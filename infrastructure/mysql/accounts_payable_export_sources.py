"""MySQL root-fact sources for the accounts-payable export."""

from __future__ import annotations

import logging
import re
from calendar import monthrange
from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

from domains.orders.lifecycle import OrderLifecycleStatus
from domains.staff_payables.reconciliation import StaffPayableStatus
from domains.staff_payables.subsidy_handoff import subsidy_refund_amount_reason
from infrastructure.mysql.order_terms_read_model import (
    select_current_assignments,
    select_scheduling_aggregate,
)
from infrastructure.mysql.payroll_amount_correction_repository import (
    historical_payable_case_has_payment_history,
)
from infrastructure.mysql.payroll_installments import installment_export_sql
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    effective_staff_obligation_balance,
    staff_obligation_funding_not_held,
)
from shared_kernel.money import MoneyNTD
from subsystems.staff_payables.accounts_payable_export import (
    CaseStaffPayableAuditItem,
    ClientRefundExportFact,
    StaffPayableExportFact,
)

_logger = logging.getLogger(__name__)


class MySqlReadOnlySnapshot:
    def __init__(self, connection) -> None:
        self._connection = connection

    def __enter__(self):
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
            )
            cursor.execute(
                "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"
            )
        return self

    def __exit__(self, exception_type, exception, traceback) -> None:
        # The caller owns snapshot finalization.  This adapter only establishes
        # the read view and must not decide transaction success or failure.
        return None


class MySqlStaffPayableExportSource:
    def __init__(self, connection, *, case_query=None) -> None:
        self._connection = connection
        self._case_query = case_query

    def load(
        self,
        target_payment_date: date,
    ) -> tuple[StaffPayableExportFact, ...]:
        month_start, month_end = _month_bounds(target_payment_date)
        with self._connection.cursor() as cursor:
            cursor.execute(installment_export_sql(_STAFF_PAYABLES_SQL), (month_start, month_end))
            rows = _staff_funding_rows(cursor, tuple(cursor.fetchall()), use_full_amount=True)
        cases = {}
        failed_cases = set()
        routed = []
        for row in rows:
            case = None
            if self._case_query is not None:
                case_no = row['case_no']
                if case_no not in cases and case_no not in failed_cases:
                    try:
                        cases[case_no] = self._case_query(case_no)
                    except (ValueError, LookupError) as error:
                        _logger.warning("Accounts payable case unavailable: case_no=%s reason=%s", case_no, error)
                        failed_cases.add(case_no)
                if case_no in failed_cases:
                    routed.append(_staff_fact({
                        **row, 'payout_status': 'anomaly',
                        'funding_reason': '月嫂應付的案件帳務暫無法核對。',
                    }))
                    continue
                case = cases[case_no]
            routed.append(_staff_fact(_staff_payment_route(row, case)))
        facts = tuple(routed)
        return tuple(sorted(facts, key=lambda item: (item.staff_id, item.obligation_identity)))

    def load_case(
        self, case_no: str, target_payment_date: date
    ) -> tuple[CaseStaffPayableAuditItem, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(installment_export_sql(_STAFF_PAYABLE_CASE_AUDIT_SQL), (case_no,))
            formal_rows = _staff_funding_rows(cursor, tuple(cursor.fetchall()))
            cursor.execute(_STAFF_PAYABLE_CASE_ORDER_FACTS_SQL, (case_no,))
            order_rows = tuple(cursor.fetchall())
            case = self._case_query(case_no) if self._case_query is not None else None
            items = tuple(_formal_case_audit_item(_staff_payment_route(row, case), target_payment_date) for row in formal_rows)
            if not order_rows:
                return items
            aggregate = select_scheduling_aggregate(cursor, case_no, lock=False)
            assignments = select_current_assignments(cursor, case_no, aggregate["effective_generation_id"])
            covered_staff = {item.staff_id for item in items}
            missing = tuple({int(assignment["staff_id"]): assignment for assignment in assignments
                             if int(assignment["staff_id"]) not in covered_staff}.values())
            names = {}
            if missing:
                cursor.execute("SELECT id,name FROM staff WHERE id IN (" + ",".join("%s" for _ in missing) + ")",
                               tuple(item["staff_id"] for item in missing))
                names = {int(row["id"]): row["name"] for row in cursor.fetchall()}
            history_blocks_creation = (
                order_rows[0]["status"] in {
                    OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
                    OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
                }
                and (bool(missing) or not items)
                and (
                    bool(order_rows[0].get("historical_accounting_settled"))
                    or order_rows[0]["status"] == OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED
                    or historical_payable_case_has_payment_history(cursor, case_no)
                )
            )
        missing_items = tuple(_missing_case_audit_item({**row, "staff_id": assignment["staff_id"] if assignment else None,
            "recipient_name": names.get(int(assignment["staff_id"])) if assignment else None})
            for row in order_rows for assignment in (missing or (() if items else (None,))))
        if history_blocks_creation:
            missing_items = tuple(replace(
                item, disposition="paid_or_settled",
                reason="本案已有月嫂出款、月嫂核銷或整案結清紀錄，只能查核，不可補建未付應付。",
            ) for item in missing_items)
        unpaid_statuses = {"pending", "partially_paid"}
        if order_rows[0]["status"] in {
            OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
            OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
        } and ((missing_items and not history_blocks_creation)
               or any(item.payment_status in unpaid_statuses for item in items)):
            from subsystems.payroll.historical_baseline_obligation_sync import (
                synchronize_historical_payroll,
            )

            outcome = synchronize_historical_payroll(self._connection, case_no, dry_run=True)
            item_outcomes: list[Mapping[str, Any]] | None = outcome.get("items")
            if item_outcomes:
                outcomes_by_obligation = {entry["obligation_identity"]: entry for entry in item_outcomes
                                          if entry.get("obligation_identity") is not None}
                outcomes_by_staff: dict[int, list[Mapping[str, Any]]] = {}
                for entry in item_outcomes:
                    if entry.get("staff_id") is not None:
                        outcomes_by_staff.setdefault(int(entry["staff_id"]), []).append(entry)
                items = tuple(
                    replace(item, reason=_audit_reason_from_outcome(outcomes_by_obligation[item.obligation_identity], item.reason))
                    if item.obligation_identity in outcomes_by_obligation
                    and item.payment_status in unpaid_statuses
                    and (
                        outcome.get("reason") == "historical_payroll_attribution_pending"
                        or item.disposition == "date_not_formed"
                    )
                    else item
                    for item in items
                )
                missing_results = []
                for item in missing_items:
                    person = outcomes_by_staff.get(item.staff_id, []) if item.staff_id is not None else []
                    reason = _audit_reason_from_outcome(person[0], item.reason) if len(person) == 1 else item.reason
                    missing_results.append(replace(item, reason=reason) if not history_blocks_creation else item)
                missing_items = tuple(missing_results)
            else:
                attribution_pending = outcome.get("reason") == "historical_payroll_attribution_pending"
                outcome_obligation = outcome.get("obligation_identity")
                outcome_staff = outcome.get("staff_id")
                items = tuple(
                    replace(item, reason=_audit_reason_from_outcome(outcome, item.reason))
                    if outcome_obligation in (None, item.obligation_identity)
                    and item.payment_status in unpaid_statuses
                    and (attribution_pending or item.disposition == "date_not_formed")
                    else item
                    for item in items
                )
                missing_items = tuple(
                    replace(item, reason=_audit_reason_from_outcome(outcome, item.reason))
                    if not history_blocks_creation and outcome_staff in (None, item.staff_id) else item
                    for item in missing_items
                )
        return items + missing_items

    def find_historical_cases(self, keyword: str, target_payment_date: date):
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT o.case_no, o.case_no=%s AS exact_case FROM orders o "
                "LEFT JOIN case_staff_assignments a ON a.case_no=o.case_no AND a.status NOT IN ('cancelled','replaced') "
                "LEFT JOIN staff s ON s.id=a.staff_id "
                "WHERE o.status IN ('歷史訂單－服務完成','歷史訂單－帳務完成') "
                "AND (o.case_no=%s OR s.name=%s OR s.union_no=%s) "
                "ORDER BY exact_case DESC, o.case_no LIMIT 21",
                (keyword, keyword, keyword, keyword),
            )
            matches = tuple(cursor.fetchall())
            exact_case = next((row["case_no"] for row in matches if row["exact_case"]), None)
            candidates = tuple(row["case_no"] for row in matches)
            cursor.execute("SELECT id FROM staff WHERE name=%s OR union_no=%s", (keyword, keyword))
            staff_ids = {int(row["id"]) for row in cursor.fetchall()}
        if len(candidates) > 20 and exact_case is None:
            raise ValueError("historical_payable_search_too_broad")
        cases = (exact_case,) if exact_case is not None else candidates
        return tuple(item for case_no in cases for item in self.load_case(case_no, target_payment_date)
                     if case_no == exact_case or item.staff_id in staff_ids)


def _audit_reason_from_outcome(outcome: Mapping[str, Any], fallback: str) -> str:
    detail = outcome.get("detail")
    if outcome.get("action") == "created":
        ready = "已查到同步所需資料，可同步月嫂應付。本次查核尚未入帳。"
        return f"{ready}{detail}" if detail else ready
    if outcome.get("action") == "updated" and outcome.get("due_date") is not None:
        return "已有正式應付，可同步付款安排。"
    return str(detail) if detail else fallback


class MySqlClientRefundExportSource:
    def __init__(self, connection, *, case_query=None) -> None:
        self._connection = connection
        self._case_query = case_query

    def load(
        self,
        target_payment_date: date,
    ) -> tuple[ClientRefundExportFact, ...]:
        month_start, month_end = _month_bounds(target_payment_date)
        with self._connection.cursor() as cursor:
            cursor.execute(_CLIENT_REFUNDS_SQL, (month_start, month_end))
            rows = tuple(cursor.fetchall())
        facts = []
        cases = {}
        for row in rows:
            fact = _refund_fact(row)
            closed = _closed_refund(row)
            if fact.refund_type == 'subsidy_return' and (
                self._case_query is not None or (fact.recipient_incomplete and not closed)
            ):
                if self._case_query is None:
                    facts.append(replace(fact, recipient_incomplete=False, anomaly=True,
                        block_reason='補助退款的案件帳務暫無法核對。'))
                    continue
                if fact.case_no not in cases:
                    try:
                        cases[fact.case_no] = self._case_query(fact.case_no)
                    except (ValueError, LookupError) as error:
                        _logger.warning("Accounts payable refund unavailable: case_no=%s reason=%s", fact.case_no, error)
                        cases[fact.case_no] = None
                handoff = cases[fact.case_no]
                if handoff is None:
                    fact = replace(fact, payable=False, anomaly=True, recipient_incomplete=False, block_reason='補助退款的案件帳務暫無法核對。')
                else:
                    reason = (None if closed else handoff.client_subsidy_reason) or (
                        subsidy_refund_amount_reason(
                            handoff.subsidy_ntd, fact.amount.amount,
                            _integer(row["net_refunded_ntd"], "net refunded") if fact.recipient_incomplete and not closed else 0,
                        ) if handoff.confirmed else None
                    )
                    if fact.recipient_incomplete and not closed and reason is None and (
                        not handoff.confirmed or handoff.scheme != 'advance' or not (handoff.subsidy_ntd or 0) > 0
                    ):
                        reason = '補助退款的案件帳務暫無法核對。'
                    if reason is not None:
                        fact = replace(fact, payable=False, anomaly=True, recipient_incomplete=False, block_reason=reason)
            facts.append(fact)
        return tuple(facts)


def _month_bounds(target_payment_date: date) -> tuple[date, date]:
    return (
        target_payment_date.replace(day=1),
        target_payment_date.replace(day=monthrange(target_payment_date.year, target_payment_date.month)[1]),
    )


def _staff_funding_rows(cursor, rows, *, use_full_amount: bool = False):
    """Reuse the payout owner's bank-specific settlement/fee/reopen projection.

    The monthly accounting ledger passes ``use_full_amount=True`` to export each
    installment's original amount; case audit and cash requirements keep the
    unpaid balance.
    """
    from infrastructure.mysql.staff_payout_repository import (
        query_staff_funding_portions,
    )
    cache, projected = {}, []
    for row in rows:
        if row.get('installment_funding') is None:
            projected.append(row)
            continue
        identity = row['obligation_identity']
        if identity not in cache:
            cache[identity] = query_staff_funding_portions(cursor, identity,
                settled_total=int(row['funding_settled_total']), amount_total=int(row['funding_root_total']))
        portion = next((p for p in cache[identity] if p.funding_kind == row['installment_funding']), None)
        if portion is None or portion.remaining_ntd is None:
            projected.append({**row, 'payout_status': 'anomaly', 'funding_reason': '來源分期與已核銷付款無法確認，請核對原付款來源及正式金額。'})
        else:
            balance = portion.remaining_ntd
            projected.append({**row, 'export_amount_ntd': portion.amount_ntd if use_full_amount else balance,
                'payout_status': 'completed' if balance == 0 else 'partially_paid' if balance < portion.amount_ntd else 'payable'})
    return tuple(projected)


def _staff_payment_route(row, case):
    """Only the affected subsidy portion consumes the shared handoff decision."""
    if row.get('funding_reason'):
        return {**row, 'outgoing_bank': '31', 'payout_status': 'anomaly'}
    settled_or_marked = (
        row.get('payout_status') == 'completed'
        or row.get('historical_confirmation_kind') is not None
        or bool(row.get('has_accounting_marker'))
        or row.get('export_amount_ntd', 0) <= 0
    )
    portion = row.get('installment_funding')
    outgoing, reason = '31', None
    if (case is not None and case.service_completed and portion is None
            and case.scheme not in {'split', 'advance', 'direct'} and case.subsidy_ntd != 0):
        reason = case.staff_subsidy_reason or '補助流向尚未確認，請查核月嫂出款安排。'
    elif case is not None and not case.confirmation_required and case.staff_subsidy_reason is not None:
        reason = case.staff_subsidy_reason
    elif case is not None and (portion == 'subsidy' or case.full_subsidy or (case.scheme == 'split' and portion is None)):
        reason = case.staff_subsidy_reason
    if reason is None and case is not None and case.scheme == 'split':
        if case.full_subsidy or portion == 'subsidy':
            outgoing = '633'
        elif portion != 'client':
            reason = '已確認補助轉交月嫂，但缺少永豐／台新正式付款分配。'
    elif reason is None and portion == 'subsidy' and (case is None or case.scheme not in {'advance', 'direct'}):
        reason = '補助款的正式方案及出款對象尚未確認。'
    if reason is not None and settled_or_marked:
        # Closed history must not block the month for a missing post-hoc subsidy confirmation.
        reason = None
        if case is not None and case.scheme == 'split' and (case.full_subsidy or portion == 'subsidy'):
            outgoing = '633'
    return {**row, 'outgoing_bank': outgoing,
            **({'payout_status': 'anomaly', 'funding_reason': reason} if reason else {})}


def query_verified_unsplit_advance_bank(connection, case_no: str) -> bool:
    """Use the same-case handoff and payable route; never assume a scheme is authority."""
    from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff

    try:
        handoff = query_subsidy_payable_handoff(connection, case_no)
    except (LookupError, ValueError):
        return False
    if (handoff.scheme != "advance" or not handoff.confirmed or not handoff.service_completed
            or handoff.full_subsidy or handoff.staff_subsidy_reason is not None):
        return False
    # The monthly caller limits this to positive, unsplit, in-range formal obligations.
    route = _staff_payment_route({"export_amount_ntd": 1}, handoff)
    return route["outgoing_bank"] == "31" and route.get("payout_status") != "anomaly"


def query_verified_unsplit_advance_bank_batch(
    connection,
    case_nos: tuple[str, ...],
    *,
    preloaded_cases: Mapping[str, Any] | None = None,
    preloaded_evidences: Mapping[str, Any] | None = None,
) -> dict[str, bool]:
    """Batch-verify advance bank routes while reusing already-loaded case accounting facts."""
    from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource

    unique_cases = tuple(dict.fromkeys(case_nos))
    if not unique_cases:
        return {}

    order_rows: dict[str, Mapping[str, Any]] = {}
    chunk_size = 200
    with connection.cursor() as cursor:
        for offset in range(0, len(unique_cases), chunk_size):
            chunk = unique_cases[offset:offset + chunk_size]
            marks = ",".join("%s" for _ in chunk)
            cursor.execute(
                "SELECT o.case_no,o.status,EXISTS(SELECT 1 FROM client_obligations b "
                "WHERE b.case_no=o.case_no AND b.obligation_type='subsidy_return' "
                "AND b.direction='payable_to_client' AND b.status='open' AND b.amount_due_ntd>0) "
                f"AS has_customer_subsidy_payable FROM orders o WHERE o.case_no IN ({marks})",
                chunk,
            )
            for row in cursor.fetchall():
                order_rows[str(row["case_no"])] = row

    bank_facts_by_case = (
        MySqlMonthlyAccountingSource(connection).case_bank_facts_batch(unique_cases)
        if preloaded_cases
        else {}
    )
    results: dict[str, bool] = {}
    for case_no in unique_cases:
        order_row = order_rows.get(case_no)
        if order_row is None:
            results[case_no] = False
            continue
        preloaded_case = None
        if preloaded_cases is not None and case_no in preloaded_cases:
            base_case = preloaded_cases[case_no]
            banks = bank_facts_by_case.get(case_no, ())
            cash_flows = None
            if all(
                bank.cash_flow in {"C", "G", "PS", "PT", "RS", "RT"} and bank.cases == (case_no,)
                for bank in banks
            ):
                cash_flows = {
                    flow: sum(bank.amount_ntd for bank in banks if bank.cash_flow == flow)
                    for flow in ("C", "G", "PS", "PT", "RS", "RT")
                }
            evidence = (
                preloaded_evidences[case_no]
                if preloaded_evidences is not None and case_no in preloaded_evidences
                else base_case.reconciled_subsidy_evidence
            )
            preloaded_case = replace(
                base_case,
                bank_facts=banks,
                cash_by_flow=cash_flows,
                reconciled_subsidy_evidence=evidence,
            )
        try:
            handoff = query_subsidy_payable_handoff(
                connection,
                case_no,
                preloaded_case=preloaded_case,
                preloaded_order_row=order_row,
            )
        except (LookupError, ValueError):
            results[case_no] = False
            continue
        if (
            handoff.scheme != "advance"
            or not handoff.confirmed
            or not handoff.service_completed
            or handoff.full_subsidy
            or handoff.staff_subsidy_reason is not None
        ):
            results[case_no] = False
            continue
        route = _staff_payment_route({"export_amount_ntd": 1}, handoff)
        results[case_no] = route["outgoing_bank"] == "31" and route.get("payout_status") != "anomaly"
    return results


def _staff_fact(row) -> StaffPayableExportFact:
    status = _staff_status(row)
    composed_bank_code = _compose_staff_bank_code(row.get("bank_code"), row.get("branch_code"))
    # Non-exportable historical statuses still retain their original bank facts.
    bank_code = _canonical_bank_value(
        composed_bank_code or (row.get("bank_code") if status is not StaffPayableStatus.ANOMALY else ""),
        status,
    )
    bank_account = _canonical_bank_value(row.get("account_no"), status)
    return StaffPayableExportFact(
        obligation_identity=str(row["obligation_identity"]),
        case_no=str(row["case_no"]),
        staff_id=_integer(row["staff_id"], "staff id"),
        recipient_name=_clean_text(row.get("recipient_name")) or "missing",
        bank_code=bank_code,
        bank_account=bank_account,
        amount=MoneyNTD(_integer(row["export_amount_ntd"], "staff payable")),
        payment_date=_date_value(row["due_date"]),
        status=status,
        recipient_identity_card=_clean_text(row.get("identity_card")),
        outgoing_bank=row.get('outgoing_bank', '31'),
        staff_union_no=_clean_text(row.get('union_no')),
        block_reason=_staff_export_block_reason(row, status),
    )


def _formal_case_audit_item(row, target_payment_date: date) -> CaseStaffPayableAuditItem:
    if row.get("installment_funding") is not None and not row.get('funding_reason'):
        balance, amount = int(row["export_amount_ntd"]), int(row["amount_due_ntd"])
        row = {**row, "payout_status": "completed" if balance == 0 else "partially_paid" if balance < amount else "payable"}
    due_date = row.get("due_date")
    payout_status = str(row.get("payout_status") or "payable")
    historical_confirmation = row.get("historical_confirmation_kind")
    status = _staff_status(row)
    if historical_confirmation is not None or payout_status == "completed":
        disposition, reason = "paid_or_settled", "已有有效付款／結清證據，不列入待付清冊。"
    elif due_date is None:
        disposition, reason = "date_not_formed", "月嫂應付日尚未形成。"
    elif status not in {StaffPayableStatus.PAYABLE, StaffPayableStatus.PARTIALLY_PAID}:
        disposition = "blocked"
        if row.get("funding_reason"):
            reason = row["funding_reason"]
        elif payout_status in {"payable", "partially_paid"} and not _staff_recipient_is_ready(row):
            reason = "月嫂主要收款帳戶缺失、重複或資料不完整，請到服務人員名冊查核。"
        else:
            reason = "現有付款狀態須查核。"
    elif _date_value(due_date) == target_payment_date:
        disposition, reason = "selected_month", "列入所選付款月份。"
    else:
        disposition, reason = "other_month", "案件屬於其他付款月份。"
    return CaseStaffPayableAuditItem(
        case_no=str(row["case_no"]),
        staff_id=_integer(row["staff_id"], "staff id"),
        recipient_name=_clean_text(row.get("recipient_name")) or None,
        obligation_identity=str(row["obligation_identity"]),
        amount_due=MoneyNTD(_integer(row["amount_due_ntd"], "staff payable")),
        balance=MoneyNTD(0 if historical_confirmation is not None else _integer(row["export_amount_ntd"], "staff payable balance")),
        order_due_date=row.get("order_due_date"),
        effective_due_date=due_date,
        source="formal_obligation",
        disposition=disposition,
        reason=reason,
        current_event_id=row.get("current_event_id"),
        payment_status=(historical_confirmation if historical_confirmation is not None else
                        "paid" if payout_status in {"completed", "recovery_required"}
                            or _integer(row["export_amount_ntd"], "staff payable balance") < 0 else
                        "partially_paid" if payout_status == "partially_paid" else "pending"),
        funding_kind=row.get('installment_funding'),
    )


def _missing_case_audit_item(row) -> CaseStaffPayableAuditItem:
    due_date = row.get("staff_payment_due_date")
    if due_date is None:
        disposition, reason = "date_not_formed", "月嫂應付與付款日尚未同步，請查核歷史服務量、月嫂時薪及付款來源。"
    else:
        disposition, reason = "missing_calculation_basis", "尚未建立月嫂應付帳務，請查核歷史服務量及月嫂時薪。"
    staff_id = row.get("staff_id")
    return CaseStaffPayableAuditItem(
        case_no=str(row["case_no"]),
        staff_id=None if staff_id is None else _integer(staff_id, "staff id"),
        recipient_name=_clean_text(row.get("recipient_name")) or None,
        obligation_identity=None,
        amount_due=None,
        balance=None,
        order_due_date=due_date,
        effective_due_date=None,
        source="order_facts",
        disposition=disposition,
        reason=reason,
    )


def _staff_status(row) -> StaffPayableStatus:
    projected_status = StaffPayableStatus(str(row["payout_status"]))
    if projected_status not in {
        StaffPayableStatus.PAYABLE, StaffPayableStatus.PARTIALLY_PAID, StaffPayableStatus.COMPLETED,
    }:
        return projected_status
    return projected_status if _staff_recipient_is_ready(row) else StaffPayableStatus.ANOMALY


def _staff_export_block_reason(row, status: StaffPayableStatus) -> str | None:
    if status is StaffPayableStatus.RECOVERY_REQUIRED:
        return "月嫂應付尚有待處理的追償。"
    if status is not StaffPayableStatus.ANOMALY:
        return None
    if row.get("funding_reason"):
        return row["funding_reason"]
    if not _staff_recipient_is_ready(row):
        return "月嫂收款資料缺少有效主帳戶或有多個主帳戶。"
    return "月嫂應付金額或付款來源尚待核對。"


def _staff_recipient_is_ready(row) -> bool:
    return (
        _integer(row["primary_account_count"], "primary account count") == 1
        and bool(_clean_text(row.get("recipient_name")))
        and bool(_clean_text(row.get("account_no")))
        and bool(_compose_staff_bank_code(row.get("bank_code"), row.get("branch_code")))
    )


def _closed_refund(row) -> bool:
    return row.get("obligation_status") == "settled" or bool(row.get("has_accounting_marker"))


# One row is materialized cohesively so payable/anomaly cannot use different facts.
def _refund_fact(row) -> ClientRefundExportFact:
    unpaid = _integer(row["amount_due_ntd"], "client refund balance")
    amount_due = _integer(row.get("scheduled_amount_ntd", unpaid), "client refund")
    net_refunded = _integer(row["net_refunded_ntd"], "net refunded")
    bank_code = _clean_text(row.get("refund_bank_code"))
    bank_account = _clean_text(row.get("refund_account_no"))
    recipient_name = _clean_text(row.get("recipient_name"))
    reason = None
    recipient_incomplete = False
    if net_refunded < 0:
        reason = "客戶退款的入帳與沖正金額尚待核對。"
    elif bank_code and not _valid_export_bank_code(bank_code):
        reason = "客戶退款的銀行代號格式不正確。"
    elif bank_account and not re.fullmatch(r"[0-9]{1,50}", bank_account):
        reason = "客戶退款的銀行帳號格式不正確。"
    elif not recipient_name or not bank_code or not bank_account:
        reason = "客戶退款缺少有效受款資料或帳戶。"
        closed = _closed_refund(row)
        status = row.get("obligation_status")
        recipient_incomplete = (
            status in {"open", "settled"}
            and amount_due > 0
            and (0 <= unpaid <= amount_due if closed else 0 < unpaid <= amount_due)
            and unpaid + net_refunded == amount_due
        )
        if recipient_incomplete and not closed:
            amount_due = unpaid
    return ClientRefundExportFact(
        obligation_identity=str(row["obligation_identity"]),
        case_no=str(row["case_no"]),
        recipient_name=recipient_name,
        bank_code=bank_code,
        bank_account=bank_account,
        amount=MoneyNTD(amount_due),
        payment_date=_date_value(row["due_date"]),
        payable=reason is None,
        anomaly=reason is not None and not recipient_incomplete,
        recipient_incomplete=recipient_incomplete,
        refund_type=_export_refund_type(row["obligation_type"]),
        block_reason=reason,
    )


def _export_refund_type(obligation_type: object) -> str:
    if obligation_type == "subsidy_return":
        return "subsidy_return"
    if obligation_type == "refund":
        return "customer_refund"
    raise ValueError("client payable obligation type is not exportable")


def _valid_export_bank_code(bank_code: str) -> bool:
    # Current snapshot writers store seven digits; historical exports may have three.
    return re.fullmatch(r"[0-9]{3}(?:[0-9]{4})?", bank_code) is not None


def _compose_staff_bank_code(bank_code_raw, branch_code_raw) -> str:
    bank_code = _clean_text(bank_code_raw)
    branch_code = _clean_text(branch_code_raw)
    if not _valid_export_bank_code(bank_code):
        return ""
    if not branch_code:
        return bank_code
    if re.fullmatch(r"[0-9]{4}", branch_code):
        complete_code = bank_code[:3] + branch_code
    elif re.fullmatch(r"[0-9]{7}", branch_code) and branch_code.startswith(bank_code[:3]):
        complete_code = branch_code
    else:
        return ""
    return complete_code if len(bank_code) == 3 or complete_code == bank_code else ""


def _canonical_bank_value(value, status: StaffPayableStatus) -> str:
    text = _clean_text(value)
    if text:
        return text
    if status is StaffPayableStatus.ANOMALY:
        return ""
    raise RuntimeError("payable staff bank fact is missing")


def _clean_text(value) -> str:
    return str(value or "").strip()


def _integer(value, field_name: str) -> int:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    raise TypeError(f"{field_name} must be an integer")


def _date_value(value) -> date:
    if isinstance(value, date):
        return value
    raise TypeError("payment date must be a date")


_STAFF_PAYABLES_SQL = f"""
SELECT obligations.obligation_identity,
       obligations.case_no,
       obligations.staff_id,
       staff.name AS recipient_name,
       staff.union_no,
       staff.identity_card,
       {effective_staff_obligation_amount()} AS amount_due_ntd,
       {effective_staff_obligation_amount()} AS export_amount_ntd,
       obligations.due_date,
       COALESCE(projection.status, 'payable') AS payout_status,
       historical_confirmation.confirmation_kind AS historical_confirmation_kind,
       EXISTS (SELECT 1 FROM finance_case_accounting_markers marker
               WHERE marker.case_no = obligations.case_no) AS has_accounting_marker,
       COUNT(bank_accounts.id) AS primary_account_count,
       MAX(bank_accounts.bank_code) AS bank_code,
       MAX(bank_accounts.branch_code) AS branch_code,
       MAX(bank_accounts.account_no) AS account_no
FROM staff_obligations obligations
JOIN staff ON staff.id = obligations.staff_id
LEFT JOIN staff_payable_projections projection
  ON projection.obligation_identity = obligations.obligation_identity
LEFT JOIN historical_staff_payout_projections historical_confirmation
  ON historical_confirmation.obligation_identity = obligations.obligation_identity
 AND historical_confirmation.amount_snapshot_ntd = obligations.amount_due_ntd
 AND historical_confirmation.obligation_payroll_version = obligations.payroll_version
LEFT JOIN staff_bank_accounts bank_accounts
  ON bank_accounts.staff_id = obligations.staff_id
 AND bank_accounts.is_primary = 1
WHERE obligations.due_date BETWEEN %s AND %s
  AND {staff_obligation_funding_not_held()}
  AND obligations.direction = 'payable_to_staff'
  AND obligations.obligation_identity NOT LIKE 'staff-handover:%%'
  AND obligations.status <> 'cancelled'
  AND obligations.amount_due_ntd > 0
  AND {effective_staff_obligation_amount()} > 0
GROUP BY obligations.obligation_identity,
         obligations.case_no,
         obligations.staff_id,
         staff.name,
         staff.union_no,
         staff.identity_card,
         obligations.amount_due_ntd,
         obligations.due_date,
         projection.status,
         historical_confirmation.confirmation_kind
ORDER BY obligations.staff_id, obligations.obligation_identity
"""


_STAFF_PAYABLE_CASE_AUDIT_SQL = f"""
SELECT obligations.obligation_identity,
       obligations.current_event_id,
       obligations.case_no,
       obligations.staff_id,
       staff.name AS recipient_name,
       staff.union_no,
       staff.identity_card,
       {effective_staff_obligation_amount()} AS amount_due_ntd,
       {effective_staff_obligation_balance()} AS export_amount_ntd,
       obligations.due_date,
       COALESCE(orders.staff_payment_due_date, obligations.due_date) AS order_due_date,
       COALESCE(projection.status, 'payable') AS payout_status,
       historical_confirmation.confirmation_kind AS historical_confirmation_kind,
       COUNT(bank_accounts.id) AS primary_account_count,
       MAX(bank_accounts.bank_code) AS bank_code,
       MAX(bank_accounts.branch_code) AS branch_code,
       MAX(bank_accounts.account_no) AS account_no
FROM staff_obligations obligations
JOIN orders ON orders.case_no = obligations.case_no
JOIN staff ON staff.id = obligations.staff_id
LEFT JOIN staff_payable_projections projection
  ON projection.obligation_identity = obligations.obligation_identity
LEFT JOIN historical_staff_payout_projections historical_confirmation
  ON historical_confirmation.obligation_identity = obligations.obligation_identity
 AND historical_confirmation.amount_snapshot_ntd = obligations.amount_due_ntd
 AND historical_confirmation.obligation_payroll_version = obligations.payroll_version
LEFT JOIN staff_bank_accounts bank_accounts
  ON bank_accounts.staff_id = obligations.staff_id
 AND bank_accounts.is_primary = 1
WHERE obligations.case_no = %s
  AND obligations.direction = 'payable_to_staff'
  AND obligations.obligation_identity NOT LIKE 'staff-handover:%%'
  AND obligations.status <> 'cancelled'
  AND obligations.amount_due_ntd > 0
GROUP BY obligations.obligation_identity,
         obligations.current_event_id,
         obligations.case_no,
         obligations.staff_id,
         staff.name,
          staff.union_no,
         staff.identity_card,
         obligations.amount_due_ntd,
         obligations.due_date,
         orders.staff_payment_due_date,
         projection.net_paid_ntd,
         projection.status,
         historical_confirmation.confirmation_kind
ORDER BY obligations.staff_id, obligations.obligation_identity
"""


_STAFF_PAYABLE_CASE_ORDER_FACTS_SQL = """
SELECT orders.case_no,orders.staff_payment_due_date,orders.status,
       EXISTS (SELECT 1 FROM finance_case_accounting_markers m WHERE m.case_no=orders.case_no)
           AS historical_accounting_settled
FROM orders
WHERE orders.case_no = %s
"""


_CLIENT_REFUNDS_SQL = f"""
SELECT obligations.obligation_identity,
       obligations.case_no,
       obligations.obligation_type,
       clients.name AS recipient_name,
       obligations.amount_due_ntd,
       event.after_amount_ntd AS scheduled_amount_ntd,
       obligations.status AS obligation_status,
       EXISTS (SELECT 1 FROM finance_case_accounting_markers marker
               WHERE marker.case_no = obligations.case_no) AS has_accounting_marker,
       obligations.due_date,
       snapshot.bank_code AS refund_bank_code,
       snapshot.bank_account AS refund_account_no,
       COALESCE(
           SUM(
               CASE
                   WHEN ledger.entry_type IN (
                       'reversal',
                       'refund_reversal',
                       'subsidy_return_reversal',
                       'subsidy_advance_reversal'
                   )
                   THEN -allocations.amount_ntd
                   ELSE allocations.amount_ntd
               END
           ),
           0
       ) AS net_refunded_ntd
FROM client_obligations obligations
JOIN client_obligation_events event ON event.id = obligations.current_event_id
JOIN clients ON clients.case_no = obligations.case_no
LEFT JOIN client_refund_recipient_snapshots snapshot
  ON snapshot.refund_obligation_identity = obligations.obligation_identity
LEFT JOIN client_ledger_obligation_allocations allocations
  ON allocations.obligation_identity = obligations.obligation_identity
LEFT JOIN client_ledger_entries ledger
  ON ledger.id = allocations.ledger_entry_id
WHERE obligations.due_date BETWEEN %s AND %s
  AND obligations.direction = 'payable_to_client'
  AND obligations.obligation_type IN ('refund', 'subsidy_return')
  AND obligations.status IN ('open', 'settled')
  AND event.after_amount_ntd > 0
GROUP BY obligations.obligation_identity,
         obligations.case_no,
         obligations.obligation_type,
         clients.name,
         obligations.amount_due_ntd,
         event.after_amount_ntd,
         obligations.status,
         obligations.due_date,
         snapshot.bank_code,
         snapshot.bank_account
ORDER BY obligations.case_no, obligations.obligation_identity
"""




__all__ = ['MySqlClientRefundExportSource', 'MySqlReadOnlySnapshot', 'MySqlStaffPayableExportSource']
