"""Ordered plans use the existing financial date owner and subsidy allocator."""
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.orders.terms import OrderTerms, ServiceTimeTerms
from domains.payroll.calculation import (
    OfficialAssignmentServiceFacts, PayrollPolicyKind, PayrollTerms,
    build_case_payroll_candidate, rate_snapshot,
)
from domains.payroll.installments import payroll_installments
from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
from shared_kernel.money import MoneyNTD
from subsystems.payroll.terms_impact import (
    ExistingStaffObligationTermsFact, PayrollTermsActionKind, PayrollTermsSourceFacts,
    SourceAssignmentPayrollTerms, StaffObligationDirection, StaffObligationKind,
    build_payroll_early_end_impact, build_payroll_terms_impact,
)

SELF = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), HourlyRates(0, 350), HourlyRates(0, 320))
SOCIAL = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120), HourlyRates(300, 350), HourlyRates(300, 300),
                          daily_subsidy_hours=Decimal(8))
DATES = tuple(date(2027, 1, 2) + timedelta(days=i) for i in (0, 1, 3, 4, 5, 6, 7))


def _plans(reverse):
    plans = (ServicePricingPlan(3, Decimal(24), SELF), ServicePricingPlan(4, Decimal(8), SOCIAL))
    return tuple(reversed(plans)) if reverse else plans


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("multi", [False, True])
def test_ordered_payroll_prices_both_plans_once_by_financial_dates(reverse, multi):
    plans = _plans(reverse)
    a_days, b_days = DATES[:plans[0].service_days], DATES[plans[0].service_days:]
    subsidy_dates = a_days if reverse else b_days
    holiday = subsidy_dates[-1]
    # The second chronological caregiver has the lower identity.
    if multi:
        facts = (
            OfficialAssignmentServiceFacts("assignment:10", 2, b_days,
                double_pay_dates=(holiday,) if holiday in b_days else ()),
            OfficialAssignmentServiceFacts("assignment:20", 1, a_days,
                double_pay_dates=(holiday,) if holiday in a_days else ()),
        )
    else:
        facts = (OfficialAssignmentServiceFacts("assignment:10", 2, DATES, (holiday,)),)
    rates = tuple(rate_snapshot(row.assignment_identity, "policy", PayrollPolicyKind.CITIZEN) for row in facts)
    result = build_case_payroll_candidate(facts, rates, PayrollTerms(
        7, 24, MoneyNTD(0), plans, SOCIAL,
    ))
    assert result.total_payable.amount == 72 * 320 + 32 * 300 + 8 * 300
    assert sum(item.actual_hours for item in result.assignments) == 104
    assert sum(item.double_pay_hours for item in result.assignments) == 8
    assert sum(item.covered_salary for item in result.assignments) == 40 * 300
    assert sum(item.excess_salary for item in result.assignments) == 72 * 320
    installments = [part for item in result.assignments for part in payroll_installments(item, DATES[-1])]
    assert sum(p.amount for p in installments if p.funding_kind == "subsidy") == 32 * 300
    assert sum(p.amount for p in installments if p.funding_kind == "client") == 72 * 320 + 8 * 300
    if multi:
        expected = {1: 32 * 300 + 8 * 300 if reverse else 72 * 320,
                    2: 72 * 320 if reverse else 32 * 300 + 8 * 300}
        assert {row.staff_id: row.total_payable.amount for row in result.assignments} == expected


def test_ordered_payroll_shortening_requires_explicit_basis():
    plans = _plans(False)
    terms = PayrollTerms(7, 24, MoneyNTD(700), plans, SOCIAL)
    fact = OfficialAssignmentServiceFacts("a", 1, DATES[:4])
    rates = (rate_snapshot("a", "policy", PayrollPolicyKind.CITIZEN),)
    with pytest.raises(ValueError, match="pricing_service_plan_days_mismatch"):
        build_case_payroll_candidate((fact,), rates, terms)
    actual = build_case_payroll_candidate((fact,), rates, replace(terms, confirmed_plan_shortening=True))
    assert actual.total_payable.amount == 72 * 320 + 8*300 + 400
    assert actual.earned_floor_fee.amount == 400


def test_ordered_holiday_half_hour_split_rounds_only_premium_and_preserves_total():
    odd = replace(SOCIAL, client=HourlyRates(275, 275), payroll=HourlyRates(275, 275))
    plans = (
        ServicePricingPlan(14, Decimal(8), odd), ServicePricingPlan(1, Decimal("7.5"), odd),
        ServicePricingPlan(1, Decimal(8), odd), ServicePricingPlan(1, Decimal(".5"), odd),
    )
    dates = tuple(date(2027, 1, 1) + timedelta(days=i) for i in range(17))
    facts = (OfficialAssignmentServiceFacts("a", 1, dates, (dates[15],)),)
    rates = (rate_snapshot("a", "policy", PayrollPolicyKind.SUBSIDIZED_CITIZEN),)
    assignment = build_case_payroll_candidate(facts, rates, PayrollTerms(
        17, 8, MoneyNTD(0), plans, odd,
    )).assignments[0]
    assert assignment.service_salary.amount == 128 * 275 + 8 * 275
    assert assignment.covered_holiday_salary == 138
    assert assignment.covered_salary == 120 * 275 + 138
    assert assignment.excess_salary == 8 * 275 + (2200 - 138)
    assert assignment.covered_salary + assignment.excess_salary == assignment.total_payable.amount


def test_ordered_terms_application_rebuilds_unpaid_but_preserves_protected_root():
    plans = _plans(False)
    terms = OrderTerms(DATES[0], 7, 24, MoneyNTD(0), ServiceTimeTerms(None,None,None),
                       service_day_quotas=tuple(p.quota for p in plans))
    def obligation(identity, source, staff, paid):
        amount = MoneyNTD(10000)
        return ExistingStaffObligationTermsFact(identity, source, staff, StaffObligationKind.SERVICE_PAY,
            StaffObligationDirection.PAYABLE_TO_STAFF, amount, MoneyNTD(0) if paid else amount,
            amount if paid else MoneyNTD(0), paid, date(2027,2,15))
    source = PayrollTermsSourceFacts("fixture-ordered", 1, (
        SourceAssignmentPayrollTerms(1, 1, "policy", PayrollPolicyKind.CITIZEN),
        SourceAssignmentPayrollTerms(2, 2, "policy", PayrollPolicyKind.CITIZEN),
    ), (obligation("a", 1, 1, True), obligation("b", 2, 2, False)), date(2027,2,15),
       ordered_pricing_plans=plans, pricing_entitlement=SOCIAL)
    scheduling = SchedulingGenerationCandidate("fixture-ordered", 2, 1, 2, (1,2), (
        AssignmentCandidate("a1",1,1,1,DATES[0],DATES[2],DATES[:3],72),
        AssignmentCandidate("a2",2,2,2,DATES[3],DATES[-1],DATES[3:],32),
    ), ())
    result = build_payroll_early_end_impact(source, scheduling, terms, "ordered-1")
    assert result.early_end_protected_assignment_keys == frozenset(("a1",))
    assert tuple(x.action for x in result.actions) == (
        PayrollTermsActionKind.CLOSE_UNPAID, PayrollTermsActionKind.ESTABLISH,
    )
    assert result.actions[-1].amount.amount == 9600
    unprotected = replace(source, existing_obligations=())
    ordinary = build_payroll_terms_impact(unprotected, scheduling, terms, "ordered-2")
    assert [a.amount.amount for a in ordinary.actions] == [23040, 9600]


def test_actual_rebuild_facts_and_preflight_share_ordered_entitlement(monkeypatch):
    from infrastructure.mysql import payroll_rebuild_repository as repo
    from infrastructure.mysql.accounts_payable_preflight_repository import _expected_staff_service_pay_total
    plans = _plans(False)
    root = {"case_no": "fixture-ordered", "aggregate_version": 1, "order_status": "服務中",
            "service_days": 7, "service_hours_per_day": 24, "floor_fee": 0,
            "identity_status": "補助市民", "staff_payment_due_date": None, "actual_end_date": None,
            "ordered_pricing_plans": plans}
    assignments = ({"id": 1, "staff_id": 1}, {"id": 2, "staff_id": 2})
    schedules = tuple({"assignment_id": 1 if i < 3 else 2, "work_date": day,
                       "holiday_hour_segments": (), "service_hours_override": None} for i, day in enumerate(DATES))
    rates = tuple({"assignment_id": i, "policy_version": "policy", "policy_kind": "citizen",
                   "hourly_rate_ntd": 300} for i in (1,2))
    facts = repo._rebuild_facts(root, assignments, schedules, rates, (), (), SOCIAL)
    assert facts.terms.ordered_pricing_plans == plans
    assert facts.staff_payment_due_date == date(2027, 2, 15)
    monkeypatch.setattr(repo.MySqlPayrollRebuildRepository, "load", lambda self, case_no, for_update: facts)
    assert _expected_staff_service_pay_total(object(), "fixture-ordered", "服務中") == 32640


def test_rebuild_load_binds_saved_plan_and_passes_nominal_quota_to_holiday_reader(monkeypatch):
    from contextlib import nullcontext
    from infrastructure.mysql import payroll_rebuild_repository as repo
    from infrastructure.mysql import pricing_configuration_repository as pricing_repo
    from infrastructure.mysql import order_terms_read_model
    from infrastructure.mysql.accounts_payable_preflight_repository import _expected_staff_service_pay_total

    plans = _plans(False)
    root = {"case_no": "fixture-bound", "aggregate_version": 1, "order_status": "服務中",
            "service_days": 7, "service_hours_per_day": 24, "floor_fee": 0, "identity_status": "補助市民",
            "staff_payment_due_date": None, "actual_end_date": None, "effective_generation_id": 3,
            "pricing_override_event_id": 4}
    assignments = ({"id": 1, "staff_id": 1},)
    def read_schedule(cursor, generation_id, owner_rows, count, hours, **kwargs):
        assert generation_id == 3 and owner_rows == assignments and count == 7
        assert kwargs["service_day_quotas"] == tuple(p.quota for p in plans)
        assert kwargs["include_service_hours"] is True
        assert kwargs["confirmed_plan_shortening"] is False
        return tuple({"assignment_id":1, "work_date":day, "holiday_hour_segments":(
            ((Decimal(0), Decimal(8)),) if day == DATES[-1] else ())} for day in DATES)
    monkeypatch.setattr(repo, "_load_root", lambda *args, **kwargs: root)
    monkeypatch.setattr(repo, "_load_assignments", lambda *args: assignments)
    monkeypatch.setattr(repo, "_load_rates", lambda *args: (
        {"assignment_id":1, "policy_version":"policy","policy_kind":"citizen","hourly_rate_ntd":300},))
    monkeypatch.setattr(repo, "_apply_explicit_case_rate", lambda cursor,case_no,rates,lock: rates)
    monkeypatch.setattr(repo, "_load_adjustments", lambda *args: ())
    monkeypatch.setattr(repo, "_load_obligations", lambda *args: ())
    monkeypatch.setattr(pricing_repo, "load_case_ordered_service_plans",
                        lambda cursor, row, **kwargs: plans if row["pricing_override_event_id"] == 4 else ())
    monkeypatch.setattr(pricing_repo, "load_case_pricing", lambda *args, **kwargs: SOCIAL)
    monkeypatch.setattr(pricing_repo, "find_service_shortening_pricing_basis", lambda *args, **kwargs: None)
    monkeypatch.setattr(order_terms_read_model, "is_holiday_pricing_excluded", lambda *args, **kwargs: False)
    monkeypatch.setattr(repo, "load_holiday_priced_service_dates", read_schedule)

    class Connection:
        def cursor(self):
            return nullcontext(object())

    assert _expected_staff_service_pay_total(Connection(), root["case_no"], root["order_status"]) == 35040


def test_ordered_holiday_mixed_payroll_writer_does_not_defer_entire_funding(monkeypatch):
    from infrastructure.mysql import payroll_installments as writer, order_terms_read_model, pricing_configuration_repository
    plans = _plans(False)
    facts = (OfficialAssignmentServiceFacts("assignment:1", 1, DATES, (DATES[-1],)),)
    rates = (rate_snapshot("assignment:1", "policy", PayrollPolicyKind.CITIZEN),)
    payroll = build_case_payroll_candidate(facts, rates, PayrollTerms(7, 24, MoneyNTD(0), plans, SOCIAL))
    order = {"ordered_service_plans": plans, "client_identity_status": "補助市民"}
    assert SOCIAL.is_full_subsidy(Decimal(104)) is True  # old scalar probe would wrongly defer the split
    monkeypatch.setattr(order_terms_read_model, "select_order", lambda *args, **kwargs: order)
    monkeypatch.setattr(pricing_configuration_repository, "load_case_pricing", lambda *args, **kwargs: SOCIAL)
    monkeypatch.setattr(writer, "select_effective_end_date", lambda *args: DATES[-1])
    monkeypatch.setattr(writer, "has_confirmed_payroll_split", lambda *args: False)
    writes = []
    monkeypatch.setattr(writer, "write_complete_staff_funding_projection",
                        lambda cursor, identity, portions, **kwargs: writes.append((identity, portions, kwargs)))
    class Cursor:
        def __init__(self, *, paid=False): self.paid = paid
        def execute(self, sql, params): self.sql = sql
        def fetchall(self):
            return ({"obligation_identity": "fixture-staff-pay", "has_payout": self.paid},)
        def fetchone(self): return None

    writer.persist_payroll_installments(Cursor(), "fixture-ordered", payroll)
    assert len(writes) == 1
    assert writes[0][0] == "fixture-staff-pay"
    assert {row.funding_kind: row.amount for row in writes[0][1]} == {"client": 25440, "subsidy": 9600}
    assert writes[0][2] == {"replace": True, "preserve_off_cycle": True}
    writer.persist_payroll_installments(Cursor(paid=True), "fixture-ordered", payroll)
    assert len(writes) == 1  # paid root isn't rewritten
