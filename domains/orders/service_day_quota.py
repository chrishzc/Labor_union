"""Allocate ordered quantities onto the existing chronological calendar.

This is a volume abstraction, not a second calendar or a pricing policy.
Scheduling remains the authority for the actual service dates; the quota only
assigns each date the agreed plan and nominal duration.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal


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
