"""Shared effective end-date and protected payout-evidence SQL."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from domains.client_finance.obligation_planning import refund_due_date
from domains.client_finance.subsidy_advance import subsidy_advance_due_date
from domains.payroll.tiered_rates import funding_due_date
from infrastructure.mysql.client_ledger_allocation_sql import REFUND_PAYOUT_HISTORY_TYPES_SQL


def _identifier(alias: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias) is None:
        raise ValueError("invalid_sql_alias")
    return alias


def effective_end_date_sql(order_alias: str = "o") -> str:
    order = _identifier(order_alias)
    return (
        f"COALESCE({order}.actual_end_date, "
        "(SELECT MAX(due_work.work_date) FROM staff_schedule due_work "
        f"WHERE due_work.case_no={order}.case_no AND due_work.effective_marker=1 "
        f"AND due_work.is_work_day=1), {order}.end_date)"
    )


def staff_payout_evidence_sql(obligation_alias: str) -> str:
    row = _identifier(obligation_alias)
    return (
        f"({row}.status='settled' OR {row}.payout_history_exists=1 "
        "OR EXISTS (SELECT 1 FROM staff_payout_obligation_links due_link "
        f"WHERE due_link.obligation_identity={row}.obligation_identity) "
        "OR EXISTS (SELECT 1 FROM historical_staff_payout_projections due_historical "
        f"WHERE due_historical.obligation_identity={row}.obligation_identity) "
        "OR EXISTS (SELECT 1 FROM payroll_amount_controls due_control "
        f"WHERE due_control.obligation_identity={row}.obligation_identity "
        "AND due_control.settlement_base_ntd IS NOT NULL))"
    )


def case_has_staff_payout(cursor: Any, case_no: str, *, for_update: bool) -> bool:
    cursor.execute(
        "SELECT 1 FROM staff_obligations evidence WHERE evidence.case_no=%s "
        f"AND {staff_payout_evidence_sql('evidence')} LIMIT 1" + (" FOR UPDATE" if for_update else ""),
        (case_no,),
    )
    return cursor.fetchone() is not None


def select_effective_end_date(cursor: Any, case_no: str) -> date | None:
    cursor.execute(
        f"SELECT {effective_end_date_sql()} AS effective_end_date FROM orders o WHERE o.case_no=%s",
        (case_no,),
    )
    row = cursor.fetchone()
    return row["effective_end_date"] if row is not None else None


def _cancellation_anchor(cursor: Any, case_no: str, refund_identity: str) -> date | None:
    cursor.execute(
        "SELECT cancellation_date FROM order_cancellation_events WHERE case_no=%s ORDER BY id DESC LIMIT 1",
        (case_no,),
    )
    row = cursor.fetchone()
    if row is not None:
        return row["cancellation_date"]
    cursor.execute(
        "SELECT JSON_UNQUOTE(JSON_EXTRACT(result_snapshot,'$.cancellation_settlement.processed_on')) AS processed_on "
        "FROM client_finance_apply_receipts WHERE case_no=%s "
        "AND JSON_UNQUOTE(JSON_EXTRACT(result_snapshot,'$.cancellation_settlement.obligation_identity'))=%s "
        "ORDER BY resulting_account_version DESC LIMIT 1",
        (case_no, refund_identity),
    )
    row = cursor.fetchone()
    value = row["processed_on"] if row else None
    if not value or value == "null":
        return None
    return date.fromisoformat(value)


def _formal_staff_date(cursor: Any, order: Mapping[str, Any], end: date) -> date:
    from domains.client_finance.subsidy_coverage import (
        default_subsidy_hour_cap,
        is_full_subsidy_case,
    )
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing

    identity = order.get("client_identity_status")
    hours = order.get("work_hours")
    if hours is None and order.get("service_days") and order.get("service_hours_per_day"):
        hours = Decimal(str(order["service_days"])) * Decimal(str(order["service_hours_per_day"]))
    try:
        pricing = load_case_pricing(cursor, order)
        limit = pricing.subsidy_hours if pricing is not None else default_subsidy_hour_cap(identity or "")
        is_subsidized = is_full_subsidy_case(identity, hours, limit, floor_fee=order.get("floor_fee"))
    except ValueError as error:
        if not str(error).startswith(("case_pricing_", "beclass_", "full_subsidy_")):
            raise
        is_subsidized = None
    return funding_due_date(end, directly_subsidized=is_subsidized is True)


@dataclass(frozen=True)
class DueDateChanges:
    orders: int = 0
    staff_obligations: int = 0
    installments: int = 0
    refunds: int = 0
    rebalanced_installments: int = 0
    synced_projections: int = 0


_STAFF_ACTIVE = frozenset({
    "待補件", "洽談中", "訂單成立", "服務中", "歷史訂單－服務中",
})
_COMPLETED_SERVICE = frozenset({"訂單完成", "歷史訂單－服務完成"})
_CANCELLED_SERVICE = frozenset({"訂單取消", "成立後未服務"})


def _needs_due_date(previous: date | None, projected: date, *, only_missing: bool) -> bool:
    # Automatically projected dates are the 15th. Respect an already existing
    # off-cycle date instead of guessing it is one of our predictions.
    return previous is None or (not only_missing and previous.day == 15 and previous != projected)


def sync_unpaid_case_due_dates(
    cursor: Any, case_no: str, *, completed: bool = False, only_missing: bool = False,
    projected_root_due: date | None = None, actor: str = "schedule-due-date",
    dry_run: bool = False, include_staff: bool = True, include_refunds: bool = True,
    include_cancelled_refunds: bool = False, include_subsidy_refunds: bool = False, refresh_payable_projections: bool = False,
) -> DueDateChanges:
    """Reschedule only unpaid dates inside the caller's transaction.

    Reads and locks money-side owners before changing projections. Pure date
    maintenance never triggers payment, posts cash or changes a lifecycle gate.
    """
    cursor.execute(
        f"SELECT o.case_no,o.status,o.service_days,o.service_hours_per_day,o.floor_fee,"
        "o.staff_payment_due_date,o.pricing_policy_id,o.pricing_override_event_id,"
        f"{effective_end_date_sql()} AS effective_end_date,c.identity_status AS client_identity_status,"
        "(SELECT SUM(COALESCE(d.service_hours_override,o.service_hours_per_day)) FROM staff_schedule d "
        "WHERE d.case_no=o.case_no AND d.effective_marker=1 AND d.is_work_day=1) AS work_hours "
        "FROM orders o LEFT JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s FOR UPDATE",
        (case_no,),
    )
    order = cursor.fetchone()
    if order is None:
        return DueDateChanges()
    cursor.execute("SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s LIMIT 1", (case_no,))
    if cursor.fetchone() is not None:
        return DueDateChanges()

    status = str(order["status"])
    end = order["effective_end_date"]
    open_case = status in _STAFF_ACTIVE
    completed_case = (completed or only_missing) and status in _COMPLETED_SERVICE
    cancelled_refund = (only_missing or include_cancelled_refunds) and status in _CANCELLED_SERVICE
    orders = staff = installments = refunds = rebalanced = projections = 0
    if include_staff and end is not None and (open_case or completed_case):
        if refresh_payable_projections:
            from infrastructure.mysql.open_staff_payable_refresh import (
                refresh_open_staff_payables,
            )

            orders, staff, installments, rebalanced, projections = refresh_open_staff_payables(
                cursor, order, end, _formal_staff_date(cursor, order, end), dry_run=dry_run,
            )
        else:
            orders, staff, installments = _sync_staff_dates(
                cursor, order, end, projected_root_due, only_missing=only_missing, dry_run=dry_run,
            )
    if include_refunds and (cancelled_refund or ((open_case or completed_case) and end is not None)):
        refunds = _sync_general_refunds(
            cursor, case_no, end, cancelled=cancelled_refund,
            only_missing=only_missing, actor=actor, dry_run=dry_run,
            include_subsidy_refunds=include_subsidy_refunds,
        )
    return DueDateChanges(orders, staff, installments, refunds, rebalanced, projections)


def _sync_staff_dates(
    cursor: Any, order: Mapping[str, Any], end: date, projected_root_due: date | None,
    *, only_missing: bool, dry_run: bool,
) -> tuple[int, int, int]:
    case_no = order["case_no"]
    cursor.execute(
        "SELECT p.obligation_identity,p.due_date,p.status,"
        f"{staff_payout_evidence_sql('p')} AS paid "
        "FROM staff_obligations p WHERE p.case_no=%s AND p.direction='payable_to_staff' "
        "ORDER BY p.obligation_identity FOR UPDATE",
        (case_no,),
    )
    roots = tuple(cursor.fetchall())
    from infrastructure.mysql.accounting_freeze import (
        is_staff_payroll_accounting_frozen,
    )

    if (any(row["paid"] for row in roots)
            or is_staff_payroll_accounting_frozen(cursor, case_no, lock=True)):
        # Client receipts alone do not freeze payroll dates; staff-side
        # overrides, frozen holiday totals and payout evidence do.
        return 0, 0, 0
    client_due = funding_due_date(end, directly_subsidized=False)
    subsidy_due = funding_due_date(end, directly_subsidized=True)
    due = (projected_root_due if projected_root_due is not None and projected_root_due in (client_due, subsidy_due)
           else _formal_staff_date(cursor, order, end))
    orders = int(_needs_due_date(order["staff_payment_due_date"], due, only_missing=only_missing))
    if orders and not dry_run:
        cursor.execute("UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s", (due, case_no))
    staff = installments = 0
    for root in roots:
        if root["status"] != "open":
            continue
        key = root["obligation_identity"]
        if _needs_due_date(root["due_date"], due, only_missing=only_missing):
            staff += 1
            if not dry_run:
                cursor.execute(
                    "UPDATE staff_obligations SET due_date=%s WHERE obligation_identity=%s AND status='open'",
                    (due, key),
                )
        cursor.execute(
            "SELECT funding_kind,due_date FROM staff_obligation_installments "
            "WHERE obligation_identity=%s AND amount_ntd>0 ORDER BY funding_kind FOR UPDATE",
            (key,),
        )
        for portion in cursor.fetchall():
            kind = portion["funding_kind"]
            portion_due = subsidy_due if kind == "subsidy" else client_due
            if _needs_due_date(portion["due_date"], portion_due, only_missing=only_missing):
                installments += 1
                if not dry_run:
                    cursor.execute(
                        "UPDATE staff_obligation_installments SET due_date=%s "
                        "WHERE obligation_identity=%s AND funding_kind=%s",
                        (portion_due, key, kind),
                    )
    return orders, staff, installments


def _sync_general_refunds(
    cursor: Any, case_no: str, end: date | None, *,
    cancelled: bool, only_missing: bool, actor: str, dry_run: bool,
    include_subsidy_refunds: bool,
) -> int:
    cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
    account = cursor.fetchone()
    if account is None:
        return 0
    refund_types = "('refund', 'subsidy_return')" if include_subsidy_refunds else "('refund')"
    cursor.execute(
        "SELECT r.obligation_identity,r.source_obligation_identity,r.due_date,r.current_event_id,r.obligation_type,"
        "e.after_amount_ntd, EXISTS(SELECT 1 FROM client_finance_apply_receipts received "
        "WHERE received.case_no=r.case_no AND JSON_UNQUOTE(JSON_EXTRACT(received.result_snapshot,"
        "'$.cancellation_settlement.obligation_identity'))=r.obligation_identity) AS cancellation_refund "
        "FROM client_obligations r JOIN client_obligation_events e ON e.id=r.current_event_id "
        f"WHERE r.case_no=%s AND r.obligation_type IN {refund_types} AND r.direction='payable_to_client' "
        "AND r.status='open' AND NOT EXISTS (SELECT 1 FROM client_ledger_obligation_allocations a "
        "JOIN client_ledger_entries cash ON cash.id=a.ledger_entry_id "
        "WHERE a.obligation_identity=r.obligation_identity AND cash.entry_type IN "
        f"({REFUND_PAYOUT_HISTORY_TYPES_SQL})) "
        "ORDER BY r.obligation_identity FOR UPDATE",
        (case_no,),
    )
    rows = tuple(cursor.fetchall())
    changes = 0
    for row in rows:
        key = row["obligation_identity"]
        obligation_type = row["obligation_type"]
        if obligation_type == "subsidy_return":
            if end is None:
                continue
            due = subsidy_advance_due_date(end)
        else:
            refund_end = _cancellation_anchor(cursor, case_no, key) if cancelled or row["cancellation_refund"] else end
            if refund_end is None:
                continue
            due = refund_due_date(refund_end)
        if not _needs_due_date(row["due_date"], due, only_missing=only_missing):
            continue
        changes += 1
        if dry_run:
            continue
        event_key = f"refund-due-date:{row['current_event_id']}:{due.isoformat()}"
        amount = int(row["after_amount_ntd"])
        cursor.execute(
            "INSERT INTO client_obligation_events "
            "(obligation_identity, case_no, obligation_type, direction,event_type,before_amount_ntd,"
            "after_amount_ntd,before_due_date,after_due_date,source_event_identity,"
            "source_obligation_identity,expected_account_version,idempotency_key,actor,reason) "
            "VALUES (%s,%s,%s,'payable_to_client','recalculated',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (key, case_no, obligation_type, amount, amount, row["due_date"], due, event_key, row["source_obligation_identity"],
             int(account["aggregate_version"]), event_key, actor, "服務日期更新，重算未付退款預計日"),
        )
        cursor.execute(
            "UPDATE client_obligations SET due_date=%s,current_event_id=%s "
            "WHERE obligation_identity=%s AND status='open' AND current_event_id=%s",
            (due, int(cursor.lastrowid), key, row["current_event_id"]),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("client_refund_due_date_conflict")
    return changes
