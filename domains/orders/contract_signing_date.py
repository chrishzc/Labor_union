"""Pure domain rules for optional contract signing date and deposit due date sync."""

from __future__ import annotations

from datetime import date, timedelta


DEPOSIT_FREEZE_ORDER_STATUSES = frozenset({"服務中", "訂單完成"})


def compute_deposit_due_date(
    contract_signing_date: date,
    planned_start_date: date | None,
    first_payment_due_date: date | None = None,
) -> date:
    """Return signing date + two days, capped by both formal due-date bounds."""
    candidate = contract_signing_date + timedelta(days=2)
    bounds = (candidate, planned_start_date, first_payment_due_date)
    return min(bound for bound in bounds if bound is not None)


def evaluate_deposit_due_date_freeze(
    *,
    order_status: str | None,
    deposit_settled: bool,
    deposit_allocated_amount_ntd: int,
    has_deposit_payment_history: bool = False,
    has_deposit_manual_override: bool = False,
    has_deposit_noncash_event: bool = False,
) -> tuple[bool, str | None]:
    """Return whether deposit_due_date must stay frozen and why."""
    if deposit_settled or deposit_allocated_amount_ntd > 0:
        return True, "deposit_already_settled_or_allocated"
    if has_deposit_payment_history:
        return True, "deposit_payment_history_exists"
    if has_deposit_manual_override:
        return True, "deposit_manual_override"
    if has_deposit_noncash_event:
        return True, "deposit_noncash_disposition"
    if (order_status or "").strip() in DEPOSIT_FREEZE_ORDER_STATUSES:
        return True, "order_in_service_or_completed"
    return False, None


__all__ = [
    "DEPOSIT_FREEZE_ORDER_STATUSES",
    "compute_deposit_due_date",
    "evaluate_deposit_due_date_freeze",
]
