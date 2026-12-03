"""Assignment-owned salary tiers and funding-specific payment months."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class TieredPayrollRate:
    covered_rate: int
    excess_rate: int
    subsidy_hours: Decimal
    directly_subsidized: bool
    daily_subsidy_hours: Decimal | None = None

    def __post_init__(self):
        if (type(self.covered_rate) is not int or self.covered_rate < 0
                or type(self.excess_rate) is not int or self.excess_rate <= 0):
            raise ValueError("payroll_tiered_rate_invalid")
        if not self.subsidy_hours.is_finite() or self.subsidy_hours < 0:
            raise ValueError("payroll_subsidy_hours_invalid")
        if self.daily_subsidy_hours is not None and (
            not self.daily_subsidy_hours.is_finite() or self.daily_subsidy_hours < 0
        ):
            raise ValueError("payroll_daily_subsidy_hours_invalid")
        if self.subsidy_hours > 0 and self.covered_rate == 0:
            raise ValueError("payroll_tiered_rate_invalid")

    @property
    def base_rate(self) -> int:
        return self.covered_rate if self.subsidy_hours > 0 else self.excess_rate


def funding_due_date(completed_on: date, *, directly_subsidized: bool) -> date:
    months = 2 if directly_subsidized else 1
    index = completed_on.month - 1 + months
    return date(completed_on.year + index // 12, index % 12 + 1, 15)


def price_hours(
    days: tuple[tuple[Decimal, bool], ...],
    rate: TieredPayrollRate,
    consumed=Decimal(0),
    *,
    apply_daily_cap: bool = True,
) -> tuple[int, int]:
    covered_amount = Decimal(0)
    excess_amount = Decimal(0)
    for hours, double_pay in days:
        daily_cap = hours if (not apply_daily_cap or rate.daily_subsidy_hours is None) else rate.daily_subsidy_hours
        covered = min(hours, daily_cap, max(Decimal(0), rate.subsidy_hours - consumed))
        multiplier = 2 if double_pay else 1
        covered_amount += covered * rate.covered_rate * multiplier
        excess_amount += (hours - covered) * rate.excess_rate * multiplier
        consumed += covered
    if any(value != value.to_integral_value() for value in (covered_amount, excess_amount)):
        raise ValueError("payroll_tiered_amount_must_be_whole_ntd")
    return int(covered_amount), int(excess_amount)
