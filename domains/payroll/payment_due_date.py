"""Canonical due-date policy for an assignment-owned staff payable."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from domains.client_finance.subsidy_coverage import is_full_subsidy_case
from domains.payroll.tiered_rates import funding_due_date


def calculate_staff_payment_due_date(
    completed_on: date,
    client_payable_amount: Decimal | int,
    is_full_subsidy_order: bool,
) -> date:
    """Return the baseline date after validating the caller's client amount."""
    if not isinstance(completed_on, date):
        raise TypeError("completed_on must be a date")
    payable_amount = _nonnegative_decimal(client_payable_amount)
    if payable_amount == 0 and not is_full_subsidy_order:
        raise ValueError("zero client payable requires a full subsidy order")
    return funding_due_date(completed_on, directly_subsidized=is_full_subsidy_order)


def is_full_subsidy_eligible(
    client_identity_status: str | None,
    service_hours: Decimal | None,
    effective_subsidy_limit: Decimal | None,
    *, floor_fee: Decimal | int | None = None,
) -> bool | None:
    return is_full_subsidy_case(client_identity_status, service_hours, effective_subsidy_limit, floor_fee=floor_fee)


def _nonnegative_decimal(value: Decimal | int) -> Decimal:
    if isinstance(value, bool):
        raise TypeError("client_payable_amount must be numeric")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise TypeError("client_payable_amount must be numeric") from exc
    if result < 0:
        raise ValueError("client_payable_amount cannot be negative")
    return result


__all__ = [
    "calculate_staff_payment_due_date",
    "is_full_subsidy_eligible",
]
