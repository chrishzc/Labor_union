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
from infrastructure.mysql.accounting_freeze import staff_principal_control_predicate
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    selectable_staff_obligation,
    staff_obligation_funding_not_held,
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
    cursor.execute(
        "SELECT o.obligation_identity,o.due_date,o.payout_history_exists,"
        f"{effective_staff_obligation_amount('o')} AS effective_total,"
        f"{staff_obligation_funding_not_held('o')} AS funding_not_held,"
        f"{staff_principal_control_predicate('c')} AS principal_controlled,"
        "p.obligation_amount_ntd,p.net_paid_ntd,p.balance_ntd,p.status AS projected_status,"
        "EXISTS(SELECT 1 FROM staff_payout_obligation_links l WHERE l.obligation_identity=o.obligation_identity) AS linked,"
        "EXISTS(SELECT 1 FROM historical_staff_payout_projections h "
        "WHERE h.obligation_identity=o.obligation_identity) AS historical "
        "FROM staff_obligations o "
        "LEFT JOIN payroll_amount_controls c ON c.obligation_identity=o.obligation_identity "
        "LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
        f"WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status='open' AND {selectable_staff_obligation('o')} "
        "ORDER BY o.obligation_identity FOR UPDATE",
        (case_no,),
    )
    roots = tuple(cursor.fetchall())
    any_evidence = case_has_staff_payout(cursor, case_no, for_update=True)
    orders = int(not any_evidence and _needs_due_date(order["staff_payment_due_date"], root_due, only_missing=False))
    if orders and not dry_run:
        cursor.execute("UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s", (root_due, case_no))
    staff = dates = amounts = projections = 0
    for row in roots:
        if not row["funding_not_held"]:
            raise SettlementReviewRequired("staff_funding_review_required")
        if row["principal_controlled"] or row["historical"] or row["projected_status"] == "completed":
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
        if not history and not net and _needs_due_date(row["due_date"], root_due, only_missing=False):
            staff += 1
            if not dry_run:
                cursor.execute("UPDATE staff_obligations SET due_date=%s WHERE obligation_identity=%s", (root_due, key))
        for old, new in zip(portions, decision.portions, strict=True):
            new_date = old.due_date
            target = funding_due_date(end, directly_subsidized=new.funding_kind == "subsidy")
            # A previously settled funding leg keeps its original payment date.
            settled = paid.get(new.funding_kind, 0)
            if (new.amount > settled and (old.amount > settled or settled == 0)
                    and _needs_due_date(old.due_date, target, only_missing=False)):
                new_date = target
            changed_date, changed_amount = new_date != old.due_date, new.amount != old.amount
            dates += int(changed_date)
            amounts += int(changed_amount)
            if (changed_date or changed_amount) and not dry_run:
                cursor.execute(
                    "UPDATE staff_obligation_installments SET amount_ntd=%s,due_date=%s "
                    "WHERE obligation_identity=%s AND funding_kind=%s",
                    (new.amount, new_date, key, new.funding_kind),
                )
        projected = (total, decision.balance, decision.status)
        if row["projected_status"] is not None and projected != (
            row["obligation_amount_ntd"], row["balance_ntd"], row["projected_status"],
        ):
            projections += 1
            if not dry_run:
                cursor.execute(
                    "UPDATE staff_payable_projections SET obligation_amount_ntd=%s,balance_ntd=%s,status=%s "
                    "WHERE obligation_identity=%s", (*projected, key),
                )
    return orders, staff, dates, amounts, projections
