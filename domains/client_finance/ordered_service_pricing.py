"""Assign existing service days to ordered pricing plans without owning dates.

The plan is an agreed quantity and a bound pricing snapshot, not a second
calendar. Eligibility and the subsidy budget belong to the existing case
pricing authority; choosing a self-pay plan cannot create a new entitlement.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from domains.client_finance.pricing_policy import CasePricingTerms, IdentityRule
from domains.client_finance.subsidy_coverage import DailyScheduleVolume, allocate_subsidy_hours


@dataclass(frozen=True, slots=True)
class ServicePricingPlan:
    service_days: int
    daily_hours: Decimal
    terms: CasePricingTerms

    def __post_init__(self) -> None:
        hours = Decimal(str(self.daily_hours))
        if type(self.service_days) is not int or self.service_days <= 0:
            raise ValueError("pricing_service_days_invalid")
        if not hours.is_finite() or not 0 < hours <= 24 or hours * 2 != (hours * 2).to_integral_value():
            raise ValueError("pricing_service_hours_invalid")
        object.__setattr__(self, "daily_hours", hours)


@dataclass(frozen=True, slots=True)
class EffectivePricingDay:
    occurred_on: date
    hours: Decimal
    double_pay: bool = False


@dataclass(frozen=True, slots=True)
class AllocatedPricingDay:
    occurred_on: date
    plan_index: int
    terms: CasePricingTerms
    hours: Decimal
    covered_hours: Decimal
    excess_hours: Decimal
    double_pay: bool
    consumed_before: Decimal


def ordered_daily_hours(plans: tuple[ServicePricingPlan, ...]) -> tuple[Decimal, ...]:
    """The existing calendar calculates this many work dates; no dates are stored here."""
    if not plans:
        raise ValueError("pricing_service_plans_required")
    return tuple(plan.daily_hours for plan in plans for _ in range(plan.service_days))


def allocate_ordered_pricing_days(
    plans: tuple[ServicePricingPlan, ...],
    days: tuple[EffectivePricingDay, ...],
    entitlement: CasePricingTerms,
    *,
    confirmed_shortening: bool = False,
    consumed: Decimal = Decimal(0),
) -> tuple[AllocatedPricingDay, ...]:
    """Use chronological effective dates/volumes supplied by Scheduling.

    Ordinary unsegmented cases are one plan. A confirmed shorter schedule uses
    the surviving prefix; callers must establish the existing shortening
    authorization and preserve protected facts before invoking that path.
    """
    if not plans:
        raise ValueError("pricing_service_plans_required")
    dates = tuple(day.occurred_on for day in days)
    if any(type(day) is not date for day in dates) or dates != tuple(sorted(set(dates))):
        raise ValueError("pricing_service_dates_invalid")
    expected_days = sum(plan.service_days for plan in plans)
    if len(days) > expected_days or (len(days) != expected_days and not confirmed_shortening):
        raise ValueError("pricing_service_plan_days_mismatch")

    for plan in plans:
        if plan.terms.rule is not IdentityRule.NON_CITIZEN and (
            plan.terms.identity_name != entitlement.identity_name
            or plan.terms.rule is not entitlement.rule
            or plan.terms.subsidy_hours != entitlement.subsidy_hours
            or plan.terms.daily_subsidy_hours != entitlement.daily_subsidy_hours
        ):
            raise ValueError("pricing_service_plan_entitlement_mismatch")

    remaining = Decimal(str(consumed))
    if not remaining.is_finite() or remaining < 0:
        raise ValueError("pricing_subsidy_hours_invalid")
    result: list[AllocatedPricingDay] = []
    offset = 0
    for index, plan in enumerate(plans):
        plan_days = days[offset:offset + plan.service_days]
        offset += plan.service_days
        if not plan_days:
            break
        # A self-pay plan contributes zero coverage regardless of earlier/later
        # eligibility. Reuse the same allocator and carry the actual consumed
        # coverage across every plan, including intervening self-pay plans.
        allocation = allocate_subsidy_hours(
            DailyScheduleVolume(tuple((day.hours, day.double_pay) for day in plan_days)),
            subsidy_limit=plan.terms.subsidy_hours,
            daily_subsidy_limit=plan.terms.daily_subsidy_hours,
            consumed=remaining,
        )
        for day, segment in zip(plan_days, allocation.segments, strict=True):
            result.append(AllocatedPricingDay(
                day.occurred_on, index, plan.terms, segment.hours,
                segment.covered_hours, segment.excess_hours,
                segment.double_pay, remaining,
            ))
            remaining += segment.covered_hours
    return tuple(result)
