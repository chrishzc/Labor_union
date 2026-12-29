"""Explicit chronological hours must conserve the bound service-plan quotas."""
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from domains.client_finance.obligation_planning import (
    ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
    build_client_finance_terms_candidate,
)
from domains.client_finance.ordered_service_pricing import (
    EffectivePricingDay, ServicePricingPlan, allocate_ordered_pricing_days,
)
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.government_subsidy.ordered_service_projection import project_ordered_subsidy
from domains.payroll.calculation import (
    OfficialAssignmentServiceFacts, PayrollPolicyKind, PayrollTerms,
    build_case_payroll_candidate, rate_snapshot,
)
from shared_kernel.money import MoneyNTD

SELF = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, D(0), HourlyRates(0, 350), HourlyRates(0, 320))
GENERAL = CasePricingTerms("一般市民", IdentityRule.CITIZEN, D(40), HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=D(4))
SOCIAL = CasePricingTerms("補助市民", IdentityRule.SOCIAL, D(120), HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=D(4))


def _scenario(operation, reverse):
    if operation == "split":
        base, policy = D(8), SOCIAL
        self_hours = [D(4), D(4)] + [base] * 9
    else:
        base, policy = D(4), GENERAL
        self_hours = [D(8)] + [base] * 8
    plans = (ServicePricingPlan(10, base, SELF), ServicePricingPlan(10, base, policy))
    groups = ((self_hours, SELF), ([base] * 10, policy))
    if reverse:
        plans, groups = plans[::-1], groups[::-1]
    hours = tuple(h for group, _ in groups for h in group)
    dates = tuple(date(2027, 1, 4)+timedelta(days=i) for i in range(len(hours)))
    expected_indexes = tuple(i for i, (group, _) in enumerate(groups) for _ in group)
    return plans, groups, dates, hours, expected_indexes, base, policy


@pytest.mark.parametrize("operation,reverse,shortening", [
    ("split", False, False), ("split", True, False), ("merge", False, False),
    ("merge", True, False), ("merge", False, True),
])
@pytest.mark.parametrize("owner", ["allocation", "client", "payroll"])
def test_adjusted_physical_days_use_hour_quota(operation, reverse, shortening, owner):
    plans, groups, dates, hours, indexes, base, policy = _scenario(operation, reverse)
    if owner == "allocation":
        rows = allocate_ordered_pricing_days(plans, tuple(EffectivePricingDay(day, amount)
            for day, amount in zip(dates, hours, strict=True)), policy, confirmed_shortening=shortening)
        assert tuple(row.plan_index for row in rows) == indexes
        assert project_ordered_subsidy(rows).covered_hours == 40
        assert sum(row.hours for row in rows) == base * 20
    elif owner == "client":
        facts = ClientFinanceTermsFacts(
            "SYNTH-CROSS-QUOTA", 0, base, MoneyNTD(0), tuple(
                ClientChargeDay(day, False, service_hours=amount if amount != base else None)
                for day, amount in zip(dates, hours, strict=True)
            ),
            ClientPaymentTerms(0, MoneyNTD(300), dates[0], dates[0], dates[-1]), (),
            identity_status=policy.identity_name, pricing=policy, ordered_pricing_plans=plans,
            confirmed_plan_shortening=shortening,
        )
        candidate = build_client_finance_terms_candidate(facts, "synthetic-adjustment")
        assert facts.total_charge_hours == 20 * base
        assert tuple(row.plan_index for row in facts.ordered_allocations) == indexes
        assert project_ordered_subsidy(facts.ordered_allocations).covered_hours == 40
        assert sum(stage.amount.amount for stage in candidate.stage_plans) == (20 * base - 40) * 350 + (0 if policy is SOCIAL else 12000)
    else:
        cut = 7
        facts = tuple(OfficialAssignmentServiceFacts(
            f"assignment:{i+1}", i+1, dates[start:end],
            service_hours_overrides=tuple((day, int(h)) for day, h in zip(dates[start:end], hours[start:end], strict=True) if h != base),
        ) for i, (start, end) in enumerate(((0, cut), (cut, len(dates)))))
        rates = tuple(rate_snapshot(item.assignment_identity, "test-policy", PayrollPolicyKind.CITIZEN)
                      for item in facts)
        candidate = build_case_payroll_candidate(facts, rates, PayrollTerms(20, base, MoneyNTD(0), plans, policy, shortening))
        assert sum(item.actual_hours for item in candidate.assignments) == base * 20
        assert sum(item.covered_salary for item in candidate.assignments) == 12000
        assert sum(item.excess_salary for item in candidate.assignments) == (20 * base - 40) * 320


def test_explicit_hour_basis_rejects_boundary_and_unconfirmed_shortening():
    from domains.orders.service_day_quota import assign_service_day_quotas_by_hours

    quotas = (ServicePricingPlan(2, D(4), SELF).quota, ServicePricingPlan(2, D(4), GENERAL).quota)
    first = date(2027, 1, 4)
    dates = tuple(first + timedelta(days=i) for i in range(3))
    with pytest.raises(ValueError, match="pricing_service_plan_boundary_split_not_allowed"):
        assign_service_day_quotas_by_hours(quotas, tuple(zip(dates, (D(6), D(6), D(4)))))
    with pytest.raises(ValueError, match="pricing_service_plan_hours_mismatch"):
        assign_service_day_quotas_by_hours(quotas, tuple(zip(dates, (D(8), D(4), D(2)))))
    rows = assign_service_day_quotas_by_hours(quotas, tuple(zip(dates, (D(8), D(4), D(2)))), confirmed_shortening=True)
    assert tuple(row.quota_index for row in rows) == (0, 1, 1)
    assert sum(row.nominal_hours for row in rows) == 14


def test_same_count_explicit_adjustment_does_not_reassign_legacy_ordinary_override():
    plans = (ServicePricingPlan(2, D(4), SELF), ServicePricingPlan(2, D(4), GENERAL))
    dates = tuple(date(2027, 1, 4) + timedelta(days=i) for i in range(4))
    days = tuple(EffectivePricingDay(day, amount)
                 for day, amount in zip(dates, (D(8), D(4), D(2), D(2))))
    old = allocate_ordered_pricing_days(plans, days, GENERAL)
    new = allocate_ordered_pricing_days(plans, days, GENERAL, allocate_by_hours=True)
    assert tuple(row.plan_index for row in old) == (0, 0, 1, 1)
    assert tuple(row.plan_index for row in new) == (0, 1, 1, 1)
    assert project_ordered_subsidy(old).covered_hours == 4
    assert project_ordered_subsidy(new).covered_hours == 8


def test_financial_split_pays_each_slice_once_without_resetting_daily_cap():
    from domains.orders.financial_service_slices import FinancialServiceSlice

    a, b, c = (date(2027, 1, 4) + timedelta(days=i) for i in range(3))
    plans = (ServicePricingPlan(1, D(13), SELF), ServicePricingPlan(1, D(8), GENERAL))
    slices = (
        FinancialServiceSlice("assignment:1", a, D(13), D(0), D(13), a, 1, "assignment:1", 1, False, 1),
        FinancialServiceSlice("assignment:1", b, D(8), D(0), D(4), b, 1, "assignment:1", 1, True, 1),
        FinancialServiceSlice("assignment:1", b, D(8), D(4), D(4), c, 2, "assignment:2", 2, False, 1),
    )
    facts = (OfficialAssignmentServiceFacts("assignment:1", 1, (a, b)),
             OfficialAssignmentServiceFacts("assignment:2", 2, (c,)))
    rates = tuple(rate_snapshot(f.assignment_identity, "synthetic", PayrollPolicyKind.CITIZEN) for f in facts)
    terms = PayrollTerms(2, D(13), MoneyNTD(0), plans, GENERAL, financial_service_slices=slices)
    candidate = build_case_payroll_candidate(facts, rates, terms)
    original, substitute = candidate.assignments
    assert original.actual_hours == 17
    assert original.covered_salary == 2400
    assert original.excess_salary == 4160
    assert substitute.actual_hours == 4
    assert substitute.covered_salary == 0
    assert substitute.excess_salary == 1280
    assert candidate.total_payable == MoneyNTD(7840)
    with pytest.raises(ValueError, match="official_service_ownership_conflict"):
        build_case_payroll_candidate(facts[:1], rates[:1], terms)
    from dataclasses import replace
    with pytest.raises(ValueError, match="financial_service_slice_source_coverage"):
        build_case_payroll_candidate(facts, rates, replace(terms, financial_service_slices=slices[:-1]))


def test_terms_source_slices_keep_client_and_payroll_financial_bases_in_sync():
    from domains.client_finance.obligation_planning import (
        ClientFinanceTermsSourceFacts, _terms_facts_from_service_dates, _daily_charges,
    )
    from domains.orders.financial_service_slices import FinancialServiceSlice
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from subsystems.payroll.terms_impact import PayrollTermsSourceFacts, _payroll_terms

    a, b, c = (date(2027, 1, 4) + timedelta(days=i) for i in range(3))
    plans = (ServicePricingPlan(1, D(13), SELF), ServicePricingPlan(1, D(8), GENERAL))
    slices = (
        FinancialServiceSlice("assignment:1", a, D(13), D(0), D(13), a, 1, "assignment:1", 1, False, 1),
        FinancialServiceSlice("assignment:1", b, D(8), D(0), D(4), b, 1, "assignment:1", 1, True, 1),
        FinancialServiceSlice("assignment:1", b, D(8), D(4), D(4), c, 2, "assignment:2", 2, False, 1),
    )
    order = OrderTerms(a, 2, 13, MoneyNTD(0), ServiceTimeTerms(None, None, None),
                       service_day_quotas=tuple(plan.quota for plan in plans))
    source = ClientFinanceTermsSourceFacts("SYNTH-CROSS", 0, ClientPaymentTerms(0, MoneyNTD(300), a, a, c), (), (),
        identity_status=GENERAL.identity_name, pricing=GENERAL, ordered_pricing_plans=plans,
        allocate_by_hours=False, financial_service_slices=slices)
    facts = _terms_facts_from_service_dates(source, order, (a, b, c), overrides={b: D(4), c: D(4)})
    assert facts.total_charge_hours == 21
    assert tuple(day.service_date for day in facts.charge_days) == (a, b)
    assert project_ordered_subsidy(facts.ordered_allocations).covered_hours == 4
    assert _daily_charges(facts) == {a: MoneyNTD(4550), b: MoneyNTD(3800)}
    payroll = _payroll_terms(order, PayrollTermsSourceFacts("SYNTH-CROSS", 0, (), (), None,
        ordered_pricing_plans=plans, pricing_entitlement=GENERAL,
        allocate_by_hours=False, financial_service_slices=slices))
    assert payroll.financial_service_slices == slices
    assert payroll.allocate_by_hours is False
