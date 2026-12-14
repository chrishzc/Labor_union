"""Refresh payable projections under the open-accounting case transaction."""

from collections.abc import Mapping
from datetime import date
from typing import Any

from domains.payroll.installment_reconciliation import (
    NeedsOverpaymentOrReview,
    NoChange,
    reconcile_obligation_installments_and_balance,
)
from domains.payroll.installments import PayrollInstallment
from domains.payroll.tiered_rates import funding_due_date
from infrastructure.mysql.staff_payable_refresh_writer import (
    lock_staff_payable_refresh_roots,
    locked_staff_refresh_funding_kinds,
    staff_payable_refresh_is_protected,
    write_staff_payable_refresh,
)


class SettlementReviewRequired(ValueError):
    """A movable projection would contradict existing settlement evidence."""


def refresh_open_staff_payables(
    cursor: Any, order: Mapping[str, Any], end: date, root_due: date, *, dry_run: bool,
) -> tuple[int, int, int, int, int]:
    from infrastructure.mysql.accounting_due_date import (
        _needs_due_date,
        case_has_staff_payout,
    )
    from infrastructure.mysql.staff_payout_repository import _funding_settlements

    case_no = order["case_no"]
    roots = lock_staff_payable_refresh_roots(cursor, case_no)
    any_evidence = case_has_staff_payout(cursor, case_no, for_update=True)
    orders = int(not any_evidence and _needs_due_date(order["staff_payment_due_date"], root_due, only_missing=False))
    if orders and not dry_run:
        cursor.execute("UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s", (root_due, case_no))
    staff = dates = amounts = projections = 0
    for row in roots:
        if not row["funding_not_held"]:
            raise SettlementReviewRequired("staff_funding_review_required")
        if staff_payable_refresh_is_protected(row):
            continue
        if row["projected_status"] in {"recovery_required", "anomaly"}:
            raise SettlementReviewRequired("staff_settlement_review_required")
        key = row["obligation_identity"]
        cursor.execute(
            "SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments "
            "WHERE obligation_identity=%s ORDER BY funding_kind FOR UPDATE", (key,),
        )
        portions = tuple(PayrollInstallment(p["funding_kind"], int(p["amount_ntd"]), p["due_date"])
                         for p in cursor.fetchall())
        paid, unknown = _funding_settlements(cursor, key) if row["linked"] else ({}, False)
        net = int(row["net_paid_ntd"] or 0)
        total = int(row["effective_total"])
        history = bool(row["linked"] or row["payout_history_exists"])
        if history and not net:
            if unknown or any(paid.values()):
                raise SettlementReviewRequired("staff_funding_settlement_unconfirmed")
            continue  # A zero-net reversal is not an unpaid obligation.
        decision = reconcile_obligation_installments_and_balance(
            total, portions, net_paid=net, settled_by_kind=paid, unconfirmed_payout=unknown,
            funding_held=not bool(row["funding_not_held"]),
        )
        if isinstance(decision, NeedsOverpaymentOrReview):
            raise SettlementReviewRequired(decision.reason_code)
        if isinstance(decision, NoChange):
            continue
        principal_controlled = bool(row["principal_controlled"])
        locked_funding = locked_staff_refresh_funding_kinds(cursor, key) if row["linked"] else frozenset()
        due_date = None
        if not principal_controlled and not history and not net and _needs_due_date(
            row["due_date"], root_due, only_missing=False,
        ):
            staff += 1
            due_date = root_due
        changed_installments = []
        for old, new in zip(portions, decision.portions, strict=True):
            new_date = old.due_date
            target = funding_due_date(end, directly_subsidized=new.funding_kind == "subsidy")
            funding_locked = new.funding_kind in locked_funding
            if funding_locked and new.amount != old.amount:
                raise SettlementReviewRequired("staff_subsidy_split_schedule_changed")
            if (not principal_controlled and not funding_locked and new.amount > 0
                    and _needs_due_date(old.due_date, target, only_missing=False)):
                new_date = target
            changed_date, changed_amount = new_date != old.due_date, new.amount != old.amount
            dates += int(changed_date)
            amounts += int(changed_amount)
            if changed_date or changed_amount:
                changed_installments.append((new.amount, new_date, new.funding_kind))
        projected: tuple[int, int, str] | None = (total, decision.balance, decision.status)
        if row["projected_status"] is not None and projected != (
            row["obligation_amount_ntd"], row["balance_ntd"], row["projected_status"],
        ):
            projections += 1
        else:
            projected = None
        if not dry_run and (due_date is not None or changed_installments or projected is not None):
            write_staff_payable_refresh(
                cursor, row, due_date=due_date, installments=changed_installments, projection=projected,
                locked_funding=locked_funding,
            )
    return orders, staff, dates, amounts, projections
