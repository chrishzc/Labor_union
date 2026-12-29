"""Allocate ordered quantities onto the existing chronological calendar.

This is a volume abstraction, not a second calendar or a pricing policy.
Scheduling remains the authority for the actual service dates; the quota only
assigns each date the agreed plan and nominal duration.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from collections.abc import Mapping


@dataclass(frozen=True, slots=True)
class ServiceDayQuota:
    service_days: int
    daily_hours: Decimal

    def __post_init__(self) -> None:
        hours = Decimal(str(self.daily_hours))
        if type(self.service_days) is not int or self.service_days <= 0:
            raise ValueError("pricing_service_days_invalid")
        if not hours.is_finite() or not 0 < hours <= 24 or hours * 2 != (hours * 2).to_integral_value():
            raise ValueError("pricing_service_hours_invalid")
        object.__setattr__(self, "daily_hours", hours)


@dataclass(frozen=True, slots=True)
class QuotaServiceDay:
    occurred_on: date
    quota_index: int
    nominal_hours: Decimal


def quota_daily_hours(quotas: tuple[ServiceDayQuota, ...]) -> tuple[Decimal, ...]:
    if not quotas:
        raise ValueError("pricing_service_plans_required")
    return tuple(quota.daily_hours for quota in quotas for _ in range(quota.service_days))


def assign_service_day_quotas(
    quotas: tuple[ServiceDayQuota, ...],
    dates: tuple[date, ...],
    *,
    confirmed_shortening: bool = False,
) -> tuple[QuotaServiceDay, ...]:
    if not quotas:
        raise ValueError("pricing_service_plans_required")
    if any(type(day) is not date for day in dates) or dates != tuple(sorted(set(dates))):
        raise ValueError("pricing_service_dates_invalid")
    expected = sum(quota.service_days for quota in quotas)
    if len(dates) > expected or (len(dates) != expected and not confirmed_shortening):
        raise ValueError("pricing_service_plan_days_mismatch")
    rows: list[QuotaServiceDay] = []
    offset = 0
    for index, quota in enumerate(quotas):
        rows.extend(QuotaServiceDay(day, index, quota.daily_hours)
                    for day in dates[offset:offset + quota.service_days])
        offset += quota.service_days
    return tuple(rows)

def _service_hours(value) -> Decimal:
    try:
        hours = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("pricing_service_hours_invalid") from exc
    if not hours.is_finite() or not 0 < hours <= 24 or hours * 2 != (hours * 2).to_integral_value():
        raise ValueError("pricing_service_hours_invalid")
    return hours


def _assign_hours(quotas, dates, day_hours, *, confirmed_shortening):
    if not quotas:
        raise ValueError("pricing_service_plans_required")
    if any(type(day) is not date for day in dates) or dates != tuple(sorted(set(dates))):
        raise ValueError("pricing_service_dates_invalid")
    if not set(day_hours).issubset(dates):
        raise ValueError("pricing_service_dates_invalid")
    remaining = [q.daily_hours * q.service_days for q in quotas]
    if len(day_hours) == len(dates):
        actual = sum(_service_hours(day_hours[day]) for day in dates)
        expected = sum(remaining)
        if actual > expected or (actual != expected and not confirmed_shortening):
            raise ValueError("pricing_service_plan_hours_mismatch")
    index = 0
    rows = []
    for day in dates:
        if index == len(quotas):
            raise ValueError("pricing_service_plan_hours_mismatch")
        hours = _service_hours(day_hours.get(day, quotas[index].daily_hours))
        if hours > remaining[index]:
            raise ValueError("pricing_service_plan_boundary_split_not_allowed")
        rows.append(QuotaServiceDay(day, index, hours))
        remaining[index] -= hours
        if remaining[index] == 0:
            index += 1
    if index != len(quotas) and not confirmed_shortening:
        raise ValueError("pricing_service_plan_hours_mismatch")
    return tuple(rows)


def assign_service_day_quotas_by_hours(
    quotas: tuple[ServiceDayQuota, ...],
    dated_hours: tuple[tuple[date, Decimal], ...],
    *,
    confirmed_shortening: bool = False,
) -> tuple[QuotaServiceDay, ...]:
    """Allocate explicit physical hours against ordered quantities; never split one day across plans."""
    return _assign_hours(quotas, tuple(day for day, _ in dated_hours), dict(dated_hours),
                         confirmed_shortening=confirmed_shortening)


def resolve_service_day_quotas(
    quotas: tuple[ServiceDayQuota, ...],
    dates: tuple[date, ...],
    *,
    day_hours: Mapping[date, Decimal] | None = None,
    confirmed_shortening: bool = False,
    allocate_by_hours: bool | None = None,
) -> tuple[QuotaServiceDay, ...]:
    """Preserve nominal date attribution unless a conserved or authorized adjusted basis is supplied."""
    hours = day_hours or {}
    count = sum(q.service_days for q in quotas)
    if allocate_by_hours is True:
        return _assign_hours(quotas, dates, hours, confirmed_shortening=confirmed_shortening)
    if allocate_by_hours is False or not hours or len(dates) == count:
        return assign_service_day_quotas(quotas, dates, confirmed_shortening=confirmed_shortening)
    if not confirmed_shortening or len(dates) > count:
        if len(dates) < count:
            nominal = assign_service_day_quotas(quotas, dates, confirmed_shortening=True)
            if all(hours.get(row.occurred_on, row.nominal_hours) == row.nominal_hours for row in nominal):
                raise ValueError("pricing_service_plan_days_mismatch")
        return _assign_hours(quotas, dates, hours, confirmed_shortening=False)
    # A conserved merge must not be mistaken for a shortened nominal prefix.
    legacy = assign_service_day_quotas(quotas, dates, confirmed_shortening=True)
    try:
        return _assign_hours(quotas, dates, hours, confirmed_shortening=False)
    except ValueError:
        expected = sum(q.daily_hours * q.service_days for q in quotas)
        if sum(_service_hours(hours.get(row.occurred_on, row.nominal_hours)) for row in legacy) >= expected:
            raise
        return legacy
