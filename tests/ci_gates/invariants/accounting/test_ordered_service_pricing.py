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


def test_subsidy_attribution_follows_last_eligible_service_day_not_later_self_pay():
    from domains.government_subsidy.ordered_service_projection import project_ordered_subsidy

    # The subsidy section ends in Q2, while the self-pay tail ends in Q3.
    plans = (ServicePricingPlan(2, D(8), SOCIAL), ServicePricingPlan(3, D(24), SELF_PAY))
    dates = (date(2027, 6, 29), date(2027, 6, 30), date(2027, 7, 1),
             date(2027, 7, 2), date(2027, 7, 3))
    days = tuple(EffectivePricingDay(day, hours) for day, hours in zip(dates, ordered_daily_hours(plans)))
    result = project_ordered_subsidy(allocate_ordered_pricing_days(plans, days, SOCIAL))
    assert result.service_start == dates[0]
    assert result.service_end == dates[1]
    assert result.service_days == 2
    assert result.service_hours == result.covered_hours == 16
    assert result.amount_ntd == 4800
    assert result.claim_schedule == (2, 2027, 7)


def test_last_subsidy_plan_day_still_counts_after_its_cap_is_exhausted():
    from domains.government_subsidy.ordered_service_projection import project_ordered_subsidy

    terms = replace(SOCIAL, subsidy_hours=D(8))
    plans = (ServicePricingPlan(3, D(8), terms), ServicePricingPlan(1, D(24), SELF_PAY))
    dates = (date(2027, 6, 29), date(2027, 6, 30), date(2027, 7, 1), date(2027, 7, 2))
    days = tuple(EffectivePricingDay(day, hours) for day, hours in zip(dates, ordered_daily_hours(plans)))
    result = project_ordered_subsidy(allocate_ordered_pricing_days(plans, days, terms))
    assert result.covered_hours == 8
    assert result.amount_ntd == 2400
    assert result.service_end == date(2027, 7, 1)
    assert result.claim_schedule == (3, 2027, 10)


def test_no_subsidy_section_never_creates_a_government_period():
    from domains.government_subsidy.ordered_service_projection import project_ordered_subsidy

    plans = (ServicePricingPlan(3, D(24), SELF_PAY),)
    result = project_ordered_subsidy(allocate_ordered_pricing_days(plans, _days(plans), SELF_PAY))
    assert result.service_start is result.service_end is result.claim_schedule is None
    assert result.service_days == result.service_hours == result.covered_hours == result.amount_ntd == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_ordered_pricing_uses_real_client_payroll_and_case_charge_kernels(reverse):
    from subsystems.client_finance.pricing_configuration import CasePricingFacts, PricingServiceDay, ordered_pricing_impact

    plans = (ServicePricingPlan(3, D(24), SELF_PAY), ServicePricingPlan(4, D(8), SOCIAL))
    if reverse:
        plans = plans[::-1]
    facts = CasePricingFacts("synthetic-order", 0, (), SOCIAL, "policy",
        tuple(PricingServiceDay(day.occurred_on, day.hours) for day in _days(plans)), 0)
    impact = ordered_pricing_impact(plans, facts)
    assert (impact.covered_hours, impact.excess_hours) == (32, 72)
    assert (impact.client_amount, impact.staff_total_amount, impact.subsidy_amount,
            impact.case_total_amount, impact.union_income_amount) == (25200, 32640, 9600, 34800, 2160)


@pytest.mark.parametrize("terms", [SOCIAL, SELF_PAY])
def test_ordered_price_single_plan_matches_existing_case_pricing(terms):
    from subsystems.client_finance.pricing_configuration import (
        CasePricingFacts, PricingServiceDay, ordered_pricing_impact, pricing_impact,
    )

    plans = (ServicePricingPlan(3, D(8), terms),)
    facts = CasePricingFacts("synthetic-order", 0, (), terms, "policy",
        tuple(PricingServiceDay(day.occurred_on, day.hours, holiday_hours=D(4) if i == 1 else D(0))
              for i, day in enumerate(_days(plans))), 100, payroll_adjustment=50)
    assert ordered_pricing_impact(plans, facts) == pricing_impact(terms, facts)


def test_ordered_projection_does_not_replace_frozen_amounts():
    from subsystems.client_finance.pricing_configuration import CasePricingFacts, PricingServiceDay, ordered_pricing_impact

    plans = (ServicePricingPlan(2, D(8), SOCIAL),)
    facts = CasePricingFacts("synthetic-order", 0, (), SOCIAL, "policy",
        tuple(PricingServiceDay(day.occurred_on, day.hours) for day in _days(plans)),
        0, frozen_amounts=(0, 4800))
    with pytest.raises(ValueError, match="pricing_ordered_plan_requires_unprotected_projection"):
        ordered_pricing_impact(plans, facts)


def test_ordered_full_subsidy_single_plan_keeps_holiday_funding_semantics():
    from subsystems.client_finance.pricing_configuration import (
        CasePricingFacts, PricingServiceDay, ordered_pricing_impact, pricing_impact,
    )
    plans = (ServicePricingPlan(2, D(8), SOCIAL),)
    facts = CasePricingFacts("synthetic-order", 0, (), SOCIAL, "policy",
        tuple(PricingServiceDay(day.occurred_on, day.hours, holiday_hours=D(4)) for day in _days(plans)), 0)
    assert ordered_pricing_impact(plans, facts) == pricing_impact(SOCIAL, facts)


def test_ordered_pricing_carries_consumed_subsidy_and_charges_floor_only_once():
    from subsystems.client_finance.pricing_configuration import CasePricingFacts, PricingServiceDay, ordered_pricing_impact
    terms = replace(SOCIAL, subsidy_hours=D(12))
    plans = (ServicePricingPlan(1, D(8), terms), ServicePricingPlan(1, D(24), SELF_PAY),
             ServicePricingPlan(1, D(8), terms))
    facts = CasePricingFacts("synthetic-order", 0, (), terms, "policy",
        tuple(PricingServiceDay(day.occurred_on, day.hours) for day in _days(plans)), 1000)
    result = ordered_pricing_impact(plans, facts)
    assert (result.covered_hours, result.excess_hours, result.subsidy_amount) == (12, 28, 3600)
    assert result.client_amount == 10800
    assert result.staff_total_amount == 13560
    assert result.case_total_amount == 14400


def test_shared_quota_assigns_dates_and_derives_true_24h_to_8h_interval():
    from datetime import time
    from domains.orders.service_day_quota import assign_service_day_quotas
    from domains.orders.terms import ServiceTimeTerms

    plans = (ServicePricingPlan(2, D(24), SELF_PAY), ServicePricingPlan(3, D(8), SOCIAL))
    days = _days(plans, "休周日")
    membership = assign_service_day_quotas(tuple(plan.quota for plan in plans),
                                          tuple(day.occurred_on for day in days))
    time_terms = ServiceTimeTerms(time(8), time(8), 1)
    intervals = [time_terms.for_daily_hours(row.nominal_hours).service_interval(row.occurred_on)
                 for row in membership]
    assert [int((end - start).total_seconds() / 3600) for start, end in intervals] == [24, 24, 8, 8, 8]
    assert intervals[1][1] == intervals[2][0]
    assert intervals[-1][1].date() == membership[-1].occurred_on
    assert ServiceTimeTerms(None, None, None).for_daily_hours(D(8)).complete is False


def test_existing_generation_uses_quota_hours_across_caregivers_without_second_calendar():
    from datetime import time
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from domains.scheduling.generation import (
        EffectiveAssignmentSegment, SchedulingGenerationFacts, build_generation_candidate,
    )
    from shared_kernel.money import MoneyNTD

    plans = (ServicePricingPlan(3, D(24), SELF_PAY), ServicePricingPlan(4, D(8), SOCIAL))
    dates = tuple(day.occurred_on for day in _days(plans, "休周日"))
    terms = OrderTerms(dates[0], len(dates), 24, MoneyNTD(0), ServiceTimeTerms(time(8), time(8), 1),
                       service_day_quotas=tuple(plan.quota for plan in plans))
    root = SchedulingGenerationFacts("synthetic-case", 1, 1, (
        EffectiveAssignmentSegment(1, 1, 1, 2, dates[0], dates[1], dates[:2]),
        EffectiveAssignmentSegment(2, 2, 2, 5, dates[2], dates[-1], dates[2:]),
    ))
    gen = build_generation_candidate(root, terms, dates)
    assert tuple(day for assignment in gen.assignments for day in assignment.service_dates) == dates
    assert [assignment.actual_hours for assignment in gen.assignments] == [48, 56]
    assert terms.agreed_service_hours == 104
    assert terms.canonical_payload()["service_day_quotas"] == [
        {"service_days": 3, "daily_hours": "24"}, {"service_days": 4, "daily_hours": "8"},
    ]
    assert "service_day_quotas" not in replace(terms, service_day_quotas=()).canonical_payload()


def test_existing_pricing_event_snapshot_roundtrip_and_legacy_format_unchanged():
    from infrastructure.mysql.pricing_configuration_repository import (
        ordered_plans_from_payload, ordered_plans_payload, terms_from_payload, _json,
    )
    from subsystems.client_finance.pricing_configuration import pricing_payload

    plans = (ServicePricingPlan(3, D(24), replace(SELF_PAY, deposit_service_days=5)),
             ServicePricingPlan(4, D(8), replace(SOCIAL, deposit_service_days=0)))
    payload = ordered_plans_payload(SOCIAL, plans)
    assert terms_from_payload(_json(payload)) == SOCIAL
    assert ordered_plans_from_payload(_json(payload)) == plans
    assert ordered_plans_from_payload(_json(pricing_payload(SOCIAL))) == ()
    with pytest.raises(ValueError, match="pricing_service_plan_entitlement_mismatch"):
        ordered_plans_payload(SELF_PAY, plans)
    with pytest.raises(ValueError, match="pricing_covered_rates_must_match"):
        ordered_plans_payload(SOCIAL, (replace(plans[1], terms=replace(SOCIAL, payroll=HourlyRates(310, 320))),))


@pytest.mark.parametrize("reverse", [False, True])
def test_existing_client_obligation_planner_bills_only_self_pay_and_preserves_stage_total(reverse):
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms, build_client_finance_terms_candidate,
    )
    from shared_kernel.money import MoneyNTD
    plans = (ServicePricingPlan(3, D(24), SELF_PAY), ServicePricingPlan(4, D(8), SOCIAL))
    if reverse:
        plans = plans[::-1]
    dates = tuple(day.occurred_on for day in _days(plans))
    facts = ClientFinanceTermsFacts(
        "synthetic-case", 0, 24, MoneyNTD(0), tuple(ClientChargeDay(day, False) for day in dates),
        ClientPaymentTerms(0, MoneyNTD(300), dates[0], dates[0], dates[-1]), (),
        identity_status=SOCIAL.identity_name, pricing=SOCIAL, ordered_pricing_plans=plans,
    )
    preview = build_client_finance_terms_candidate(facts, "synthetic-ordered-preview")
    assert facts.total_charge_hours == 104
    assert not preview.blockers
    assert sum(stage.amount.amount for stage in preview.stage_plans) == 25200
    paid_dates = preview.stage_plans[1].service_dates
    assert paid_dates == (dates[-3:] if reverse else dates[:3])


def test_existing_client_obligation_planner_confirmed_shortening_retains_surviving_plan_prefix():
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms, build_client_finance_terms_candidate,
    )
    from shared_kernel.money import MoneyNTD
    plans = (ServicePricingPlan(3, D(24), SELF_PAY), ServicePricingPlan(4, D(8), SOCIAL))
    dates = tuple(day.occurred_on for day in _days(plans))[:2]
    facts = ClientFinanceTermsFacts(
        "synthetic-case", 0, 24, MoneyNTD(0), tuple(ClientChargeDay(day, False) for day in dates),
        ClientPaymentTerms(0, MoneyNTD(300), dates[0], dates[0], dates[-1]), (),
        identity_status=SOCIAL.identity_name, pricing=SOCIAL, ordered_pricing_plans=plans,
        confirmed_plan_shortening=True,
    )
    assert facts.total_charge_hours == 48
    preview = build_client_finance_terms_candidate(facts, "synthetic-shortening")
    assert sum(stage.amount.amount for stage in preview.stage_plans) == 16800
    with pytest.raises(ValueError, match="pricing_service_plan_days_mismatch"):
        build_client_finance_terms_candidate(replace(facts, confirmed_plan_shortening=False),
                                             "unconfirmed-shortening")


@pytest.mark.parametrize("reverse", [False, True])
def test_selection_resolves_rates_from_case_bound_entitlement_and_policy(reverse):
    from domains.client_finance.ordered_service_pricing import (
        ServicePricingPlanChoice, resolve_ordered_pricing_plan_choices,
    )
    from domains.client_finance.pricing_policy import PricingPolicy
    citizen = CasePricingTerms("一般市民", IdentityRule.CITIZEN, D(40),
                               HourlyRates(300, 300), HourlyRates(300, 300))
    policy = PricingPolicy(date(2026, 1, 1), (citizen, SOCIAL, SELF_PAY),
                           HourlyRates(330, 330), HourlyRates(330, 330))
    entitlement = replace(SOCIAL, subsidy_hours=D(96), deposit_service_days=4)
    choices = (ServicePricingPlanChoice(3, D(24), "非市民", HourlyRates(0, 360), HourlyRates(0, 320)),
               ServicePricingPlanChoice(4, D(8), "補助市民"))
    if reverse:
        choices = choices[::-1]
    plans = resolve_ordered_pricing_plan_choices(choices, entitlement, policy)
    self_pay = next(plan for plan in plans if plan.terms.rule is IdentityRule.NON_CITIZEN)
    eligible = next(plan for plan in plans if plan.terms.rule is IdentityRule.SOCIAL)
    assert self_pay.terms.client.excess == 360
    assert self_pay.terms.subsidy_hours == 0
    assert eligible.terms == entitlement
    assert tuple(plan.quota for plan in plans) == tuple(choice.quota for choice in choices)


def test_selection_cannot_grant_identity_or_invent_unbound_self_pay_rates():
    from domains.client_finance.ordered_service_pricing import (
        ServicePricingPlanChoice, resolve_ordered_pricing_plan_choices,
    )
    for entitlement, identity in ((SELF_PAY, "補助市民"), (SOCIAL, "一般市民"), (SOCIAL, "非市民")):
        with pytest.raises(ValueError, match="pricing_service_plan_entitlement_mismatch"):
            resolve_ordered_pricing_plan_choices(
                (ServicePricingPlanChoice(1, D(8), identity),), entitlement, None,
            )
    with pytest.raises(ValueError, match="pricing_covered_rates_must_match"):
        resolve_ordered_pricing_plan_choices(
            (ServicePricingPlanChoice(1, D(8), "補助市民", HourlyRates(310, 350)),), SOCIAL, None,
        )


def test_order_terms_plan_choice_rate_and_order_are_canonical_payment_inputs():
    from datetime import time
    from domains.client_finance.obligation_planning import payment_terms_inputs_changed
    from domains.client_finance.ordered_service_pricing import ServicePricingPlanChoice
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from shared_kernel.money import MoneyNTD

    choices = (ServicePricingPlanChoice(3, D(24), "非市民"),
               ServicePricingPlanChoice(4, D(8), "補助市民"))
    original = OrderTerms(date(2027, 5, 26), 7, 24, MoneyNTD(0),
                          ServiceTimeTerms(time(8), time(8), 1),
                          ordered_pricing_choices=choices)
    rate_changed = replace(original, ordered_pricing_choices=(
        replace(choices[0], client=HourlyRates(0, 360)), choices[1],
    ))
    assert original.agreed_service_hours == 104
    assert payment_terms_inputs_changed(original, rate_changed)
    assert rate_changed.canonical_payload()["ordered_pricing_choices"][0]["client"]["excess"] == 360
    assert original.canonical_payload() != rate_changed.canonical_payload()
    with pytest.raises(ValueError, match="pricing_service_plan_days_mismatch"):
        replace(original, service_days=6)


@pytest.mark.parametrize("reverse", [False, True])
def test_case_registry_gross_and_protected_pricing_read_use_ordered_plan(reverse):
    from domains.client_finance.obligation_planning import ClientChargeDay
    from infrastructure.mysql.pricing_configuration_repository import _current_pricing_total
    from subsystems.client_finance.pricing_configuration import (
        CasePricingFacts, PricingServiceDay, case_total_amount, current_pricing_impact,
    )
    plans = (ServicePricingPlan(3, D(24), SELF_PAY), ServicePricingPlan(4, D(8), SOCIAL))
    if reverse:
        plans = plans[::-1]
    days = _days(plans)
    case = {"case_no":"SYNTH-READ", "service_days":7, "service_hours_per_day":float(plans[0].daily_hours),
            "floor_fee":0, "ordered_service_plans":plans}
    charge_days = tuple(ClientChargeDay(day.occurred_on, False) for day in days)
    assert _current_pricing_total(case, SOCIAL, None, charge_days, False) == 34800
    assert _current_pricing_total(case, SOCIAL, None, (), True) == 34800
    facts = CasePricingFacts("SYNTH-READ", 0, (), SOCIAL, "manual",
        tuple(PricingServiceDay(day.occurred_on, day.hours) for day in days), 0,
        ordered_service_plans=plans)
    assert case_total_amount(facts) == 34800
    assert current_pricing_impact(facts).staff_total_amount == 32640
    frozen = replace(facts, frozen_case_total=40000, frozen_amounts=(21000, 27000))
    result = current_pricing_impact(frozen)
    assert (result.case_total_amount, result.client_amount, result.staff_total_amount) == (40000, 21000, 27000)
