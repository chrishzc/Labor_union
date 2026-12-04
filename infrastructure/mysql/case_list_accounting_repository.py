"""Single-case finance list facts without drawer ledgers or bank-row detail."""
from __future__ import annotations

from datetime import date
from typing import Protocol

from pydantic import BaseModel
from pymysql.cursors import Cursor

from domains.client_finance.obligation_balance_projection import BalanceReconciliationNeeded, ObligationBalanceFacts
from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
from infrastructure.mysql.client_payments_query_repository import ClientCoverageReconciliationRequired, query_case_payment_terms
from infrastructure.mysql.client_subsidy_obligation_writer import query_subsidy_coverage_pending_reason
from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts
from infrastructure.mysql.client_subsidy_obligation_balance import load_case_obligation_balances
from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
from infrastructure.mysql.order_terms_read_model import select_scheduling_aggregate
from infrastructure.mysql.pricing_configuration_repository import query_case_pricing_total
from infrastructure.mysql.staff_payable_correction_sql import effective_staff_obligation_amount, selectable_staff_obligation
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.case_accounting_query import ClientAccountingItem
from subsystems.finance_import.case_list_accounting import historical_obligations_mismatch, resolve_case_collection
from subsystems.finance_import.case_list_query import CaseListAccounting, CaseListSource


class _CursorConnection(Protocol):
    def cursor(self) -> Cursor: ...


class _ClientObligation(BaseModel):
    obligation_identity: str
    obligation_type: str
    direction: str
    due_date: date | None
    status: str
    amount_due_ntd: int
    after_amount_ntd: int
    allocated_ntd: int
    allocation_count: int
    recognized_ntd: int
    overage_ntd: int
    confirmation_kind: str | None
    amount_snapshot_ntd: int | None
    historical_event: int | None


class _Recovery(BaseModel):
    recovery_identity: str
    status: str
    original_ntd: int
    collected_ntd: int
    recognized_ntd: int


class _StaffTotal(BaseModel):
    total_ntd: int | None
    missing_projection: int


class _Party(BaseModel):
    staff_name: str


class _Amount(BaseModel):
    amount_ntd: int


class _EvidenceEntry(BaseModel):
    id: int
    net_ntd: int
    entry_type: str
    finance_import_row_id: int | None
    direction: str | None


class _StaffEvidence(BaseModel):
    finance_import_row_id: int


_ALLOCATION_KINDS = """(
    l.entry_type IN ('receipt','refund','subsidy_return','subsidy_advance') OR
    (l.entry_type IN ('reversal','refund_reversal','subsidy_return_reversal')
     AND base.entry_type IN ('receipt','refund','subsidy_return','subsidy_advance'))
)"""


def _query_client_items(connection: _CursorConnection, case_no: str) -> tuple[ClientAccountingItem, ...]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.obligation_identity,o.obligation_type,o.direction,o.due_date,o.status,"
            "o.amount_due_ntd,e.after_amount_ntd,COALESCE(paid.allocated_ntd,0) AS allocated_ntd,"
            "COALESCE(paid.allocation_count,0) AS allocation_count,"
            "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n "
            "WHERE n.target_identity=o.obligation_identity),0) AS recognized_ntd,"
            "COALESCE((SELECT SUM(d.overage_amount_ntd) FROM client_receipt_overage_dispositions d "
            "WHERE d.case_no=o.case_no AND d.receivable_obligation_identity=o.obligation_identity "
            "AND NOT EXISTS(SELECT 1 FROM client_ledger_entries r WHERE r.reversal_of_entry_id=d.receipt_ledger_entry_id)),0)"
            "+COALESCE((SELECT SUM(event.after_amount_ntd) FROM client_over_refund_recoveries recovery "
            "JOIN client_over_refund_recovery_events event ON event.recovery_identity=recovery.recovery_identity "
            "AND event.event_type='established' WHERE recovery.case_no=o.case_no "
            "AND recovery.refund_obligation_identity=o.obligation_identity "
            "AND NOT EXISTS(SELECT 1 FROM client_ledger_entries r WHERE r.reversal_of_entry_id=recovery.refund_ledger_entry_id)),0) AS overage_ntd,"
            "h.confirmation_kind,h.amount_snapshot_ntd,h.current_event_id AS historical_event "
            "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
            "LEFT JOIN client_finance_accounts a ON a.case_no=o.case_no "
            "LEFT JOIN historical_client_payment_projections h ON h.obligation_identity=o.obligation_identity "
            "AND h.case_no=o.case_no AND h.amount_snapshot_ntd=o.amount_due_ntd "
            "AND h.obligation_projection_version=o.projection_version AND h.account_version=COALESCE(a.aggregate_version,0) "
            "LEFT JOIN (SELECT x.obligation_identity,COUNT(*) AS allocation_count,"
            "SUM(CASE WHEN l.entry_type IN ('reversal','refund_reversal','subsidy_return_reversal') "
            "THEN -x.amount_ntd ELSE x.amount_ntd END) AS allocated_ntd "
            "FROM client_ledger_entries l JOIN client_ledger_obligation_allocations x ON x.ledger_entry_id=l.id "
            "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
            "WHERE l.case_no=%s AND " + _ALLOCATION_KINDS + " GROUP BY x.obligation_identity) paid "
            "ON paid.obligation_identity=o.obligation_identity "
            "WHERE o.case_no=%s AND o.status<>'cancelled' ORDER BY o.obligation_identity",
            (case_no, case_no),
        )
        rows = tuple(_ClientObligation.model_validate(row) for row in cursor.fetchall())
        cursor.execute(
            "SELECT r.recovery_identity,r.status,e.after_amount_ntd AS original_ntd,"
            "COALESCE((SELECT SUM(x.before_amount_ntd-x.after_amount_ntd) FROM client_over_refund_recovery_events x "
            "WHERE x.recovery_identity=r.recovery_identity AND x.event_type='collected'),0) AS collected_ntd,"
            "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n "
            "WHERE n.target_identity=r.recovery_identity),0) AS recognized_ntd "
            "FROM client_over_refund_recoveries r JOIN client_over_refund_recovery_events e "
            "ON e.recovery_identity=r.recovery_identity AND e.event_type='established' "
            "WHERE r.case_no=%s ORDER BY r.recovery_identity", (case_no,),
        )
        recoveries = tuple(_Recovery.model_validate(row) for row in cursor.fetchall())
    balances = load_case_obligation_balances(
        MySqlClientSubsidyCoverageReceipts(connection), case_no,
        tuple(ObligationBalanceFacts(
            case_no, row.obligation_identity, "gross", MoneyNTD(row.after_amount_ntd),
            MoneyNTD(row.allocated_ntd), MoneyNTD(row.recognized_ntd),
        ) for row in rows if row.direction == "receivable_from_client"
              and row.obligation_type in {"deposit", "first", "second"}
              and row.status in {"open", "settled"} and not row.historical_event
              and min(row.after_amount_ntd, row.allocated_ntd, row.recognized_ntd) >= 0),
    )
    if isinstance(balances, BalanceReconciliationNeeded):
        raise ClientCoverageReconciliationRequired(balances.reason.value)
    covered = {item.facts.identity: item for item in balances if not item.subsidy_coverage.is_zero}
    items: list[ClientAccountingItem] = []
    for row in rows:
        expected = row.amount_due_ntd + row.allocated_ntd + row.recognized_ntd
        if row.status == "settled":
            expected = max(expected, row.after_amount_ntd)
        coverage = covered.get(row.obligation_identity)
        if coverage is not None:
            if coverage.due.amount != row.amount_due_ntd or coverage.settled != (row.status == "settled"):
                raise ClientCoverageReconciliationRequired("subsidy_coverage_projection_stale")
            expected = coverage.facts.nominal.amount
        paid = row.allocated_ntd + row.overage_ntd
        if row.confirmation_kind == "paid":
            paid += row.amount_snapshot_ntd or 0
        items.append(ClientAccountingItem(
            row.obligation_identity, "receivable" if row.direction == "receivable_from_client" else "payable",
            "", "", expected, paid, row.allocation_count > 0 or row.confirmation_kind == "paid", "",
            row.due_date.isoformat() if row.due_date else None,
            settled=row.confirmation_kind == "settled" or row.status == "settled",
            recognized_ntd=row.recognized_ntd,
            payment_stage=row.obligation_type if row.obligation_type in {"deposit", "first", "second"} else None,
            obligation_type=row.obligation_type,
            payment_evidence="historical_" + row.confirmation_kind if row.confirmation_kind else None,
            subsidy_covered_ntd=coverage.subsidy_coverage.amount if coverage is not None else 0,
        ))
    items.extend(ClientAccountingItem(
        row.recovery_identity, "receivable", "", "", row.original_ntd, row.collected_ntd,
        row.collected_ntd > 0, "", None,
        settled=row.status in {"recovered", "adjusted", "settled", "cancelled"},
        recognized_ntd=row.recognized_ntd,
    ) for row in recoveries)
    return tuple(items)


def _has_client_cash(connection: _CursorConnection, case_no: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM client_ledger_entries l "
            "JOIN client_ledger_obligation_allocations x ON x.ledger_entry_id=l.id "
            "JOIN client_obligations o ON o.obligation_identity=x.obligation_identity "
            "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
            "WHERE l.case_no=%s AND o.case_no=%s AND o.status<>'cancelled' AND x.amount_ntd<>0 AND "
            + _ALLOCATION_KINDS + " LIMIT 1", (case_no, case_no),
        )
        if cursor.fetchone() is not None:
            return True
        cursor.execute(
            "SELECT 1 FROM client_over_refund_recovery_events event JOIN client_over_refund_recoveries recovery "
            "ON recovery.recovery_identity=event.recovery_identity "
            "JOIN client_ledger_entries l ON l.id=event.receipt_ledger_entry_id "
            "WHERE recovery.case_no=%s AND event.event_type='collected' "
            "AND event.before_amount_ntd<>event.after_amount_ntd LIMIT 1", (case_no,),
        )
        if cursor.fetchone() is not None:
            return True
        cursor.execute(
            "SELECT 1 FROM client_ledger_entries l WHERE l.case_no=%s "
            "AND l.entry_type IN ('receipt','refund','reversal','refund_reversal') "
            "AND l.amount_ntd-COALESCE((SELECT SUM(x.amount_ntd) FROM client_ledger_obligation_allocations x "
            "WHERE x.ledger_entry_id=l.id),0) "
            "-COALESCE((SELECT SUM(d.overage_amount_ntd) FROM client_receipt_overage_dispositions d "
            "WHERE d.case_no=l.case_no AND d.receipt_ledger_entry_id=l.id AND NOT EXISTS(SELECT 1 "
            "FROM client_ledger_entries r WHERE r.reversal_of_entry_id=d.receipt_ledger_entry_id)),0) "
            "-COALESCE((SELECT SUM(event.after_amount_ntd) FROM client_over_refund_recoveries recovery "
            "JOIN client_over_refund_recovery_events event ON event.recovery_identity=recovery.recovery_identity "
            "AND event.event_type='established' WHERE recovery.case_no=l.case_no "
            "AND recovery.refund_ledger_entry_id=l.id AND NOT EXISTS(SELECT 1 FROM client_ledger_entries r "
            "WHERE r.reversal_of_entry_id=recovery.refund_ledger_entry_id)),0) "
            "-COALESCE((SELECT SUM(event.before_amount_ntd-event.after_amount_ntd) "
            "FROM client_over_refund_recovery_events event WHERE event.receipt_ledger_entry_id=l.id "
            "AND event.event_type='collected'),0)>0 LIMIT 1", (case_no,),
        )
        return cursor.fetchone() is not None


def _query_staff_total(connection: _CursorConnection, case_no: str) -> tuple[int | None, str | None]:
    amount = effective_staff_obligation_amount("o")
    selectable = selectable_staff_obligation("o")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT SUM(" + amount + ") AS total_ntd,COALESCE(SUM(p.net_paid_ntd IS NULL AND EXISTS("
            "SELECT 1 FROM staff_payout_obligation_links link JOIN staff_payout_events event ON event.id=link.payout_event_id "
            "WHERE link.obligation_identity=o.obligation_identity)),0) AS missing_projection "
            "FROM staff_obligations o JOIN staff s ON s.id=o.staff_id "
            "LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
            "WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status<>'cancelled' AND " + selectable,
            (case_no,),
        )
        aggregate = _StaffTotal.model_validate(cursor.fetchone())
        if aggregate.missing_projection:
            raise ValueError("staff_payment_projection_missing")
        cursor.execute(
            "SELECT DISTINCT d.payout_difference_identity,d.obligation_total_ntd AS amount_ntd "
            "FROM staff_payout_difference_sources d JOIN staff_payout_difference_source_obligations x "
            "ON x.payout_difference_identity=d.payout_difference_identity "
            "JOIN staff_obligations o ON o.obligation_identity=x.obligation_identity "
            "WHERE o.case_no=%s AND d.difference_mode='overpayment' "
            "AND (SELECT COUNT(*) FROM staff_payout_difference_source_obligations all_x "
            "WHERE all_x.payout_difference_identity=d.payout_difference_identity)>1 "
            "AND NOT EXISTS(SELECT 1 FROM staff_payout_difference_source_bank_rows source_row "
            "JOIN staff_payout_events payout ON payout.finance_import_row_id=source_row.finance_import_row_id "
            "JOIN staff_payout_events reversal ON reversal.reversal_of_event_id=payout.id "
            "WHERE source_row.payout_difference_identity=d.payout_difference_identity)", (case_no,),
        )
        overages = tuple(_Amount.model_validate(row) for row in cursor.fetchall())
        cursor.execute(
            "SELECT s.name AS staff_name FROM staff_obligations o JOIN staff s ON s.id=o.staff_id "
            "WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status<>'cancelled' AND "
            + selectable + " ORDER BY o.obligation_identity", (case_no,),
        )
        parties = tuple(_Party.model_validate(row).staff_name for row in cursor.fetchall())
    total = aggregate.total_ntd
    if overages:
        total = (total or 0) + sum(item.amount_ntd for item in overages)
    return total, "、".join(dict.fromkeys(parties)) or None


def _query_evidence(connection: _CursorConnection, case_no: str) -> ReconciledSubsidyEvidence:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT e.id,e.amount_ntd-COALESCE(SUM(r.amount_ntd),0) AS net_ntd,"
            "e.entry_type,e.finance_import_row_id,b.direction "
            "FROM client_ledger_entries e LEFT JOIN client_ledger_entries r "
            "ON r.reversal_of_entry_id=e.id AND r.case_no=e.case_no "
            "AND r.entry_type IN ('reversal','refund_reversal','subsidy_return_reversal','subsidy_advance_reversal') "
            "LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
            "WHERE e.case_no=%s AND (e.entry_type='receipt' OR "
            "(e.entry_type IN ('subsidy_return','subsidy_advance') AND b.format_id='taishin' AND b.direction='outgoing')) "
            "AND e.reversal_of_entry_id IS NULL AND NOT EXISTS(SELECT 1 "
            "FROM client_over_refund_recovery_events adjustment WHERE adjustment.receipt_ledger_entry_id=e.id "
            "AND adjustment.event_type='collected') "
            "GROUP BY e.id,e.amount_ntd,e.entry_type,e.finance_import_row_id,b.direction ORDER BY e.id", (case_no,),
        )
        ledger = tuple(_EvidenceEntry.model_validate(row) for row in cursor.fetchall())
        cursor.execute(
            "SELECT DISTINCT e.id,e.finance_import_row_id FROM staff_obligations o "
            "JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
            "JOIN staff_payout_events e ON e.id=l.payout_event_id AND e.staff_id=o.staff_id "
            "JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
            "WHERE o.case_no=%s AND e.event_type='payout' AND b.format_id='taishin' AND b.direction='outgoing' "
            "AND COALESCE(b.summary,'')<>'人工補登' AND EXISTS(SELECT 1 FROM staff_obligation_installments i "
            "WHERE i.obligation_identity=o.obligation_identity AND i.funding_kind='subsidy') "
            "AND NOT EXISTS(SELECT 1 FROM staff_payout_events r WHERE r.reversal_of_event_id=e.id "
            "AND r.event_type IN ('return','reversal')) ORDER BY e.id", (case_no,),
        )
        staff = tuple(_StaffEvidence.model_validate(row) for row in cursor.fetchall())
        cursor.execute(
            "SELECT 1 FROM government_subsidy_period_members m "
            "JOIN government_subsidy_period_entries e ON e.id=m.receipt_id "
            "WHERE m.case_no=%s AND e.reversal_of_id IS NULL AND NOT EXISTS(SELECT 1 "
            "FROM government_subsidy_period_entries r WHERE r.reversal_of_id=e.id) LIMIT 1", (case_no,),
        )
        government_received = cursor.fetchone() is not None
        if not government_received:
            cursor.execute(
                "SELECT i.id FROM subsidy_claim_batch_items i JOIN government_subsidy_allocations a ON a.claim_item_id=i.id "
                "JOIN government_subsidy_transactions t ON t.id=a.transaction_id "
                "WHERE i.case_no=%s AND t.transaction_status='succeeded' AND a.allocation_type IN ('receipt','reversal') "
                "GROUP BY i.id HAVING SUM(CASE WHEN a.allocation_type='receipt' "
                "THEN a.allocated_amount ELSE -a.allocated_amount END)>0 LIMIT 1", (case_no,),
            )
            government_received = cursor.fetchone() is not None
    receipts = tuple((f"client:{row.id}", row.net_ntd) for row in ledger if row.entry_type == "receipt" and row.net_ntd > 0)
    payouts = tuple(dict.fromkeys(f"bank:{row.finance_import_row_id}" for row in staff))
    refunds = tuple(dict.fromkeys(f"bank:{row.finance_import_row_id}" for row in ledger if row.entry_type != "receipt" and row.net_ntd > 0))
    bank_ids = tuple(sorted({row.finance_import_row_id for row in ledger if row.net_ntd > 0 and row.finance_import_row_id is not None}
                            | {row.finance_import_row_id for row in staff}))
    ambiguous = any(row.net_ntd < 0 or (row.net_ntd > 0 and row.entry_type == "receipt"
                    and row.finance_import_row_id is not None and row.direction != "incoming") for row in ledger)
    if bank_ids:
        ambiguous |= _has_other_bank_case(connection, case_no, bank_ids)
    if receipts:
        receipt_ids = tuple(row.id for row in ledger if row.entry_type == "receipt" and row.net_ntd > 0)
        marks = ",".join("%s" for _ in receipt_ids)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM client_ledger_obligation_allocations a JOIN client_obligations o "
                "ON o.obligation_identity=a.obligation_identity "
                f"WHERE a.ledger_entry_id IN ({marks}) AND o.case_no<>%s LIMIT 1", (*receipt_ids, case_no),
            )
            ambiguous |= cursor.fetchone() is not None
    return ReconciledSubsidyEvidence(receipts, payouts, refunds, government_received, ambiguous)


def _has_other_bank_case(connection: _CursorConnection, case_no: str, bank_ids: tuple[int, ...]) -> bool:
    marks = ",".join("%s" for _ in bank_ids)
    branches = (
        "SELECT 1 FROM client_ledger_entries e WHERE e.finance_import_row_id IN (" + marks + ") AND e.case_no<>%s",
        "SELECT 1 FROM staff_payout_events e JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
        "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
        "WHERE e.finance_import_row_id IN (" + marks + ") AND o.case_no<>%s",
        "SELECT 1 FROM government_subsidy_transactions t JOIN government_subsidy_allocations a ON a.transaction_id=t.id "
        "JOIN subsidy_claim_batch_items i ON i.id=a.claim_item_id WHERE t.finance_import_row_id IN (" + marks + ") "
        "AND t.transaction_status='succeeded' AND i.case_no<>%s",
        "SELECT 1 FROM government_subsidy_period_entries e JOIN government_subsidy_period_members m "
        "ON m.receipt_id=COALESCE(e.reversal_of_id,e.id) WHERE e.finance_import_row_id IN (" + marks + ") AND m.case_no<>%s",
        "SELECT 1 FROM staff_overpayment_recovery_events e JOIN staff_overpayment_recoveries recovery "
        "ON recovery.recovery_identity=e.recovery_identity JOIN staff_obligations o "
        "ON JSON_CONTAINS(recovery.source_obligation_identities,JSON_QUOTE(o.obligation_identity)) "
        "WHERE e.event_type='cash_recovered' AND e.finance_import_row_id IN (" + marks + ") AND o.case_no<>%s",
    )
    with connection.cursor() as cursor:
        for branch in branches:
            cursor.execute(branch + " LIMIT 1", (*bank_ids, case_no))
            if cursor.fetchone() is not None:
                return True
    return False


def _has_cancellation_settlement(connection: _CursorConnection, case_no: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM client_finance_apply_receipts finance "
            "JOIN order_lifecycle_control_state state ON state.case_no=finance.case_no "
            "JOIN order_cancellation_apply_receipts receipt ON receipt.case_no=state.case_no "
            "AND receipt.cancellation_control_event_id=state.current_event_id "
            "WHERE finance.case_no=%s AND state.control_type='cancellation' "
            "AND state.control_key='order_cancelled' AND state.state='active' "
            "AND JSON_CONTAINS_PATH(finance.result_snapshot,'one','$.cancellation_settlement') "
            "AND receipt.cancellation_event_id=JSON_EXTRACT(finance.result_snapshot,"
            "'$.cancellation_settlement.cancellation_event_id') LIMIT 1", (case_no,),
        )
        return cursor.fetchone() is not None


def query_case_list_accounting(connection: _CursorConnection, case_no: str, order_status: str) -> CaseListSource:
    """Read the list facts within the caller's read-only snapshot."""
    client_items = _query_client_items(connection, case_no)
    staff_total, parties = _query_staff_total(connection, case_no)
    state = MySqlAccountingWorkspaceState(connection)
    terms = query_case_payment_terms(connection, case_no)
    plan = state.subsidy_plan(case_no)
    gross_total = query_case_pricing_total(connection, case_no)
    collection = resolve_case_collection(
        client_items, terms,
        has_client_cash=_has_client_cash(connection, case_no), staff_total=staff_total,
        subsidy=query_case_subsidy_amount(connection, case_no).amount_ntd,
        gross_total=gross_total,
        evidence=_query_evidence(connection, case_no),
        arrangement=state.arrangement(case_no), plan=plan,
    )
    pending = list(collection.pending_reasons)
    if (terms.historical_stages and historical_obligations_mismatch(client_items, collection, gross_total)
            and not _has_cancellation_settlement(connection, case_no)):
        pending.append("historical_client_obligations_total_mismatch")
    if plan.selected_scheme == "split":
        coverage_reason = query_subsidy_coverage_pending_reason(connection, case_no)
        if coverage_reason is not None:
            pending.append(coverage_reason)
    if order_status == "成立後未服務":
        total = staff_total or 0
    elif collection.scheme_total is not None:
        total = collection.scheme_total
    elif order_status in {"訂單取消", "歷史訂單－已取消"} or _has_cancellation_settlement(connection, case_no):
        total = 0
    else:
        total = query_case_pricing_total(connection, case_no, fallback_to_agreed_estimate=True)
    formal = bool(client_items or staff_total is not None)
    estimate_stage = None
    if total is not None and not formal and not terms.historical_stages and order_status not in {
        "訂單取消", "成立後未服務", "訂單完成",
    }:
        with connection.cursor() as cursor:
            schedule = select_scheduling_aggregate(cursor, case_no, lock=False)
        estimate_stage = "detailed" if schedule["effective_generation_id"] is not None else "rough"
    return CaseListSource(
        CaseListAccounting(
            total,
            collection.collection_progress,
            collection.ongoing_completed,
            accounting_pending_reasons=tuple(dict.fromkeys(pending)),
            scheme_pending_reason=collection.scheme_reason,
            has_formal_obligations=formal,
            historical_stages=terms.historical_stages,
            full_subsidy=collection.full_subsidy and not collection.conflict,
            estimate_stage=estimate_stage,
            historical_marked=(marker := (state.marker(case_no) if callable(getattr(state, "marker", None)) else None)) is not None,
            historical_marker_reason=marker.reason if marker is not None else None,
        ),
        parties,
    )
