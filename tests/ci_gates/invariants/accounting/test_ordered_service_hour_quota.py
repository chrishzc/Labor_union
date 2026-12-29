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
