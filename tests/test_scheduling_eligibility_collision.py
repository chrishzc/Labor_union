"""
File: test_scheduling_eligibility_collision.py
Description: 驗證 Scheduling eligibility/collision projection 的 typed 唯讀契約。
"""

from datetime import date, datetime, time

import pytest

from api.routes.scheduling_eligibility_collision import router
from api.schemas.scheduling_eligibility_collision import (
    SchedulingEligibilityCollisionProjectionView,
)
from domains.orders.terms import ServiceTimeTerms
from infrastructure.mysql.scheduling_eligibility_collision_repository import (
    MySqlSchedulingEligibilityCollisionRepository,
)
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from subsystems.scheduling.eligibility_collision_query import (
    AvailabilityState,
    CollisionKind,
    CollisionSeverity,
    CoverageState,
    EligibilityState,
    EligibilityCollisionQueryError,
    QualificationCheckState,
    SchedulingAssignmentFact,
    SchedulingBufferFact,
    SchedulingCaseFacts,
    SchedulingEligibilityCollisionFacts,
    SchedulingEligibilityCollisionQuery,
    SchedulingEligibilityCollisionQueryWorkflow,
    SchedulingLockFact,
    SchedulingPreferenceFact,
    SchedulingScheduleFact,
    SchedulingStaffFacts,
)


class _FactsRepository:
    def __init__(self, facts):
        self.facts = facts
        self.requests = []

    def load_facts(self, request):
        self.requests.append(request)
        return self.facts


def _case(**overrides):
    values = {
        "case_no": "CASE-ELIG-001",
        "status": "洽談中",
        "start_date": date(2026, 8, 20),
        "end_date": date(2026, 8, 22),
        "service_days": 3,
        "service_hours_per_day": 8,
        "requires_cooking": False,
        "location_text": "新竹市東區",
        "scheduling_version": 7,
    }
    values.update(overrides)
    return SchedulingCaseFacts(**values)


def _staff(**overrides):
    values = {
        "staff_id": 11,
        "status": "active",
        "lifecycle_state": "active",
        "regions": ("東區",),
        "cooking_skills": ("葷食",),
        "preferences": (
            SchedulingPreferenceFact(
                "preferred_service_days",
                "service_days",
                "range_with_tolerance",
                {"minimum": 1, "maximum": 10},
                4,
            ),
            SchedulingPreferenceFact(
                "daily_service_hours",
                "service_hours_per_day",
                "contains_integer",
                {"values": [8, 12, 24]},
                4,
            ),
        ),
    }
    values.update(overrides)
    return SchedulingStaffFacts(**values)


def _workflow(facts):
    return SchedulingEligibilityCollisionQueryWorkflow(
        _FactsRepository(facts),
        FixedBusinessClock(datetime(2026, 8, 21, 9, 30, tzinfo=TAIPEI_TIME_ZONE)),
    )


def test_query_projects_qualification_and_hard_collisions_without_writes():
    terms = ServiceTimeTerms(time(8), time(16), 0)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(service_time=terms),
        staff=(_staff(),),
        assignments=(
            SchedulingAssignmentFact(
                91,
                "OTHER-001",
                11,
                date(2026, 8, 21),
                date(2026, 8, 21),
            ),
        ),
        schedules=(
            SchedulingScheduleFact(
                92,
                "OTHER-002",
                92,
                11,
                date(2026, 8, 22),
                True,
                True,
                service_time=terms,
                owner_known=True,
                source_confirmed=True,
            ),
        ),
    )

    result = _workflow(facts).query(
        SchedulingEligibilityCollisionQuery(
            "CASE-ELIG-001", date(2026, 8, 21), staff_id=11
        )
    )

    item = result.staff[0]
    assert result.as_of == date(2026, 8, 21)
    assert result.evaluated_at.tzinfo is not None
    assert item.eligibility is EligibilityState.ELIGIBLE
    assert item.availability is AvailabilityState.BLOCKED
    assert item.coverage.status is CoverageState.INCOMPLETE
    assert item.coverage.missing_dates == (date(2026, 8, 22),)
    assert item.coverage.review_dates == (date(2026, 8, 21),)
    assert {collision.kind for collision in item.collisions} == {
        CollisionKind.ASSIGNMENT_INTERVAL,
        CollisionKind.OFFICIAL_SCHEDULE,
    }


def test_missing_qualification_facts_are_partial_not_false_negative():
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(
            requires_cooking=None,
            location_text=None,
        ),
        staff=(_staff(regions=(), cooking_skills=(), preferences=()),),
        buffers=(
            SchedulingBufferFact(
                33,
                91,
                "OTHER-003",
                11,
                date(2026, 8, 20),
            ),
        ),
    )

    result = _workflow(facts).query(
        SchedulingEligibilityCollisionQuery("CASE-ELIG-001", date(2026, 8, 21))
    )

    item = result.staff[0]
    assert item.eligibility is EligibilityState.PARTIAL
    assert item.availability is AvailabilityState.REQUIRES_REVIEW
    assert item.coverage.status is CoverageState.REQUIRES_REVIEW
    assert item.coverage.missing_dates == ()
    assert item.coverage.review_dates == ()
    buffer, = item.collisions
    assert buffer.kind is CollisionKind.SEVEN_DAY_BUFFER
    assert buffer.collision_date == date(2026, 8, 20)
    assert buffer.severity is CollisionSeverity.ADVISORY
    assert all(
        check.status is QualificationCheckState.UNKNOWN
        for check in item.qualification_checks
        if check.code != "active_lifecycle"
    )
    assert "case_location_missing" in item.partial_data
    assert "staff_regions_missing" in item.partial_data


def test_unknown_case_and_staff_fail_closed():
    empty_case = _workflow(SchedulingEligibilityCollisionFacts(None, ()))
    with pytest.raises(EligibilityCollisionQueryError) as case_error:
        empty_case.query(
            SchedulingEligibilityCollisionQuery("MISSING", date(2026, 8, 21))
        )
    assert case_error.value.code == "case_not_found"

    missing_staff = _workflow(SchedulingEligibilityCollisionFacts(_case(), ()))
    with pytest.raises(EligibilityCollisionQueryError) as staff_error:
        missing_staff.query(
            SchedulingEligibilityCollisionQuery(
                "CASE-ELIG-001", date(2026, 8, 21), staff_id=11
            )
        )
    assert staff_error.value.code == "staff_not_found"


def test_non_current_as_of_never_reuses_current_facts_as_historical_truth():
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(),
        staff=(_staff(),),
        assignments=(
            SchedulingAssignmentFact(
                91,
                "OTHER-001",
                11,
                date(2026, 8, 21),
                date(2026, 8, 21),
            ),
        ),
    )

    result = _workflow(facts).query(
        SchedulingEligibilityCollisionQuery(
            "CASE-ELIG-001", date(2026, 8, 20), staff_id=11
        )
    )

    item = result.staff[0]
    assert result.case_status == "unavailable"
    assert result.scheduling_version is None
    assert "historical_as_of_snapshot_unavailable" in result.partial_data
    assert item.eligibility is EligibilityState.UNAVAILABLE
    assert item.availability is AvailabilityState.UNKNOWN
    assert item.coverage.status is CoverageState.UNAVAILABLE
    assert item.collisions == ()
    assert all(
        check.status is QualificationCheckState.UNKNOWN
        for check in item.qualification_checks
    )


class _SqlCaptureCursor:
    def __init__(self, rows=()):
        self.sql = ""
        self.rows = rows

    def execute(self, sql, _parameters):
        self.sql = sql

    def fetchall(self):
        return self.rows


@pytest.mark.parametrize(
    ("loader_name", "malformed_clause"),
    [
        ("_load_assignments", "a.assigned_start_date IS NULL"),
        ("_load_schedules", "s.work_date IS NULL"),
        ("_load_buffers", "b.buffer_date IS NULL"),
        ("_load_locks", "d.lock_date IS NULL"),
        ("_load_unavailability", "start_date IS NULL"),
    ],
)
def test_repository_preserves_malformed_temporal_rows_for_partial_projection(
    loader_name, malformed_clause
):
    cursor = _SqlCaptureCursor()
    loader = getattr(MySqlSchedulingEligibilityCollisionRepository, loader_name)

    assert loader(
        cursor,
        (date(2026, 8, 20), date(2026, 8, 22)),
        (11,),
    ) == []
    assert malformed_clause in cursor.sql


def test_schedule_repository_uses_current_generation_evidence_and_preserves_unknowns():
    day = date(2026, 8, 21)
    schedule = {
        "id": 92, "case_no": "OTHER", "assignment_id": 91, "staff_id": 11,
        "work_date": day, "is_work_day": 1, "effective_marker": 1, "owner_case_no": "OTHER",
        "service_start_time": time(8), "service_end_time": time(16), "service_end_day_offset": 0,
    }
    cursor = _SqlCaptureCursor((
        {**schedule, "source_confirmed": 0},
        {**schedule, "id": 93, "source_confirmed": 1, "service_hours_override": 4},
    ))

    unproven, coordinated = MySqlSchedulingEligibilityCollisionRepository._load_schedules(cursor, (day, day), (11,))

    assert "a.case_no=s.case_no AND a.staff_id=s.staff_id" in cursor.sql
    assert "g.id=s.generation_id" in cursor.sql
    assert "a.generation_id=g.id AND g.case_no=a.case_no" in cursor.sql
    assert "g.status='effective' AND g.effective_marker=1" in cursor.sql
    assert "sa.effective_generation_id=g.id" in cursor.sql
    assert "s.effective_marker=1 AND s.is_work_day=1" in cursor.sql
    assert unproven.owner_known and not unproven.source_confirmed
    assert unproven.service_time == ServiceTimeTerms(time(8), time(16), 0)
    assert coordinated.source_confirmed and coordinated.coordinated
    assert coordinated.service_time is None


def test_public_route_is_get_only_and_response_is_strictly_typed():
    route = next(
        item
        for item in router.routes
        if item.path == "/api/v1/scheduling/eligibility-collisions"
    )
    assert route.methods == {"GET"}

    projection = _workflow(
        SchedulingEligibilityCollisionFacts(case=_case(), staff=(_staff(),))
    ).query(SchedulingEligibilityCollisionQuery("CASE-ELIG-001", date(2026, 8, 21)))
    payload = {
        "case_no": projection.case_no,
        "case_status": projection.case_status,
        "as_of": projection.as_of,
        "evaluated_at": projection.evaluated_at,
        "scheduling_version": projection.scheduling_version,
        "staff": [
            {
                "staff_id": item.staff_id,
                "eligibility": item.eligibility,
                "availability": item.availability,
                "qualification_checks": [
                    {
                        "code": check.code,
                        "status": check.status,
                        "owner": check.owner,
                        "source_identity": check.source_identity,
                        "source_version": check.source_version,
                        "detail": check.detail,
                    }
                    for check in item.qualification_checks
                ],
                "collisions": [],
                "coverage": {
                    "start_date": item.coverage.start_date,
                    "end_date": item.coverage.end_date,
                    "required_day_count": item.coverage.required_day_count,
                    "available_day_count": item.coverage.available_day_count,
                    "missing_dates": list(item.coverage.missing_dates),
                    "review_dates": list(item.coverage.review_dates),
                    "status": item.coverage.status,
                },
                "partial_data": list(item.partial_data),
            }
            for item in projection.staff
        ],
        "partial_data": list(projection.partial_data),
    }
    assert SchedulingEligibilityCollisionProjectionView.model_validate(payload).case_no == "CASE-ELIG-001"


@pytest.mark.parametrize(
    ("order_status", "expected_kind", "expected_severity", "expected_availability"),
    [
        ("洽談中", CollisionKind.WAITING_DEPOSIT_LOCK, CollisionSeverity.ADVISORY, AvailabilityState.AVAILABLE),
        ("訂單成立", CollisionKind.ESTABLISHED_ORDER_LOCK, CollisionSeverity.HARD_BLOCK, AvailabilityState.BLOCKED),
        ("服務中", CollisionKind.ESTABLISHED_ORDER_LOCK, CollisionSeverity.HARD_BLOCK, AvailabilityState.BLOCKED),
    ],
)
def test_lock_from_established_order_is_hard_block_not_advisory(
    order_status, expected_kind, expected_severity, expected_availability,
):
    terms = ServiceTimeTerms(time(8, 30), time(12, 30), 0)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(
            start_date=date(2026, 12, 28),
            end_date=date(2026, 12, 30),
            service_days=3,
            service_time=terms,
        ),
        staff=(_staff(),),
        locks=(
            SchedulingLockFact(
                lock_day_id=501,
                lock_id=71,
                segment_id=9,
                case_no="115000206",
                staff_id=11,
                lock_date=date(2026, 12, 29),
                service_time=terms,
                order_status=order_status,
            ),
        ),
    )
    result = _workflow(facts).query(
        SchedulingEligibilityCollisionQuery("CASE-ELIG-001", date(2026, 8, 21), staff_id=11)
    )
    item = result.staff[0]
    assert item.availability is expected_availability
    collision, = item.collisions
    assert collision.kind is expected_kind
    assert collision.severity is expected_severity
    if expected_kind is CollisionKind.ESTABLISHED_ORDER_LOCK:
        assert "已成立案件檔期鎖定（尚未轉正式排班）" in collision.detail
        assert item.coverage.status is CoverageState.INCOMPLETE
        assert item.coverage.missing_dates == (date(2026, 12, 29),)
    else:
        assert item.coverage.status is CoverageState.COMPLETE


def test_load_locks_sql_projects_order_status():
    cursor = _SqlCaptureCursor((
        {
            "lock_day_id": 1,
            "lock_id": 2,
            "segment_id": 3,
            "case_no": "115000206",
            "staff_id": 11,
            "lock_date": date(2026, 12, 29),
            "order_status": "訂單成立",
            "service_start_time": time(8, 30),
            "service_end_time": time(12, 30),
            "service_end_day_offset": 0,
        },
    ))
    locks = MySqlSchedulingEligibilityCollisionRepository._load_locks(
        cursor, (date(2026, 12, 28), date(2026, 12, 30)), (11,),
    )
    assert "o.status AS order_status" in cursor.sql
    assert locks[0].order_status == "訂單成立"


@pytest.mark.parametrize(
    ("other_start", "other_end", "expected_kind", "expected_severity", "expected_availability"),
    [
        (time(9, 0), time(13, 0), CollisionKind.OFFICIAL_SCHEDULE, CollisionSeverity.HARD_BLOCK, AvailabilityState.BLOCKED),
        (time(13, 0), time(17, 0), CollisionKind.SAME_DAY_OTHER_SHIFT, CollisionSeverity.ADVISORY, AvailabilityState.AVAILABLE),
    ],
)
def test_same_day_official_schedule_overlap_vs_non_overlapping_shift_advisory(
    other_start, other_end, expected_kind, expected_severity, expected_availability,
):
    morning = ServiceTimeTerms(time(8, 30), time(12, 30), 0)
    afternoon = ServiceTimeTerms(other_start, other_end, 0)
    facts = SchedulingEligibilityCollisionFacts(
        case=_case(
            start_date=date(2027, 1, 14),
            end_date=date(2027, 1, 15),
            service_days=2,
            service_time=morning,
        ),
        staff=(_staff(),),
        schedules=(
            SchedulingScheduleFact(
                schedule_id=153,
                case_no="115000153",
                assignment_id=153,
                staff_id=11,
                work_date=date(2027, 1, 14),
                is_work_day=True,
                effective=True,
                service_time=afternoon,
                owner_known=True,
                source_confirmed=True,
            ),
        ),
    )
    result = _workflow(facts).query(
        SchedulingEligibilityCollisionQuery("CASE-ELIG-001", date(2026, 8, 21), staff_id=11)
    )
    item = result.staff[0]
    assert item.availability is expected_availability
    collision, = item.collisions
    assert collision.kind is expected_kind
    assert collision.severity is expected_severity
    assert collision.case_no == "115000153"
    assert collision.collision_date == date(2027, 1, 14)
    assert collision.service_start_at is not None and collision.service_end_at is not None
    if expected_kind is CollisionKind.SAME_DAY_OTHER_SHIFT:
        assert "同日已有他案正式排班（不同時段）" in collision.detail
        assert item.coverage.status is CoverageState.COMPLETE
    else:
        assert item.coverage.status is CoverageState.INCOMPLETE
