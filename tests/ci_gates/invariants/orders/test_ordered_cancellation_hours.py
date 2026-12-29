"""Orders §3.6: confirmed service volume is the actual daily quantity, not row count."""
from datetime import date, timedelta
from decimal import Decimal

import pytest

from domains.orders.cancellation import (
    CancellationAssignmentFacts, CancellationCandidateError, CancellationOrderFacts,
    CancellationSchedulingFacts, ConfirmedServiceDay, build_cancellation_candidate,
)
from domains.orders.service_day_quota import ServiceDayQuota


def fixture(reverse, split=False, locked=False):
    start = date(2027, 1, 1)
    quota = (ServiceDayQuota(2, Decimal(13)), ServiceDayQuota(2, Decimal(8)))
    if reverse:
        quota = tuple(reversed(quota))
    actual = [hour for item in quota for hour in [item.daily_hours] * item.service_days]
    overrides = ()
    if split:
        index = actual.index(Decimal(8))
        actual[index:index+1] = [Decimal(4), Decimal(4)]
        overrides = (index, index+1)
    days = tuple(start + timedelta(days=i) for i in range(len(actual)))
    cut = 1
    order = CancellationOrderFacts("SYNTH-CANCEL", 1, 4, float(quota[0].daily_hours), start, True, locked,
                                   service_day_quotas=quota)
    assignment = lambda ident, staff, indices: CancellationAssignmentFacts(
        ident, staff, ident, tuple(days[i] for i in indices),
        service_hours_overrides=tuple((days[i], 4) for i in indices if i in overrides),
        service_hours_by_date=tuple((days[i], actual[i]) for i in indices),
    )
    assignments = (assignment(1, 11, range(cut)), assignment(2, 12, range(cut, len(days))))
    scheduling = CancellationSchedulingFacts(order.case_no, 1, 1, assignments)
    confirmed = tuple(ConfirmedServiceDay(day, item.staff_id) for item in assignments for day in item.service_dates)
    return order, scheduling, days, actual, confirmed


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_ordered_partial_service_keeps_full_case_daily_mapping(reverse, split):
    order, scheduling, days, actual, confirmed = fixture(reverse, split)
    candidate = build_cancellation_candidate(order, scheduling, days[-1], confirmed[:-1])
    assert candidate.official_service_hours == sum(actual[:-1])
    assert candidate.official_service_day_count == len(days)-1
    first, second = candidate.scheduling.assignments
    assert first.actual_hours == actual[0]
    assert second.actual_hours == sum(actual[1:-1])
    assert sum(item.actual_hours for item in candidate.scheduling.assignments) == candidate.official_service_hours
    assert dict(second.nominal_service_hours_by_date) == dict(zip(days[1:-1], actual[1:-1]))
    for item in candidate.scheduling.assignments:
        expected = {day: value for day, value in zip(days, actual) if day in item.service_dates and value == 4}
        assert dict(item.service_hours_overrides) == expected


@pytest.mark.parametrize("reverse", [False, True])
def test_split_full_service_guard_uses_hours_not_number_of_rows(reverse):
    order, scheduling, days, _, confirmed = fixture(reverse, split=True)
    assert len(confirmed) == 5
    with pytest.raises(CancellationCandidateError, match="order_cancellation_after_full_service"):
        build_cancellation_candidate(order, scheduling, days[-1], confirmed)
    locked, _, _, _, _ = fixture(reverse, split=True, locked=True)
    with pytest.raises(CancellationCandidateError, match="cancellation_service_data_locked_inconsistent"):
        build_cancellation_candidate(locked, scheduling, days[-1], confirmed[:-1])


def test_merged_full_service_guard_uses_hours_and_same_segment():
    start = date(2027, 1, 1)
    quota = (ServiceDayQuota(2, Decimal(4)), ServiceDayQuota(2, Decimal(4)))
    order = CancellationOrderFacts("SYNTH-CANCEL", 1, 4, 4, start, True, False, service_day_quotas=quota)
    days = tuple(start + timedelta(days=i) for i in range(3))
    scheduling = CancellationSchedulingFacts(order.case_no, 1, 1, (
        CancellationAssignmentFacts(1, 11, 1, (days[0],),
            service_hours_overrides=((days[0], 8),), service_hours_by_date=((days[0], Decimal(8)),)),
        CancellationAssignmentFacts(2, 12, 2, days[1:], service_hours_by_date=tuple((day, Decimal(4)) for day in days[1:])),
    ))
    confirmed = (ConfirmedServiceDay(days[0], 11), *(ConfirmedServiceDay(day, 12) for day in days[1:]))
    partial = build_cancellation_candidate(order, scheduling, days[-1], confirmed[:-1])
    assert partial.official_service_hours == 12
    with pytest.raises(CancellationCandidateError, match="order_cancellation_after_full_service"):
        build_cancellation_candidate(order, scheduling, days[-1], confirmed)


def test_zero_service_creates_no_actual_hours_even_if_planned_adjusted_schedule():
    order, scheduling, days, _, _ = fixture(False, split=True)
    candidate = build_cancellation_candidate(order, scheduling, days[-1], ())
    assert candidate.official_service_hours == candidate.official_service_day_count == 0
    assert candidate.scheduling.assignments == ()


def test_single_plan_override_preserved():
    day = date(2027, 1, 1)
    order = CancellationOrderFacts("SYNTH-CANCEL", 1, 2, 8, day, True, False)
    scheduling = CancellationSchedulingFacts(order.case_no, 1, 1, (
        CancellationAssignmentFacts(1, 11, 1, (day,), service_hours_overrides=((day, 4),)),
    ))
    candidate = build_cancellation_candidate(order, scheduling, day, (ConfirmedServiceDay(day, 11),))
    assert candidate.official_service_hours == 4
    assert candidate.scheduling.assignments[0].service_hours_overrides == ((day, 4),)


def test_ordinary_cancellation_still_rejects_partial_work_even_when_split_day_count_equals_contract():
    from types import SimpleNamespace
    from domains.orders.lifecycle import OrderLifecycleStatus
    from shared_kernel.identities import CorrelationId
    from subsystems.orders.cancellation_workflow import CancellationWorkflowError, _ensure_cancellation_allowed

    order, scheduling, _, _, confirmed = fixture(True, split=True)
    facts = SimpleNamespace(order=order, scheduling=scheduling,
        lifecycle=SimpleNamespace(current_status=OrderLifecycleStatus.IN_SERVICE, cancellation_effective=False),
        historical_cancellation_origin=False)
    with pytest.raises(CancellationWorkflowError) as error:
        _ensure_cancellation_allowed(facts, confirmed[:-1], CorrelationId("partial-service"))
    assert error.value.error.code == "order_cancellation_has_actual_service"
    with pytest.raises(CancellationWorkflowError) as error:
        _ensure_cancellation_allowed(facts, confirmed, CorrelationId("full-service"))
    assert error.value.error.code == "order_cancellation_after_full_service"


def test_ordered_unknown_source_day_rejected_without_receipt():
    order, scheduling, days, _, confirmed = fixture(False)
    with pytest.raises(CancellationCandidateError, match="cancellation_actual_service_facts_required"):
        build_cancellation_candidate(order, scheduling, days[-1]+timedelta(days=1),
            (ConfirmedServiceDay(days[-1]+timedelta(days=1), confirmed[-1].staff_id),))
