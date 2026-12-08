"""Assignment-owned salary tiers and funding-specific payment months."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from domains.client_finance.subsidy_coverage import (
    DailyScheduleVolume,
    HistoricalAggregateVolume,
    ServiceVolumeBasis,
    allocate_subsidy_hours,
)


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


def price_volume(
    volume: ServiceVolumeBasis,
    rate: TieredPayrollRate,
    consumed: Decimal = Decimal(0),
) -> tuple[int, int]:
    """Compute covered and excess payroll amounts using the shared subsidy split kernel."""
    allocation = allocate_subsidy_hours(
        volume,
        subsidy_limit=rate.subsidy_hours,
        daily_subsidy_limit=rate.daily_subsidy_hours,
        consumed=consumed,
    )
    covered_amount = Decimal(0)
    excess_amount = Decimal(0)
    for seg in allocation.segments:
        multiplier = 2 if seg.double_pay else 1
        covered_amount += seg.covered_hours * rate.covered_rate * multiplier
        excess_amount += seg.excess_hours * rate.excess_rate * multiplier
    if any(value != value.to_integral_value() for value in (covered_amount, excess_amount)):
        raise ValueError("payroll_tiered_amount_must_be_whole_ntd")
    return int(covered_amount), int(excess_amount)


def price_historical_assignments(
    ordered_hours: tuple[tuple[str, Decimal | None], ...],
    rate: TieredPayrollRate,
) -> dict[str, int]:
    """Price in ownership order without guessing an unknown tier."""
    salaries: dict[str, int] = {}
    consumed: Decimal | None = Decimal(0)
    for identity, hours in ordered_hours:
        if hours is None:
            if consumed is not None and consumed < rate.subsidy_hours:
                consumed = None
            continue
        if consumed is None and rate.covered_rate != rate.excess_rate:
            continue
        covered, excess = price_volume(HistoricalAggregateVolume(hours), rate, consumed or Decimal(0))
        salaries[identity] = covered + excess
        if consumed is not None:
            consumed += hours
    return salaries


def price_hours(
    days: tuple[tuple[Decimal, bool], ...],
    rate: TieredPayrollRate,
    consumed=Decimal(0),
    *,
    apply_daily_cap: bool = True,
) -> tuple[int, int]:
    effective_rate = (
        rate
        if apply_daily_cap or rate.daily_subsidy_hours is None
        else TieredPayrollRate(
            rate.covered_rate,
            rate.excess_rate,
            rate.subsidy_hours,
            rate.directly_subsidized,
            None,
        )
    )
    return price_volume(DailyScheduleVolume(days), effective_rate, consumed)
