"""Pure domain rules for optional contract signing date and deposit due date sync."""

from __future__ import annotations

from datetime import date, timedelta


DEPOSIT_FREEZE_ORDER_STATUSES = frozenset({"服務中", "訂單完成"})


def compute_deposit_due_date(
    contract_signing_date: date,
    planned_start_date: date | None,
) -> date:
    """Return min(contract_signing_date + 2 calendar days, planned_start_date)."""
    candidate = contract_signing_date + timedelta(days=2)
    if planned_start_date is not None and candidate > planned_start_date:
        return planned_start_date
    return candidate


def evaluate_deposit_due_date_freeze(
    *,
    order_status: str | None,
    deposit_settled: bool,
    deposit_allocated_amount_ntd: int,
) -> tuple[bool, str | None]:
    """Return whether deposit_due_date must stay frozen and why."""
    if deposit_settled or deposit_allocated_amount_ntd > 0:
        return True, "deposit_already_settled_or_allocated"
    if (order_status or "").strip() in DEPOSIT_FREEZE_ORDER_STATUSES:
        return True, "order_in_service_or_completed"
    return False, None


__all__ = [
    "DEPOSIT_FREEZE_ORDER_STATUSES",
    "compute_deposit_due_date",
    "evaluate_deposit_due_date_freeze",
]
