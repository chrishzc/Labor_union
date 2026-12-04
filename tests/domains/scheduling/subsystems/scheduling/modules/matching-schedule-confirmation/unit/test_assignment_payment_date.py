from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from domains.orders.terms import OrderTerms, ServiceTimeTerms
from domains.payroll.calculation import PayrollPolicyKind
from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
from shared_kernel.money import MoneyNTD
from subsystems.payroll.terms_impact import CasePayrollPolicyTerms, PayrollTermsSourceFacts
from subsystems.scheduling.assignment_plan_impacts import (
    _staff_payment_due_date,
    build_payroll_assignment_impact,
)


def _inputs(identity, payable, *, hours=8, floor=0, existing=None):
    days = (date(2026, 12, 30), date(2027, 1, 2))
    scheduling = SchedulingGenerationCandidate(
        'CASE-DATE', 1, 0, 1, (),
        (AssignmentCandidate('segment-1', None, 1, 1, days[0], days[-1], days, hours * 2),), (),
    )
    facts = SimpleNamespace(
        payroll=PayrollTermsSourceFacts(
            'CASE-DATE', 0, (), (), existing,
            CasePayrollPolicyTerms('approved-rates-v1', PayrollPolicyKind.CITIZEN),
        ),
        client_finance=SimpleNamespace(identity_status=identity, pricing=None),
        order_terms=OrderTerms(days[0], 2, hours, MoneyNTD(floor), ServiceTimeTerms(None, None, None)),
    )
    finance = SimpleNamespace(payload=SimpleNamespace(
        stage_plans=(SimpleNamespace(amount=MoneyNTD(payable)),),
    ))
    return facts, scheduling, finance


@pytest.mark.parametrize('identity,payable,hours,floor,expected', [
    ('一般市民', 4800, 8, 0, date(2027, 2, 15)),
    ('社福', 0, 8, 0, date(2027, 3, 15)),
    ('補助市民', 1000, 8, 1000, date(2027, 3, 15)),
    ('補助市民', 2400, 80, 0, date(2027, 2, 15)),
])
def test_first_assignment_forms_payment_date_before_service_starts(identity, payable, hours, floor, expected):
    facts, scheduling, finance = _inputs(identity, payable, hours=hours, floor=floor)
    assert _staff_payment_due_date(facts, scheduling, finance) == expected
    # Payroll receives that date in its formal obligation candidate, before completion.
    if hours == 8:
        impact = build_payroll_assignment_impact(facts, scheduling, finance)
        assert impact.payload.actions
        assert all(action.due_date == expected for action in impact.payload.actions)


@pytest.mark.parametrize('identity,payable,expected', [
    ('一般市民', 4800, date(2027, 2, 15)),
    ('社福', 0, date(2027, 3, 15)),
])
def test_new_formal_schedule_recomputes_the_projected_payment_date(identity, payable, expected):
    facts, scheduling, finance = _inputs(identity, payable, existing=date(2026, 11, 15))

    assert _staff_payment_due_date(facts, scheduling, finance) == expected
    impact = build_payroll_assignment_impact(facts, scheduling, finance)
    assert impact.payload.actions
    assert all(action.due_date == expected for action in impact.payload.actions)


def test_schedule_repricing_preserves_an_already_paid_obligation():
    from subsystems.payroll.terms_impact import (
        ExistingStaffObligationTermsFact, SourceAssignmentPayrollTerms,
        StaffObligationDirection, StaffObligationKind,
    )

    existing_date = date(2026, 11, 15)
    facts, scheduling, finance = _inputs('一般市民', 4800, existing=existing_date)
    paid = ExistingStaffObligationTermsFact(
        'paid-original', 1, 1, StaffObligationKind.SERVICE_PAY,
        StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(4800), MoneyNTD(0),
        MoneyNTD(4800), True, existing_date,
    )
    facts.payroll = replace(
        facts.payroll, existing_obligations=(paid,),
        source_terms=(SourceAssignmentPayrollTerms(1, 1, 'approved-rates-v1', PayrollPolicyKind.CITIZEN),),
    )
    scheduling = replace(scheduling, assignments=(replace(scheduling.assignments[0], source_assignment_id=1),))

    assert _staff_payment_due_date(facts, scheduling, finance) == date(2027, 2, 15)
    impact = build_payroll_assignment_impact(facts, scheduling, finance)
    assert not impact.payload.actions
    settlement, = impact.payload.frozen_settlements
    assert (settlement.obligation_identity, settlement.paid_net_amount, settlement.correction_identity) == (
        'paid-original', MoneyNTD(4800), None,
    )
    assert facts.payroll.existing_obligations[0].due_date == existing_date


def test_candidate_without_formal_service_dates_leaves_existing_projection_unchanged():
    existing = date(2026, 11, 15)
    facts, scheduling, finance = _inputs('一般市民', 4800, existing=existing)

    assert _staff_payment_due_date(facts, replace(scheduling, assignments=()), finance) == existing


@pytest.mark.parametrize('identity,limit,hours,payable,expected', [
    ('原住民', 16, 8, 0, date(2027, 3, 15)),
    ('補助市民', 200, 80, 0, date(2027, 3, 15)),
    ('原住民', 8, 8, 1000, date(2027, 2, 15)),
])
def test_first_payment_date_uses_the_cases_formal_subsidy_limit(identity, limit, hours, payable, expected):
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule

    facts, scheduling, finance = _inputs(identity, payable, hours=hours)
    facts.client_finance.pricing = CasePricingTerms(
        identity, IdentityRule.SOCIAL, Decimal(limit), HourlyRates(350, 350), HourlyRates(350, 350),
    )

    assert _staff_payment_due_date(facts, scheduling, finance) == expected


def test_zero_client_amount_without_formal_full_subsidy_does_not_invent_payment_date():
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule

    facts, scheduling, finance = _inputs('原住民', 0)
    facts.client_finance.pricing = CasePricingTerms(
        '原住民', IdentityRule.SOCIAL, Decimal(8), HourlyRates(350, 350), HourlyRates(350, 350),
    )

    with pytest.raises(ValueError, match='zero client payable requires a full subsidy order'):
        _staff_payment_due_date(facts, scheduling, finance)


def test_no_assignment_does_not_invent_payment_date():
    facts, scheduling, finance = _inputs('一般市民', 4800)
    assert _staff_payment_due_date(facts, replace(scheduling, assignments=()), finance) is None


def test_existing_assignment_save_aligns_order_and_finance_to_first_workday():
    from datetime import datetime, time

    from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts, ClientPaymentTerms
    from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
    from domains.scheduling.assignment_plan import EffectiveAssignmentFact
    from shared_kernel.clock import TAIPEI_TIME_ZONE
    from subsystems.scheduling.assignment_plan_impacts import (
        build_client_finance_assignment_impact,
        build_orders_assignment_impact,
    )
    from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanWorkflowFacts

    inputs, scheduling, _ = _inputs('一般市民', 4800)
    previous_start = date(2026, 12, 29)
    first_workday = date(2026, 12, 30)
    existing = EffectiveAssignmentFact(
        1, 1, 1, previous_start, date(2027, 1, 2), (first_workday, date(2027, 1, 2)),
    )
    terms = ClientPaymentTerms(1, MoneyNTD(300), date(2026, 12, 20), previous_start, None)
    facts = AssignmentPlanWorkflowFacts(
        SimpleNamespace(current_waiting_lock_ids=(), effective_assignments=(existing,), order_version=7, office_schedule=False,
                        automatic_first_schedule=False),
        replace(inputs.order_terms, service_time=ServiceTimeTerms(time(9), time(17), 0)),
        ClientFinanceTermsSourceFacts(
            'CASE-DATE', 0, terms, (), (),
            identity_status=inputs.client_finance.identity_status,
            effective_start_date=previous_start,
        ),
        inputs.payroll,
        OrderLifecycleRootFacts('CASE-DATE', OrderLifecycleStatus.ESTABLISHED, True, previous_start, True, False, False),
    )

    finance = build_client_finance_assignment_impact(facts, scheduling)
    orders = build_orders_assignment_impact(facts, scheduling, finance, datetime(2027, 1, 3, tzinfo=TAIPEI_TIME_ZONE))

    assert finance.payload.payment_terms.first_payment_due_date == first_workday
    assert orders.payload.actual_start_date == first_workday


@pytest.mark.parametrize('payment_terms_changed,expected_blockers', [
    (False, ()),
    (True, ('waiting_lock_conversion.deposit_required',)),
])
def test_formal_assignment_preserves_only_current_unpaid_override(
    payment_terms_changed, expected_blockers,
):
    from datetime import datetime, time
    from shared_kernel.clock import TAIPEI_TIME_ZONE
    from shared_kernel.fingerprints import fingerprint_payload
    from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
    from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts, ClientPaymentTerms, ClientSettlementProjection
    from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanWorkflowFacts
    from subsystems.scheduling.assignment_plan_impacts import build_orders_assignment_impact

    inputs, scheduling, finance = _inputs('一般市民', 4800, existing=date(2027, 2, 15))
    terms = ClientPaymentTerms(2, MoneyNTD(300), date(2026, 12, 20), date(2026, 12, 30), None)
    source = ClientFinanceTermsSourceFacts('CASE-DATE', 0, terms, (), (), deposit_gate_override_active=True)
    roots = OrderLifecycleRootFacts('CASE-DATE', OrderLifecycleStatus.ESTABLISHED,
                                    True, date(2026, 12, 30), True, False, False,
                                    deposit_gate_override_active=True)
    facts = AssignmentPlanWorkflowFacts(
        SimpleNamespace(current_waiting_lock_ids=(1,), effective_assignments=(), order_version=7, office_schedule=False,
                        automatic_first_schedule=False),
        replace(inputs.order_terms, service_time=ServiceTimeTerms(time(9), time(17), 0)),
        source, inputs.payroll, roots,
    )
    settlement = ClientSettlementProjection(False, False, fingerprint_payload({'test': 'unpaid'}))
    finance.payload.settlement = settlement
    finance.payload.payment_terms = replace(terms, client_hourly_rate=MoneyNTD(350)) if payment_terms_changed else terms
    impact = build_orders_assignment_impact(facts, scheduling, finance, datetime(2027, 1, 3, tzinfo=TAIPEI_TIME_ZONE))
    assert impact.blockers == expected_blockers
    expected_status = OrderLifecycleStatus.DISCUSSION if payment_terms_changed else OrderLifecycleStatus.IN_SERVICE
    assert impact.payload.lifecycle.after_status is expected_status
    assert settlement.deposit_settled is False
