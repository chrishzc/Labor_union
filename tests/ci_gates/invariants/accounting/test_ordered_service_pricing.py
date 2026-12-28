from datetime import date
from decimal import Decimal
from dataclasses import replace

import pytest

from domains.client_finance.ordered_service_pricing import (
    EffectivePricingDay, ServicePricingPlan, allocate_ordered_pricing_days, ordered_daily_hours,
)
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.client_finance.subsidy_coverage import DailyScheduleVolume, allocate_subsidy_hours
from domains.orders.actual_start import calculate_service_dates

D = Decimal
SELF_PAY = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, D(0), HourlyRates(0, 350), HourlyRates(0, 320))
SOCIAL = CasePricingTerms("補助市民", IdentityRule.SOCIAL, D(120), HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=D(8))


def _days(plans, mode="連續服務"):
    hours = ordered_daily_hours(plans)
    dates = calculate_service_dates(date(2027, 5, 26), len(hours), mode, ())
    return tuple(EffectivePricingDay(day, volume) for day, volume in zip(dates, hours, strict=True))


@pytest.mark.parametrize("reverse", [False, True])
def test_only_eligible_plan_spends_single_case_subsidy_budget(reverse):
    # Short B deliberately does not reach the cap: a self-pay day must never
    # consume subsidy even if the aggregate is a subsidized case.
    plans = (ServicePricingPlan(3, D(24), SELF_PAY), ServicePricingPlan(4, D(8), SOCIAL))
    if reverse:
        plans = plans[::-1]
    result = allocate_ordered_pricing_days(plans, _days(plans), SOCIAL)
    assert sum(row.covered_hours for row in result) == 32
    assert sum(row.excess_hours for row in result) == 72
    assert all(row.covered_hours == 0 for row in result if row.terms == SELF_PAY)
    assert sum(row.covered_hours * row.terms.payroll.covered for row in result) == 9600


def test_single_plan_matches_existing_allocator_for_varied_effective_hours():
    plans = (ServicePricingPlan(3, D(8), SOCIAL),)
    days = tuple(replace(day, hours=hours, double_pay=(i == 1))
                 for i, (day, hours) in enumerate(zip(_days(plans), (D(4), D(10), D(8)), strict=True)))
    expected = allocate_subsidy_hours(DailyScheduleVolume(tuple((d.hours, d.double_pay) for d in days)),
                                     subsidy_limit=SOCIAL.subsidy_hours,
                                     daily_subsidy_limit=SOCIAL.daily_subsidy_hours)
    actual = allocate_ordered_pricing_days(plans, days, SOCIAL)
    assert [(x.covered_hours, x.excess_hours, x.double_pay) for x in actual] == [
        (x.covered_hours, x.excess_hours, x.double_pay) for x in expected.segments]


def test_existing_calendar_skips_rest_days_and_plans_follow_service_day_quota():
    plans = (ServicePricingPlan(5, D(24), SELF_PAY), ServicePricingPlan(20, D(8), SOCIAL))
    result = allocate_ordered_pricing_days(plans, _days(plans, "休周日"), SOCIAL)
    assert result[4].occurred_on == date(2027, 5, 31)
    assert result[5].occurred_on == date(2027, 6, 1)
    assert result[-1].occurred_on == date(2027, 6, 23)
    assert [row.plan_index for row in result] == [0]*5+[1]*20


def test_shared_cap_survives_intervening_self_pay_plan():
    plans = (ServicePricingPlan(10, D(8), SOCIAL), ServicePricingPlan(2, D(24), SELF_PAY), ServicePricingPlan(10, D(8), SOCIAL))
    rows = allocate_ordered_pricing_days(plans, _days(plans), SOCIAL)
    assert [sum(row.covered_hours for row in rows if row.plan_index == i) for i in range(3)] == [80, 0, 40]


def test_cannot_create_subsidy_entitlement_by_selecting_plan_or_changing_cap():
    plans = (ServicePricingPlan(1, D(8), SOCIAL),)
    with pytest.raises(ValueError, match="pricing_service_plan_entitlement_mismatch"):
        allocate_ordered_pricing_days(plans, _days(plans), SELF_PAY)
    inflated = (replace(plans[0], terms=replace(SOCIAL, subsidy_hours=D(122))),)
    with pytest.raises(ValueError, match="pricing_service_plan_entitlement_mismatch"):
        allocate_ordered_pricing_days(inflated, _days(inflated), SOCIAL)


def test_shortening_explicit_only_and_existing_effective_service_day_order():
    plans = (ServicePricingPlan(3, D(24), SELF_PAY), ServicePricingPlan(4, D(8), SOCIAL))
    days = _days(plans)
    with pytest.raises(ValueError, match="pricing_service_plan_days_mismatch"):
        allocate_ordered_pricing_days(plans, days[:5], SOCIAL)
    rows = allocate_ordered_pricing_days(plans, days[:5], SOCIAL, confirmed_shortening=True)
    assert sum(row.covered_hours for row in rows) == 16
    with pytest.raises(ValueError, match="pricing_service_dates_invalid"):
        allocate_ordered_pricing_days(plans, days[::-1], SOCIAL)
