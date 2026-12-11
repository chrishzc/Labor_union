"""Apply a prepared subsidy-coverage command inside the owner's MySQL UoW."""

import json
import re
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any, Iterable, Literal, Mapping

from domains.client_finance.obligation_balance_projection import (
    BalanceReconciliationNeeded,
    ObligationBalance,
    ObligationBalanceFacts,
)
from domains.client_finance.subsidy_funded_settlement import (
    AppliedCoverage,
    CoverageFacts,
    CoveragePlan,
    CoverageStatus,
    CustomerCash,
    SettledGeneralRefund,
    GovernmentFunding,
    PayoutAllocation,
    ReceivableCoverageProof,
    plan_subsidy_funded_settlement,
)
from domains.finance_import.statement_archive import CaseArrangement, ReconciledSubsidyEvidence
from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
    CoverageReceiptLineage,
    CoverageReceiptPayload,
    CoverageReceiptReversal,
    CoverageReceiptTarget,
    CoverageReceipts,
    CoverageTargetProof,
    MySqlClientSubsidyCoverageReceipts,
    StoredCoverageReceipt,
    SubsidyCoverageReceiptConflict,
)
from infrastructure.mysql.client_subsidy_obligation_balance import (
    load_case_obligation_balances,
    project_case_obligation_balances,
)
from shared_kernel.money import MoneyNTD


@dataclass(frozen=True, slots=True)
class PreparedCoverageTarget:
    identity: str
    nominal_ntd: int
    cash_ntd: int
    manual_relief_ntd: int
    remaining_ntd: int
    current_event_id: int


@dataclass(frozen=True, slots=True)
class VerifiedCoverageSource:
    """Source-owner evidence from this transaction, not a user-supplied assertion."""

    case_no: str
    payout_allocation_id: int
    government_period_receipt_id: int
    covered_ntd: int
    billing_basis: Literal["gross"]
    reversal_event_identity: str | None = None


@dataclass(frozen=True, slots=True)
class PreparedCoverageWrite:
    receipt: CoverageReceiptPayload
    source: VerifiedCoverageSource
    expected_account_version: int
    preview_fingerprint: str
    targets: tuple[PreparedCoverageTarget, ...]


class SubsidyCoverageLockContention(RuntimeError):
    """Coverage evidence could not be locked; retry the original command."""


def _reject(reason: str) -> None:
    raise SubsidyCoverageReceiptConflict(reason)


def apply_subsidy_obligation_balance(
    connection: Any, command: PreparedCoverageWrite, *, account_version_already_advanced: bool = False,
) -> StoredCoverageReceipt:
    """Never commits; caller must roll back the entire owner transaction on error."""
    receipt, source = command.receipt, command.source
    expected = command.expected_account_version
    reversal = receipt.reversal
    targets = {t.identity: t for t in command.targets}
    amounts = {t.obligation_identity: t.amount_ntd for t in receipt.targets}
    if (type(expected) is not int or not 0 <= expected < 2**64 - 1
            or not isinstance(command.preview_fingerprint, str)
            or not re.fullmatch(r"[0-9a-f]{64}", command.preview_fingerprint)
            or len(targets) != len(command.targets) or targets.keys() != amounts.keys()):
        _reject("subsidy_coverage_invalid_prepared_write")
    resulting_version = expected if account_version_already_advanced else expected + 1
    if account_version_already_advanced and (reversal is None or expected == 0):
        _reject("subsidy_coverage_invalid_prepared_write")
    if (source.case_no != receipt.case_no or source.payout_allocation_id != receipt.payout_allocation_id
            or source.government_period_receipt_id != receipt.government_period_receipt_id
            or source.covered_ntd != sum(amounts.values()) or source.billing_basis != "gross"
            or source.reversal_event_identity != (reversal.source_event_identity if reversal else None)):
        _reject("subsidy_coverage_source_mismatch")

    repository = MySqlClientSubsidyCoverageReceipts(connection)
    with connection.cursor() as cursor:
        account_version = _lock_case_account(cursor, receipt.case_no)
        existing = repository.load(receipt.case_no, receipt.payout_allocation_id,
                                   reversal=reversal is not None, lock=True)
        if existing is not None:
            cursor.execute("SELECT preview_fingerprint FROM client_finance_apply_receipts WHERE id=%s FOR UPDATE",
                           (existing.id,))
            if (existing.payload != receipt or existing.resulting_account_version != resulting_version
                    or cursor.fetchone()["preview_fingerprint"] != command.preview_fingerprint):
                _reject("subsidy_coverage_receipt_conflict")
            return existing
        if account_version != expected:
            _reject("subsidy_coverage_account_stale")
        lineage = receipt.lineage
        if lineage is None:
            raise SubsidyCoverageReceiptConflict("subsidy_coverage_source_lineage_required")
        if not reversal and (
            {p.obligation_identity: p.original_event_id for p in lineage.target_proofs}
            != {identity: t.current_event_id for identity, t in targets.items()}
        ):
            _reject("subsidy_coverage_target_proof_mismatch")
        if reversal:
            original = repository.load(receipt.case_no, receipt.payout_allocation_id, lock=True)
            if (original is None or original.id != reversal.original_receipt_id
                    or original.payload.targets != receipt.targets
                    or original.payload.lineage != receipt.lineage
                    or original.payload.government_period_receipt_id != receipt.government_period_receipt_id):
                _reject("subsidy_coverage_reversal_lineage_mismatch")

        rows = _lock_case_receivables(cursor, receipt.case_no)
        if not targets.keys() <= rows.keys():
            _reject("subsidy_coverage_target_missing")
        facts = tuple(_facts(cursor, receipt.case_no, identity, row) for identity, row in rows.items())
        previous = load_case_obligation_balances(repository, receipt.case_no, facts, lock=True)
        if isinstance(previous, BalanceReconciliationNeeded):
            _reject(previous.reason.value)
        before = {balance.facts.identity: balance for balance in previous}
        for identity, target in targets.items():
            row, balance = rows[identity], before[identity]
            if (target.current_event_id != row["current_event_id"]
                    or target.nominal_ntd != balance.facts.nominal.amount
                    or target.cash_ntd != balance.facts.cash_received.amount
                    or target.manual_relief_ntd != balance.facts.manual_relief.amount):
                _reject("subsidy_coverage_obligation_facts_changed")
            if (balance.due.amount != row["amount_due_ntd"]
                    or balance.settled != (row["status"] == "settled")):
                _reject("subsidy_coverage_nominal_unverified")
            if target.remaining_ntd != balance.due.amount:
                _reject("subsidy_coverage_obligation_facts_changed")
            if ((not reversal and amounts[identity] > balance.due.amount)
                    or (reversal and amounts[identity] > balance.subsidy_coverage.amount)):
                _reject("subsidy_coverage_exceeds_balance")

        result = repository.record(receipt, preview_fingerprint=command.preview_fingerprint,
                                   resulting_account_version=resulting_version)
        projected = load_case_obligation_balances(repository, receipt.case_no, facts, lock=True)
        if isinstance(projected, BalanceReconciliationNeeded):
            _reject(projected.reason.value)
        for balance in projected:
            identity = balance.facts.identity
            if identity not in targets:
                continue
            cursor.execute(
                "UPDATE client_obligations SET amount_due_ntd=%s,status=%s,projection_version=%s "
                "WHERE case_no=%s AND obligation_identity=%s AND projection_version=%s",
                (balance.due.amount, "settled" if balance.settled else "open", resulting_version,
                 receipt.case_no, identity, rows[identity]["projection_version"]),
            )
            if cursor.rowcount != 1:
                _reject("subsidy_coverage_projection_stale")
        if not account_version_already_advanced:
            cursor.execute("UPDATE client_finance_accounts SET aggregate_version=%s "
                           "WHERE case_no=%s AND aggregate_version=%s",
                           (expected + 1, receipt.case_no, expected))
            if cursor.rowcount != 1:
                _reject("subsidy_coverage_account_stale")
        return result


def _lock_case_account(cursor: Any, case_no: str) -> int:
    cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
    if not cursor.fetchone():
        _reject("subsidy_coverage_case_missing")
    cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE",
                   (case_no,))
    account = cursor.fetchone()
    if not account:
        _reject("subsidy_coverage_account_missing")
    return int(account["aggregate_version"])


def _lock_case_receivables(cursor: Any, case_no: str) -> dict[str, dict[str, Any]]:
    cursor.execute(
        "SELECT o.obligation_identity,o.current_event_id,o.amount_due_ntd,o.projection_version,o.status,"
        "e.after_amount_ntd AS nominal FROM client_obligations o "
        "JOIN client_obligation_events e ON e.id=o.current_event_id AND e.case_no=o.case_no "
        "AND e.obligation_identity=o.obligation_identity "
        "WHERE o.case_no=%s AND o.direction='receivable_from_client' "
        "AND o.obligation_type IN ('deposit','first','second') AND o.status IN ('open','settled') "
        "ORDER BY o.obligation_identity FOR UPDATE", (case_no,),
    )
    rows = {row["obligation_identity"]: row for row in cursor.fetchall()}
    return rows


def reverse_subsidy_coverage_for_source(
    connection: Any,
    *,
    case_no: str,
    source_kind: Literal["staff_allocation", "government_receipt", "customer_receipt", "general_refund"],
    source_id: int,
    source_event_identity: str,
    actor: str,
    reason: str,
    account_version_already_advanced: bool = False,
) -> tuple[StoredCoverageReceipt, ...]:
    """Compensate coverage inside the source owner's transaction without committing.

    Acquire Orders then Client before any source-owner locks, or call with both
    already locked in that order. The caller must verify the original reversal.
    Client's own reversal shares its already-advanced account version.
    """
    repository = MySqlClientSubsidyCoverageReceipts(connection)
    with connection.cursor() as cursor:
        version = _lock_case_account(cursor, case_no)
        originals = repository.list_active_for_source(
            case_no, source_kind=source_kind, source_id=source_id, lock=True,
        )
        if not originals:
            return ()
        rows = _lock_case_receivables(cursor, case_no)
        facts = tuple(_facts(cursor, case_no, identity, row) for identity, row in rows.items())
    applied: list[StoredCoverageReceipt] = []
    for original in originals:
        balances = load_case_obligation_balances(repository, case_no, facts, lock=True)
        if isinstance(balances, BalanceReconciliationNeeded):
            raise SubsidyCoverageReceiptConflict(balances.reason.value)
        before = {balance.facts.identity: balance for balance in balances}
        payload = original.payload
        targets = []
        for item in payload.targets:
            identity = item.obligation_identity
            if identity not in before:
                raise SubsidyCoverageReceiptConflict("subsidy_coverage_target_missing")
            balance = before[identity]
            targets.append(PreparedCoverageTarget(
                identity, balance.facts.nominal.amount, balance.facts.cash_received.amount,
                balance.facts.manual_relief.amount, balance.due.amount, rows[identity]["current_event_id"],
            ))
        reversal = replace(payload, actor=actor, reason=reason,
                           reversal=CoverageReceiptReversal(original.id, source_event_identity))
        proof = VerifiedCoverageSource(case_no, payload.payout_allocation_id, payload.government_period_receipt_id,
                                       sum(item.amount_ntd for item in payload.targets), "gross", source_event_identity)
        fingerprint = sha256(f"subsidy-reverse:{original.id}:{source_event_identity}".encode()).hexdigest()
        applied.append(apply_subsidy_obligation_balance(
            connection, PreparedCoverageWrite(reversal, proof, version, fingerprint, tuple(targets)),
            account_version_already_advanced=account_version_already_advanced,
        ))
        if not account_version_already_advanced:
            version += 1
    return tuple(applied)


def _prepare_subsidy_coverage(connection, cursor, repository, case_no: str, *, lock: bool) -> CoveragePlan | None:
    """Evaluate the same evidence for the owner write and the read-only pending reason."""
    from infrastructure.mysql.accounting_workspace_repository import (
        MySqlAccountingWorkspaceState, query_reconciled_subsidy_evidence,
    )
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
    from infrastructure.mysql.pricing_configuration_repository import query_case_pricing_total

    rows = _coverage_stage_rows(cursor, case_no, lock=lock)
    if not _coverage_stages_eligible(rows, lock=lock):
        return None
    try:
        facts = tuple(_facts(cursor, case_no, identity, row, lock=lock) for identity, row in rows.items())
    except SubsidyCoverageReceiptConflict:
        return None
    balances = load_case_obligation_balances(repository, case_no, facts, lock=lock)
    if isinstance(balances, BalanceReconciliationNeeded) or not _coverage_balances_match(rows, balances):
        return None
    total = query_case_pricing_total(connection, case_no, for_update=lock)
    subsidy = query_case_subsidy_amount(connection, case_no, lock=lock).amount_ntd
    if total is None or subsidy is None or not _coverage_total_matches(rows, total):
        return None
    state = MySqlAccountingWorkspaceState(connection)
    if state.subsidy_plan(case_no, for_update=lock).selected_scheme != "split":
        return None
    if state.arrangement(case_no, for_update=lock).direct_confirmed:
        return None
    evidence = query_reconciled_subsidy_evidence(connection, case_no, for_update=lock)
    refund_needed = subsidy - (total - evidence.customer_received)
    ordinary_refund = (_verified_coverage_general_refunds(cursor, (case_no,), lock=lock).get(case_no)
                       if 0 < refund_needed < subsidy else None)
    customer_cash = _coverage_customer_cash(case_no, evidence, balances, ordinary_refund)
    if customer_cash is None:
        return None
    government_id = _coverage_government_receipt(cursor, case_no, subsidy, lock=lock)
    if government_id is None:
        return None
    if sum(balance.due.amount for balance in balances) == 0:
        return None
    # A NOWAIT contention here must not be read as missing evidence:
    # _coverage_staff_allocations raises SubsidyCoverageLockContention,
    # and the original entry rolls back retryably instead of committing
    # without the offset. Missing rows still return None below.
    staff_allocations = _coverage_staff_allocations(cursor, case_no, lock=lock)
    if staff_allocations is None:
        return None
    applied = _coverage_applied(repository, case_no, staff_allocations, lock=lock)
    return _plan_verified_coverage(case_no, rows, balances, total, subsidy, customer_cash, government_id,
                                   staff_allocations, applied)


def _coverage_stages_eligible(rows: dict[str, dict[str, Any]], *, lock: bool) -> bool:
    return (
        bool(rows) and len({row["obligation_type"] for row in rows.values()}) == len(rows)
        and (lock or sum(int(row["amount_due_ntd"]) > 0 for row in rows.values()) >= 2)
    )


def _coverage_balances_match(rows: dict[str, dict[str, Any]], balances: tuple[ObligationBalance, ...]) -> bool:
    before = {balance.facts.identity: balance for balance in balances}
    return all(
        before[identity].due.amount == int(row["amount_due_ntd"])
        and before[identity].settled == (row["status"] == "settled")
        for identity, row in rows.items()
    )


def _coverage_total_matches(rows: dict[str, dict[str, Any]], total: int) -> bool:
    return sum(int(row["nominal"]) for row in rows.values()) == total


def _verified_coverage_general_refunds(
    cursor: Any, case_nos: tuple[str, ...], *, lock: bool = False,
) -> dict[str, SettledGeneralRefund]:
    """Prove one fully paid same-case refund from a formal Terms correction."""
    marks = ",".join("%s" for _ in case_nos)
    cursor.execute(
        "SELECT l.case_no,l.id,l.amount_ntd, ("
        "bank.format_id IN ('sinopac','legacy') AND bank.direction='outgoing' "
        "AND COALESCE(bank.summary,'')<>'人工補登' AND l.reversal_of_entry_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM client_ledger_entries r WHERE r.reversal_of_entry_id=l.id) "
        "AND EXISTS (SELECT 1 FROM client_ledger_obligation_allocations a "
        "JOIN client_obligations o ON o.obligation_identity=a.obligation_identity "
        "JOIN client_obligations source ON source.obligation_identity=o.source_obligation_identity "
        "JOIN order_terms_apply_receipts terms ON terms.case_no=l.case_no "
        "AND o.obligation_identity=CONCAT('client-correction:',"
        "SHA2(CONCAT(terms.case_no,':',terms.idempotency_key,':merged-refund'),256)) "
        "WHERE a.ledger_entry_id=l.id AND a.amount_ntd=l.amount_ntd "
        "AND o.case_no=l.case_no AND source.case_no=l.case_no "
        "AND o.obligation_type='refund' AND o.direction='payable_to_client' AND o.status='settled' "
        "AND source.obligation_type IN ('deposit','first','second') "
        "AND NOT EXISTS (SELECT 1 FROM client_receipt_overage_dispositions overage "
        "WHERE overage.refund_obligation_identity=o.obligation_identity)) "
        "AND (SELECT COUNT(*) FROM client_ledger_obligation_allocations a WHERE a.ledger_entry_id=l.id)=1"
        ") AS verified "
        "FROM client_ledger_entries l LEFT JOIN finance_import_rows bank ON bank.id=l.finance_import_row_id "
        f"WHERE l.case_no IN ({marks}) AND l.entry_type='refund' ORDER BY l.case_no,l.id"
        + (" FOR UPDATE" if lock else ""),
        case_nos,
    )
    by_case: dict[str, list[dict[str, Any]]] = {}
    for row in cursor.fetchall():
        by_case.setdefault(str(row["case_no"]), []).append(row)
    return {
        case_no: SettledGeneralRefund(f"client:{rows[0]['id']}", int(rows[0]["amount_ntd"]))
        for case_no, rows in by_case.items()
        if len(rows) == 1 and rows[0]["verified"] and int(rows[0]["amount_ntd"]) > 0
    }


def _coverage_customer_cash(
    case_no: str, evidence: ReconciledSubsidyEvidence, balances: tuple[ObligationBalance, ...],
    general_refund: SettledGeneralRefund | None = None,
) -> CustomerCash | None:
    if evidence.ambiguous or evidence.customer_refunds or not evidence.receipts:
        return None
    receipt_ids = tuple(int(identity.split(":", 1)[1]) for identity, _ in evidence.receipts)
    amount = evidence.customer_received
    if amount <= 0 or sum(balance.facts.cash_received.amount for balance in balances) != amount:
        return None
    return CustomerCash(case_no, tuple(f"client:{receipt_id}" for receipt_id in receipt_ids), amount, general_refund)


def _plan_verified_coverage(
    case_no: str, rows: dict[str, dict[str, Any]], balances: tuple[ObligationBalance, ...],
    total: int, subsidy: int, customer_cash: CustomerCash, government_id: int,
    staff_allocations: tuple[tuple[int, int], ...], applied: tuple[AppliedCoverage, ...] | None,
) -> CoveragePlan | None:
    if applied is None:
        return None
    applied_ids = {int(item.payout_allocation_id) for item in applied}
    unapplied = tuple(item for item in staff_allocations if item[0] not in applied_ids)
    refund = customer_cash.settled_general_refund
    if refund is not None and len(staff_allocations) != 1:
        return None
    creditable = tuple((allocation_id, amount - (refund.amount_ntd if refund else 0))
                       for allocation_id, amount in unapplied)
    if sum(balance.due.amount for balance in balances) != sum(amount for _, amount in creditable):
        return None
    targets = _coverage_targets(rows, {balance.facts.identity: balance for balance in balances}, creditable)
    plan = plan_subsidy_funded_settlement(CoverageFacts(
        case_no, total, subsidy,
        customer_cash,
        GovernmentFunding(case_no, str(government_id), subsidy),
        staff_payouts=tuple(PayoutAllocation(case_no, str(allocation_id), amount)
                            for allocation_id, amount in staff_allocations),
        targets=targets or (), applied=applied, billing_basis="gross",
    ))
    if (plan.reason == "receivable_coverage_unverified" and targets is None
            and sum(balance.due.amount > 0 for balance in balances) > 1):
        return replace(plan, reason="subsidy_coverage_stage_ambiguous")
    return plan


def query_subsidy_coverage_pending_reason(connection, case_no: str) -> str | None:
    with connection.cursor() as cursor:
        plan = _prepare_subsidy_coverage(
            connection, cursor, MySqlClientSubsidyCoverageReceipts(connection), case_no, lock=False,
        )
    return _pending_coverage_reason(plan)


def _pending_coverage_reason(plan: CoveragePlan | None) -> str | None:
    return plan.reason if plan is not None and plan.reason == "subsidy_coverage_stage_ambiguous" else None


@dataclass(frozen=True, slots=True)
class _PendingCoverageFacts:
    balances: tuple[ObligationBalance, ...]
    total: int
    subsidy: int
    customer_cash: CustomerCash


def query_subsidy_coverage_pending_reason_batch(
    connection: Any,
    case_nos: tuple[str, ...],
    *,
    totals: Mapping[str, int | None],
    subsidies: Mapping[str, int | None],
    arrangements: Mapping[str, CaseArrangement],
    evidence: Mapping[str, ReconciledSubsidyEvidence],
    receipts: Mapping[str, CoverageReceipts],
) -> dict[str, str | None | LookupError | ValueError]:
    """Read split coverage reasons from one bounded snapshot of case-list facts."""
    if not case_nos:
        return {}
    result: dict[str, str | None | LookupError | ValueError] = dict.fromkeys(case_nos)
    with connection.cursor() as cursor:
        stage_rows = _group_coverage_rows(cursor, _BATCH_STAGE_SQL, case_nos)
        stages: dict[str, dict[str, dict[str, Any]]] = {}
        for case_no in case_nos:
            try:
                rows = {row["obligation_identity"]: row for row in stage_rows.get(case_no, ())}
                if _coverage_stages_eligible(rows, lock=False) and not any(
                    row["has_historical_projection"] for row in rows.values()
                ):
                    stages[case_no] = rows
            except (LookupError, ValueError) as error:
                result[case_no] = error
        if not stages:
            return result

        allocation_rows = _group_coverage_rows(cursor, _BATCH_ALLOCATION_SQL, tuple(stages))
        refund_cases = tuple(case_no for case_no in stages if (
            (total := totals[case_no]) is not None and (subsidy := subsidies[case_no]) is not None
            and 0 < subsidy - (total - evidence[case_no].customer_received) < subsidy
        ))
        refunds = _verified_coverage_general_refunds(cursor, refund_cases) if refund_cases else {}
        pending: dict[str, _PendingCoverageFacts] = {}
        for case_no, rows in stages.items():
            try:
                facts = _read_pending_coverage_facts(
                    case_no, rows, allocation_rows.get(case_no, ()), receipts[case_no],
                    totals[case_no], subsidies[case_no], arrangements[case_no], evidence[case_no], refunds.get(case_no),
                )
                if facts is not None:
                    pending[case_no] = facts
            except (LookupError, ValueError) as error:
                result[case_no] = error
        if not pending:
            return result

        government_rows = _group_coverage_rows(cursor, _BATCH_GOVERNMENT_COVERAGE_SQL, tuple(pending))
        government_ids: dict[str, int] = {}
        for case_no, facts in pending.items():
            try:
                government_id = _coverage_government_id(government_rows.get(case_no, ()), facts.subsidy)
                if government_id is not None:
                    government_ids[case_no] = government_id
            except (LookupError, ValueError) as error:
                result[case_no] = error
        if not government_ids:
            return result

        payout_rows = _group_coverage_rows(cursor, _BATCH_STAFF_COVERAGE_SQL, tuple(government_ids))

    for case_no, government_id in government_ids.items():
        try:
            allocations = _positive_staff_allocations(payout_rows.get(case_no, ()))
            if allocations is None:
                continue
            case_receipts = receipts[case_no]
            if isinstance(case_receipts, SubsidyCoverageReceiptConflict):
                continue
            facts = pending[case_no]
            plan = _plan_verified_coverage(
                case_no, stages[case_no], facts.balances, facts.total, facts.subsidy, facts.customer_cash,
                government_id, allocations, _coverage_applied_from_receipts(case_no, allocations, case_receipts),
            )
            result[case_no] = _pending_coverage_reason(plan)
        except (LookupError, ValueError) as error:
            result[case_no] = error
    return result


def _read_pending_coverage_facts(
    case_no: str, rows: dict[str, dict[str, Any]], allocation_rows: Iterable[dict[str, Any]],
    receipts: CoverageReceipts, total: int | None, subsidy: int | None,
    arrangement: CaseArrangement, evidence: ReconciledSubsidyEvidence,
    general_refund: SettledGeneralRefund | None = None,
) -> _PendingCoverageFacts | None:
    cash_rows: dict[str, list[dict[str, Any]]] = {}
    relief_rows: dict[str, list[dict[str, Any]]] = {}
    for row in allocation_rows:
        group = cash_rows if row["fact_kind"] == "cash" else relief_rows
        group.setdefault(row["obligation_identity"], []).append(row)
    try:
        facts = tuple(_balance_facts(
            case_no, identity, row,
            _coverage_cash_amount(case_no, cash_rows.get(identity, ())),
            _coverage_relief_amount(case_no, relief_rows.get(identity, ())),
        ) for identity, row in rows.items())
    except SubsidyCoverageReceiptConflict:
        return None
    balances = project_case_obligation_balances(case_no, facts, receipts)
    if isinstance(balances, BalanceReconciliationNeeded) or not _coverage_balances_match(rows, balances):
        return None
    if total is None or subsidy is None or not _coverage_total_matches(rows, total) or arrangement.direct_confirmed:
        return None
    customer_cash = _coverage_customer_cash(case_no, evidence, balances, general_refund)
    if customer_cash is None:
        return None
    return _PendingCoverageFacts(balances, total, subsidy, customer_cash)


def _group_coverage_rows(
    cursor: Any, sql: str, case_nos: tuple[str, ...],
) -> dict[str, list[dict[str, Any]]]:
    marks = ",".join("%s" for _ in case_nos)
    cursor.execute(sql.format(cases=marks), case_nos)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in cursor.fetchall():
        grouped.setdefault(row["scope_case_no"], []).append(row)
    return grouped


def attempt_subsidy_coverage(
    connection: Any, *, case_no: str, actor: str, reason: str,
) -> tuple[StoredCoverageReceipt, ...]:
    """Write noncash coverage only when the original formal sources are complete.

    The caller owns the transaction; incomplete evidence never writes coverage.
    """
    repository = MySqlClientSubsidyCoverageReceipts(connection)
    with connection.cursor() as cursor:
        version = _lock_case_account(cursor, case_no)
        plan = _prepare_subsidy_coverage(connection, cursor, repository, case_no, lock=True)
        if plan is None or plan.status is not CoverageStatus.READY or not plan.credits:
            return ()
        credits = plan.credits
        government_id = int(credits[0].government_member_id)
        receipt_ids = tuple(sorted(int(identity.split(":", 1)[1]) for identity in credits[0].customer_receipt_ids))

    applied_receipts: list[StoredCoverageReceipt] = []
    for credit in credits:
        allocation_id = int(credit.payout_allocation_id)
        refund = credit.settled_general_refund
        refund_metadata = ({'general_refund_ledger_id': int(refund.ledger_entry_id.split(':', 1)[1]),
                            'general_refund_ntd': refund.amount_ntd} if refund else {})
        with connection.cursor() as cursor:
            _lock_case_account(cursor, case_no)
            current_rows = _lock_case_receivables(cursor, case_no)
            current_facts = tuple(
                _facts(cursor, case_no, identity, row) for identity, row in current_rows.items()
            )
            current_balances = load_case_obligation_balances(repository, case_no, current_facts, lock=True)
            if isinstance(current_balances, BalanceReconciliationNeeded):
                raise SubsidyCoverageReceiptConflict(current_balances.reason.value)
            current_before = {balance.facts.identity: balance for balance in current_balances}
            prepared_targets = []
            proofs = []
            payload_targets = []
            for target in credit.targets:
                balance = current_before[target.obligation_id]
                row = current_rows[target.obligation_id]
                prepared_targets.append(PreparedCoverageTarget(
                    target.obligation_id, balance.facts.nominal.amount,
                    balance.facts.cash_received.amount, balance.facts.manual_relief.amount,
                    balance.due.amount, int(row["current_event_id"]),
                ))
                proofs.append(CoverageTargetProof(target.obligation_id, int(row["current_event_id"])))
                payload_targets.append(CoverageReceiptTarget(target.obligation_id, target.covered_ntd))
            fingerprint = sha256(json.dumps({
                "case_no": case_no, "payout_allocation_id": allocation_id,
                "government_period_receipt_id": government_id,
                "customer_receipt_ids": receipt_ids,
                **refund_metadata,
                "targets": [(target.obligation_id, target.covered_ntd,
                             int(current_rows[target.obligation_id]["current_event_id"]))
                            for target in credit.targets],
            }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            payload = CoverageReceiptPayload(
                case_no, allocation_id, government_id, tuple(payload_targets), actor,
                reason or "Subsidy coverage from reconciled formal sources",
                lineage=CoverageReceiptLineage(case_no, receipt_ids, fingerprint, tuple(proofs), **refund_metadata),
            )
            command = PreparedCoverageWrite(
                payload,
                VerifiedCoverageSource(case_no, allocation_id, government_id,
                                       sum(target.covered_ntd for target in credit.targets), "gross"),
                version, fingerprint, tuple(prepared_targets),
            )
        applied_receipts.append(apply_subsidy_obligation_balance(connection, command))
        version += 1
    return tuple(applied_receipts)


_STAGE_FIELDS = (
    "o.obligation_identity,o.obligation_type,o.current_event_id,o.amount_due_ntd,"
    "o.projection_version,o.status,e.after_amount_ntd AS nominal"
)
_STAGE_FROM = (
    " FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id AND e.case_no=o.case_no "
    "AND e.obligation_identity=o.obligation_identity WHERE "
)
_STAGE_PREDICATE = (
    " AND o.direction='receivable_from_client' "
    "AND o.obligation_type IN ('deposit','first','second') AND o.status IN ('open','settled') "
)
_STAGE_ORDER = "ORDER BY FIELD(o.obligation_type,'deposit','first','second'),o.obligation_identity"


def _coverage_stage_rows(cursor: Any, case_no: str, *, lock: bool = True) -> dict[str, dict[str, Any]]:
    cursor.execute(
        "SELECT " + _STAGE_FIELDS + _STAGE_FROM + "o.case_no=%s" + _STAGE_PREDICATE + _STAGE_ORDER
        + (" FOR UPDATE" if lock else ""), (case_no,),
    )
    return {row["obligation_identity"]: row for row in cursor.fetchall()}


_GOVERNMENT_COVERAGE_FROM = (
    " FROM government_subsidy_period_members member "
    "JOIN government_subsidy_period_entries entry ON entry.id=member.receipt_id WHERE "
)
_GOVERNMENT_COVERAGE_PREDICATE = (
    " AND entry.reversal_of_id IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM government_subsidy_period_entries reversal "
    "WHERE reversal.reversal_of_id=entry.id) "
    "AND NOT EXISTS (SELECT 1 FROM government_subsidy_period_operations operation "
    "JOIN government_subsidy_period_balances balance "
    "ON balance.balance_identity=operation.balance_identity WHERE balance.root_receipt_id=entry.id) "
    "ORDER BY entry.id"
)


def _coverage_government_receipt(cursor: Any, case_no: str, subsidy: int, *, lock: bool = True) -> int | None:
    cursor.execute(
        "SELECT entry.id,member.amount_ntd" + _GOVERNMENT_COVERAGE_FROM + "member.case_no=%s"
        + _GOVERNMENT_COVERAGE_PREDICATE + (" FOR UPDATE" if lock else ""), (case_no,),
    )
    return _coverage_government_id(cursor.fetchall(), subsidy)


def _coverage_government_id(rows: list[dict[str, Any]] | tuple[dict[str, Any], ...], subsidy: int) -> int | None:
    if len(rows) != 1 or int(rows[0]["amount_ntd"]) != subsidy:
        return None
    return int(rows[0]["id"])


_STAFF_COVERAGE_FROM = (
    " FROM staff_payout_obligation_links links "
    "JOIN staff_obligations obligations ON obligations.obligation_identity=links.obligation_identity "
    "JOIN staff_payout_events events ON events.id=links.payout_event_id "
    "AND events.staff_id=obligations.staff_id "
    "JOIN finance_import_rows bank ON bank.id=events.finance_import_row_id WHERE "
)
_STAFF_COVERAGE_PREDICATE = (
    " AND events.event_type='payout' "
    "AND bank.format_id='taishin' AND bank.direction='outgoing' "
    "AND COALESCE(bank.summary,'')<>'人工補登' "
    "AND NOT EXISTS (SELECT 1 FROM staff_payout_events reopen "
    "WHERE reopen.reversal_of_event_id=events.id AND reopen.event_type IN ('return','reversal')) "
    "ORDER BY links.id"
)


def _coverage_staff_allocations(cursor: Any, case_no: str, *, lock: bool = True) -> tuple[tuple[int, int], ...] | None:
    try:
        cursor.execute(
            "SELECT links.id,links.allocated_amount_ntd" + _STAFF_COVERAGE_FROM + "obligations.case_no=%s"
            + _STAFF_COVERAGE_PREDICATE + (" FOR UPDATE NOWAIT" if lock else ""), (case_no,),
        )
    except Exception as error:
        if getattr(error, "args", (None,))[0] == 3572:
            raise SubsidyCoverageLockContention(
                "subsidy coverage staff allocation lock contention"
            ) from error
        raise
    return _positive_staff_allocations(cursor.fetchall())


def _positive_staff_allocations(rows: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> tuple[tuple[int, int], ...] | None:
    if not rows or any(int(row["allocated_amount_ntd"]) <= 0 for row in rows):
        return None
    return tuple((int(row["id"]), int(row["allocated_amount_ntd"])) for row in rows)


def _coverage_applied(
    repository: MySqlClientSubsidyCoverageReceipts, case_no: str,
    staff_allocations: tuple[tuple[int, int], ...], *, lock: bool = True,
) -> tuple[AppliedCoverage, ...] | None:
    return _coverage_applied_from_receipts(case_no, staff_allocations, repository.iter_for_case(case_no, lock=lock))


def _coverage_applied_from_receipts(
    case_no: str, staff_allocations: tuple[tuple[int, int], ...], receipts: Iterable[StoredCoverageReceipt],
) -> tuple[AppliedCoverage, ...] | None:
    staff_ids = {allocation_id for allocation_id, _ in staff_allocations}
    originals: dict[int, StoredCoverageReceipt] = {}
    for receipt in receipts:
        payload = receipt.payload
        if payload.reversal is not None:
            continue
        if payload.payout_allocation_id in originals:
            return None
        originals[payload.payout_allocation_id] = receipt
    applied: list[AppliedCoverage] = []
    for allocation_id, receipt in originals.items():
        if allocation_id not in staff_ids:
            continue
        payload = receipt.payload
        if payload.lineage is None:
            return None
        lineage = payload.lineage
        refund = (SettledGeneralRefund(f"client:{lineage.general_refund_ledger_id}", lineage.general_refund_ntd)
                  if lineage.general_refund_ledger_id is not None and lineage.general_refund_ntd is not None else None)
        applied.append(AppliedCoverage(
            case_no, str(allocation_id), str(payload.government_period_receipt_id),
            tuple(f"client:{receipt_id}" for receipt_id in payload.lineage.customer_receipt_ids),
            tuple(ReceivableCoverageProof(
                case_no, str(allocation_id), target.obligation_identity,
                f"coverage-receipt:{receipt.id}", target.amount_ntd, target.amount_ntd,
            ) for target in payload.targets), refund,
        ))
    return tuple(applied)


def _coverage_targets(
    rows: dict[str, dict[str, Any]], before: dict[str, Any],
    unapplied: tuple[tuple[int, int], ...],
) -> tuple[ReceivableCoverageProof, ...] | None:
    # Original per-stage balances come from the shared Client Finance projection.
    # An exact single source covers all open stages by their actual balances;
    # with one stage, each original source has that same unambiguous target.
    open_balances = {identity: before[identity].due.amount for identity in rows
                     if before[identity].due.amount > 0}
    if (not open_balances or not unapplied or any(amount <= 0 for _, amount in unapplied)
            or sum(open_balances.values()) != sum(amount for _, amount in unapplied)):
        return None

    def proof(allocation_id: int, identity: str, covered: int) -> ReceivableCoverageProof:
        balance = before[identity]
        return ReceivableCoverageProof(
            balance.facts.case_no, str(allocation_id), identity,
            f"client-obligation-event:{int(rows[identity]['current_event_id'])}",
            covered, balance.due.amount,
        )

    if len(unapplied) == 1:
        allocation_id, _ = unapplied[0]
        return tuple(proof(allocation_id, identity, amount) for identity, amount in open_balances.items())
    if len(open_balances) == 1:
        identity, = open_balances
        return tuple(proof(allocation_id, identity, amount) for allocation_id, amount in unapplied)
    # Several sources and several targets need documented allocation for precise reversal.
    return None


def _facts(cursor: Any, case_no: str, identity: str, row: dict[str, Any], *, lock: bool = True) -> ObligationBalanceFacts:
    cursor.execute(
        "SELECT current_event_id FROM historical_client_payment_projections "
        "WHERE case_no=%s AND obligation_identity=%s" + (" FOR UPDATE" if lock else ""), (case_no, identity),
    )
    if cursor.fetchone() is not None:
        _reject("subsidy_coverage_historical_confirmation_unverified")
    cursor.execute(
        "SELECT l.case_no,l.entry_type,a.amount_ntd,base.case_no AS original_case,"
        "base.entry_type AS original_entry_type FROM client_ledger_obligation_allocations a "
        "JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
        "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
        "WHERE a.obligation_identity=%s" + (" FOR UPDATE" if lock else ""),
        (identity,),
    )
    cash = _coverage_cash_amount(case_no, cursor.fetchall())
    cursor.execute("SELECT case_no,amount_ntd FROM client_finance_noncash_events "
                   "WHERE target_identity=%s" + (" FOR UPDATE" if lock else ""), (identity,))
    relief = _coverage_relief_amount(case_no, cursor.fetchall())
    return _balance_facts(case_no, identity, row, cash, relief)


def _coverage_cash_amount(case_no: str, rows: Iterable[dict[str, Any]]) -> int:
    cash = 0
    for item in rows:
        if (item["case_no"] != case_no or item["entry_type"] not in ("receipt", "reversal")
                or (item["entry_type"] == "reversal"
                    and (item["original_case"], item["original_entry_type"]) != (case_no, "receipt"))):
            _reject("subsidy_coverage_cash_lineage_unverified")
        cash += int(item["amount_ntd"]) * (-1 if item["entry_type"] == "reversal" else 1)
    return cash


def _coverage_relief_amount(case_no: str, rows: Iterable[dict[str, Any]]) -> int:
    relief = 0
    for item in rows:
        if item["case_no"] != case_no:
            _reject("subsidy_coverage_relief_lineage_unverified")
        relief += int(item["amount_ntd"])
    return relief


def _balance_facts(case_no: str, identity: str, row: dict[str, Any], cash: int, relief: int) -> ObligationBalanceFacts:
    return ObligationBalanceFacts(case_no, identity, "gross", MoneyNTD(int(row["nominal"])),
                                  MoneyNTD(cash), MoneyNTD(relief))


_BATCH_STAGE_SQL = (
    "SELECT o.case_no AS scope_case_no," + _STAGE_FIELDS + ",EXISTS (SELECT 1 "
    "FROM historical_client_payment_projections h WHERE h.case_no=o.case_no "
    "AND h.obligation_identity=o.obligation_identity) AS has_historical_projection"
    + _STAGE_FROM + "o.case_no IN ({cases})" + _STAGE_PREDICATE + _STAGE_ORDER
)
_BATCH_ALLOCATION_SQL = (
    "WITH coverage_stages AS (SELECT o.case_no,o.obligation_identity FROM client_obligations o "
    "WHERE o.case_no IN ({cases})" + _STAGE_PREDICATE + ") "
    "SELECT o.case_no AS scope_case_no,o.obligation_identity,'cash' AS fact_kind,"
    "l.case_no,l.entry_type,a.amount_ntd,base.case_no AS original_case,base.entry_type AS original_entry_type "
    "FROM coverage_stages o JOIN client_ledger_obligation_allocations a ON a.obligation_identity=o.obligation_identity "
    "JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
    "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
    "UNION ALL "
    "SELECT o.case_no,o.obligation_identity,'relief',n.case_no,NULL,n.amount_ntd,NULL,NULL "
    "FROM coverage_stages o JOIN client_finance_noncash_events n ON n.target_identity=o.obligation_identity"
)
_BATCH_GOVERNMENT_COVERAGE_SQL = (
    "SELECT member.case_no AS scope_case_no,entry.id,member.amount_ntd"
    + _GOVERNMENT_COVERAGE_FROM + "member.case_no IN ({cases})" + _GOVERNMENT_COVERAGE_PREDICATE
)
_BATCH_STAFF_COVERAGE_SQL = (
    "SELECT obligations.case_no AS scope_case_no,links.id,links.allocated_amount_ntd"
    + _STAFF_COVERAGE_FROM + "obligations.case_no IN ({cases})" + _STAFF_COVERAGE_PREDICATE
)
