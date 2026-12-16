"""Read finance list facts without drawer ledgers or bank-row detail."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
import logging
from datetime import date
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel
from pymysql.cursors import DictCursor

from domains.client_finance.obligation_balance_projection import (
    BalanceReconciliationNeeded, ObligationBalance, ObligationBalanceFacts, ReconciliationReason,
)
from domains.finance_import.statement_archive import CaseArrangement, CaseSubsidyPlan, ReconciledSubsidyEvidence
from domains.client_finance.obligation_balance_projection import effective_obligation_nominal_ntd
from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState, build_accounting_workspace
from infrastructure.mysql.client_ledger_allocation_sql import ALLOCATION_REVERSAL_TYPES_SQL, valid_allocation_entry_sql
from infrastructure.mysql.client_payments_query_repository import ClientCoverageReconciliationRequired, query_case_payment_terms
from infrastructure.mysql.client_subsidy_obligation_writer import query_subsidy_coverage_pending_reason
from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts
from infrastructure.mysql.client_subsidy_obligation_balance import load_case_obligation_balances
from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
from infrastructure.mysql.order_terms_read_model import select_scheduling_aggregate
from infrastructure.mysql.pricing_configuration_repository import query_case_pricing_total
from infrastructure.mysql.staff_payable_correction_sql import effective_staff_obligation_amount, selectable_staff_obligation
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
from subsystems.finance_import.accounting_workspace import HistoricalAccountingMarker
from infrastructure.mysql.staff_case_settlement_repository import (
    query_staff_case_settlement,
    query_staff_case_settlement_batch,
)
from subsystems.finance_import.case_list_accounting import (
    CaseCollectionAccounting,
    apply_case_review_blockers,
    historical_obligations_mismatch,
    resolve_case_collection,
)
from subsystems.finance_import.case_list_query import CaseListAccounting, CaseListSource


logger = logging.getLogger(__name__)

# Only domain-owned reason tags may cross the list boundary. Validation
# exceptions can include a raw input value (a name, bank ID, or receipt data).
_CASE_LIST_ERROR_DETAILS = {
    *(reason.value for reason in ReconciliationReason),
    "subsidy_coverage_projection_stale",
    "staff_payment_projection_missing",
    "case_pricing_birth_source_ambiguous",
    "case_pricing_bound_policy_missing",
    "case_pricing_override_missing",
    "case_pricing_rate_authority_invalid",
}


class _CursorConnection(Protocol):
    def cursor(self) -> DictCursor: ...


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
    has_subsidy_installments: bool = False


class _Party(BaseModel):
    staff_name: str


class _Amount(BaseModel):
    amount_ntd: int


class _EvidenceEntry(BaseModel):
    # The shared single-case and batch reader validates only evidence used here.
    id: int
    net_ntd: int
    entry_type: str
    finance_import_row_id: int | None
    direction: str | None = None


class _StaffEvidence(BaseModel):
    finance_import_row_id: int
    allocated_amount_ntd: int | None = None
    has_subsidy_installment: bool = True
    reconciliation_status: str | None = None


_ALLOCATION_KINDS = valid_allocation_entry_sql("l", "base")


_CLIENT_OBLIGATIONS_SQL = (
    "SELECT o.case_no,o.obligation_identity,o.obligation_type,o.direction,o.due_date,o.status,"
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
    "LEFT JOIN (SELECT l.case_no,x.obligation_identity,COUNT(*) AS allocation_count,"
    f"SUM(CASE WHEN l.entry_type IN ({ALLOCATION_REVERSAL_TYPES_SQL}) "
    "THEN -x.amount_ntd ELSE x.amount_ntd END) AS allocated_ntd "
    "FROM client_ledger_entries l JOIN client_ledger_obligation_allocations x ON x.ledger_entry_id=l.id "
    "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
    "WHERE l.case_no{case_filter} AND " + _ALLOCATION_KINDS + " GROUP BY l.case_no,x.obligation_identity) paid "
    "ON paid.case_no=o.case_no AND paid.obligation_identity=o.obligation_identity "
    "WHERE o.case_no{case_filter} AND o.status<>'cancelled' ORDER BY o.obligation_identity"
)

_CLIENT_RECOVERIES_SQL = (
    "SELECT r.case_no,r.recovery_identity,r.status,e.after_amount_ntd AS original_ntd,"
    "COALESCE((SELECT SUM(x.before_amount_ntd-x.after_amount_ntd) FROM client_over_refund_recovery_events x "
    "WHERE x.recovery_identity=r.recovery_identity AND x.event_type='collected'),0) AS collected_ntd,"
    "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n "
    "WHERE n.target_identity=r.recovery_identity),0) AS recognized_ntd "
    "FROM client_over_refund_recoveries r JOIN client_over_refund_recovery_events e "
    "ON e.recovery_identity=r.recovery_identity AND e.event_type='established' "
    "WHERE r.case_no{case_filter} ORDER BY r.recovery_identity"
)

_ALLOCATED_CASH_SQL = (
    "SELECT l.case_no FROM client_ledger_entries l "
    "JOIN client_ledger_obligation_allocations x ON x.ledger_entry_id=l.id "
    "JOIN client_obligations o ON o.obligation_identity=x.obligation_identity "
    "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
    "WHERE l.case_no{case_filter} AND o.case_no=l.case_no AND o.status<>'cancelled' AND x.amount_ntd<>0 AND "
    + _ALLOCATION_KINDS + "{limit}"
)

_RECOVERY_CASH_SQL = (
    "SELECT recovery.case_no FROM client_over_refund_recovery_events event JOIN client_over_refund_recoveries recovery "
    "ON recovery.recovery_identity=event.recovery_identity "
    "JOIN client_ledger_entries l ON l.id=event.receipt_ledger_entry_id "
    "WHERE recovery.case_no{case_filter} AND event.event_type='collected' "
    "AND event.before_amount_ntd<>event.after_amount_ntd{limit}"
)

_UNALLOCATED_CASH_SQL = (
    "SELECT l.case_no FROM client_ledger_entries l WHERE l.case_no{case_filter} "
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
    "AND event.event_type='collected'),0)>0{limit}"
)

_STAFF_TOTAL_SQL = (
    "SELECT {group_case}SUM({amount}) AS total_ntd,COALESCE(SUM(p.net_paid_ntd IS NULL AND EXISTS("
    "SELECT 1 FROM staff_payout_obligation_links link JOIN staff_payout_events event ON event.id=link.payout_event_id "
    "WHERE link.obligation_identity=o.obligation_identity)),0) AS missing_projection,"
    "COALESCE(MAX(EXISTS(SELECT 1 FROM staff_obligation_installments i "
    "WHERE i.obligation_identity=o.obligation_identity AND i.funding_kind='subsidy' AND i.amount_ntd>0)),0) AS has_subsidy_installments "
    "FROM staff_obligations o JOIN staff s ON s.id=o.staff_id "
    "LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
    "WHERE o.case_no{case_filter} AND o.direction='payable_to_staff' AND o.status<>'cancelled' AND {selectable}{group_by}"
)

_STAFF_OVERAGES_SQL = (
    "SELECT DISTINCT o.case_no,d.payout_difference_identity,d.obligation_total_ntd AS amount_ntd "
    "FROM staff_payout_difference_sources d JOIN staff_payout_difference_source_obligations x "
    "ON x.payout_difference_identity=d.payout_difference_identity "
    "JOIN staff_obligations o ON o.obligation_identity=x.obligation_identity "
    "WHERE o.case_no{case_filter} AND d.difference_mode='overpayment' "
    "AND (SELECT COUNT(*) FROM staff_payout_difference_source_obligations all_x "
    "WHERE all_x.payout_difference_identity=d.payout_difference_identity)>1 "
    "AND NOT EXISTS(SELECT 1 FROM staff_payout_difference_source_bank_rows source_row "
    "JOIN staff_payout_events payout ON payout.finance_import_row_id=source_row.finance_import_row_id "
    "JOIN staff_payout_events reversal ON reversal.reversal_of_event_id=payout.id "
    "WHERE source_row.payout_difference_identity=d.payout_difference_identity)"
)

_STAFF_PARTIES_SQL = (
    "SELECT o.case_no,CONCAT(COALESCE(s.union_no, '未設定'), ' ', s.name) AS staff_name FROM staff_obligations o JOIN staff s ON s.id=o.staff_id "
    "WHERE o.case_no{case_filter} AND o.direction='payable_to_staff' AND o.status<>'cancelled' AND "
    "{selectable} ORDER BY o.obligation_identity"
)

_LEDGER_EVIDENCE_SQL = (
    "SELECT e.case_no,e.id,e.amount_ntd-COALESCE(SUM(r.amount_ntd),0) AS net_ntd,"
    "e.entry_type,e.finance_import_row_id,b.direction "
    "FROM client_ledger_entries e LEFT JOIN client_ledger_entries r "
    "ON r.reversal_of_entry_id=e.id AND r.case_no=e.case_no "
    "AND r.entry_type IN ('reversal','refund_reversal','subsidy_return_reversal','subsidy_advance_reversal') "
    "LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
    "WHERE e.case_no{case_filter} AND (e.entry_type='receipt' OR "
    "(e.entry_type IN ('subsidy_return','subsidy_advance') AND b.format_id='taishin' AND b.direction='outgoing')) "
    "AND e.reversal_of_entry_id IS NULL AND NOT EXISTS(SELECT 1 "
    "FROM client_over_refund_recovery_events adjustment WHERE adjustment.receipt_ledger_entry_id=e.id "
    "AND adjustment.event_type='collected') "
    "GROUP BY e.case_no,e.id,e.amount_ntd,e.entry_type,e.finance_import_row_id,b.direction ORDER BY e.id"
)

_STAFF_EVIDENCE_SQL = (
    "SELECT DISTINCT o.case_no,e.id,e.finance_import_row_id,l.id AS allocation_id,l.allocated_amount_ntd,"
    "b.reconciliation_status, EXISTS (SELECT 1 FROM staff_obligation_installments i "
    "WHERE i.obligation_identity=o.obligation_identity AND i.funding_kind='subsidy') AS has_subsidy_installment "
    "FROM staff_obligations o "
    "JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
    "JOIN staff_payout_events e ON e.id=l.payout_event_id AND e.staff_id=o.staff_id "
    "JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
    "WHERE o.case_no{case_filter} AND e.event_type='payout' AND b.format_id='taishin' AND b.direction='outgoing' "
    "AND COALESCE(b.summary,'')<>'人工補登' "
    "AND NOT EXISTS(SELECT 1 FROM staff_payout_events r WHERE r.reversal_of_event_id=e.id "
    "AND r.event_type IN ('return','reversal')) ORDER BY e.id"
)

_GOVERNMENT_PERIOD_SQL = (
    "SELECT m.case_no FROM government_subsidy_period_members m "
    "JOIN government_subsidy_period_entries e ON e.id=m.receipt_id "
    "WHERE m.case_no{case_filter} AND e.reversal_of_id IS NULL AND NOT EXISTS(SELECT 1 "
    "FROM government_subsidy_period_entries r WHERE r.reversal_of_id=e.id){limit}"
)

_GOVERNMENT_LEGACY_SQL = (
    "SELECT i.case_no,i.id FROM subsidy_claim_batch_items i JOIN government_subsidy_allocations a ON a.claim_item_id=i.id "
    "JOIN government_subsidy_transactions t ON t.id=a.transaction_id "
    "WHERE i.case_no{case_filter} AND t.transaction_status='succeeded' AND a.allocation_type IN ('receipt','reversal') "
    "GROUP BY i.case_no,i.id HAVING SUM(CASE WHEN a.allocation_type='receipt' "
    "THEN a.allocated_amount ELSE -a.allocated_amount END)>0{limit}"
)

_CANCELLATION_SQL = (
    "SELECT finance.case_no FROM client_finance_apply_receipts finance "
    "JOIN order_lifecycle_control_state state ON state.case_no=finance.case_no "
    "JOIN order_cancellation_apply_receipts receipt ON receipt.case_no=state.case_no "
    "AND receipt.cancellation_control_event_id=state.current_event_id "
    "WHERE finance.case_no{case_filter} AND state.control_type='cancellation' "
    "AND state.control_key='order_cancelled' AND state.state='active' "
    "AND JSON_CONTAINS_PATH(finance.result_snapshot,'one','$.cancellation_settlement') "
    "AND receipt.cancellation_event_id=JSON_EXTRACT(finance.result_snapshot,"
    "'$.cancellation_settlement.cancellation_event_id'){limit}"
)


def _query_client_items(connection: _CursorConnection, case_no: str) -> tuple[ClientAccountingItem, ...]:
    with connection.cursor() as cursor:
        cursor.execute(
            _CLIENT_OBLIGATIONS_SQL.format(case_filter="=%s"), (case_no, case_no),
        )
        rows = tuple(_ClientObligation.model_validate(row) for row in cursor.fetchall())
        cursor.execute(
            _CLIENT_RECOVERIES_SQL.format(case_filter="=%s"), (case_no,),
        )
        recoveries = tuple(_Recovery.model_validate(row) for row in cursor.fetchall())
    balances = load_case_obligation_balances(
        MySqlClientSubsidyCoverageReceipts(connection), case_no, _balance_facts(case_no, rows),
    )
    return _assemble_client_items(rows, recoveries, balances)


def _balance_facts(case_no: str, rows: tuple[_ClientObligation, ...]) -> tuple[ObligationBalanceFacts, ...]:
    return tuple(
        ObligationBalanceFacts(
            case_no, row.obligation_identity, "gross", MoneyNTD(row.after_amount_ntd),
            MoneyNTD(row.allocated_ntd), MoneyNTD(row.recognized_ntd),
        )
        for row in rows if row.direction == "receivable_from_client"
        and row.obligation_type in {"deposit", "first", "second"}
        and row.status in {"open", "settled"} and not row.historical_event
        and min(row.after_amount_ntd, row.allocated_ntd, row.recognized_ntd) >= 0
    )


def _assemble_client_items(
    rows: tuple[_ClientObligation, ...],
    recoveries: tuple[_Recovery, ...],
    balances: tuple[ObligationBalance, ...] | BalanceReconciliationNeeded,
) -> tuple[ClientAccountingItem, ...]:
    if isinstance(balances, BalanceReconciliationNeeded):
        raise ClientCoverageReconciliationRequired(balances.reason.value)
    covered = {item.facts.identity: item for item in balances if not item.subsidy_coverage.is_zero}
    items: list[ClientAccountingItem] = []
    for row in rows:
        expected = effective_obligation_nominal_ntd(
            remaining_ntd=row.amount_due_ntd, allocated_cash_ntd=row.allocated_ntd,
            noncash_ntd=row.recognized_ntd, last_event_amount_ntd=row.after_amount_ntd,
            settled=row.status == "settled",
        )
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
            _ALLOCATED_CASH_SQL.format(case_filter="=%s", limit=" LIMIT 1"), (case_no,),
        )
        if cursor.fetchone() is not None:
            return True
        cursor.execute(
            _RECOVERY_CASH_SQL.format(case_filter="=%s", limit=" LIMIT 1"), (case_no,),
        )
        if cursor.fetchone() is not None:
            return True
        cursor.execute(
            _UNALLOCATED_CASH_SQL.format(case_filter="=%s", limit=" LIMIT 1"), (case_no,),
        )
        return cursor.fetchone() is not None


def _query_staff_total(connection: _CursorConnection, case_no: str) -> tuple[int | None, str | None, bool]:
    amount = effective_staff_obligation_amount("o")
    selectable = selectable_staff_obligation("o")
    with connection.cursor() as cursor:
        cursor.execute(
            _STAFF_TOTAL_SQL.format(case_filter="=%s", group_case="", group_by="", amount=amount, selectable=selectable), (case_no,),
        )
        aggregate = _StaffTotal.model_validate(cursor.fetchone())
        if aggregate.missing_projection:
            raise ValueError("staff_payment_projection_missing")
        cursor.execute(
            _STAFF_OVERAGES_SQL.format(case_filter="=%s"), (case_no,),
        )
        overages = tuple(_Amount.model_validate(row) for row in cursor.fetchall())
        cursor.execute(
            _STAFF_PARTIES_SQL.format(case_filter="=%s", selectable=selectable), (case_no,),
        )
        parties = tuple(_Party.model_validate(row).staff_name for row in cursor.fetchall())
    return _assemble_staff_total(aggregate, overages, parties)


def _assemble_staff_total(
    aggregate: _StaffTotal, overages: tuple[_Amount, ...], parties: tuple[str, ...],
) -> tuple[int | None, str | None, bool]:
    if aggregate.missing_projection:
        raise ValueError("staff_payment_projection_missing")
    total = aggregate.total_ntd
    if overages:
        total = (total or 0) + sum(item.amount_ntd for item in overages)
    return total, "、".join(dict.fromkeys(parties)) or None, aggregate.has_subsidy_installments


def _query_evidence(connection: _CursorConnection, case_no: str) -> ReconciledSubsidyEvidence:
    with connection.cursor() as cursor:
        cursor.execute(
            _LEDGER_EVIDENCE_SQL.format(case_filter="=%s"), (case_no,),
        )
        ledger = tuple(_EvidenceEntry.model_validate(row) for row in cursor.fetchall())
        cursor.execute(
            _STAFF_EVIDENCE_SQL.format(case_filter="=%s"), (case_no,),
        )
        staff = tuple(_StaffEvidence.model_validate(row) for row in cursor.fetchall())
        cursor.execute(
            _GOVERNMENT_PERIOD_SQL.format(case_filter="=%s", limit=" LIMIT 1"), (case_no,),
        )
        government_received = cursor.fetchone() is not None
        if not government_received:
            cursor.execute(
                _GOVERNMENT_LEGACY_SQL.format(case_filter="=%s", limit=" LIMIT 1"), (case_no,),
            )
            government_received = cursor.fetchone() is not None
    bank_ids = _evidence_bank_ids(ledger, staff)
    other_bank_case = bool(bank_ids) and _has_other_bank_case(connection, case_no, bank_ids)
    receipt_ids = _evidence_receipt_ids(ledger)
    other_receipt_case = False
    if receipt_ids:
        marks = ",".join("%s" for _ in receipt_ids)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM client_ledger_obligation_allocations a JOIN client_obligations o "
                "ON o.obligation_identity=a.obligation_identity "
                f"WHERE a.ledger_entry_id IN ({marks}) AND o.case_no<>%s LIMIT 1", (*receipt_ids, case_no),
            )
            other_receipt_case = cursor.fetchone() is not None
    return _assemble_evidence(ledger, staff, government_received, other_bank_case or other_receipt_case)


def _evidence_bank_ids(ledger: tuple[_EvidenceEntry, ...], staff: tuple[_StaffEvidence, ...]) -> tuple[int, ...]:
    return tuple(sorted(
        {row.finance_import_row_id for row in ledger if row.net_ntd > 0 and row.finance_import_row_id is not None}
        | {row.finance_import_row_id for row in staff},
    ))


def _evidence_receipt_ids(ledger: tuple[_EvidenceEntry, ...]) -> tuple[int, ...]:
    return tuple(row.id for row in ledger if row.entry_type == "receipt" and row.net_ntd > 0)


def _assemble_evidence(
    ledger: tuple[_EvidenceEntry, ...], staff: tuple[_StaffEvidence, ...],
    government_received: bool, cross_case: bool,
) -> ReconciledSubsidyEvidence:
    receipts = tuple((f"client:{row.id}", row.net_ntd) for row in ledger if row.entry_type == "receipt" and row.net_ntd > 0)
    payouts = tuple(dict.fromkeys(f"bank:{row.finance_import_row_id}" for row in staff if row.has_subsidy_installment))
    refunds = tuple(dict.fromkeys(f"bank:{row.finance_import_row_id}" for row in ledger if row.entry_type in {"subsidy_return", "subsidy_advance"}
        and row.finance_import_row_id is not None and row.net_ntd > 0))
    ambiguous = any(row.net_ntd < 0 or (row.net_ntd > 0 and row.entry_type == "receipt"
                    and row.finance_import_row_id is not None and row.direction != "incoming") for row in ledger)
    allocated = tuple(row.allocated_amount_ntd for row in staff if row.reconciliation_status != "excluded")
    paid = (sum(amount for amount in allocated if amount is not None)
            if allocated and all(amount is not None and amount > 0 for amount in allocated) else None)
    return ReconciledSubsidyEvidence(receipts, payouts, refunds, government_received, ambiguous or cross_case, paid)


def _has_other_bank_case(connection: _CursorConnection, case_no: str, bank_ids: tuple[int, ...]) -> bool:
    marks = ",".join("%s" for _ in bank_ids)
    branches = _bank_proof_branches(" IN (" + marks + ")", exclude_case=True)
    with connection.cursor() as cursor:
        for branch in branches:
            cursor.execute(branch + " LIMIT 1", (*bank_ids, case_no))
            if cursor.fetchone() is not None:
                return True
    return False


def _bank_proof_branches(bank_filter: str, *, exclude_case: bool = False) -> tuple[str, ...]:
    ledger, staff, claim, period = (
        f" AND {alias}.case_no<>%s" if exclude_case else "" for alias in ("e", "o", "i", "m")
    )
    return (
        "SELECT e.finance_import_row_id AS bank_id,e.case_no FROM client_ledger_entries e "
        f"WHERE e.finance_import_row_id{bank_filter}{ledger}",
        "SELECT e.finance_import_row_id AS bank_id,o.case_no FROM staff_payout_events e "
        "JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
        "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
        f"WHERE e.finance_import_row_id{bank_filter}{staff}",
        "SELECT t.finance_import_row_id AS bank_id,i.case_no FROM government_subsidy_transactions t "
        "JOIN government_subsidy_allocations a ON a.transaction_id=t.id "
        "JOIN subsidy_claim_batch_items i ON i.id=a.claim_item_id "
        f"WHERE t.finance_import_row_id{bank_filter} AND t.transaction_status='succeeded'{claim}",
        "SELECT e.finance_import_row_id AS bank_id,m.case_no FROM government_subsidy_period_entries e "
        "JOIN government_subsidy_period_members m ON m.receipt_id=COALESCE(e.reversal_of_id,e.id) "
        f"WHERE e.finance_import_row_id{bank_filter}{period}",
        "SELECT e.finance_import_row_id AS bank_id,o.case_no FROM staff_overpayment_recovery_events e "
        "JOIN staff_overpayment_recoveries recovery "
        "ON recovery.recovery_identity=e.recovery_identity JOIN staff_obligations o "
        "ON JSON_CONTAINS(recovery.source_obligation_identities,JSON_QUOTE(o.obligation_identity)) "
        f"WHERE e.event_type='cash_recovered' AND e.finance_import_row_id{bank_filter}{staff}",
    )


def _has_cancellation_settlement(connection: _CursorConnection, case_no: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            _CANCELLATION_SQL.format(case_filter="=%s", limit=" LIMIT 1"), (case_no,),
        )
        return cursor.fetchone() is not None


def query_case_list_accounting(connection: _CursorConnection, case_no: str, order_status: str) -> CaseListSource:
    """Read the list facts within the caller's read-only snapshot."""
    client_items = _query_client_items(connection, case_no)
    staff_total, parties, has_staff_subsidy_installments = _query_staff_total(connection, case_no)
    state = MySqlAccountingWorkspaceState(connection)
    terms = query_case_payment_terms(connection, case_no)
    plan = state.subsidy_plan(case_no)
    gross_total = query_case_pricing_total(connection, case_no)
    subsidy_detail = query_case_subsidy_amount(connection, case_no)
    collection = resolve_case_collection(
        client_items, terms,
        has_client_cash=_has_client_cash(connection, case_no), staff_total=staff_total,
        subsidy=subsidy_detail.amount_ntd, subsidy_amount_manual=subsidy_detail.manually_controlled,
        gross_total=gross_total,
        evidence=_query_evidence(connection, case_no),
        arrangement=state.arrangement(case_no), plan=plan,
        has_staff_subsidy_installments=has_staff_subsidy_installments,
        staff_settlement=query_staff_case_settlement(connection, case_no),
    )
    projection = _CaseListProjection(client_items, staff_total, parties, terms, gross_total, collection)
    mismatch = projection.historical_mismatch() and not _has_cancellation_settlement(connection, case_no)
    coverage_reason = (
        query_subsidy_coverage_pending_reason(connection, case_no)
        if plan.selected_scheme == "split" and not collection.historical_split_review else None
    )
    cancellation = projection.needs_cancellation(order_status) and _has_cancellation_settlement(connection, case_no)
    total = projection.total(order_status, cancellation)
    if projection.needs_estimate(order_status, cancellation):
        total = query_case_pricing_total(connection, case_no, fallback_to_agreed_estimate=True)
    estimate_stage = None
    if projection.shows_estimate_stage(order_status, total):
        with connection.cursor() as cursor:
            schedule = select_scheduling_aggregate(cursor, case_no, lock=False)
        estimate_stage = "detailed" if schedule["effective_generation_id"] is not None else "rough"
    read_marker = getattr(state, "marker", None)
    marker_value = read_marker(case_no) if callable(read_marker) else None
    marker = marker_value if isinstance(marker_value, HistoricalAccountingMarker) else None
    return projection.source(
        total, mismatch, coverage_reason, estimate_stage, marker,
        marker is not None and build_accounting_workspace(connection).root_close_balances_cleared(marker),
    )


_CANCELLED = frozenset({"訂單取消", "歷史訂單－已取消"})


@dataclass(frozen=True)
class _CaseListProjection:
    items: tuple[ClientAccountingItem, ...]
    staff_total: int | None
    parties: str | None
    terms: ClientCasePaymentTerms
    gross_total: int | None
    collection: CaseCollectionAccounting

    @property
    def formal(self) -> bool:
        return bool(self.items or self.staff_total is not None)

    def historical_mismatch(self) -> bool:
        return self.terms.historical_stages and historical_obligations_mismatch(
            self.items, self.collection, self.gross_total,
        )

    def needs_cancellation(self, order_status: str) -> bool:
        return (
            order_status != "成立後未服務" and self.collection.scheme_total is None and order_status not in _CANCELLED
        )

    def needs_estimate(self, order_status: str, cancellation: bool) -> bool:
        return self.needs_cancellation(order_status) and not cancellation

    def total(self, order_status: str, cancellation: bool) -> int | None:
        if order_status == "成立後未服務":
            return self.staff_total or 0
        if self.collection.scheme_total is not None:
            return self.collection.scheme_total
        return 0 if order_status in _CANCELLED or cancellation else None

    def shows_estimate_stage(self, order_status: str, total: int | None) -> bool:
        return total is not None and not self.formal and not self.terms.historical_stages and order_status not in {
            "訂單取消", "成立後未服務", "訂單完成",
        }

    def source(
        self, total: int | None, historical_mismatch: bool, coverage_reason: str | None, estimate_stage: Literal["rough", "detailed"] | None,
        marker: HistoricalAccountingMarker | None, root_balances_cleared: bool,
        *, read_errors: tuple[str, ...] = (),
    ) -> CaseListSource:
        review = list(read_errors)
        if historical_mismatch:
            review.append("historical_client_obligations_total_mismatch")
        if coverage_reason is not None:
            review.append(coverage_reason)
        collection = apply_case_review_blockers(self.collection, tuple(review), root_closed=root_balances_cleared)
        pending = [*collection.pending_reasons, *review]
        return CaseListSource(
            CaseListAccounting(
                total, collection.collection_progress, collection.ongoing_completed,
                accounting_pending_reasons=tuple(dict.fromkeys(pending)),
                scheme_pending_reason=collection.scheme_reason,
                has_formal_obligations=self.formal,
                historical_stages=self.terms.historical_stages,
                full_subsidy=collection.full_subsidy and not collection.conflict,
                estimate_stage=estimate_stage,
                historical_marked=root_balances_cleared,
                historical_marker_reason=marker.reason if marker is not None else None,
                ongoing_blocking_reasons=collection.ongoing_blocking_reasons,
                customer_collection_and_plan_complete=collection.customer_collection_and_plan_complete,
            ),
            self.parties, accounting_read_failed=bool(read_errors),
            customer_collection=collection.customer_collection,
        )


_T = TypeVar("_T")
_Row = Mapping[str, Any]


def _value(value: _T | LookupError | ValueError) -> _T:
    if isinstance(value, (LookupError, ValueError)):
        raise value
    return value


def _chunked(values: tuple[_T, ...], size: int = 200) -> Iterator[tuple[_T, ...]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _case_filter(case_nos: tuple[str, ...]) -> str:
    return " IN (" + ",".join("%s" for _ in case_nos) + ")"


def _group_rows(
    cursor: DictCursor, sql: str, case_nos: tuple[str, ...], *, repeats: int = 1, **format_args: str,
) -> dict[str, list[_Row]]:
    rows: dict[str, list[_Row]] = defaultdict(list)
    if case_nos:
        cursor.execute(sql.format(case_filter=_case_filter(case_nos), **format_args), case_nos * repeats)
        for row in cursor.fetchall():
            rows[row["case_no"]].append(row)
    return rows


def _client_cash_cases(cursor: DictCursor, case_nos: tuple[str, ...]) -> set[str]:
    sql = " UNION ".join((_ALLOCATED_CASH_SQL, _RECOVERY_CASH_SQL, _UNALLOCATED_CASH_SQL))
    return set(_group_rows(cursor, sql, case_nos, repeats=3, limit=""))


def _batch_evidence_links(
    cursor: DictCursor,
    evidence_rows: Mapping[str, tuple[tuple[_EvidenceEntry, ...], tuple[_StaffEvidence, ...]]],
) -> set[str]:
    cases_by_bank: dict[int, set[str]] = defaultdict(set)
    cases_by_receipt: dict[int, str] = {}
    for case_no, (ledger, staff) in evidence_rows.items():
        for bank_id in _evidence_bank_ids(ledger, staff):
            cases_by_bank[bank_id].add(case_no)
        for receipt_id in _evidence_receipt_ids(ledger):
            cases_by_receipt[receipt_id] = case_no

    ambiguous: set[str] = set()
    for bank_ids in _chunked(tuple(cases_by_bank)):
        branches = _bank_proof_branches(" IN (" + ",".join("%s" for _ in bank_ids) + ")")
        cursor.execute(" UNION ".join(branches), bank_ids * len(branches))
        for row in cursor.fetchall():
            if row["case_no"] is not None:
                ambiguous.update(cases_by_bank[row["bank_id"]] - {row["case_no"]})
    for receipt_ids in _chunked(tuple(cases_by_receipt)):
        marks = ",".join("%s" for _ in receipt_ids)
        cursor.execute(
            "SELECT DISTINCT a.ledger_entry_id,o.case_no FROM client_ledger_obligation_allocations a "
            "JOIN client_obligations o ON o.obligation_identity=a.obligation_identity "
            f"WHERE a.ledger_entry_id IN ({marks})",
            receipt_ids,
        )
        for row in cursor.fetchall():
            case_no = cases_by_receipt[row["ledger_entry_id"]]
            if row["case_no"] is not None and row["case_no"] != case_no:
                ambiguous.add(case_no)
    return ambiguous


def query_case_list_accounting_batch(
    connection: _CursorConnection, cases: Mapping[str, str],
) -> dict[str, CaseListSource | None]:
    """Load bounded case facts in the caller's read-only transaction."""
    result: dict[str, CaseListSource | None] = {}
    for case_nos in _chunked(tuple(cases)):
        result.update(_query_case_list_chunk(connection, case_nos, cases))
    return result


def _query_case_list_chunk(
    connection: _CursorConnection, case_nos: tuple[str, ...], cases: Mapping[str, str],
) -> dict[str, CaseListSource | None]:
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms_batch
    from infrastructure.mysql.client_subsidy_obligation_balance import project_case_obligation_balances
    from infrastructure.mysql.client_subsidy_obligation_writer import query_subsidy_coverage_pending_reason_batch
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount_batch
    from infrastructure.mysql.order_terms_read_model import select_scheduling_aggregate_batch
    from infrastructure.mysql.pricing_configuration_repository import load_case_list_pricing_facts, query_case_pricing_total_batch

    result: dict[str, CaseListSource | None] = dict.fromkeys(case_nos)
    errors: dict[str, list[str]] = defaultdict(list)

    def record_error(case_no: str, reason: str, error: Exception, *, traceback: bool = False) -> None:
        detail = str(error)
        known_detail = detail if detail in _CASE_LIST_ERROR_DETAILS else None
        logger.warning("case list case_no=%s reason=%s detail=%s error_type=%s",
            case_no, reason, known_detail, type(error).__name__, exc_info=traceback)
        errors[case_no].append(reason)
        if known_detail is not None:
            errors[case_no].append(known_detail)

    def fallback(case_no: str) -> CaseListSource:
        return CaseListSource(CaseListAccounting(
            None, None, False, accounting_pending_reasons=tuple(errors[case_no]),
            historical_stages=cases[case_no].startswith("歷史訂單"),
        ), accounting_read_failed=True)

    selectable = selectable_staff_obligation("o")
    with connection.cursor() as cursor:
        obligations = _group_rows(cursor, _CLIENT_OBLIGATIONS_SQL, case_nos, repeats=2)
        recoveries = _group_rows(cursor, _CLIENT_RECOVERIES_SQL, case_nos)
        totals = _group_rows(
            cursor, _STAFF_TOTAL_SQL, case_nos, amount=effective_staff_obligation_amount("o"),
            selectable=selectable, group_case="o.case_no,", group_by=" GROUP BY o.case_no",
        )
        overages = _group_rows(cursor, _STAFF_OVERAGES_SQL, case_nos)
        parties = _group_rows(cursor, _STAFF_PARTIES_SQL, case_nos, selectable=selectable)
        ledger = _group_rows(cursor, _LEDGER_EVIDENCE_SQL, case_nos)
        payouts = _group_rows(cursor, _STAFF_EVIDENCE_SQL, case_nos)
        government = set(_group_rows(cursor, _GOVERNMENT_PERIOD_SQL, case_nos, limit=""))
        legacy_cases = tuple(case_no for case_no in case_nos if case_no not in government)
        government.update(_group_rows(cursor, _GOVERNMENT_LEGACY_SQL, legacy_cases, limit=""))
        evidence_rows: dict[str, tuple[tuple[_EvidenceEntry, ...], tuple[_StaffEvidence, ...]]] = {}
        for case_no in case_nos:
            try:
                evidence_rows[case_no] = (
                    tuple(_EvidenceEntry.model_validate(row) for row in ledger[case_no]),
                    tuple(_StaffEvidence.model_validate(row) for row in payouts[case_no]),
                )
            except (LookupError, ValueError) as error:
                reason = "case_list_evidence_unavailable"
                record_error(case_no, reason, error)
                result[case_no] = fallback(case_no)
        cross_case = _batch_evidence_links(cursor, evidence_rows)

    receipt_reader = MySqlClientSubsidyCoverageReceipts(connection)
    receipts = receipt_reader.list_for_cases(case_nos)
    state = MySqlAccountingWorkspaceState(connection)
    workspace = state.case_list_plan_arrangement_batch(case_nos)
    markers = state.case_list_markers_batch(case_nos)
    subsidies = query_case_subsidy_amount_batch(connection, case_nos)
    staff_settlement = query_staff_case_settlement_batch(connection, case_nos)
    pricing_facts = load_case_list_pricing_facts(connection, case_nos)
    pricing = query_case_pricing_total_batch(connection, case_nos, preloaded=pricing_facts)
    terms = query_case_payment_terms_batch(connection, case_nos, preloaded=pricing_facts)

    # Collection reads cash for funded cases, including cases with existing obligations.
    cash_cases = tuple(
        case_no for case_no, case_terms in terms.items()
        if isinstance(case_terms, ClientCasePaymentTerms) and case_terms.funding is not None
    )
    with connection.cursor() as cursor:
        cash = _client_cash_cases(cursor, cash_cases)

    projections: dict[str, _CaseListProjection] = {}
    split: dict[str, tuple[CaseArrangement, ReconciledSubsidyEvidence, int | None]] = {}
    historical_mismatches: set[str] = set()
    for case_no, (ledger_rows, staff_rows) in evidence_rows.items():
        step = "case_list_client_balance_unavailable"
        try:
            obligation_rows = tuple(_ClientObligation.model_validate(row) for row in obligations[case_no])
            items = _assemble_client_items(
                obligation_rows, tuple(_Recovery.model_validate(row) for row in recoveries[case_no]),
                project_case_obligation_balances(case_no, _balance_facts(case_no, obligation_rows), receipts[case_no]),
            )
            step = "case_list_staff_payables_unavailable"
            staff_total, staff_names, has_staff_subsidy_installments = _assemble_staff_total(
                _StaffTotal.model_validate(totals[case_no][0]) if totals[case_no] else _StaffTotal(
                    total_ntd=None, missing_projection=0,
                ),
                tuple(_Amount.model_validate(row) for row in overages[case_no]),
                tuple(_Party.model_validate(row).staff_name for row in parties[case_no]),
            )
            step = "case_list_subsidy_plan_unavailable"
            plan, arrangement = _value(workspace[case_no])
            step = "case_list_payment_terms_unavailable"
            case_terms = _value(terms[case_no])
            try:
                gross_total = _value(_value(pricing[case_no])[0])
            except (LookupError, ValueError) as error:
                gross_total = None
                record_error(case_no, "case_list_pricing_unavailable", error)
            step = "case_list_subsidy_unavailable"
            subsidy_detail = _value(subsidies[case_no])
            subsidy = subsidy_detail.amount_ntd
            step = "case_list_evidence_unavailable"
            evidence = _assemble_evidence(ledger_rows, staff_rows, case_no in government, case_no in cross_case)
            step = "case_list_collection_unavailable"
            collection = resolve_case_collection(
                items, case_terms, has_client_cash=case_no in cash, staff_total=staff_total,
                subsidy=subsidy, gross_total=gross_total, evidence=evidence, arrangement=arrangement, plan=plan,
                subsidy_amount_manual=subsidy_detail.manually_controlled,
                has_staff_subsidy_installments=has_staff_subsidy_installments,
                staff_settlement=staff_settlement[case_no],
            )
            projection = _CaseListProjection(items, staff_total, staff_names, case_terms, gross_total, collection)
            if projection.historical_mismatch():
                historical_mismatches.add(case_no)
            projections[case_no] = projection
            if plan.selected_scheme == "split" and not collection.historical_split_review:
                split[case_no] = (arrangement, evidence, subsidy)
        except ClientCoverageReconciliationRequired as error:
            record_error(case_no, "case_list_client_balance_unavailable", error)
            result[case_no] = fallback(case_no)
        except (LookupError, ValueError) as error:
            record_error(case_no, step, error)
            result[case_no] = fallback(case_no)

    cancellation_cases = tuple(
        case_no for case_no, projection in projections.items()
        if case_no in historical_mismatches or projection.needs_cancellation(cases[case_no])
    )
    with connection.cursor() as cursor:
        cancellations = _group_rows(cursor, _CANCELLATION_SQL, cancellation_cases, limit="")
    coverage_reasons = query_subsidy_coverage_pending_reason_batch(
        connection, tuple(split),
        totals={case_no: projections[case_no].gross_total for case_no in split},
        subsidies={case_no: facts[2] for case_no, facts in split.items()},
        arrangements={case_no: facts[0] for case_no, facts in split.items()},
        evidence={case_no: facts[1] for case_no, facts in split.items()},
        receipts=receipts,
    )

    case_totals: dict[str, int | None] = {}
    schedule_cases: list[str] = []
    for case_no, projection in projections.items():
        try:
            order_status = cases[case_no]
            cancellation = case_no in cancellations
            total = projection.total(order_status, cancellation)
            if projection.needs_estimate(order_status, cancellation):
                total = _value(_value(pricing[case_no])[1])
            if projection.shows_estimate_stage(order_status, total):
                schedule_cases.append(case_no)
            case_totals[case_no] = total
        except (LookupError, ValueError) as error:
            record_error(case_no, "case_list_pricing_unavailable", error)
            case_totals[case_no] = None
    schedules = select_scheduling_aggregate_batch(
        connection, tuple(schedule_cases),
        preloaded_orders={case_no: pricing_facts[case_no].order for case_no in schedule_cases},
    )

    for case_no, total in case_totals.items():
        estimate_stage = None
        try:
            if case_no in schedules:
                schedule = _value(schedules[case_no])
                estimate_stage = "detailed" if schedule["effective_generation_id"] is not None else "rough"
        except (LookupError, ValueError) as error:
            record_error(case_no, "case_list_schedule_unavailable", error)
        marker = None
        cleared = False
        try:
            marker = _value(markers.get(case_no))
            cleared = marker is not None and build_accounting_workspace(connection).root_close_balances_cleared(marker)
        except (LookupError, ValueError, TypeError) as error:
            record_error(case_no, "case_list_marker_unreadable", error, traceback=True)
            marker = None
        coverage_reason = None
        try:
            coverage_reason = _value(coverage_reasons.get(case_no))
        except (LookupError, ValueError) as error:
            record_error(case_no, "case_list_coverage_unavailable", error)
        result[case_no] = projections[case_no].source(
            total, case_no in historical_mismatches and case_no not in cancellations,
            coverage_reason, estimate_stage, marker, cleared,
            read_errors=tuple(errors[case_no]),
        )
    return result
