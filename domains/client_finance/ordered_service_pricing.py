"""Assign existing service days to ordered pricing plans without owning dates.

The plan is an agreed quantity and a bound pricing snapshot, not a second
calendar. Eligibility and the subsidy budget belong to the existing case
pricing authority; choosing a self-pay plan cannot create a new entitlement.
"""

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from itertools import groupby

from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule, PricingPolicy
from domains.client_finance.subsidy_coverage import AgreedVolume, DailyScheduleVolume, ServiceVolumeBasis, allocate_subsidy_hours
from domains.orders.service_day_quota import ServiceDayQuota, resolve_service_day_quotas, quota_daily_hours
from domains.orders.financial_service_slices import FinancialServiceSlice, validate_financial_service_slices


@dataclass(frozen=True, slots=True)
class ServicePricingPlan:
    service_days: int
    daily_hours: Decimal
    terms: CasePricingTerms

    def __post_init__(self) -> None:
        quota = self.quota
        object.__setattr__(self, "daily_hours", quota.daily_hours)

    @property
    def quota(self) -> ServiceDayQuota:
        return ServiceDayQuota(self.service_days, self.daily_hours)


@dataclass(frozen=True, slots=True)
class ServicePricingPlanChoice:
    """User-entered volume and optional rates; entitlement is never an input."""

    service_days: int
    daily_hours: Decimal
    identity_name: str
    client: HourlyRates | None = None
    payroll: HourlyRates | None = None

    def __post_init__(self) -> None:
        quota = ServiceDayQuota(self.service_days, self.daily_hours)
        if not isinstance(self.identity_name, str) or not self.identity_name or self.identity_name.strip() != self.identity_name:
            raise ValueError("pricing_identity_name_required")
        if self.client is not None and not isinstance(self.client, HourlyRates):
            raise ValueError("pricing_hourly_rate_invalid")
        if self.payroll is not None and not isinstance(self.payroll, HourlyRates):
            raise ValueError("pricing_hourly_rate_invalid")
        object.__setattr__(self, "daily_hours", quota.daily_hours)

    @property
    def quota(self) -> ServiceDayQuota:
        return ServiceDayQuota(self.service_days, self.daily_hours)

    @classmethod
    def from_snapshot(cls, plan: ServicePricingPlan) -> "ServicePricingPlanChoice":
        return cls(plan.service_days, plan.daily_hours, plan.terms.identity_name,
                   plan.terms.client, plan.terms.payroll)

    def canonical_payload(self) -> dict:
        def rates(value: HourlyRates | None):
            return {"covered": value.covered, "excess": value.excess} if value is not None else None

        return {"service_days": self.service_days, "daily_hours": str(self.daily_hours),
                "identity_name": self.identity_name, "client": rates(self.client),
                "payroll": rates(self.payroll)}


def resolve_ordered_pricing_plan_choices(
    choices: tuple[ServicePricingPlanChoice, ...],
    entitlement: CasePricingTerms,
    policy: PricingPolicy | None,
    *,
    twins: bool = False,
) -> tuple[ServicePricingPlan, ...]:
    """Bind each selected plan to the immutable case policy or its exact entitlement.

    A change in pricing mode never reclassifies the client's case or grants
    subsidy. Rates may be overridden under the existing pricing permission;
    subsidy limits and deposit policy are read only from the bound authority.
    """
    if not choices:
        raise ValueError("pricing_service_plans_required")
    plans = []
    for choice in choices:
        if choice.identity_name == entitlement.identity_name:
            terms = entitlement
        elif choice.identity_name == "非市民" and policy is not None:
            terms = policy.for_case(choice.identity_name, twins=twins)
        else:
            raise ValueError("pricing_service_plan_entitlement_mismatch")
        terms = replace(
            terms,
            client=choice.client if choice.client is not None else terms.client,
            payroll=choice.payroll if choice.payroll is not None else terms.payroll,
        )
        terms.validate_subsidy_rates()
        plans.append(ServicePricingPlan(choice.service_days, choice.daily_hours, terms))
    result = tuple(plans)
    allocate_ordered_pricing_days(result, (), entitlement, confirmed_shortening=True)
    return result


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
    return quota_daily_hours(tuple(plan.quota for plan in plans))


def _allocate_plan_coverage(plan: ServicePricingPlan, volume: ServiceVolumeBasis, consumed: Decimal):
    return allocate_subsidy_hours(
        volume, subsidy_limit=plan.terms.subsidy_hours,
        daily_subsidy_limit=plan.terms.daily_subsidy_hours, consumed=consumed,
    )


def allocate_ordered_pricing_days(
    plans: tuple[ServicePricingPlan, ...],
    days: tuple[EffectivePricingDay, ...],
    entitlement: CasePricingTerms,
    *,
    confirmed_shortening: bool = False,
    consumed: Decimal = Decimal(0),
    allocate_by_hours: bool | None = None,
) -> tuple[AllocatedPricingDay, ...]:
    """Use chronological effective dates/volumes supplied by Scheduling.

    Ordinary unsegmented cases are one plan. A confirmed shorter schedule uses
    the surviving prefix; callers must establish the existing shortening
    authorization and preserve protected facts before invoking that path.
    """
    membership = resolve_service_day_quotas(
        tuple(plan.quota for plan in plans), tuple(day.occurred_on for day in days),
        confirmed_shortening=confirmed_shortening,
        day_hours={day.occurred_on: day.hours for day in days},
        allocate_by_hours=allocate_by_hours,
    )
    by_date = {day.occurred_on: day for day in days}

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
    for index, members in groupby(membership, key=lambda row: row.quota_index):
        plan = plans[index]
        plan_days = tuple(by_date[row.occurred_on] for row in members)
        # A self-pay plan contributes zero coverage regardless of earlier/later
        # eligibility. Reuse the same allocator and carry the actual consumed
        # coverage across every plan, including intervening self-pay plans.
        allocation = _allocate_plan_coverage(
            plan, DailyScheduleVolume(tuple((day.hours, day.double_pay) for day in plan_days)), remaining,
        )
        for day, segment in zip(plan_days, allocation.segments, strict=True):
            result.append(AllocatedPricingDay(
                day.occurred_on, index, plan.terms, segment.hours,
                segment.covered_hours, segment.excess_hours,
                segment.double_pay, remaining,
            ))
            remaining += segment.covered_hours
    return tuple(result)


def allocate_financial_service_slices(
    plans: tuple[ServicePricingPlan, ...],
    slices: tuple[FinancialServiceSlice, ...],
    entitlement: CasePricingTerms,
    *,
    confirmed_shortening: bool = False,
    allocate_by_hours: bool | None = None,
) -> tuple[tuple[AllocatedPricingDay, ...], tuple[tuple[FinancialServiceSlice, AllocatedPricingDay], ...]]:
    """Price each verified source day once; clip its same cap/plan by financial offset."""
    source_days = validate_financial_service_slices(slices)
    allocated = allocate_ordered_pricing_days(
        plans, tuple(EffectivePricingDay(day, parts[0].source_day_hours) for day, parts in source_days.items()),
        entitlement, confirmed_shortening=confirmed_shortening, allocate_by_hours=allocate_by_hours,
    )
    by_day = {row.occurred_on: row for row in allocated}
    pieces = []
    for part in slices:
        source = by_day[part.source_date]
        covered = max(Decimal(0), min(part.hours, source.covered_hours - part.offset))
        pieces.append((part, replace(
            source, hours=part.hours, covered_hours=covered, excess_hours=part.hours - covered,
            double_pay=part.double_pay,
        )))
    return allocated, tuple(pieces)


def ordered_subsidy_return_amount(days: tuple[AllocatedPricingDay, ...]) -> int:
    """Use the earned covered hours and bound client rates, not government pay."""
    amount = 0
    for _, members in groupby(days, key=lambda row: row.plan_index):
        group = tuple(members)
        amount += group[0].terms.subsidy_return(sum((row.covered_hours for row in group), Decimal(0)))
    return amount

def _ordered_agreed_coverage(plans: tuple[ServicePricingPlan, ...], entitlement: CasePricingTerms):
    allocate_ordered_pricing_days(plans, (), entitlement, confirmed_shortening=True)
    consumed = Decimal(0)
    for plan in plans:
        allocation = _allocate_plan_coverage(
            plan, AgreedVolume(plan.service_days, plan.daily_hours), consumed,
        )
        yield plan, allocation
        consumed = allocation.consumed_after


def ordered_agreed_subsidy_return_amount(
    plans: tuple[ServicePricingPlan, ...], entitlement: CasePricingTerms,
) -> int:
    """Before actual service exists, estimate from agreed volume, not invented dates."""
    return sum(plan.terms.subsidy_return(allocation.covered_hours)
               for plan, allocation in _ordered_agreed_coverage(plans, entitlement))


def ordered_agreed_fully_subsidized(
    plans: tuple[ServicePricingPlan, ...], entitlement: CasePricingTerms, *, floor_fee: int,
) -> bool:
    """Classify planned funding from the same capped coverage as the actual days."""
    allocations = tuple(allocation for _, allocation in _ordered_agreed_coverage(plans, entitlement))
    covered = sum((row.covered_hours for row in allocations), Decimal(0))
    excess = sum((row.excess_hours for row in allocations), Decimal(0))
    return entitlement.is_full_subsidy(
        covered + excess, floor_fee=floor_fee, customer_self_pay_ntd=int(excess > 0),
    ) is True
