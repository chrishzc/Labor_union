"""Cross-owner regression matrix for PR657 ordered plan/adjustment composition.

Orders owns the full case quota; Scheduling owns daily physical hours and
attribution; Payroll, Client Finance and Government Subsidy consume that
quantity without resetting plan entitlement at day/assignment boundaries.
Synthetic IDs and rates; no external systems or mocked domain calculation.
See Orders service terms and Scheduling service-date adjustment contracts.
"""
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from domains.client_finance.obligation_planning import (
    ClientChargeDay,
    ClientFinanceTermsFacts,
    ClientPaymentTerms,
    build_client_finance_terms_candidate,
)
from domains.client_finance.ordered_service_pricing import (
    EffectivePricingDay,
    ServicePricingPlan,
    allocate_ordered_pricing_days,
)
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.government_subsidy.ordered_service_projection import project_ordered_subsidy
from domains.orders.cancellation import (
    CancellationAssignmentFacts,
    CancellationOrderFacts,
    CancellationSchedulingFacts,
    ConfirmedServiceDay,
    build_cancellation_candidate,
)
from domains.payroll.calculation import (
    OfficialAssignmentServiceFacts,
    PayrollPolicyKind,
    PayrollTerms,
    build_case_payroll_candidate,
    rate_snapshot,
)
from domains.scheduling.assignment_plan import AssignmentPlanFacts, EffectiveAssignmentFact
from domains.scheduling.leave_substitution import (
    LeaveResolutionType,
    LeaveSubstitutionBatchIntent,
    LeaveSubstitutionFacts,
    LeaveSubstitutionItem,
    OfficialScheduleFact,
    build_leave_substitution_candidate,
)
from domains.scheduling.service_date_adjustment import AdjustmentTarget, ServiceDay
from shared_kernel.money import MoneyNTD
from subsystems.scheduling.service_date_adjustment import (
    ServiceDateAdjustmentFacts,
    ServiceDateAdjustmentIntent,
    ServiceDateAdjustmentPair,
    _preview,
)

SELF = CasePricingTerms(
    "非市民", IdentityRule.NON_CITIZEN, D(0), HourlyRates(0, 350), HourlyRates(0, 320),
)
GENERAL = CasePricingTerms(
    "一般市民", IdentityRule.CITIZEN, D(40), HourlyRates(300, 350), HourlyRates(300, 300),
    daily_subsidy_hours=D(4),
)
SOCIAL = CasePricingTerms(
    "補助市民", IdentityRule.SOCIAL, D(40), HourlyRates(300, 350), HourlyRates(300, 300),
    daily_subsidy_hours=D(8),
)
START = date(2027, 4, 1)


def _days(n):
    # Leave an empty real calendar date between every service day to exercise
    # split insertion without accidentally colliding with another service day.
    return tuple(START + timedelta(days=2 * i) for i in range(n))


def _plans(a_days, a_hours, b_days, b_hours, entitlement=GENERAL):
    return (
        ServicePricingPlan(a_days, D(a_hours), SELF),
        ServicePricingPlan(b_days, D(b_hours), entitlement),
    )


def _effective(dates, hours, *, holidays=()):
    return tuple(EffectivePricingDay(day, D(hour), day in holidays) for day, hour in zip(dates, hours, strict=True))


def _split(dates, hours, index):
    source = dates[index]
    inserted = source + timedelta(days=1)
    rows = tuple(zip(dates, hours, strict=True))
    return (*rows[:index], (source, 4), (inserted, 4), *rows[index + 1:])


def _merge(dates, hours, index):
    rows = tuple(zip(dates, hours, strict=True))
    return (*rows[:index], (dates[index], 8), *rows[index + 2:])


def _payroll(plans, entitlement, dates, *, cut=None, overrides=(), holidays=(), floor=0, shortening=False, by_hours=None):
    groups = (dates,) if cut is None else (dates[:cut], dates[cut:])
    facts = tuple(
        OfficialAssignmentServiceFacts(
            f"assignment:{i}", i, group,
            double_pay_dates=tuple(day for day in group if day in holidays),
            service_hours_overrides=tuple((day, hour) for day, hour in overrides if day in group),
        )
        for i, group in enumerate(groups, 1)
    )
    rates = tuple(rate_snapshot(item.assignment_identity, "synthetic-policy", PayrollPolicyKind.CITIZEN) for item in facts)
    return build_case_payroll_candidate(
        facts, rates,
        PayrollTerms(sum(plan.service_days for plan in plans), plans[0].daily_hours, MoneyNTD(floor), plans,
                     entitlement, shortening, **({"allocate_by_hours": by_hours} if by_hours is not None else {})),
    )


def _client(plans, entitlement, dates, hours, *, shortening=False, by_hours=None):
    facts = ClientFinanceTermsFacts(
        "synthetic-combination", 0, int(plans[0].daily_hours), MoneyNTD(0),
        tuple(ClientChargeDay(day, False, service_hours=D(hour)) for day, hour in zip(dates, hours, strict=True)),
        ClientPaymentTerms(0, MoneyNTD(300), dates[0], dates[0], dates[-1]), (),
        identity_status=entitlement.identity_name, pricing=entitlement, ordered_pricing_plans=plans,
        confirmed_plan_shortening=shortening,
        **({"allocate_by_hours": by_hours} if by_hours is not None else {}),
    )
    result = build_client_finance_terms_candidate(facts, "synthetic-combination-preview")
    assert not result.blockers
    return facts, sum(stage.amount.amount for stage in result.stage_plans)


def _coverage(plans, entitlement, dates, hours, *, holidays=(), shortening=False, by_hours=None):
    allocation = allocate_ordered_pricing_days(
        plans, _effective(dates, hours, holidays=holidays), entitlement,
        confirmed_shortening=shortening,
        **({"allocate_by_hours": by_hours} if by_hours is not None else {}),
    )
    return allocation, project_ordered_subsidy(allocation)


def test_c1_ordinary_two_staff_cross_plan_holiday_and_floor_fee_control():
    plans = _plans(24, 13, 20, 8)
    dates = _days(44)
    # Staff 1 works the first 20 self-pay days; staff 2 crosses the segment.
    # Holiday on a 13 h self-pay day and an 8 h General Citizen day.
    holidays = (dates[3], dates[25])
    rows, subsidy = _coverage(plans, GENERAL, dates, (13,) * 24 + (8,) * 20, holidays=holidays)
    result = _payroll(plans, GENERAL, dates, cut=20, holidays=holidays, floor=2000)
    assert [item.actual_hours for item in result.assignments] == [260, 212]
    assert [item.floor_fee_allocated.amount for item in result.assignments] == [909, 1091]
    assert [item.total_payable.amount for item in result.assignments] == [88269, 68131]
    assert result.total_payable.amount == 156400
    assert (subsidy.covered_hours, subsidy.amount_ntd) == (D(40), 12000)
    assert all(row.covered_hours == 0 for row in rows if row.plan_index == 0)


def test_c2_holiday_premium_cannot_consume_additional_government_coverage_control():
    plans = _plans(4, 13, 5, 8)
    dates = _days(9)
    hours = (13,) * 4 + (8,) * 5
    holidays = (dates[1], dates[5])
    rows, claim = _coverage(plans, GENERAL, dates, hours, holidays=holidays)
    _, ordinary = _coverage(plans, GENERAL, dates, hours)
    assert claim == ordinary
    assert [(row.hours, row.covered_hours) for row in rows if row.double_pay] == [(13, 0), (8, 4)]


def test_c3_ordinary_early_completion_preserves_prefix_and_multi_staff_control():
    plans = _plans(24, 13, 20, 8)
    dates = _days(30)
    rows, claim = _coverage(plans, GENERAL, dates, (13,) * 24 + (8,) * 6, shortening=True)
    payroll = _payroll(plans, GENERAL, dates, cut=20, shortening=True)
    assert sum(row.hours for row in rows) == 360
    assert [item.actual_hours for item in payroll.assignments] == [260, 100]
    assert payroll.total_payable.amount == 312 * 320 + 48 * 300
    assert (claim.covered_hours, claim.amount_ntd) == (24, 7200)


def test_c4_legacy_single_plan_split_holiday_premium_control():
    dates, _ = zip(*_split(_days(10), (8,) * 10, 2), strict=True)
    split = (dates[2], dates[3])
    fact = OfficialAssignmentServiceFacts("assignment:1", 1, tuple(dates),
        double_pay_dates=(split[1],), service_hours_overrides=((split[0], 4), (split[1], 4)))
    result = build_case_payroll_candidate(
        (fact,), (rate_snapshot(fact.assignment_identity, "synthetic-policy", PayrollPolicyKind.CITIZEN),),
        PayrollTerms(10, 8, MoneyNTD(0)),
    )
    assert result.assignments[0].actual_hours == 80
    assert result.assignments[0].double_pay_hours == 4
    assert result.total_payable.amount == 25200


def test_f1_split_ordered_160_hours_keeps_entitlement_plan_cut_and_all_three_owners():
    plans = _plans(10, 8, 10, 8, SOCIAL)
    initial = _days(20)
    dates, hours = zip(*_split(initial, (8,) * 20, 2), strict=True)
    rows, claim = _coverage(plans, SOCIAL, dates, hours)
    assert len(rows) == 21
    assert sum(row.hours for row in rows) == 160
    assert rows[10].plan_index == 0
    assert rows[11].occurred_on == initial[10] and rows[11].plan_index == 1
    assert (claim.service_hours, claim.covered_hours, claim.amount_ntd) == (80, 40, 12000)
    split = tuple((day, 4) for day, hour in zip(dates, hours, strict=True) if hour == 4)
    payroll = _payroll(plans, SOCIAL, dates, cut=11, overrides=split)
    facts, amount = _client(plans, SOCIAL, dates, hours)
    assert facts.total_charge_hours == 160
    assert amount == 120 * 350
    assert [person.actual_hours for person in payroll.assignments] == [80, 80]
    assert payroll.total_payable.amount == 80 * 320 + 80 * 300


@pytest.mark.parametrize("shortening", [False, True], ids=["f2-full", "f3-confirmed-prefix"])
def test_f2_f3_merge_preserves_first_subsidized_date_and_no_36_hour_silent_underclaim(shortening):
    plans = _plans(10, 4, 10, 4)
    initial = _days(20)
    dates, hours = zip(*_merge(initial, (4,) * 20, 1), strict=True)
    rows, claim = _coverage(plans, GENERAL, dates, hours, shortening=shortening)
    assert len(rows) == 19
    assert rows[9].occurred_on == initial[10] and rows[9].plan_index == 1
    assert (claim.service_hours, claim.covered_hours, claim.amount_ntd) == (40, 40, 12000)
    assert sum(row.hours for row in rows) == 80
    payroll = _payroll(plans, GENERAL, dates, cut=9, overrides=((dates[1], 8),), shortening=shortening)
    facts, amount = _client(plans, GENERAL, dates, hours, shortening=shortening)
    assert facts.total_charge_hours == 80
    assert amount == 40 * 350 + 40 * 300
    assert [item.actual_hours for item in payroll.assignments] == [40, 40]
    assert payroll.total_payable.amount == 40 * 320 + 40 * 300


def _step5_facts(plans, dates, hours):
    return ServiceDateAdjustmentFacts(
        "synthetic-step5", 1, 1, 1, None, plans[0].daily_hours,
        tuple(ServiceDay(day, 7, None) for day in dates), ((7, "synthetic"),), (),
        len(dates), tuple(sorted({*dates, *(day + timedelta(days=1) for day in dates)})),
        service_day_quotas=tuple(plan.quota for plan in plans),
        nominal_hours_by_date=tuple((day, D(hour)) for day, hour in zip(dates, hours, strict=True)),
    )


def test_f4_step5_13h_rejects_8h_splits_and_exact_reverse_restores_volume():
    plans = _plans(24, 13, 20, 8)
    dates = _days(44)
    facts = _step5_facts(plans, dates, (13,) * 24 + (8,) * 20)
    for i in (0, 24):
        day = dates[i]
        intent = ServiceDateAdjustmentIntent((day,), (AdjustmentTarget(day, 7), AdjustmentTarget(day + timedelta(days=1), 7)))
        if i == 0:
            with pytest.raises(ValueError, match="service_date_adjustment_invalid_hours_or_day_count"):
                _preview(facts, intent)
        else:
            change = _preview(facts, intent).change
            assert change.total_hours == 472
            assert len(change.days) == 45
            assert [(item.service_date, item.hours_override) for item in change.inserted] == [(day, 4), (day+timedelta(days=1), 4)]
            restored = _preview(replace(facts, days=change.days, pairs=(ServiceDateAdjustmentPair(1, change),)),
                ServiceDateAdjustmentIntent((day,), (), reverse_receipt_id=1)).change
            assert restored.days == facts.days
            assert restored.total_hours == 472


def test_f4_step5_rejects_merging_equal_4h_on_opposite_pricing_plans():
    plans = _plans(10, 4, 10, 4)
    dates = _days(20)
    facts = _step5_facts(plans, dates, (4,) * 20)
    with pytest.raises(ValueError, match="service_date_adjustment_cross_plan_merge_not_allowed"):
        _preview(facts, ServiceDateAdjustmentIntent((dates[9], dates[10]), (AdjustmentTarget(dates[9], 7),)))
    assert len(facts.days) == 20


def test_f1_c1_multi_staff_cross_segment_split_holiday_keeps_base_and_bonus_hours():
    plans = _plans(24, 13, 20, 8)
    initial = _days(44)
    dates, hours = zip(*_split(initial, (13,) * 24 + (8,) * 20, 25), strict=True)
    split = (initial[25], initial[25] + timedelta(days=1))
    holidays = (initial[3], split[1])
    rows, claim = _coverage(plans, GENERAL, dates, hours, holidays=holidays)
    payroll = _payroll(plans, GENERAL, dates, cut=20, overrides=tuple((day, 4) for day in split), holidays=holidays)
    assert [row.plan_index for row in rows if row.occurred_on in split] == [1, 1]
    assert sum(item.actual_hours for item in payroll.assignments) == 472
    assert [item.actual_hours for item in payroll.assignments] == [260, 212]
    assert [item.double_pay_hours for item in payroll.assignments] == [13, 4]
    assert [item.service_salary.amount for item in payroll.assignments] == [87360, 65840]
    assert (claim.covered_hours, claim.amount_ntd) == (40, 12000)


@pytest.mark.parametrize("split", [False, True], ids=["8h", "4h-after-split"])
def test_f5_leave_substitute_keeps_physical_hours_and_case_volume(split):
    plans = _plans(2, 13, 2, 8)
    initial = _days(4)
    dates = initial
    overrides = {}
    if split:
        dates, hours = zip(*_split(initial, (13, 13, 8, 8), 3), strict=True)
        overrides = {day: 4 for day, hours in zip(dates, hours, strict=True) if hours == 4}
    assignment = EffectiveAssignmentFact(1, 7, 1, dates[0], dates[-1], dates)
    plan = AssignmentPlanFacts("synthetic-leave", 1, 1, 1, 1, 1, 4, 13, True, (assignment,),
        service_day_quotas=tuple(plan.quota for plan in plans))
    facts = LeaveSubstitutionFacts(plan,
        tuple(OfficialScheduleFact(i + 1, 1, 7, day, service_hours_override=overrides.get(day))
              for i, day in enumerate(dates)), False)
    intent = LeaveSubstitutionBatchIntent(1,
        (LeaveSubstitutionItem(len(dates), dates[-1], LeaveResolutionType.SUBSTITUTE, 8),))
    result = build_leave_substitution_candidate(facts, intent)
    substitute = next(item for item in result.scheduling.assignments if item.staff_id == 8)
    assert substitute.actual_hours == (4 if split else 8)
    assert sum(item.actual_hours for item in result.scheduling.assignments) == 42
    assert substitute.service_dates == (dates[-1],)


def test_f6_cancellation_uses_actual_hours_not_first_plan_scalar():
    # A two-staff split scenario: 13+13 hours, then 8 and 4+4. Confirm only
    # the first four service dates, leaving one 4h day not delivered.
    initial = _days(4)
    dates, hours = zip(*_split(initial, (13, 13, 8, 8), 3), strict=True)
    order = CancellationOrderFacts("synthetic-cancel", 1, 4, 13, dates[0], True, False,
        service_day_quotas=tuple(plan.quota for plan in _plans(2, 13, 2, 8)))
    scheduling = CancellationSchedulingFacts("synthetic-cancel", 1, 1, (
        CancellationAssignmentFacts(1, 7, 1, dates[:2],
            service_hours_by_date=tuple((day,D(hour)) for day,hour in zip(dates[:2],hours[:2],strict=True))),
        CancellationAssignmentFacts(2, 8, 2, dates[2:],
            service_hours_overrides=tuple((day,4) for day in dates[-2:]),
            service_hours_by_date=tuple((day,D(hour)) for day,hour in zip(dates[2:],hours[2:],strict=True))),
    ))
    candidate = build_cancellation_candidate(order, scheduling, dates[-2],
        tuple(ConfirmedServiceDay(day, 7 if i < 2 else 8) for i, day in enumerate(dates[:-1])))
    assert candidate.official_service_hours == 38
    assert [item.actual_hours for item in candidate.scheduling.assignments] == [26, 12]
    with pytest.raises(ValueError, match="cancellation_after_full_service"):
        build_cancellation_candidate(order, scheduling, dates[-1], tuple(
            ConfirmedServiceDay(day, 7 if i < 2 else 8) for i,day in enumerate(dates)))


def test_f3_genuine_confirmed_shortening_after_merge_remains_hour_prefix():
    plans = _plans(10, 4, 11, 4)
    initial = _days(20)
    dates, hours = zip(*_merge(initial, (4,) * 20, 1), strict=True)
    rows, claim = _coverage(plans, GENERAL, dates, hours, shortening=True, by_hours=True)
    assert rows[9].occurred_on == initial[10] and rows[9].plan_index == 1
    assert (claim.covered_hours, claim.amount_ntd) == (40, 12000)
    payroll = _payroll(plans, GENERAL, dates, cut=9, overrides=((dates[1],8),),
                       shortening=True, by_hours=True)
    facts, amount = _client(plans, GENERAL, dates, hours, shortening=True, by_hours=True)
    assert facts.total_charge_hours == 80
    assert amount == 26000
    assert payroll.total_payable.amount == 40 * 320 + 40 * 300


def test_f4_split_insertion_cannot_change_earlier_plan_membership():
    plans = _plans(2, 4, 2, 8)
    dates = _days(4)
    facts = _step5_facts(plans, dates, (4,4,8,8))
    with pytest.raises(ValueError, match="service_date_adjustment_plan_boundary_shift_not_allowed"):
        _preview(facts, ServiceDateAdjustmentIntent((dates[2],), (
            AdjustmentTarget(dates[0]+timedelta(days=1),7),
            AdjustmentTarget(dates[2],7),
        )))


@pytest.mark.parametrize("paid", [0, 13120], ids=["unpaid", "fully-paid-original"] )
def test_f6_handover_before_after_uses_adjusted_actual_volume_for_owner_accounting(paid):
    from types import SimpleNamespace
    from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from subsystems.payroll.terms_impact import (
        PayrollTermsSourceFacts, SourceAssignmentPayrollTerms, build_payroll_handover_impact,
        ExistingStaffObligationTermsFact, StaffObligationKind, StaffObligationDirection,
    )
    from subsystems.scheduling.assignment_plan_impacts import build_client_finance_assignment_impact
    from subsystems.scheduling.service_handover_accounting import build_handover_accounting

    plans = _plans(2, 13, 2, 8)
    quotas = tuple(plan.quota for plan in plans)
    dates, hours = zip(*_split(_days(4), (13, 13, 8, 8), 3), strict=True)
    assignment = EffectiveAssignmentFact(1, 7, 1, dates[0], dates[-1], dates)
    plan = AssignmentPlanFacts("synthetic-handover", 1, 1, 1, 1, 1, 4, 13, True,
        (assignment,), service_day_quotas=quotas)
    official = tuple(OfficialScheduleFact(i+1, 1, 7, day,
                     service_hours_override=4 if hour == 4 else None)
                     for i,(day,hour) in enumerate(zip(dates,hours,strict=True)))
    source = LeaveSubstitutionFacts(plan, official, False)
    intent = LeaveSubstitutionBatchIntent(1, (
        LeaveSubstitutionItem(len(dates), dates[-1], LeaveResolutionType.SUBSTITUTE, 8),
    ))
    scheduling = build_leave_substitution_candidate(source, intent).scheduling
    terms = OrderTerms(dates[0], 4, 13, MoneyNTD(0), ServiceTimeTerms(None,None,None),
                       service_day_quotas=quotas)
    original = (ExistingStaffObligationTermsFact("original-obligation", 1, 7,
        StaffObligationKind.SERVICE_PAY, StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(13120), MoneyNTD(13120-paid), MoneyNTD(paid), True, dates[-1]),) if paid else ()
    payroll = PayrollTermsSourceFacts("synthetic-handover", 1,
        (SourceAssignmentPayrollTerms(1,7,"synthetic-policy",PayrollPolicyKind.CITIZEN),),
        original, dates[-1], ordered_pricing_plans=plans, pricing_entitlement=GENERAL)
    finance = ClientFinanceTermsSourceFacts("synthetic-handover", 1,
        ClientPaymentTerms(0, MoneyNTD(350), dates[0], dates[0], dates[-1]), (), (),
        pricing=GENERAL, identity_status="一般市民", ordered_pricing_plans=plans)
    owners = SimpleNamespace(assignment_plan=plan, order_terms=terms, payroll=payroll,
        client_finance=finance, accounting_frozen=False, first_schedule_adjusted_days=())
    after_payroll = build_payroll_handover_impact(payroll, scheduling, terms, "synthetic-handover")
    finance_impact = build_client_finance_assignment_impact(owners, scheduling)
    accounting = build_handover_accounting(owners, scheduling,
        SimpleNamespace(blockers=after_payroll.blockers, payload=after_payroll),
        finance_impact, official_schedules=official)
    assert accounting is not None
    assert sum(item.actual_hours for item in after_payroll.payroll.assignments) == 42
    person = {item.staff_id:item for item in accounting.staff}
    assert person[7].before.salary_ntd == 26*320 + 16*300
    assert person[7].after.salary_ntd == 26*320 + 12*300
    assert person[8].after.salary_ntd == 4*300
    assert sum(item.before.salary_ntd for item in accounting.staff) == sum(item.after.salary_ntd for item in accounting.staff)
    assert accounting.client.after_ntd == 26*350 + 12*300 + 4*350
    if paid:
        assert payroll.existing_obligations == original
        assert person[7].paid_net_ntd == paid
        assert person[7].recovery_increase_ntd == 1200
        assert person[8].payable_after_ntd == 1200


def test_financial_source_split_below_cap_does_not_double_funding_or_rewrite_paid_cash():
    from domains.orders.financial_service_slices import FinancialServiceSlice
    from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
    from subsystems.payroll.terms_impact import (
        ExistingStaffObligationTermsFact, PayrollTermsImpactFacts, SourceAssignmentPayrollTerms,
        StaffObligationKind, StaffObligationDirection, PayrollTermsActionKind,
        build_payroll_terms_impact_candidate,
    )

    a, b = _days(2)
    c = b + timedelta(days=1)
    # Different covered/excess rates expose any accidental cap reset. The B
    # source is 8h with a 4h daily cap; original payable is independent of
    # the extra physical day and of which payee receives the second slice.
    policy = CasePricingTerms("一般市民", IdentityRule.CITIZEN, D(40),
        HourlyRates(300, 350), HourlyRates(275, 320), daily_subsidy_hours=D(4))
    plans = _plans(1, 13, 1, 8, policy)
    slices = (
        FinancialServiceSlice("assignment:1", a, D(13), D(0), D(13), a, 7, "after:7", 7, False, 7),
        FinancialServiceSlice("assignment:1", b, D(8), D(0), D(4), b, 7, "after:7", 7, False, 7),
        FinancialServiceSlice("assignment:1", b, D(8), D(4), D(4), c, 8, "after:8", 8, True, 7),
    )
    owner_facts = (OfficialAssignmentServiceFacts("after:7", 7, (a,b)),
                   OfficialAssignmentServiceFacts("after:8", 8, (c,)))
    rates = tuple(rate_snapshot(f.assignment_identity,"synthetic-policy",PayrollPolicyKind.CITIZEN)
                  for f in owner_facts)
    terms = PayrollTerms(2, D(13), MoneyNTD(0), plans, policy, financial_service_slices=slices)
    payroll = build_case_payroll_candidate(owner_facts, rates, terms)
    staff7, staff8 = payroll.assignments
    assert (staff7.actual_hours,staff8.actual_hours) == (17,4)
    assert (staff7.covered_salary,staff7.excess_salary) == (1100,4160)
    assert (staff8.covered_salary,staff8.excess_salary) == (0,2560)
    assert (staff7.double_pay_hours,staff8.double_pay_hours) == (0,4)
    assert payroll.total_payable == MoneyNTD(7820)
    from domains.client_finance.ordered_service_pricing import allocate_financial_service_slices
    original_rows, pieces = allocate_financial_service_slices(plans,slices,policy)
    claim = project_ordered_subsidy(original_rows)
    assert [(piece.plan_index,piece.covered_hours,piece.excess_hours) for _,piece in pieces] == [
        (0,0,13),(1,4,0),(1,0,4),
    ]
    assert original_rows[1].covered_hours == 4
    assert (claim.covered_hours,claim.amount_ntd) == (4,1100)
    # Direct owner ledger impact, with the full cash amount already paid.
    # A new legal payable/correction is permitted, rewriting paid history is not.
    generation = SchedulingGenerationCandidate("synthetic-slice", 2, 1, 2, (), (
        AssignmentCandidate("after:7",1,7,1,a,b,(a,b),17,(1,),
            service_hours_overrides=((b,4),)),
        AssignmentCandidate("after:8",2,8,2,c,c,(c,),4,(2,),
            service_hours_overrides=((c,4),))), ())
    root = ExistingStaffObligationTermsFact("frozen-root",1,7,
        StaffObligationKind.SERVICE_PAY,StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(7820),MoneyNTD(0),MoneyNTD(7820),True,c)
    source = (
        SourceAssignmentPayrollTerms(1,7,"synthetic-policy",PayrollPolicyKind.CITIZEN),
        SourceAssignmentPayrollTerms(2,8,"synthetic-policy",PayrollPolicyKind.CITIZEN),
    )
    impact_facts = PayrollTermsImpactFacts("synthetic-slice",1,generation,terms,source,(root,),c)
    impact = build_payroll_terms_impact_candidate(impact_facts,"synthetic-slice-transfer")
    assert not impact.blockers
    assert impact.payroll.total_payable == MoneyNTD(7820)
    (settlement,) = impact.frozen_settlements
    assert settlement.obligation_identity == root.obligation_identity
    assert settlement.previous_entitlement == settlement.paid_net_amount == MoneyNTD(7820)
    assert settlement.revised_entitlement == MoneyNTD(5260)
    assert settlement.recovery_increase == MoneyNTD(2560)
    assert impact_facts.existing_obligations == (root,)
    assert sum(a.amount.amount for a in impact.actions
               if a.action is PayrollTermsActionKind.ESTABLISH and a.staff_id == 8) == 2560

    # Exercise the public client/Payroll source propagation, not only their
    # direct calculation builders. Persisted source slice readers are upstream.
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from domains.client_finance.obligation_planning import (
        ClientFinanceTermsSourceFacts, ExistingClientStageObligation,
        build_client_finance_terms_impact,
    )
    from subsystems.payroll.terms_impact import PayrollTermsSourceFacts, build_payroll_handover_impact
    order_terms = OrderTerms(a, 2, 13, MoneyNTD(0),ServiceTimeTerms(None,None,None),
                            service_day_quotas=tuple(plan.quota for plan in plans))
    source_payroll = PayrollTermsSourceFacts("synthetic-slice",1,source,(root,),c,
        ordered_pricing_plans=plans,pricing_entitlement=policy,financial_service_slices=slices)
    owner_impact = build_payroll_handover_impact(source_payroll,generation,order_terms,"synthetic-slice-transfer")
    assert owner_impact.frozen_settlements == impact.frozen_settlements
    assert owner_impact.payroll.total_payable == MoneyNTD(7820)
    source_client = ClientFinanceTermsSourceFacts("synthetic-slice",1,
        ClientPaymentTerms(0,MoneyNTD(350),a,a,c),(),(),
        pricing=policy,identity_status="一般市民",ordered_pricing_plans=plans,
        financial_service_slices=slices)
    client = build_client_finance_terms_impact(source_client,order_terms,generation,"synthetic-slice-client")
    assert not client.blockers
    assert sum(stage.amount.amount for stage in client.stage_plans) == 8550
    paid_stages = tuple(ExistingClientStageObligation(f"paid-stage:{stage.payment_stage.value}",
        stage.payment_stage,stage.amount,stage.amount,stage.due_date,True)
        for stage in client.stage_plans)
    paid_source = replace(source_client,existing_obligations=paid_stages)
    paid_client = build_client_finance_terms_impact(paid_source,order_terms,generation,"synthetic-slice-client")
    assert not paid_client.blockers
    assert all(action.action.value == "unchanged" and action.direction_amount_ntd == 0
               for action in paid_client.actions)
    assert paid_source.existing_obligations == paid_stages

    # Reject unverifiable source quantity, coverage, or payee mappings instead
    # of inferring a slice from the physical owner or calendar day count.
    for altered, code in (
        (slices[:-1], "financial_service_slice_source_coverage"),
        ((*slices[:2],replace(slices[2],offset=D(0))), "financial_service_slice_source_coverage"),
        ((*slices[:2],replace(slices[2],source_staff_id=8)), "financial_service_slice_source_conflict"),
        ((*slices[:2],replace(slices[2],payee_assignment_identity="other-payee")), "official_service_ownership_conflict"),
    ):
        with pytest.raises(ValueError,match=code):
            build_case_payroll_candidate(owner_facts,rates,replace(terms,financial_service_slices=altered))
