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
from infrastructure.mysql.client_obligation_writer import ClientObligationWriter, classify_client_obligation_mutability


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
        "OR EXISTS (SELECT 1 FROM historical_staff_payout_obligation_links due_historical_link "
        f"WHERE due_historical_link.obligation_identity={row}.obligation_identity) "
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


def _formal_staff_date(cursor: Any, order: Mapping[str, Any], end: date, *, lock: bool = False) -> date:
    from domains.client_finance.subsidy_coverage import (
        default_subsidy_hour_cap,
        is_full_subsidy_case,
    )
    from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans, load_case_pricing
    from infrastructure.mysql.staff_payable_refresh_writer import SettlementReviewRequired

    if order.get("pricing_override_event_id") is not None:
        try:
            plans = load_case_ordered_service_plans(cursor, order, lock=lock)
            if plans:
                return funding_due_date(end, directly_subsidized=_ordered_staff_funding(cursor, order, plans, lock=lock))
        except ValueError as error:
            # An unverified ordered binding or schedule may not be collapsed
            # into the first plan's rate/hours to infer a payment month.
            raise SettlementReviewRequired("staff_ordered_due_date_source_requires_review") from error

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


def _ordered_staff_funding(cursor: Any, order: Mapping[str, Any], plans, *, lock: bool) -> bool:
    from domains.client_finance.ordered_service_pricing import ordered_agreed_fully_subsidized
    from domains.payroll.calculation import ordered_payroll_fully_subsidized
    from infrastructure.mysql.formal_payroll_schedule import formal_payroll_evidence_sql
    from infrastructure.mysql.payroll_rebuild_repository import (
        _financial_slice_schedules, _load_assignments, _parse_assignment_identity,
        _payroll_terms, _schedule_index, _service_facts,
    )
    from infrastructure.mysql.terms_financial_slices import load_current_financial_slices
    from infrastructure.mysql.pricing_configuration_repository import find_service_shortening_pricing_basis, load_case_pricing
    from infrastructure.mysql.service_date_adjustment_repository import load_ordered_effective_service_hours, load_payroll_service_dates

    entitlement = load_case_pricing(cursor, order, lock=lock)
    if entitlement is None:
        raise ValueError("pricing_service_plan_entitlement_mismatch")
    status = order.get("order_status", order.get("status"))
    cursor.execute(
        "SELECT agg.effective_generation_id,g.id AS generation_id,g.status AS generation_status,"
        f"g.effective_marker AS generation_marker,{formal_payroll_evidence_sql()} AS formal_schedule_published,"
        "EXISTS(SELECT 1 FROM staff_schedule work WHERE work.case_no=agg.case_no "
        "AND work.generation_id=agg.effective_generation_id AND work.effective_marker=1 AND work.is_work_day=1) AS has_work_days,"
        "EXISTS(SELECT 1 FROM scheduling_command_receipts receipt WHERE receipt.case_no=agg.case_no "
        "AND receipt.resulting_generation_id=agg.effective_generation_id AND NOT COALESCE("
        "receipt.command_family IN ('orders_terms_rebuild','orders_cancellation_rebuild',"
        "'orders_service_before_rematch','orders_historical_precision_restart') "
        "AND JSON_TYPE(JSON_EXTRACT(receipt.result_snapshot,'$.assignment_ids'))='OBJECT' "
        "AND JSON_LENGTH(JSON_EXTRACT(receipt.result_snapshot,'$.assignment_ids'))=0,0)) AS requires_formal_days "
        "FROM scheduling_aggregates agg LEFT JOIN scheduling_generations g "
        "ON g.id=agg.effective_generation_id AND g.case_no=agg.case_no WHERE agg.case_no=%s"
        + (" FOR UPDATE" if lock else ""), (order["case_no"],),
    )
    current = cursor.fetchone()
    generation_id = current["effective_generation_id"] if current else None
    if generation_id is not None and (
        current["generation_id"] != generation_id or current["generation_status"] != "effective"
        or current["generation_marker"] != 1
    ):
        raise ValueError("scheduling_effective_generation_invalid")
    terms = _payroll_terms({**order, "ordered_pricing_plans": plans}, entitlement)
    # A terms/rematch generation can have an explicit empty assignment receipt
    # before any service days exist. It is not a published financial schedule.
    # Conversely, a nonempty or malformed publication receipt without its days
    # must not be mistaken for a planned estimate.
    if (status in {"待補件", "洽談中", "訂單成立"} and not order.get("work_hours")
            and (current is None or not (current["has_work_days"] or current["requires_formal_days"]))):
        return ordered_agreed_fully_subsidized(plans, entitlement, floor_fee=terms.floor_fee.amount)
    if not (current and current["formal_schedule_published"]):
        raise ValueError("payroll_effective_generation_missing")
    shortening = find_service_shortening_pricing_basis(cursor, {**order, "status": status}, lock=lock) is not None
    if shortening:
        terms = _payroll_terms({**order, "ordered_pricing_plans": plans, "confirmed_plan_shortening": True}, entitlement)
    assignments = _load_assignments(cursor, {**order, "effective_generation_id": generation_id}, lock)
    if not assignments:
        raise ValueError("payroll_effective_generation_missing")
    slices = load_current_financial_slices(cursor, order["case_no"], generation_id, lock=lock)
    if slices is not None:
        # Funding date is case-level math, never a write to historical payees.
        # The verified receipt, not current physical owner, identifies them.
        payees = tuple({"id": identifier, "staff_id": staff_id} for identifier, staff_id in sorted({
            _parse_assignment_identity(part.payee_assignment_identity): part.payee_staff_id for part in slices
        }.items()))
        schedules = _financial_slice_schedules(slices, payees)
        terms = _payroll_terms({
            **order, "ordered_pricing_plans": plans, "confirmed_plan_shortening": shortening,
            "financial_service_slices": slices,
        }, entitlement)
        return ordered_payroll_fully_subsidized(
            terms, _service_facts(payees, _schedule_index(payees, schedules)))
    # Check the actual effective-date receipt chain, then price the financial
    # original days so a neutral 8h -> 4h+4h split cannot consume extra quota.
    effective = load_ordered_effective_service_hours(
        cursor, order["case_no"], generation_id, terms.contracted_service_days,
        Decimal(str(terms.service_hours_per_day)), tuple(plan.quota for plan in plans),
        lock=lock, confirmed_plan_shortening=shortening,
    )
    schedules = load_payroll_service_dates(
        cursor, generation_id, assignments, terms.contracted_service_days,
        lock=lock, include_service_hours=True,
    )
    if not effective or not schedules:
        raise ValueError("payroll_effective_generation_missing")
    return ordered_payroll_fully_subsidized(terms, _service_facts(assignments, _schedule_index(assignments, schedules)))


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
                cursor, order, end, _formal_staff_date(cursor, order, end, lock=True), dry_run=dry_run,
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
    from infrastructure.mysql.staff_payable_refresh_writer import (
        StaffObligationWriter,
        lock_staff_payable_refresh_roots,
    )

    case_no = order["case_no"]
    roots, mutability = lock_staff_payable_refresh_roots(cursor, case_no)
    writer = StaffObligationWriter(cursor, mutability)
    client_due = funding_due_date(end, directly_subsidized=False)
    subsidy_due = funding_due_date(end, directly_subsidized=True)
    can_move_case_projection = not mutability.root_closed and (
        not mutability.obligations or any(
            row["funding_not_held"] and mutability.decision(row["obligation_identity"]).mutable for row in roots
        )
    )
    due = None
    if can_move_case_projection:
        due = (projected_root_due if projected_root_due in (client_due, subsidy_due)
               else _formal_staff_date(cursor, order, end, lock=True))
    orders = int(due is not None and _needs_due_date(order["staff_payment_due_date"], due,
                                                     only_missing=only_missing))
    staff = installments = 0
    for root in roots:
        key = root["obligation_identity"]
        if not root["funding_not_held"]:
            continue
        principal = mutability.decision(key)
        root_due = due if principal.mutable and due is not None and _needs_due_date(
            root["due_date"], due, only_missing=only_missing,
        ) else None
        parts = []
        for part in mutability.installments.get(key, ()):
            target = subsidy_due if part.funding_kind == "subsidy" else client_due
            if (part.decision.mutable and part.amount_ntd > 0
                    and _needs_due_date(part.due_date, target, only_missing=only_missing)):
                parts.append((part.amount_ntd, target, part.funding_kind))
        writer.maintain(root, due_date=root_due, installments=parts, dry_run=dry_run)
        staff += int(root_due is not None)
        installments += len(parts)
    if orders and not dry_run:
        cursor.execute("UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s", (due, case_no))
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
    mutability = classify_client_obligation_mutability(cursor, case_no, lock=True)
    writer = ClientObligationWriter(cursor)
    refund_types = "('refund', 'subsidy_return')" if include_subsidy_refunds else "('refund')"
    cursor.execute(
        "SELECT r.obligation_identity,r.source_obligation_identity,r.due_date,r.current_event_id,r.obligation_type,"
        "e.after_amount_ntd, EXISTS(SELECT 1 FROM client_finance_apply_receipts received "
        "WHERE received.case_no=r.case_no AND JSON_UNQUOTE(JSON_EXTRACT(received.result_snapshot,"
        "'$.cancellation_settlement.obligation_identity'))=r.obligation_identity) AS cancellation_refund "
        "FROM client_obligations r JOIN client_obligation_events e ON e.id=r.current_event_id "
        f"WHERE r.case_no=%s AND r.obligation_type IN {refund_types} AND r.direction='payable_to_client' "
        "AND r.status='open' "
        "ORDER BY r.obligation_identity FOR UPDATE",
        (case_no,),
    )
    rows = tuple(cursor.fetchall())
    changes = 0
    for row in rows:
        key = row["obligation_identity"]
        if not mutability.permits_repricing(key):
            continue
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
        writer.replace_refund_due_date(key, due, int(cursor.lastrowid), row["current_event_id"])
    return changes
