"""Eligibility keeps tentative reservations visible without reducing actual coverage."""

from datetime import date, time, timedelta

import pytest

from domains.orders.terms import ServiceTimeTerms
from subsystems.scheduling.eligibility_collision_query import (
    AvailabilityState, CollisionKind, CollisionSeverity, CoverageState, SchedulingBufferFact,
    SchedulingEligibilityCollisionFacts, SchedulingEligibilityCollisionQuery, SchedulingHistoricalReservationFact,
    SchedulingLockFact, SchedulingScheduleFact, SchedulingUnavailabilityFact,
)
from infrastructure.mysql.scheduling_occupancy_facts import historical_reservation_occupancy
from tests.test_scheduling_eligibility_collision import _case, _staff, _workflow


@pytest.mark.parametrize("current_actual", [None, date(2026, 8, 21)])
@pytest.mark.parametrize("other_actual", [None, date(2026, 8, 21)])
def test_traceable_formal_schedule_blocks_and_preserves_source_span(current_actual, other_actual):
    terms = ServiceTimeTerms(time(8), time(16), 0)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(service_time=terms, actual_start_date=current_actual), staff=(_staff(),),
        schedules=(SchedulingScheduleFact(92, "OTHER", 92, 11, date(2026, 8, 21), True, True,
            service_time=terms, actual_start_date=other_actual, owner_known=True, source_confirmed=True),),
    )
    result = _workflow(facts).query(SchedulingEligibilityCollisionQuery("CASE-ELIG-001", date(2026, 8, 21), 11)).staff[0]
    assert result.availability is AvailabilityState.BLOCKED
    assert result.coverage.status is CoverageState.INCOMPLETE
    assert result.coverage.missing_dates == (date(2026, 8, 21),)
    conflict, = result.collisions
    assert conflict.severity is CollisionSeverity.HARD_BLOCK
    assert conflict.case_no == "OTHER"
    assert conflict.actual_start_date == other_actual
    assert conflict.service_start_at.isoformat() == "2026-08-21T08:00:00+08:00"
    assert conflict.service_end_at.isoformat() == "2026-08-21T16:00:00+08:00"


@pytest.mark.parametrize("current_actual", [None, date(2026, 8, 21)])
@pytest.mark.parametrize("known_time", [False, True])
def test_waiting_deposit_remains_available_with_source_case_and_optional_shift(current_actual, known_time):
    terms = ServiceTimeTerms(time(8), time(16), 0)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(service_time=terms, actual_start_date=current_actual), staff=(_staff(),),
        locks=(SchedulingLockFact(8, 9, 10, "WAITING", 11, date(2026, 8, 21), service_time=terms if known_time else None),),
    )
    result = _workflow(facts).query(SchedulingEligibilityCollisionQuery("CASE-ELIG-001", date(2026, 8, 21), 11)).staff[0]
    assert result.availability is AvailabilityState.AVAILABLE
    assert result.coverage.status is CoverageState.COMPLETE
    conflict, = result.collisions
    assert conflict.kind is CollisionKind.WAITING_DEPOSIT_LOCK
    assert conflict.severity is CollisionSeverity.ADVISORY and conflict.case_no == "WAITING"
    assert (conflict.service_start_at.isoformat() if conflict.service_start_at else None) == (
        "2026-08-21T08:00:00+08:00" if known_time else None)


@pytest.mark.parametrize("current_actual", [None, date(2026, 8, 21)])
@pytest.mark.parametrize("other_actual", [None, date(2026, 8, 21)])
def test_historical_reservation_with_unknown_time_remains_advisory(current_actual, other_actual):
    day = date(2026, 8, 21)
    occupied = historical_reservation_occupancy({"staff_id": 11, "case_no": "HISTORY", "start_date": day,
        "end_date": day, "actual_start_date": other_actual})
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(service_time=ServiceTimeTerms(time(8), time(16), 0), actual_start_date=current_actual), staff=(_staff(),),
        historical_reservations=(SchedulingHistoricalReservationFact(99, occupied),),
    )
    result = _workflow(facts).query(SchedulingEligibilityCollisionQuery("CASE-ELIG-001", day, 11)).staff[0]
    assert result.availability is AvailabilityState.AVAILABLE
    assert result.coverage.status is CoverageState.COMPLETE
    conflict, = result.collisions
    assert conflict.kind is CollisionKind.HISTORICAL_RESERVATION
    assert conflict.severity is CollisionSeverity.ADVISORY
    assert conflict.service_start_at is None and conflict.service_end_at is None
    assert "時段待確認" in conflict.detail


@pytest.mark.parametrize("other_start,collides", [(time(15), True), (time(16), False)])
def test_calendar_read_changes_preserve_overlap_warning_and_touching_endpoint(other_start, collides):
    """S: two started cases; A: overlap or touch; R: only overlap blocks."""
    started = date(2026, 8, 21)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(service_time=ServiceTimeTerms(time(8), time(16), 0), actual_start_date=started),
        staff=(_staff(),),
        schedules=(SchedulingScheduleFact(
            92, "OTHER", 92, 11, started, True, True,
            service_time=ServiceTimeTerms(other_start, time(20), 0),
            actual_start_date=started, owner_known=True, source_confirmed=True,
        ),),
    )
    result = _workflow(facts).query(SchedulingEligibilityCollisionQuery("CASE-ELIG-001", started, 11)).staff[0]
    assert result.availability is (AvailabilityState.BLOCKED if collides else AvailabilityState.AVAILABLE)
    if collides:
        assert any(item.severity is CollisionSeverity.HARD_BLOCK for item in result.collisions)
    else:
        assert result.collisions
        assert all(item.severity is CollisionSeverity.ADVISORY for item in result.collisions)
        assert any(item.kind is CollisionKind.SAME_DAY_OTHER_SHIFT for item in result.collisions)


@pytest.mark.parametrize("source_confirmed, service_time, detail", [
    (False, ServiceTimeTerms(time(8), time(16), 0), "正式排班來源待核對"),
    (True, None, "服務時段待確認"),
    (True, ServiceTimeTerms(time(16), time(8), 0), "服務時段待確認"),
])
def test_unconfirmed_schedule_source_or_time_requires_review(source_confirmed, service_time, detail):
    day = date(2026, 8, 21)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(service_time=ServiceTimeTerms(time(8), time(16), 0), actual_start_date=day),
        staff=(_staff(),),
        schedules=(SchedulingScheduleFact(
            92, "OTHER", 92, 11, day, True, True,
            service_time=service_time, actual_start_date=day, owner_known=True, source_confirmed=source_confirmed,
        ),),
    )

    result = _workflow(facts).query(SchedulingEligibilityCollisionQuery("CASE-ELIG-001", day, 11)).staff[0]

    assert result.availability is AvailabilityState.REQUIRES_REVIEW
    assert result.coverage.status is CoverageState.REQUIRES_REVIEW
    assert result.coverage.missing_dates == ()
    assert result.coverage.review_dates == (day,)
    collision, = result.collisions
    assert collision.severity is CollisionSeverity.REQUIRES_REVIEW
    assert collision.detail == detail


def test_all_day_unavailability_blocks_only_known_demand_day_when_wanted_time_is_missing():
    unavailable_day = date(2026, 8, 22)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(),
        staff=(_staff(),),
        unavailability=(SchedulingUnavailabilityFact(9, 11, "leave", unavailable_day, unavailable_day),),
    )

    result = _workflow(facts).query(SchedulingEligibilityCollisionQuery("CASE-ELIG-001", date(2026, 8, 21), 11)).staff[0]

    assert result.coverage.missing_dates == (unavailable_day,)
    assert result.coverage.review_dates == (date(2026, 8, 21),)


def test_cross_month_required_days_keep_buffer_advisory_and_only_proven_intersections_hard():
    start, end = date(2027, 3, 15), date(2027, 4, 27)
    buffer_day, rest_day = date(2027, 3, 18), date(2027, 4, 11)
    hard_days = (date(2027, 3, 20), date(2027, 4, 10))
    required_days = tuple(
        day for offset in range((end - start).days + 1)
        if (day := start + timedelta(days=offset)) != rest_day
    )
    other_time = ServiceTimeTerms(time(13), time(18), 0)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(service_time=ServiceTimeTerms(time(9), time(17), 0), start_date=start, end_date=end,
                   service_days=len(required_days), confirmed_service_dates=required_days),
        staff=(_staff(),),
        schedules=tuple(
            SchedulingScheduleFact(
                source_id, "OTHER", 92, 11, day, True, True,
                service_time=other_time, owner_known=True, source_confirmed=True,
            )
            for source_id, day in enumerate((*hard_days, rest_day), start=1)
        ),
        buffers=(SchedulingBufferFact(93, 92, "OTHER", 11, buffer_day),),
    )

    result = _workflow(facts).query(SchedulingEligibilityCollisionQuery("CASE-ELIG-001", date(2026, 8, 21), 11)).staff[0]

    assert result.availability is AvailabilityState.BLOCKED
    assert result.coverage.missing_dates == hard_days
    assert result.coverage.review_dates == ()
    assert [(item.collision_date, item.severity) for item in result.collisions] == [
        (buffer_day, CollisionSeverity.ADVISORY),
        (hard_days[0], CollisionSeverity.HARD_BLOCK),
        (hard_days[1], CollisionSeverity.HARD_BLOCK),
    ]
