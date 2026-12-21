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
    SettlementReviewRequired as SettlementReviewRequired,
    StaffObligationWriter,
    lock_staff_payable_refresh_roots,
    permits_unpaid_controlled_funding_repair,
)


def refresh_open_staff_payables(
    cursor: Any, order: Mapping[str, Any], end: date, root_due: date, *, dry_run: bool,
) -> tuple[int, int, int, int, int]:
    from infrastructure.mysql.accounting_due_date import _needs_due_date

    case_no = order["case_no"]
    roots, mutability = lock_staff_payable_refresh_roots(cursor, case_no)
    writer = StaffObligationWriter(cursor, mutability)
    can_move_case_projection = not mutability.root_closed and (
        not mutability.obligations or any(mutability.decision(row["obligation_identity"]).mutable for row in roots)
    )
    orders = int(can_move_case_projection and _needs_due_date(
        order["staff_payment_due_date"], root_due, only_missing=False,
    ))
    staff = dates = amounts = projections = 0
    for row in roots:
        key = row["obligation_identity"]
        principal = mutability.decision(key)
        funding = mutability.installments.get(key, ())
        if not principal.mutable and not any(
            part.decision.mutable or permits_unpaid_controlled_funding_repair(principal, part.decision)
            for part in funding
        ):
            continue
        if not row["funding_not_held"]:
            raise SettlementReviewRequired("staff_funding_review_required")
        if row["projected_status"] in {"recovery_required", "anomaly"}:
            raise SettlementReviewRequired("staff_settlement_review_required")
        if (
            not principal.mutable
            and row["projected_status"] == "completed"
            and row.get("balance_ntd") is not None
            and int(row["effective_total"]) == principal.paid_ntd
            and int(row["balance_ntd"]) == 0
        ):
            continue
        portions = tuple(PayrollInstallment(part.funding_kind, part.amount_ntd, part.due_date) for part in funding)
        paid = {part.funding_kind: part.decision.paid_ntd for part in funding}
        net = principal.paid_ntd
        total = int(row["effective_total"])
        decision = reconcile_obligation_installments_and_balance(
            total, portions, net_paid=net, settled_by_kind=paid,
            unconfirmed_payout=any(part.decision.reason_code == "payroll_funding_owner_unverified" for part in funding),
            funding_held=False,
        )
        if isinstance(decision, NeedsOverpaymentOrReview):
            raise SettlementReviewRequired(decision.reason_code)
        if isinstance(decision, NoChange):
            continue
        due_date = None
        if principal.mutable and _needs_due_date(row["due_date"], root_due, only_missing=False):
            staff += 1
            due_date = root_due
        changed_installments = []
        for old, new, part in zip(portions, decision.portions, funding, strict=True):
            new_date = old.due_date
            target = funding_due_date(end, directly_subsidized=new.funding_kind == "subsidy")
            if (not part.decision.mutable and new.amount != old.amount
                    and not permits_unpaid_controlled_funding_repair(principal, part.decision)):
                raise SettlementReviewRequired("staff_subsidy_split_schedule_changed")
            if (part.decision.mutable and new.amount > 0
                    and _needs_due_date(old.due_date, target, only_missing=False)):
                new_date = target
            changed_date, changed_amount = new_date != old.due_date, new.amount != old.amount
            dates += int(changed_date)
            amounts += int(changed_amount)
            if changed_date or changed_amount:
                changed_installments.append((new.amount, new_date, new.funding_kind))
        projected: tuple[int, int, str] | None = (total, decision.balance, decision.status)
        if principal.mutable and row["projected_status"] is not None and projected != (
            row["obligation_amount_ntd"], row["balance_ntd"], row["projected_status"],
        ):
            projections += 1
        else:
            projected = None
        writer.maintain(row, due_date=due_date, installments=changed_installments, projection=projected, dry_run=dry_run)
    if orders and not dry_run:
        cursor.execute("UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s", (root_due, case_no))
    return orders, staff, dates, amounts, projections
