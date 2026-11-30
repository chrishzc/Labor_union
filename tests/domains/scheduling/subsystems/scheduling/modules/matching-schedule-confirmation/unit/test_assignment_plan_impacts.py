from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from datetime import date, datetime, time
from decimal import Decimal
import pytest

from subsystems.scheduling.assignment_plan_impacts import (
    _assignment_plan_readiness_blockers,
)
from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanWorkflowFacts


def _facts(*, assignments=(), waiting_lock_ids=(), completed=True, service_complete=True, automatic=False):
    return AssignmentPlanWorkflowFacts(
        SimpleNamespace(
            effective_assignments=assignments,
            current_waiting_lock_ids=waiting_lock_ids,
            explicit_service_start_result=False,
            office_schedule=False,
            automatic_first_schedule=automatic,
        ),
        SimpleNamespace(service_time=SimpleNamespace(complete=service_complete)),
        object(),
        object(),
        SimpleNamespace(contract_completed=completed),
    )


def test_assignment_plan_impacts_is_readable_source_without_bytecode_bridge():
    source = Path("subsystems/scheduling/assignment_plan_impacts.py").read_text(encoding="utf-8")
    assert "load_preserved_module" not in source
    assert "_bytecode_bridge" not in source


def test_existing_assignment_without_waiting_lock_has_no_conversion_blocker():
    blockers = _assignment_plan_readiness_blockers(
        _facts(assignments=(object(),)),
        SimpleNamespace(deposit_settled=False),
    )

    assert blockers == ()


def test_first_assignment_requires_waiting_lock_before_domain_impacts():
    blockers = _assignment_plan_readiness_blockers(
        _facts(),
        SimpleNamespace(deposit_settled=True),
    )

    assert blockers == ("assignment_plan_bootstrap.waiting_lock_required",)


def test_waiting_lock_conversion_reports_each_missing_business_root():
    blockers = _assignment_plan_readiness_blockers(
        _facts(waiting_lock_ids=(8,), completed=False, service_complete=False),
        SimpleNamespace(deposit_settled=False),
    )

    assert blockers == (
        "waiting_lock_conversion.contract_required",
        "waiting_lock_conversion.service_time_required",
        "waiting_lock_conversion.deposit_required",
    )


def test_automatic_first_schedule_does_not_require_contract_or_waiting_lock():
    blockers = _assignment_plan_readiness_blockers(
        _facts(completed=False, automatic=True), SimpleNamespace(deposit_settled=False),
    )
    assert blockers == ()


def test_automatic_first_schedule_still_reports_missing_service_time():
    blockers = _assignment_plan_readiness_blockers(
        _facts(completed=False, automatic=True, service_complete=False), SimpleNamespace(deposit_settled=True),
    )
    assert blockers == ('waiting_lock_conversion.service_time_required',)


@pytest.mark.parametrize('identity', ['補助市民', '原住民'])
def test_unsigned_full_subsidy_first_schedule_runs_real_domain_impacts_and_apply(identity):
    from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts, ClientPaymentTerms
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from domains.payroll.calculation import PayrollPolicyKind
    from domains.payroll.tiered_rates import TieredPayrollRate
    from domains.scheduling.assignment_plan import AssignmentPlanFacts, AssignmentPlanIntent, AssignmentPlanSegmentIntent
    from shared_kernel.clock import TAIPEI_TIME_ZONE
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from shared_kernel.money import MoneyNTD
    from subsystems.payroll.terms_impact import CasePayrollPolicyTerms, PayrollTermsSourceFacts
    from subsystems.scheduling.assignment_plan_impacts import (
        build_client_finance_assignment_impact, build_orders_assignment_impact, build_payroll_assignment_impact,
    )
    from subsystems.scheduling.assignment_plan_workflow import (
        AssignmentPlanApplyEvidence, AssignmentPlanApplyRequest, AssignmentPlanPreviewRequest,
        AssignmentPlanWorkflow, CommandClaimState,
    )
    from tests.test_assignment_plan_workflow import _ReplayRepository, _UnitOfWork

    start, end = date(2030, 1, 1), date(2030, 1, 2)
    shift = ServiceTimeTerms(time(9), time(17), 0)
    pricing = CasePricingTerms(identity, IdentityRule.SOCIAL if identity == '補助市民' else IdentityRule.CITIZEN,
                               Decimal(120 if identity == '補助市民' else 80), HourlyRates(350, 350), HourlyRates(350, 350))
    facts = AssignmentPlanWorkflowFacts(
        AssignmentPlanFacts('CASE-1', 0, 0, 0, 0, 0, 2, 8, False, service_time=shift,
                            office_schedule=True, automatic_first_schedule=True),
        OrderTerms(start, 2, 8, MoneyNTD(0), shift),
        ClientFinanceTermsSourceFacts('CASE-1', 0, ClientPaymentTerms(5, MoneyNTD(350), start, start, None),
                                      (), (), identity_status=identity, pricing=pricing),
        PayrollTermsSourceFacts('CASE-1', 0, (), (), None,
                                CasePayrollPolicyTerms('formal-pricing-v1', PayrollPolicyKind.CITIZEN, MoneyNTD(350),
                                    TieredPayrollRate(350, 350, pricing.subsidy_hours, True))),
        OrderLifecycleRootFacts('CASE-1', OrderLifecycleStatus.DISCUSSION, False, None, False, False, False),
    )
    repository = _ReplayRepository(facts, None)
    repository.load_for_apply = lambda *_args: AssignmentPlanApplyEvidence(facts, CommandClaimState.CREATED, None)
    persisted = {}
    repository.replace_scheduling_generation = lambda generation, _context: persisted.update(generation=generation)
    repository.save_receipt = lambda *_args: persisted.update(receipt=True)
    def port(builder, name):
        return SimpleNamespace(preview_assignment_plan=builder,
                               persist_assignment_plan=lambda candidate, *_args: persisted.update({name: candidate}))
    client = port(build_client_finance_assignment_impact, 'finance')
    payroll = port(build_payroll_assignment_impact, 'payroll')
    orders = port(lambda *arguments: build_orders_assignment_impact(
        *arguments, datetime(2029, 12, 1, tzinfo=TAIPEI_TIME_ZONE)), 'orders')
    unit = _UnitOfWork()
    workflow = AssignmentPlanWorkflow(repository, client, payroll, orders, lambda: unit)
    intent = AssignmentPlanIntent((AssignmentPlanSegmentIntent(1, start, end, (start, end)),))
    preview = workflow.preview(AssignmentPlanPreviewRequest('CASE-1', intent, CorrelationId('zero-preview')))
    assert preview.client_finance_impact.payload.settlement.deposit_settled is True
    assert all(stage.amount.amount == 0 for stage in preview.client_finance_impact.payload.stage_plans)
    assert preview.orders_impact.blockers == ()
    assert preview.orders_impact.payload.lifecycle.after_status is OrderLifecycleStatus.ESTABLISHED
    assert preview.candidate.scheduling.buffers[0].active is True
    result = workflow.apply(AssignmentPlanApplyRequest(
        'CASE-1', intent, ExpectedVersion(0), ExpectedVersion(0), ExpectedVersion(0), ExpectedVersion(0),
        preview.fingerprint, IdempotencyKey('automatic-zero-' + identity), ActorContext('system:test'),
        'formal deposit exemption', CorrelationId('zero-apply'),
    ))
    assert result.scheduling_generation == 1
    assert unit.committed is True
    assert persisted['generation'].assignments[0].staff_id == 1
    assert persisted['finance'].payload.settlement.deposit_settled is True
    assert persisted['payroll'].payload.actions
    assert persisted['orders'].payload.actual_start_date == start
    assert facts.lifecycle.contract_completed is False
    assert facts.assignment_plan.explicit_service_start_result is False
