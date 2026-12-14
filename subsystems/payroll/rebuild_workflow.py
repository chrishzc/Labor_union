"""
File: rebuild_workflow.py
Description: 以正式服務、費率、到期日與既有付款歷史重建 Payroll obligations。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from typing import Callable, Literal, Protocol

from domains.payroll.calculation import (
    AssignmentRateSnapshot,
    CasePayrollCandidate,
    OfficialAssignmentServiceFacts,
    PayrollAdjustment,
    PayrollTerms,
    build_case_payroll_candidate,
)
from domains.payroll.historical_calculation import HistoricalCasePayrollCandidate
from domains.orders.lifecycle import OrderLifecycleStatus
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from shared_kernel.money import MoneyNTD
from shared_kernel.ports import UnitOfWork
from shared_kernel.validation import (
    require_canonical_text,
    require_nonnegative_integer,
)

_IDENTITY_MAXIMUM_LENGTH = 191
_SOURCE_SYNC_REASON = "系統依已確認服務資料同步月嫂應付"


class StaffObligationActionKind(StrEnum):
    CREATE = "create"
    REPLACE_UNPAID = "replace_unpaid"
    APPEND_FROZEN_DELTA = "append_frozen_delta"
    UNCHANGED = "unchanged"


@dataclass(frozen=True, slots=True)
class ExistingStaffObligation:
    assignment_identity: str
    obligation_identity: str
    amount_due: MoneyNTD
    payout_history_exists: bool
    due_date: date | None
    handover_corrections_exist: bool = False

    def __post_init__(self) -> None:
        require_canonical_text(self.assignment_identity, "assignment identity", _IDENTITY_MAXIMUM_LENGTH)
        require_canonical_text(self.obligation_identity, "obligation identity", _IDENTITY_MAXIMUM_LENGTH)
        if not isinstance(self.amount_due, MoneyNTD):
            raise TypeError("staff obligation amount must be MoneyNTD")
        require_nonnegative_integer(self.amount_due.amount, "staff obligation amount")
        if not isinstance(self.payout_history_exists, bool):
            raise TypeError("payout history flag must be bool")
        if self.due_date is not None and not isinstance(self.due_date, date):
            raise TypeError("staff obligation due date must be a date")


@dataclass(frozen=True, slots=True)
class PayrollRebuildFacts:
    case_no: str
    payroll_version: int
    service_facts: tuple[OfficialAssignmentServiceFacts, ...]
    rate_snapshots: tuple[AssignmentRateSnapshot, ...]
    terms: PayrollTerms
    adjustments: tuple[PayrollAdjustment, ...]
    existing_obligations: tuple[ExistingStaffObligation, ...]
    staff_payment_due_date: date | None
    order_status: OrderLifecycleStatus | None = None
    recalculate_projected_due_date: bool = False

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", _IDENTITY_MAXIMUM_LENGTH)
        require_nonnegative_integer(self.payroll_version, "payroll version")
        if self.staff_payment_due_date is not None and not isinstance(
            self.staff_payment_due_date, date
        ):
            raise TypeError("staff payment due date must be a date")


@dataclass(frozen=True, slots=True)
class StaffObligationAction:
    assignment_identity: str
    obligation_identity: str
    action: StaffObligationActionKind
    before_amount: MoneyNTD
    after_amount: MoneyNTD
    delta_amount: MoneyNTD
    due_date: date | None


@dataclass(frozen=True, slots=True)
class PayrollRebuildPreview:
    payroll: CasePayrollCandidate | HistoricalCasePayrollCandidate
    actions: tuple[StaffObligationAction, ...]
    payroll_version: int
    fingerprint: PreviewFingerprint


@dataclass(frozen=True, slots=True)
class PayrollRebuildRequest:
    case_no: str
    expected_payroll_version: ExpectedVersion
    preview_fingerprint: PreviewFingerprint
    idempotency_key: IdempotencyKey
    actor: ActorContext
    reason: str
    correlation_id: CorrelationId

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", 50)
        require_canonical_text(self.reason, "rebuild reason", 500, allow_empty=True)


@dataclass(frozen=True, slots=True)
class PayrollRebuildReceipt:
    case_no: str
    payroll_version: int
    action_count: int
    total_payable: MoneyNTD
    preview_fingerprint: PreviewFingerprint
    backfill_result: CompletedPayrollBackfillResult | None = None


@dataclass(frozen=True, slots=True)
class StoredPayrollReceipt:
    command_fingerprint: PreviewFingerprint
    receipt: PayrollRebuildReceipt


@dataclass(frozen=True, slots=True)
class PayrollRebuildPersistence:
    request: PayrollRebuildRequest
    preview: PayrollRebuildPreview
    command_fingerprint: PreviewFingerprint
    receipt: PayrollRebuildReceipt
    created_assignments_only: bool = False
    synchronize_funding: bool = True
    synchronize_due_date: bool = True


@dataclass(frozen=True, slots=True)
class CompletedPayrollBackfillResult:
    action: Literal["created", "unchanged", "skipped"]
    reason: str | None = None
    created_assignment_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class DurablePayrollBackfillIdentity:
    key: IdempotencyKey
    correlation_id: CorrelationId


@dataclass(frozen=True, slots=True)
class ExistingServicePayOwner:
    assignment_id: int
    staff_id: int
    cancelled: bool


def missing_payroll_assignments(
    assignments: tuple[tuple[int, int], ...],
    existing: tuple[ExistingServicePayOwner, ...],
    *,
    assignment_id: int | None,
    staff_id: int | None,
) -> tuple[frozenset[int], str | None]:
    selected = tuple(
        (aid, sid) for aid, sid in assignments
        if (assignment_id is None or aid == assignment_id) and (staff_id is None or sid == staff_id)
    )
    if not selected or ((assignment_id is not None or staff_id is not None) and len(selected) != 1):
        return frozenset(), "payroll_backfill_assignment_unconfirmed"

    current = set(assignments)
    eligible: set[int] = set()
    reason = None
    for aid, sid in selected:
        originals = tuple(row for row in existing if row.assignment_id == aid)
        live = tuple(row for row in originals if not row.cancelled)
        stale = any(row.staff_id == sid and (row.assignment_id, row.staff_id) not in current for row in existing)
        if (len(live) > 1 or stale or any(row.staff_id != sid for row in originals)
                or (originals and not live)):
            reason = "payroll_backfill_original_obligation_conflict"
        elif not originals:
            eligible.add(aid)
    return frozenset(eligible), reason


def payroll_backfill_source_reason(error: ValueError) -> str:
    code = str(error)
    return code if code.isascii() and code.isidentifier() and "_" in code else "payroll_backfill_source_unavailable"


class PayrollRebuildRepository(Protocol):
    def load(self, case_no: str, *, for_update: bool) -> PayrollRebuildFacts: ...

    def find_receipt(self, key: IdempotencyKey) -> StoredPayrollReceipt | None: ...

    def find_legacy_backfill_created_assignment_ids(
        self, key: IdempotencyKey, receipt: PayrollRebuildReceipt,
    ) -> tuple[int, ...]: ...

    def persist_rebuild(self, persistence: PayrollRebuildPersistence) -> None: ...

    def resolve_handover_obligations(
        self, facts: PayrollRebuildFacts, *, for_update: bool,
    ) -> PayrollRebuildFacts: ...


class PayrollRebuildError(Exception):
    def __init__(self, error: TypedError) -> None:
        super().__init__(error.message)
        self.error = error


class PayrollRebuildWorkflow:
    def __init__(
        self,
        repository: PayrollRebuildRepository,
        unit_of_work_factory: Callable[[], UnitOfWork],
    ) -> None:
        self._repository = repository
        self._unit_of_work_factory = unit_of_work_factory

    def preview(self, case_no: str) -> PayrollRebuildPreview:
        return _build_preview(self._repository.load(case_no, for_update=False))

    def apply(self, request: PayrollRebuildRequest) -> PayrollRebuildReceipt:
        try:
            return self._apply_transaction(request)
        except PayrollRebuildError:
            raise
        except (TypeError, ValueError) as error:
            raise _request_validation_error(request, error) from error

    def _apply_transaction(self, request):
        command_fingerprint = _command_fingerprint(request)
        with self._unit_of_work_factory() as unit_of_work:
            replay = self._find_replay(request, command_fingerprint)
            if replay:
                unit_of_work.commit()
                return replay
            preview = self._fresh_preview(request)
            receipt = _receipt(request, preview)
            self._persist(request, preview, command_fingerprint, receipt)
            unit_of_work.commit()
            return receipt

    def synchronize_in_unit_of_work(self, case_no, *, actor, key, correlation_id):
        """Automatic source-fact synchronization; the caller owns commit/rollback."""
        facts = self._repository.load(case_no, for_update=True)
        if facts.order_status is OrderLifecycleStatus.ESTABLISHED_UNSERVED:
            return facts.staff_payment_due_date
        preview = self._synchronization_preview(facts, for_update=True)
        if all(action.action is StaffObligationActionKind.UNCHANGED for action in preview.actions):
            if any(item.tiered_pricing for item in preview.payroll.assignments):
                self._repository.synchronize_installments(case_no, preview.payroll)
            return facts.staff_payment_due_date
        self.persist_source_preview(case_no, preview, actor=actor, key=key, correlation_id=correlation_id)
        return facts.staff_payment_due_date

    def completion_sources_are_ready(self, case_no: str) -> bool:
        """Read current synchronization prerequisites without locking or writing."""
        try:
            facts = self._repository.load(case_no, for_update=False)
            if facts.order_status is not OrderLifecycleStatus.IN_SERVICE or not facts.service_facts:
                return False
            self._synchronization_preview(facts, for_update=False)
        except (PayrollRebuildError, ValueError):
            return False
        return True

    def _synchronization_preview(
        self, facts: PayrollRebuildFacts, *, for_update: bool,
    ) -> PayrollRebuildPreview:
        if not any(item.handover_corrections_exist for item in facts.existing_obligations):
            return _build_preview(facts)
        facts = self._repository.resolve_handover_obligations(facts, for_update=for_update)
        payroll = build_case_payroll_candidate(
            facts.service_facts, facts.rate_snapshots, facts.terms, facts.adjustments,
        )
        actions = _build_actions(
            payroll,
            facts.existing_obligations,
            facts.staff_payment_due_date,
            recalculate_due_date=facts.recalculate_projected_due_date,
        )
        if any(action.action is not StaffObligationActionKind.UNCHANGED for action in actions):
            raise ValueError("payroll_handover_settlement_required")
        return _preview_result(facts, payroll, actions)

    def backfill_completed_in_unit_of_work(
        self,
        facts: PayrollRebuildFacts,
        existing: tuple[ExistingServicePayOwner, ...],
        *,
        actor: ActorContext,
        key: IdempotencyKey,
        correlation_id: CorrelationId,
        assignment_id: int | None,
        staff_id: int | None,
        record_durable_result: bool = False,
        synchronize_funding: bool = True,
        formal_historical: bool = False,
    ) -> CompletedPayrollBackfillResult:
        historical = facts.order_status is OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED and formal_historical
        if facts.order_status is not OrderLifecycleStatus.COMPLETED and not historical:
            return CompletedPayrollBackfillResult("skipped", "payroll_backfill_order_not_completed")
        assignments = tuple(
            (int(item.assignment_identity.removeprefix("assignment:")), item.staff_id)
            for item in facts.service_facts if item.effective
        )
        missing, reason = missing_payroll_assignments(
            assignments, existing, assignment_id=assignment_id, staff_id=staff_id,
        )
        if not missing:
            if reason:
                return CompletedPayrollBackfillResult("skipped", reason)
            return CompletedPayrollBackfillResult("unchanged")
        if historical and (existing or facts.existing_obligations):
            # An earlier obligation could already cover service now attributed to
            # a second caregiver. The unattended backfill cannot infer ownership
            # from staff identity; route partial cases to the correction preview.
            return CompletedPayrollBackfillResult("skipped", "payroll_backfill_original_obligation_conflict")
        if historical and len(missing) != len(assignments):
            return CompletedPayrollBackfillResult("skipped", "payroll_backfill_assignment_unconfirmed")
        if any(item.handover_corrections_exist for item in facts.existing_obligations):
            return CompletedPayrollBackfillResult("skipped", "payroll_handover_settlement_required")
        if historical and facts.staff_payment_due_date is None:
            return CompletedPayrollBackfillResult("skipped", "payroll_completion_due_date_basis_missing")
        try:
            payroll = build_case_payroll_candidate(facts.service_facts, facts.rate_snapshots, facts.terms, facts.adjustments)
        except ValueError as error:
            return CompletedPayrollBackfillResult("skipped", payroll_backfill_source_reason(error))

        identities = {f"assignment:{aid}": aid for aid in missing}
        actions = tuple(
            _new_obligation_action(item, facts.staff_payment_due_date)
            for item in payroll.assignments
            if item.assignment_identity in identities and item.total_payable.amount > 0
        )
        if not actions:
            return CompletedPayrollBackfillResult("skipped", "payroll_backfill_no_positive_service_pay")
        created = tuple(identities[action.assignment_identity] for action in actions)
        if len(created) != len(missing) and reason is None:
            reason = "payroll_backfill_no_positive_service_pay"
        result = CompletedPayrollBackfillResult("created", reason, created)
        self.persist_source_preview(
            facts.case_no, _preview_result(facts, payroll, actions),
            actor=actor, key=key, correlation_id=correlation_id, created_assignments_only=True,
            backfill_result=result if record_durable_result else None,
            synchronize_funding=synchronize_funding and not historical,
            synchronize_due_date=not historical,
        )
        return result

    def find_durable_backfill_replay(
        self, case_no: str, *, actor: ActorContext, identity: DurablePayrollBackfillIdentity,
    ) -> CompletedPayrollBackfillResult | None:
        stored = self._repository.find_receipt(identity.key)
        if stored is None:
            return None
        receipt = stored.receipt
        if receipt.case_no == case_no and receipt.payroll_version > 0:
            request = PayrollRebuildRequest(
                case_no, ExpectedVersion(receipt.payroll_version - 1), receipt.preview_fingerprint,
                identity.key, actor, _SOURCE_SYNC_REASON, identity.correlation_id,
            )
            if stored.command_fingerprint == _command_fingerprint(request):
                if receipt.backfill_result is not None:
                    return receipt.backfill_result
                created = self._repository.find_legacy_backfill_created_assignment_ids(identity.key, receipt)
                if created and len(created) == receipt.action_count:
                    return CompletedPayrollBackfillResult("created", created_assignment_ids=created)
        raise PayrollRebuildError(TypedError(
            ErrorCategory.IDEMPOTENCY_MISMATCH, "idempotency_conflict",
            "Idempotency key was used by another Payroll command.", identity.correlation_id,
        ))

    def persist_source_preview(
        self,
        case_no: str,
        preview: PayrollRebuildPreview,
        *,
        actor: ActorContext,
        key: IdempotencyKey,
        correlation_id: CorrelationId,
        created_assignments_only: bool = False,
        backfill_result: CompletedPayrollBackfillResult | None = None,
        synchronize_funding: bool = True,
        synchronize_due_date: bool = True,
        reason: str = _SOURCE_SYNC_REASON,
    ) -> None:
        request = PayrollRebuildRequest(case_no, ExpectedVersion(preview.payroll_version), preview.fingerprint,
            key, actor, reason, correlation_id)
        command = _command_fingerprint(request)
        replay = self._find_replay(request, command)
        if replay is None:
            self._persist(
                request, preview, command, replace(_receipt(request, preview), backfill_result=backfill_result),
                created_assignments_only=created_assignments_only, synchronize_funding=synchronize_funding,
                synchronize_due_date=synchronize_due_date,
            )

    def _find_replay(self, request, command_fingerprint):
        stored = self._repository.find_receipt(request.idempotency_key)
        if stored is None:
            return None
        if stored.command_fingerprint == command_fingerprint:
            return stored.receipt
        raise _error(
            request,
            ErrorCategory.IDEMPOTENCY_MISMATCH,
            "idempotency_conflict",
            "Idempotency key was used by another Payroll command.",
        )

    def _fresh_preview(self, request):
        facts = self._repository.load(request.case_no, for_update=True)
        if facts.payroll_version != request.expected_payroll_version.value:
            raise _error(request, ErrorCategory.CONFLICT, "payroll_candidate_stale", "Payroll version changed before Apply.", current_version=facts.payroll_version)
        preview = _build_preview(facts)
        if preview.fingerprint != request.preview_fingerprint:
            raise _error(request, ErrorCategory.CONFLICT, "payroll_candidate_stale", "Payroll root facts changed after Preview.", current_version=facts.payroll_version)
        return preview

    def _persist(self, request, preview, command_fingerprint, receipt, *,
                 created_assignments_only=False, synchronize_funding=True, synchronize_due_date=True) -> None:
        if created_assignments_only and any(action.action is not StaffObligationActionKind.CREATE for action in preview.actions):
            raise ValueError("payroll_backfill_may_only_create")
        self._repository.persist_rebuild(PayrollRebuildPersistence(
            request, preview, command_fingerprint, receipt, created_assignments_only, synchronize_funding,
            synchronize_due_date,
        ))


def _build_preview(facts: PayrollRebuildFacts) -> PayrollRebuildPreview:
    if facts.order_status is OrderLifecycleStatus.ESTABLISHED_UNSERVED:
        raise PayrollRebuildError(TypedError(
            ErrorCategory.DOMAIN_BLOCKED,
            "payroll_zero_service_terminated",
            "成立後未服務案件應沿原帳務更正流程處理，不可依登記服務量重建薪資。",
            CorrelationId("payroll-rebuild-preview"),
        ))
    if any(item.handover_corrections_exist for item in facts.existing_obligations):
        raise ValueError("payroll_handover_settlement_required")
    payroll = build_case_payroll_candidate(facts.service_facts, facts.rate_snapshots, facts.terms, facts.adjustments)
    return _preview_result(
        facts,
        payroll,
        _build_actions(
            payroll,
            facts.existing_obligations,
            facts.staff_payment_due_date,
            recalculate_due_date=facts.recalculate_projected_due_date,
        ),
    )


def _preview_result(facts, payroll, actions) -> PayrollRebuildPreview:
    return build_source_preview(facts.case_no, facts.payroll_version, payroll, actions)


def build_source_preview(case_no, payroll_version, payroll, actions) -> PayrollRebuildPreview:
    return PayrollRebuildPreview(
        payroll,
        actions,
        payroll_version,
        fingerprint_payload({
            "case_no": case_no,
            "payroll_version": payroll_version,
            "payroll_fingerprint": payroll.fingerprint.value,
            "actions": tuple(_action_payload(item) for item in actions),
        }),
    )


def _build_actions(payroll, existing_obligations, staff_payment_due_date, *, recalculate_due_date=False):
    existing = {item.assignment_identity: item for item in existing_obligations}
    if len(existing) != len(existing_obligations):
        raise ValueError("invalid_payroll_facts")
    candidate_actions = tuple(
        _obligation_action(
            item,
            existing.get(item.assignment_identity),
            staff_payment_due_date,
            recalculate_due_date=recalculate_due_date,
        )
        for item in payroll.assignments
    )
    candidate_identities = {item.assignment_identity for item in payroll.assignments}
    removed_actions = tuple(_removed_obligation_action(item) for identity, item in sorted(existing.items()) if identity not in candidate_identities)
    return candidate_actions + removed_actions


def _obligation_action(candidate, existing, staff_payment_due_date, *, recalculate_due_date=False):
    if existing is None:
        return _new_obligation_action(candidate, staff_payment_due_date)
    delta = candidate.total_payable - existing.amount_due
    if existing.payout_history_exists:
        due_date = existing.due_date
    elif recalculate_due_date and staff_payment_due_date is not None:
        due_date = staff_payment_due_date
    else:
        due_date = existing.due_date or staff_payment_due_date
    return StaffObligationAction(
        candidate.assignment_identity,
        existing.obligation_identity,
        _existing_action_kind(existing, delta, due_date),
        existing.amount_due,
        candidate.total_payable,
        delta,
        due_date,
    )


def _new_obligation_action(candidate, due_date):
    zero = MoneyNTD(0)
    return StaffObligationAction(candidate.assignment_identity, f"staff-obligation:{candidate.assignment_identity}", StaffObligationActionKind.CREATE, zero, candidate.total_payable, candidate.total_payable, due_date)


def _removed_obligation_action(existing):
    zero = MoneyNTD(0)
    delta = zero - existing.amount_due
    return StaffObligationAction(existing.assignment_identity, existing.obligation_identity, _existing_action_kind(existing, delta, existing.due_date), existing.amount_due, zero, delta, existing.due_date)


def _existing_action_kind(existing, delta, due_date):
    if delta.is_zero:
        if not existing.payout_history_exists and due_date is not None and due_date != existing.due_date:
            return StaffObligationActionKind.REPLACE_UNPAID
        return StaffObligationActionKind.UNCHANGED
    if existing.payout_history_exists:
        return StaffObligationActionKind.APPEND_FROZEN_DELTA
    return StaffObligationActionKind.REPLACE_UNPAID


def _action_payload(action) -> dict[str, object]:
    return {
        "assignment_identity": action.assignment_identity,
        "obligation_identity": action.obligation_identity,
        "action": action.action.value,
        "before_amount_ntd": action.before_amount.amount,
        "after_amount_ntd": action.after_amount.amount,
        "delta_amount_ntd": action.delta_amount.amount,
        "due_date": action.due_date.isoformat() if action.due_date else None,
    }


def _command_fingerprint(request) -> PreviewFingerprint:
    return fingerprint_payload({
        "case_no": request.case_no,
        "expected_payroll_version": request.expected_payroll_version.value,
        "preview_fingerprint": request.preview_fingerprint.value,
        "actor_id": request.actor.actor_id,
        "reason": request.reason,
    })


def _receipt(request, preview) -> PayrollRebuildReceipt:
    return PayrollRebuildReceipt(
        request.case_no,
        preview.payroll_version + 1,
        sum(item.action is not StaffObligationActionKind.UNCHANGED for item in preview.actions),
        preview.payroll.total_payable,
        preview.fingerprint,
    )


def _error(request, category, code, message, *, current_version=None) -> PayrollRebuildError:
    return PayrollRebuildError(TypedError(category, code, message, request.correlation_id, current_version=_expected_version(current_version)))


def _expected_version(current_version):
    return None if current_version is None else ExpectedVersion(current_version)


def _request_validation_error(request, error):
    code = str(error) or "invalid_payroll_facts"
    category = ErrorCategory.CONFLICT if code == "payroll_candidate_stale" else ErrorCategory.DOMAIN_BLOCKED if code in {"staff_obligation_frozen", "payroll_handover_settlement_required"} else ErrorCategory.VALIDATION
    return _error(request, category, code, "Payroll rebuild root facts or persistence state are invalid.")


__all__ = [
    "ExistingStaffObligation", "PayrollRebuildError", "PayrollRebuildFacts",
    "PayrollRebuildPersistence", "PayrollRebuildPreview", "PayrollRebuildReceipt",
    "PayrollRebuildRequest", "PayrollRebuildWorkflow", "StaffObligationAction",
    "StaffObligationActionKind", "StoredPayrollReceipt",
]
