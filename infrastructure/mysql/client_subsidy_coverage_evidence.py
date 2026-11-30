"""Current owner reads for the explicitly selected noncash subsidy stage."""

from collections.abc import Mapping
from typing import Any, Literal

from domains.client_finance.subsidy_funded_settlement import CustomerCash
from domains.finance_import.planning import SubsidyClientObligationSelection
from infrastructure.mysql.client_subsidy_coverage_coordinator import (
    ClientFinanceCoverageFacts,
    LockedCoverageTarget,
)
from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
    MySqlClientSubsidyCoverageReceipts,
    SubsidyCoverageReceiptConflict,
)
from infrastructure.mysql.client_subsidy_obligation_writer import PreparedCoverageTarget, _facts
from infrastructure.mysql.order_terms_read_model import select_order
from infrastructure.mysql.pricing_configuration_repository import load_case_pricing, query_case_pricing_total
from subsystems.finance_import.import_workflow import SubsidyCoverageRejected

_STAGE_SQL = """
SELECT o.case_no,o.obligation_identity,o.obligation_type,o.current_event_id,
       o.amount_due_ntd,o.projection_version,o.status,e.after_amount_ntd AS nominal
FROM client_obligations o
JOIN client_obligation_events e ON e.id=o.current_event_id
 AND e.case_no=o.case_no AND e.obligation_identity=o.obligation_identity
WHERE o.case_no=%s AND o.direction='receivable_from_client'
 AND o.obligation_type IN ('deposit','first','second') AND o.status IN ('open','settled')
ORDER BY o.obligation_identity FOR UPDATE
"""

_CASE_RECEIPTS_SQL = """
SELECT e.id,e.case_no,e.amount_ntd,e.finance_import_row_id,b.direction,
       r.id AS reversal_id,r.case_no AS reversal_case,r.entry_type AS reversal_type,
       r.amount_ntd AS reversed_ntd
FROM client_ledger_entries e
LEFT JOIN client_ledger_entries r ON r.reversal_of_entry_id=e.id
LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id
WHERE e.case_no=%s AND e.entry_type='receipt' AND e.reversal_of_entry_id IS NULL
ORDER BY e.id,r.id FOR UPDATE
"""


class MySqlClientFinanceCoverageEvidence:
    """First coverage only; no production binding until all source branches are verified."""

    def lock_original_target(
        self, connection: Any, selection: SubsidyClientObligationSelection,
    ) -> LockedCoverageTarget:
        case_no = selection.case_no
        with connection.cursor() as cursor:
            cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
            order = cursor.fetchone()
            if not order or order["case_no"] != case_no:
                raise SubsidyCoverageRejected("subsidy_coverage_case_missing")
            version = _account_version(cursor, case_no)
            rows = _stage_rows(cursor, case_no)
            target = next((row for row in rows
                           if row["obligation_identity"] == selection.original_client_obligation_identity), None)
            if target is None or target["status"] != "open" or target["amount_due_ntd"] <= 0:
                raise SubsidyCoverageRejected("subsidy_coverage_target_missing")
            try:
                balance = _facts(cursor, case_no, target["obligation_identity"], target)
            except (SubsidyCoverageReceiptConflict, ValueError) as error:
                raise SubsidyCoverageRejected("subsidy_coverage_target_facts_unverified") from error
            return LockedCoverageTarget(case_no, version, PreparedCoverageTarget(
                balance.identity, balance.nominal.amount, balance.cash_received.amount,
                balance.manual_relief.amount, target["amount_due_ntd"], target["current_event_id"],
            ))

    def read_fresh_case_facts(
        self, connection: Any, target: LockedCoverageTarget,
    ) -> ClientFinanceCoverageFacts:
        case_no = target.case_no
        with connection.cursor() as cursor:
            # A caller may already have established an InnoDB consistent-read snapshot.
            # Keep every input in this supported slice a current locking read.
            try:
                order = select_order(cursor, case_no, lock=True)
            except ValueError as error:
                raise SubsidyCoverageRejected("subsidy_coverage_case_missing") from error
            if order["case_no"] != case_no or _account_version(cursor, case_no) != target.account_version:
                raise SubsidyCoverageRejected("subsidy_coverage_account_stale")
            rows = _stage_rows(cursor, case_no)
            live = next((row for row in rows if row["obligation_identity"] == target.target.identity), None)
            if (live is None or live["current_event_id"] != target.target.current_event_id
                    or live["nominal"] != target.target.nominal_ntd
                    or live["amount_due_ntd"] != target.target.remaining_ntd or live["status"] != "open"):
                raise SubsidyCoverageRejected("subsidy_coverage_obligation_facts_changed")
            cash = _cash(cursor, case_no)
            subsidy = _recorded_subsidy(cursor, case_no)
            total = _historical_formal_total(connection, cursor, order, case_no)

        try:
            prior = MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case_no, limit=1, lock=True)
        except SubsidyCoverageReceiptConflict as error:
            raise SubsidyCoverageRejected("subsidy_coverage_existing_lineage_unverified") from error
        if prior.receipts:
            # Existing receipt payloads lack original customer receipt IDs. An old
            # preview hash or the current receipts cannot reconstruct that lineage.
            raise SubsidyCoverageRejected("subsidy_coverage_existing_lineage_unverified")
        return ClientFinanceCoverageFacts(total, subsidy, cash, _billing_basis(rows, total))


def _account_version(cursor: Any, case_no: str) -> int:
    cursor.execute("SELECT case_no,aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE",
                   (case_no,))
    row = cursor.fetchone()
    if not row or row["case_no"] != case_no:
        raise SubsidyCoverageRejected("subsidy_coverage_account_missing")
    return row["aggregate_version"]


def _stage_rows(cursor: Any, case_no: str) -> tuple[dict, ...]:
    cursor.execute(_STAGE_SQL, (case_no,))
    rows = tuple(cursor.fetchall())
    if any(row["case_no"] != case_no for row in rows):
        raise SubsidyCoverageRejected("subsidy_coverage_target_scope_mismatch")
    return rows


def _billing_basis(rows: tuple[dict, ...], total: int | None) -> Literal["gross"] | None:
    # Matching T-S is not positive proof of net billing; a missing stage can
    # yield the same sum. Without a recorded basis, do not authorize a credit.
    if (total is not None and rows
            and len({row["obligation_type"] for row in rows}) == len(rows)
            and all(type(row["nominal"]) is int and row["nominal"] >= 0 for row in rows)
            and sum(row["nominal"] for row in rows) == total):
        return "gross"
    return None


def _cash(cursor: Any, case_no: str) -> CustomerCash | None:
    cursor.execute(_CASE_RECEIPTS_SQL, (case_no,))
    ledger = tuple(cursor.fetchall())
    totals: dict[int, int] = {}
    reversals: dict[int, int] = {}
    entry_ids = set()
    for row in ledger:
        identity = row["id"]
        if (row["case_no"] != case_no or (row["finance_import_row_id"] is not None and row["direction"] != "incoming")
                or row["amount_ntd"] <= 0):
            return None
        totals[identity] = row["amount_ntd"]
        entry_ids.add(identity)
        if row["reversal_id"] is not None:
            if (row["reversal_case"] != case_no or row["reversal_type"] != "reversal"
                    or row["reversed_ntd"] <= 0):
                return None
            entry_ids.add(row["reversal_id"])
            reversals[identity] = reversals.get(identity, 0) + row["reversed_ntd"]
    if entry_ids:
        marks = ",".join("%s" for _ in entry_ids)
        cursor.execute(
            "SELECT o.case_no FROM client_ledger_obligation_allocations a "
            "JOIN client_obligations o ON o.obligation_identity=a.obligation_identity "
            f"WHERE a.ledger_entry_id IN ({marks}) ORDER BY a.id FOR UPDATE", tuple(sorted(entry_ids)),
        )
        if any(row["case_no"] != case_no for row in cursor.fetchall()):
            return None
        cursor.execute(
            "SELECT receipt_ledger_entry_id FROM client_over_refund_recovery_events "
            f"WHERE receipt_ledger_entry_id IN ({marks}) AND event_type='collected' ORDER BY id FOR UPDATE",
            tuple(sorted(entry_ids)),
        )
        if cursor.fetchone() is not None:
            # Recovery C-lineage must be handled explicitly; do not silently
            # classify the affected case from an incomplete cash picture.
            return None
    balances = {i: amount - reversals.get(i, 0) for i, amount in totals.items()}
    if any(net < 0 for net in balances.values()):
        return None
    return CustomerCash(case_no, tuple(f"client:{i}" for i in sorted(balances) if balances[i] > 0),
                        sum(balances.values()))


def _recorded_subsidy(cursor: Any, case_no: str) -> int | None:
    # Only the existing Government manual amount control is read here. The
    # automatic estimate path has nested evidence reads needing separate proof.
    cursor.execute("SELECT case_no,amount_mode,effective_ntd FROM government_subsidy_amount_controls "
                   "WHERE case_no=%s FOR UPDATE", (case_no,))
    row = cursor.fetchone()
    if row and row["case_no"] == case_no and row["amount_mode"] == "manual":
        return row["effective_ntd"]
    return None


def _historical_formal_total(connection: Any, cursor: Any, order: Mapping[str, Any], case_no: str) -> int | None:
    # Ordinary pricing's frozen-holiday helper contains consistent reads. The
    # historical confirmed-volume branch of the owner query does not call it.
    if order["status"] not in ("歷史訂單－服務完成", "歷史訂單－帳務完成"):
        return None
    cursor.execute("SELECT p.case_no FROM historical_service_day_projections p "
                   "JOIN historical_service_day_events e ON e.id=p.current_event_id AND e.case_no=p.case_no "
                   "WHERE p.case_no=%s FOR UPDATE", (case_no,))
    volume = cursor.fetchone()
    if not volume or volume["case_no"] != case_no:
        return None
    try:
        if load_case_pricing(cursor, order, lock=True) is None:
            return None
    except ValueError:
        return None
    return query_case_pricing_total(connection, case_no, for_update=True)
