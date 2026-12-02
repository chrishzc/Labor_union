"""Apply a prepared subsidy-coverage command inside the owner's MySQL UoW."""

import re
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any, Literal

from domains.client_finance.obligation_balance_projection import (
    BalanceReconciliationNeeded,
    ObligationBalanceFacts,
)
from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
    CoverageReceiptPayload,
    CoverageReceiptReversal,
    MySqlClientSubsidyCoverageReceipts,
    StoredCoverageReceipt,
    SubsidyCoverageReceiptConflict,
)
from infrastructure.mysql.client_subsidy_obligation_balance import load_case_obligation_balances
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
    source_kind: Literal["staff_allocation", "government_receipt", "customer_receipt"],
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


def _facts(cursor: Any, case_no: str, identity: str, row: dict[str, Any]) -> ObligationBalanceFacts:
    cursor.execute(
        "SELECT current_event_id FROM historical_client_payment_projections "
        "WHERE case_no=%s AND obligation_identity=%s FOR UPDATE", (case_no, identity),
    )
    if cursor.fetchone() is not None:
        _reject("subsidy_coverage_historical_confirmation_unverified")
    cursor.execute(
        "SELECT l.case_no,l.entry_type,a.amount_ntd,base.case_no AS original_case,"
        "base.entry_type AS original_entry_type FROM client_ledger_obligation_allocations a "
        "JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
        "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
        "WHERE a.obligation_identity=%s FOR UPDATE",
        (identity,),
    )
    cash = 0
    for item in cursor.fetchall():
        if (item["case_no"] != case_no or item["entry_type"] not in ("receipt", "reversal")
                or (item["entry_type"] == "reversal"
                    and (item["original_case"], item["original_entry_type"]) != (case_no, "receipt"))):
            _reject("subsidy_coverage_cash_lineage_unverified")
        cash += int(item["amount_ntd"]) * (-1 if item["entry_type"] == "reversal" else 1)
    cursor.execute("SELECT case_no,amount_ntd FROM client_finance_noncash_events "
                   "WHERE target_identity=%s FOR UPDATE", (identity,))
    relief = 0
    for item in cursor.fetchall():
        if item["case_no"] != case_no:
            _reject("subsidy_coverage_relief_lineage_unverified")
        relief += int(item["amount_ntd"])
    return ObligationBalanceFacts(case_no, identity, "gross", MoneyNTD(int(row["nominal"])),
                                  MoneyNTD(cash), MoneyNTD(relief))
