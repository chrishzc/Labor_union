from dataclasses import replace
from datetime import date, time
from domains.orders.terms import ServiceTimeTerms
from domains.scheduling.commitment_execution import CommitmentExecutionMismatch
import pytest
from domains.scheduling.assignment_plan import (
    AssignmentPlanIntent, AssignmentPlanSegmentIntent, EffectiveAssignmentFact, StaffOccupancyFact,
)
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.scheduling.assignment_plan_workflow import (
    AssignmentPlanWorkflow, AssignmentPlanPreviewRequest, AssignmentPlanApplyRequest,
    AssignmentPlanApplyEvidence, AssignmentPlanWorkflowError, CommandClaimState,
)
from tests.test_assignment_plan_workflow import _ports, _ReplayRepository, _facts, _intent, _UnitOfWork


def test_effective_conflict_appearing_after_preview_rejects_apply_without_commit():
    client, payroll, orders = _ports()
    facts = _facts()
    terms = ServiceTimeTerms(time(9), time(17), 0)
    repository = _ReplayRepository(replace(
        facts, assignment_plan=replace(facts.assignment_plan, service_time=terms),
    ), None)
    repository.load_for_apply = lambda *_args: AssignmentPlanApplyEvidence(repository.facts, CommandClaimState.CREATED, None)
    unit_of_work = _UnitOfWork()
    workflow = AssignmentPlanWorkflow(repository, client, payroll, orders, lambda: unit_of_work)
    preview = workflow.preview(AssignmentPlanPreviewRequest("CASE-1", _intent(), CorrelationId("preview")))
    repository.facts = replace(repository.facts, assignment_plan=replace(
        repository.facts.assignment_plan,
        external_occupancy=(StaffOccupancyFact(
            1, date(2026, 8, 3), "OTHER-CASE", ServiceTimeTerms(time(13), time(18), 0),
        ),),
    ))
    request = AssignmentPlanApplyRequest(
        "CASE-1", _intent(), ExpectedVersion(3), ExpectedVersion(4), ExpectedVersion(5), ExpectedVersion(6),
        preview.fingerprint, IdempotencyKey("actual-conflict"), ActorContext("admin"), "confirm", CorrelationId("apply"),
    )
    with pytest.raises(AssignmentPlanWorkflowError) as error:
        workflow.apply(request)
    assert error.value.error.code == "staff_occupancy_conflict"
    assert unit_of_work.committed is False


def test_preview_reports_signed_dates_mismatch_before_accepting_a_background_job():
    client, payroll, orders = _ports()
    repository = _ReplayRepository(_facts(), None)
    def mismatch(*_):
        raise CommitmentExecutionMismatch('commitment_execution_mismatch')
    repository.load_for_preview = mismatch
    workflow = AssignmentPlanWorkflow(repository, client, payroll, orders, _UnitOfWork)
    with pytest.raises(AssignmentPlanWorkflowError) as error:
        workflow.preview(AssignmentPlanPreviewRequest('CASE-1', _intent(), CorrelationId('preview')))
    assert error.value.error.category.value == 'domain_blocked'
    assert error.value.error.code == 'commitment_execution_mismatch'


def test_proposed_buffer_overlapping_other_actual_service_does_not_block_preview():
    client, payroll, orders = _ports()
    facts = _facts()
    facts = replace(facts, assignment_plan=replace(facts.assignment_plan,
        external_occupancy=(StaffOccupancyFact(1, date(2026, 8, 4), "OTHER-CASE"),)))
    workflow = AssignmentPlanWorkflow(_ReplayRepository(facts, None), client, payroll, orders, _UnitOfWork)
    preview = workflow.preview(AssignmentPlanPreviewRequest("CASE-1", _intent(), CorrelationId("buffer-preview")))
    assert preview.candidate.scheduling.buffers[0].active is True


@pytest.mark.parametrize(("start_hour", "blocked"), [(12, False), (13, False), (11, True)])
def test_assignment_plan_checks_the_actual_same_day_shift(start_hour, blocked):
    client, payroll, orders = _ports()
    facts = _facts()
    facts = replace(facts, assignment_plan=replace(
        facts.assignment_plan,
        service_time=ServiceTimeTerms(time(start_hour), time(start_hour + 4), 0),
        external_occupancy=(StaffOccupancyFact(
            1, date(2026, 8, 3), "MORNING", ServiceTimeTerms(time(8), time(12), 0),
        ),),
    ))
    workflow = AssignmentPlanWorkflow(_ReplayRepository(facts, None), client, payroll, orders, _UnitOfWork)
    request = AssignmentPlanPreviewRequest("CASE-1", _intent(), CorrelationId("shift-preview"))
    if blocked:
        with pytest.raises(AssignmentPlanWorkflowError) as error:
            workflow.preview(request)
        assert error.value.error.code == "staff_occupancy_conflict"
    else:
        assert workflow.preview(request).candidate.scheduling.assignments


@pytest.mark.parametrize("move_override", [False, True])
def test_assignment_plan_preserves_daily_hours_and_actual_day_count_after_merge(move_override):
    first, second, moved = date(2026, 8, 3), date(2026, 8, 4), date(2026, 8, 5)
    target = moved if move_override else first
    dates = tuple(sorted((target, second)))
    facts = _facts()
    facts = replace(facts, assignment_plan=replace(
        facts.assignment_plan, contracted_service_days=3, service_hours_per_day=4,
        effective_assignments=(EffectiveAssignmentFact(
            1, 1, 1, first, second, (first, second), service_hours_overrides=((first, 8),),
        ),),
    ))
    client, payroll, orders = _ports()
    workflow = AssignmentPlanWorkflow(_ReplayRepository(facts, None), client, payroll, orders, _UnitOfWork)
    intent = AssignmentPlanIntent((AssignmentPlanSegmentIntent(2, dates[0], dates[-1], dates),))

    result = workflow.preview(AssignmentPlanPreviewRequest("CASE-1", intent, CorrelationId("adjusted-plan")))
    assignment, = result.candidate.scheduling.assignments

    assert assignment.staff_id == 2
    assert assignment.service_dates == dates
    assert assignment.service_hours_overrides == ((target, 8),)
    assert assignment.actual_hours == 12
