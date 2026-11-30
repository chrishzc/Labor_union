"""Coordinate one explicitly selected subsidy receipt within Finance Import's transaction."""

from collections.abc import Callable
import re
from dataclasses import asdict, dataclass
from typing import Any, Literal, Protocol

from domains.client_finance.subsidy_funded_settlement import (
    AppliedCoverage,
    CoverageFacts,
    CoverageStatus,
    CustomerCash,
    ReceivableCoverageProof,
    plan_subsidy_funded_settlement,
)
from domains.finance_import.planning import SubsidyClientObligationSelection
from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
    CoverageReceiptLineage,
    CoverageReceiptPayload,
    CoverageReceiptTarget,
    CoverageTargetProof,
    SubsidyCoverageReceiptConflict,
)
from infrastructure.mysql.client_subsidy_disbursement_facts import (
    read_selected_bank_staff_payout,
    read_subsidy_disbursement_facts,
)
from infrastructure.mysql.client_subsidy_obligation_writer import (
    PreparedCoverageTarget,
    PreparedCoverageWrite,
    VerifiedCoverageSource,
    apply_subsidy_obligation_balance,
)
from shared_kernel.fingerprints import fingerprint_payload
from subsystems.finance_import.import_workflow import (
    FinanceDispatchOutcome,
    FinanceImportApplyRequest,
    FinanceImportDispatchResult,
    SubsidyCoverageRejected,
)


@dataclass(frozen=True, slots=True)
class LockedCoverageTarget:
    case_no: str
    account_version: int
    target: PreparedCoverageTarget


@dataclass(frozen=True, slots=True)
class ClientFinanceCoverageFacts:
    total_ntd: int | None
    subsidy_ntd: int | None
    cash: CustomerCash | None
    billing_basis: Literal["gross", "net"] | None
    applied: tuple[AppliedCoverage, ...] = ()


class ClientFinanceCoverageEvidence(Protocol):
    def lock_original_target(
        self, connection: Any, selection: SubsidyClientObligationSelection,
    ) -> LockedCoverageTarget:
        """Lock Orders then Client Finance and the original target before Staff Payables."""

    def read_fresh_case_facts(
        self, connection: Any, target: LockedCoverageTarget,
    ) -> ClientFinanceCoverageFacts:
        """Read formal T/S, net allocated customer cash, billing basis, and coverage lineage.

        Reads must observe the transaction's writes and current source-owner facts,
        not an earlier consistent-read snapshot or an estimate.
        """


class MySqlSubsidyCoverageCoordinator:
    """Requires the real source-owner adapter before enabling the review entry point."""

    def __init__(self, connection: Any, evidence: ClientFinanceCoverageEvidence) -> None:
        self._connection, self._evidence = connection, evidence

    def prepare(
        self, selection: SubsidyClientObligationSelection, request: FinanceImportApplyRequest,
    ) -> Callable[[FinanceImportDispatchResult], None]:
        row = re.fullmatch(r"finance-import-row:([1-9][0-9]{0,18})", selection.review_row_identity)
        if row is None:
            raise SubsidyCoverageRejected("subsidy_coverage_bank_row_invalid")
        bank_row_id = _positive_id(row[1])
        target = self._evidence.lock_original_target(self._connection, selection)
        if (target.case_no != selection.case_no
                or target.target.identity != selection.original_client_obligation_identity):
            raise SubsidyCoverageRejected("subsidy_coverage_target_scope_mismatch")

        def complete(result: FinanceImportDispatchResult) -> None:
            reference = result.result_reference
            if (result.row_identity != selection.review_row_identity
                    or result.outcome is not FinanceDispatchOutcome.RECONCILED
                    or reference is None or not re.fullmatch(r"staff-payables:[0-9a-f]{64}", reference)):
                raise SubsidyCoverageRejected("subsidy_coverage_posting_reference_invalid")
            self._complete(request, target, bank_row_id, reference)

        return complete

    def _complete(
        self, request: FinanceImportApplyRequest, target: LockedCoverageTarget,
        bank_row_id: int, posting_reference: str,
    ) -> None:
        case_no = target.case_no
        client = self._evidence.read_fresh_case_facts(self._connection, target)
        with self._connection.cursor() as cursor:
            actual = read_selected_bank_staff_payout(cursor, case_no, bank_row_id)
            disbursement = read_subsidy_disbursement_facts(cursor, case_no)
        if actual is None or actual not in disbursement.staff_payouts:
            raise SubsidyCoverageRejected("subsidy_coverage_bank_allocation_unverified")
        plan = plan_subsidy_funded_settlement(CoverageFacts(
            case_no, client.total_ntd, client.subsidy_ntd, client.cash, disbursement.government,
            disbursement.staff_payouts, disbursement.customer_refunds,
            (ReceivableCoverageProof(
                case_no, actual.allocation_id, target.target.identity, request.preview_fingerprint.value,
                actual.allocated_ntd, target.target.remaining_ntd,
            ),),
            client.applied, client.billing_basis, disbursement.conflicting_evidence,
        ))
        # The selected command must prove one write for this bank row. Existing
        # same-command replay happens before dispatch; never re-credit old rows.
        credit = plan.credits[0] if len(plan.credits) == 1 else None
        if plan.status is not CoverageStatus.READY or credit is None or credit.payout_allocation_id != actual.allocation_id:
            raise SubsidyCoverageRejected(plan.reason or "subsidy_coverage_not_ready")
        allocation_id = _positive_id(credit.payout_allocation_id)
        government_id = _positive_id(credit.government_member_id)
        try:
            lineage = CoverageReceiptLineage(
                case_no, tuple(_client_receipt_id(i) for i in credit.customer_receipt_ids),
                request.preview_fingerprint.value,
                (CoverageTargetProof(target.target.identity, target.target.current_event_id),),
            )
            fingerprint = fingerprint_payload({
                "review": request.preview_fingerprint.value,
                "posting_reference": posting_reference,
                "review_bank_row_id": bank_row_id,
                "customer_receipts": lineage.customer_receipt_ids,
                "government_receipt_id": government_id,
                "payout_allocation_id": allocation_id,
                "target": asdict(target.target),
            })
            apply_subsidy_obligation_balance(self._connection, PreparedCoverageWrite(
                CoverageReceiptPayload(
                    case_no, allocation_id, government_id,
                    tuple(CoverageReceiptTarget(item.obligation_id, item.covered_ntd) for item in credit.targets),
                    request.actor.actor_id, request.reason,
                    lineage=lineage,
                ),
                VerifiedCoverageSource(case_no, allocation_id, government_id, actual.allocated_ntd, "gross"),
                target.account_version, fingerprint.value, (target.target,),
            ))
        except SubsidyCoverageReceiptConflict as error:
            raise SubsidyCoverageRejected(str(error)) from error


def _positive_id(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) > 2**63 - 1:
        raise SubsidyCoverageRejected("subsidy_coverage_source_identity_invalid")
    return int(value)


def _client_receipt_id(value: str) -> int:
    if not value.startswith("client:"):
        raise SubsidyCoverageRejected("subsidy_coverage_customer_receipt_identity_invalid")
    return _positive_id(value.removeprefix("client:"))
