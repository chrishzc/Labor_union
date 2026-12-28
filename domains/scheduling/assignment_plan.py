"""Pure Assignment Plan contracts and generation candidate builder."""

from __future__ import annotations

from domains.orders.terms import ServiceTimeTerms
from domains.orders.service_day_quota import ServiceDayQuota, assign_service_day_quotas
from decimal import Decimal

from dataclasses import dataclass, replace
from datetime import date, timedelta
from enum import StrEnum

from domains.scheduling.generation import (
    AssignmentCandidate,
    BufferCandidate,
    SchedulingGenerationCandidate,
    candidate_nominal_hours,
)
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.validation import (
    require_canonical_text,
    require_nonnegative_integer,
    require_positive_half_hour,
    require_positive_integer,
)

_BUFFER_DAY_COUNT = 7
_CASE_NUMBER_MAXIMUM_LENGTH = 50
_MAXIMUM_SEGMENT_COUNT = 4


@dataclass(frozen=True, slots=True)
class OpeningAssignmentIdentity:
    assignment_id: int
    staff_id: int
    sequence: int
    first_service_date: date | None


@dataclass(frozen=True, slots=True)
class OpeningAssignmentLineage:
    source_assignment_id: int
    resulting_assignment_id: int


@dataclass(frozen=True, slots=True)
class OpeningSubstitutionIdentity:
    original_assignment_id: int
    original_work_date: date
    resulting_assignment_id: int
    resulting_service_date: date


def resolve_opening_primary_staff(
    first_assignment_id: int,
    assignments: tuple[OpeningAssignmentIdentity, ...],
    lineage: tuple[OpeningAssignmentLineage, ...],
    substitutions: tuple[OpeningSubstitutionIdentity, ...],
) -> int:
    """Retain the opening principal through date rebuilds and first-day leave.

    A pre-service replacement changes the principal. A committed daily
    substitution retains its original principal; same-person rebuild lineage
    leads back to the exact assignment identities used by those outcomes.
    """
    identities = {item.assignment_id: item for item in assignments}
    current_id = first_assignment_id
    if current_id not in identities:
        raise ValueError("opening_assignment_lineage_incomplete")
    work_date = identities[current_id].first_service_date
    visited = set()
    while True:
        if current_id in visited or current_id not in identities:
            raise ValueError("opening_assignment_lineage_invalid")
        visited.add(current_id)
        current = identities[current_id]
        origins = {(item.original_assignment_id, item.original_work_date) for item in substitutions
                   if item.resulting_assignment_id == current_id and item.resulting_service_date == work_date}
        if len(origins) > 1:
            raise ValueError("opening_assignment_lineage_ambiguous")
        if origins:
            current_id, work_date = next(iter(origins))
            continue
        source_ids = {item.source_assignment_id for item in lineage if item.resulting_assignment_id == current_id}
        if any(source_id not in identities for source_id in source_ids):
            raise ValueError("opening_assignment_lineage_incomplete")
        same_person = [identities[source_id] for source_id in source_ids if identities[source_id].staff_id == current.staff_id]
        if not same_person:
            return current.staff_id
        earliest = min(item.sequence for item in same_person)
        candidates = [item for item in same_person if item.sequence == earliest]
        if len(candidates) != 1:
            raise ValueError("opening_assignment_lineage_ambiguous")
        current_id = candidates[0].assignment_id
        work_date = candidates[0].first_service_date


class AssignmentPlanIssue(StrEnum):
    INVALID_INTENT = "invalid_scheduling_intent"
    COVERAGE_INCOMPLETE = "coverage_incomplete"
    SERVICE_OWNERSHIP_CONFLICT = "service_ownership_conflict"
    STAFF_OCCUPANCY_CONFLICT = "staff_occupancy_conflict"
    STAFF_OCCUPANCY_REQUIRES_REVIEW = "scheduling_data_integrity_violation"


class ShiftOccupancyConflict(StrEnum):
    BLOCKING = "blocking"
    REQUIRES_REVIEW = "requires_review"


class AssignmentPlanDomainError(ValueError):
    def __init__(self, issue: AssignmentPlanIssue, message: str) -> None:
        super().__init__(message)
        self.issue = issue


@dataclass(frozen=True, slots=True)
class EffectiveAssignmentFact:
    assignment_id: int
    staff_id: int
    sequence: int
    assigned_start_date: date | None = None
    assigned_end_date: date | None = None
    official_service_dates: tuple[date, ...] = ()
    service_hours_overrides: tuple[tuple[date, int], ...] = ()

    def __post_init__(self) -> None:
        require_positive_integer(self.assignment_id, "assignment id")
        require_positive_integer(self.staff_id, "staff id")
        require_positive_integer(self.sequence, "assignment sequence")
        _validate_effective_assignment_detail(self)


@dataclass(frozen=True, slots=True)
class StaffOccupancyFact:
    staff_id: int
    occupancy_date: date
    source_case_no: str
    service_time: ServiceTimeTerms | None = None
    all_day: bool = False
    block_end: date | None = None
    possible_end: date | None = None
    actual_start_date: date | None = None
    reservation_only: bool = False
    coordinated: bool = False
    source_confirmed: bool = True
    generation_id: int | None = None
    service_hours_override: int | None = None

    def __post_init__(self) -> None:
        require_positive_integer(self.staff_id, "staff id")
        _require_calendar_date(self.occupancy_date, "occupancy date")
        require_canonical_text(
            self.source_case_no,
            "source case number",
            _CASE_NUMBER_MAXIMUM_LENGTH,
        )


@dataclass(frozen=True, slots=True)
class AssignmentPlanSegmentIntent:
    staff_id: int
    assigned_start_date: date
    assigned_end_date: date
    official_service_dates: tuple[date, ...]

    def __post_init__(self) -> None:
        require_positive_integer(self.staff_id, "staff id")
        _require_calendar_date(self.assigned_start_date, "assigned start date")
        _require_calendar_date(self.assigned_end_date, "assigned end date")
        _validate_segment_interval(self)
        _validate_official_service_dates(self)


@dataclass(frozen=True, slots=True)
class AssignmentPlanIntent:
    segments: tuple[AssignmentPlanSegmentIntent, ...]
    office_day_allocation: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.segments, tuple):
            raise TypeError("assignment plan segments must be a tuple")
        if not 1 <= len(self.segments) <= _MAXIMUM_SEGMENT_COUNT:
            _raise_invalid("assignment plan requires one to four segments")
        if any(
            not isinstance(segment, AssignmentPlanSegmentIntent)
            for segment in self.segments
        ):
            raise TypeError("assignment plan contains an invalid segment")
        if not self.office_day_allocation:
            _validate_consecutive_intervals(self.segments)


@dataclass(frozen=True, slots=True)
class AssignmentPlanFacts:
    case_no: str
    order_version: int
    scheduling_version: int
    scheduling_generation: int
    client_finance_version: int
    payroll_version: int
    contracted_service_days: int
    service_hours_per_day: float | int
    service_started: bool
    effective_assignments: tuple[EffectiveAssignmentFact, ...] = ()
    external_occupancy: tuple[StaffOccupancyFact, ...] = ()
    current_waiting_lock_ids: tuple[int, ...] = ()
    explicit_service_start_result: bool = False
    service_time: ServiceTimeTerms | None = None
    office_schedule: bool = False
    automatic_first_schedule: bool = False
    service_day_quotas: tuple[ServiceDayQuota, ...] = ()

    def __post_init__(self) -> None:
        require_canonical_text(
            self.case_no,
            "case number",
            _CASE_NUMBER_MAXIMUM_LENGTH,
        )
        _validate_fact_versions(self)
        require_positive_integer(
            self.contracted_service_days,
            "contracted service days",
        )
        require_positive_half_hour(
            self.service_hours_per_day,
            "service hours per day",
        )
        _validate_fact_collections(self)


@dataclass(frozen=True, slots=True)
class AssignmentPlanCandidate:
    scheduling: SchedulingGenerationCandidate
    impacted_staff_ids: tuple[int, ...]
    waiting_lock_ids: tuple[int, ...]
    fingerprint: PreviewFingerprint


def build_assignment_plan_candidate(
    facts: AssignmentPlanFacts,
    intent: AssignmentPlanIntent,
) -> AssignmentPlanCandidate:
    if intent.office_day_allocation and not facts.office_schedule:
        _raise_invalid("daily allocation requires office first scheduling")
    overrides = _validate_service_conservation(facts, intent)
    assignments = _build_assignments(facts, intent, overrides)
    buffers = _build_buffers(assignments, active=not facts.service_started)
    _validate_internal_occupancy(assignments)
    _validate_external_occupancy(facts, assignments)
    scheduling = _build_generation(facts, assignments, buffers)
    fingerprint = fingerprint_payload(_candidate_payload(facts, intent, scheduling))
    return AssignmentPlanCandidate(
        scheduling=scheduling,
        impacted_staff_ids=impacted_staff_ids(facts, intent),
        waiting_lock_ids=facts.current_waiting_lock_ids,
        fingerprint=fingerprint,
    )


def impacted_staff_ids(
    facts: AssignmentPlanFacts,
    intent: AssignmentPlanIntent,
) -> tuple[int, ...]:
    staff_ids = {segment.staff_id for segment in intent.segments}
    staff_ids.update(item.staff_id for item in facts.effective_assignments)
    return tuple(sorted(staff_ids))


def _validate_segment_interval(segment: AssignmentPlanSegmentIntent) -> None:
    if segment.assigned_end_date < segment.assigned_start_date:
        _raise_invalid("assignment segment interval is inverted")


def _validate_effective_assignment_detail(
    assignment: EffectiveAssignmentFact,
) -> None:
    dates = (
        assignment.assigned_start_date,
        assignment.assigned_end_date,
    )
    if dates == (None, None) and not assignment.official_service_dates:
        return
    if any(type(value) is not date for value in dates):
        raise TypeError("effective assignment interval is incomplete")
    if assignment.assigned_end_date < assignment.assigned_start_date:
        raise ValueError("effective assignment interval is inverted")
    if not assignment.official_service_dates:
        raise ValueError("effective assignment service dates are required")
    service_dates = assignment.official_service_dates
    if service_dates != tuple(sorted(set(service_dates))):
        raise ValueError("effective assignment service dates are not canonical")
    if any(
        value < assignment.assigned_start_date
        or value > assignment.assigned_end_date
        for value in service_dates
    ):
        raise ValueError("effective assignment service date is outside interval")
    if (len(dict(assignment.service_hours_overrides)) != len(assignment.service_hours_overrides)
            or any(day not in service_dates or hours not in (4, 8) for day, hours in assignment.service_hours_overrides)):
        raise ValueError("invalid effective assignment daily service hours")


def _validate_official_service_dates(
    segment: AssignmentPlanSegmentIntent,
) -> None:
    service_dates = segment.official_service_dates
    if not isinstance(service_dates, tuple) or not service_dates:
        _raise_invalid("each assignment segment requires official service dates")
    if any(type(value) is not date for value in service_dates):
        _raise_invalid("half-day or non-calendar service dates are not supported")
    if service_dates != tuple(sorted(set(service_dates))):
        _raise_ownership("official service dates must be sorted and unique")
    if any(not _date_is_within_segment(value, segment) for value in service_dates):
        _raise_coverage("official service date falls outside its segment")


def _validate_consecutive_intervals(
    segments: tuple[AssignmentPlanSegmentIntent, ...],
) -> None:
    for previous, current in zip(segments, segments[1:]):
        expected_start = previous.assigned_end_date + timedelta(days=1)
        if current.assigned_start_date == expected_start:
            continue
        if current.assigned_start_date <= previous.assigned_end_date:
            _raise_invalid("assignment segment intervals overlap")
        _raise_invalid("assignment segment intervals contain a gap")


def _validate_service_conservation(
    facts: AssignmentPlanFacts,
    intent: AssignmentPlanIntent,
) -> dict[date, int]:
    service_dates = tuple(
        service_date
        for segment in intent.segments
        for service_date in segment.official_service_dates
    )
    if len(service_dates) != len(set(service_dates)):
        _raise_ownership("one official service date has multiple owners")
    current_overrides = dict(item for assignment in facts.effective_assignments for item in assignment.service_hours_overrides)
    if not current_overrides:
        if len(service_dates) != facts.contracted_service_days:
            _raise_coverage("official service days do not conserve the contract")
        return {}
    current_dates = {day for assignment in facts.effective_assignments for day in assignment.official_service_dates}
    if len(service_dates) != len(current_dates):
        _raise_coverage("official service days do not conserve the contract")
    proposed_dates = set(service_dates)
    destinations = {day: day for day in current_dates & proposed_dates}
    destinations.update(zip(sorted(current_dates - proposed_dates), sorted(proposed_dates - current_dates)))
    return {destinations[day]: hours for day, hours in current_overrides.items()}


def _build_assignments(
    facts: AssignmentPlanFacts,
    intent: AssignmentPlanIntent,
    overrides: dict[date, int],
) -> tuple[AssignmentCandidate, ...]:
    nominal = {
        row.occurred_on: row.nominal_hours for row in assign_service_day_quotas(
            facts.service_day_quotas,
            tuple(sorted(day for segment in intent.segments for day in segment.official_service_dates)),
        )
    } if facts.service_day_quotas else {}
    return tuple(
        _build_assignment(
            facts,
            segment,
            sequence,
            _lineage_for_segment(facts, segment),
            overrides,
            nominal,
        )
        for sequence, segment in enumerate(intent.segments, start=1)
    )


def _lineage_for_segment(
    facts: AssignmentPlanFacts,
    segment: AssignmentPlanSegmentIntent,
) -> tuple[int, ...]:
    sources = tuple(
        assignment.assignment_id
        for assignment in facts.effective_assignments
        if _assignment_overlaps_segment(assignment, segment)
        or (facts.office_schedule and not assignment.official_service_dates and assignment.staff_id == segment.staff_id)
    )
    return tuple(sorted(set(sources)))


def _assignment_overlaps_segment(
    assignment: EffectiveAssignmentFact,
    segment: AssignmentPlanSegmentIntent,
) -> bool:
    if set(assignment.official_service_dates).intersection(
        segment.official_service_dates
    ):
        return True
    if assignment.assigned_start_date is None:
        return False
    return (
        assignment.assigned_start_date <= segment.assigned_end_date
        and assignment.assigned_end_date >= segment.assigned_start_date
    )


# Kept cohesive because one immutable assignment comes from one validated segment.
def _build_assignment(
    facts: AssignmentPlanFacts,
    segment: AssignmentPlanSegmentIntent,
    sequence: int,
    lineage: tuple[int, ...],
    overrides: dict[date, int],
    nominal: dict[date, Decimal],
) -> AssignmentCandidate:
    candidate_key = (
        f"{facts.case_no}:g{facts.scheduling_generation + 1}:a{sequence}"
    )
    return AssignmentCandidate(
        candidate_key=candidate_key,
        source_assignment_id=lineage[0] if facts.office_schedule and len(lineage) == 1 else None,
        staff_id=segment.staff_id,
        sequence=sequence,
        assigned_start_date=segment.assigned_start_date,
        assigned_end_date=segment.assigned_end_date,
        service_dates=segment.official_service_dates,
        actual_hours=sum(overrides.get(day, nominal.get(day, facts.service_hours_per_day)) for day in segment.official_service_dates),
        lineage_source_assignment_ids=lineage,
        service_hours_overrides=tuple((day, overrides[day]) for day in segment.official_service_dates if day in overrides),
        nominal_service_hours_by_date=tuple((day, nominal[day]) for day in segment.official_service_dates) if nominal else (),
    )


def _build_buffers(
    assignments: tuple[AssignmentCandidate, ...],
    *,
    active: bool,
) -> tuple[BufferCandidate, ...]:
    return tuple(_build_buffer(assignment, active) for assignment in assignments)


def _build_buffer(
    assignment: AssignmentCandidate,
    active: bool,
) -> BufferCandidate:
    dates = tuple(
        assignment.assigned_end_date + timedelta(days=offset)
        for offset in range(1, _BUFFER_DAY_COUNT + 1)
    )
    return BufferCandidate(
        candidate_key=f"{assignment.candidate_key}:buffer",
        staff_id=assignment.staff_id,
        dates=dates,
        active=active,
    )


def _validate_internal_occupancy(
    assignments: tuple[AssignmentCandidate, ...],
) -> None:
    occupied: set[tuple[int, date]] = set()
    for assignment in assignments:
        _claim_dates(occupied, assignment.staff_id, _assignment_interval(assignment))


def _validate_external_occupancy(
    facts: AssignmentPlanFacts,
    assignments: tuple[AssignmentCandidate, ...],
) -> None:
    validate_shift_occupancy(facts.case_no, facts.service_time, assignments, facts.external_occupancy, service_day_quotas=facts.service_day_quotas)


@dataclass(frozen=True, slots=True)
class ShiftConflictDetail:
    date: date
    staff_id: int
    fact: StaffOccupancyFact
    classification: ShiftOccupancyConflict


def validate_shift_occupancy(
    case_no: str,
    service_time: ServiceTimeTerms | None,
    assignments: tuple[AssignmentCandidate, ...],
    occupancy: tuple[StaffOccupancyFact, ...],
    *, service_day_quotas: tuple[ServiceDayQuota, ...] = (), confirmed_shortening: bool = False,
) -> None:
    result = _first_shift_conflict(case_no, service_time, assignments, occupancy,
        service_day_quotas=service_day_quotas, confirmed_shortening=confirmed_shortening)
    if result is None:
        return
    conflict, classification = result
    if classification is ShiftOccupancyConflict.REQUIRES_REVIEW:
        raise AssignmentPlanDomainError(
            AssignmentPlanIssue.STAFF_OCCUPANCY_REQUIRES_REVIEW,
            f"既有班次來源或時段待核對（{conflict.source_case_no}，{conflict.occupancy_date}）。",
        )
    _raise_occupancy(f"staff {conflict.staff_id}: {conflict.source_case_no} on {conflict.occupancy_date}")


def collect_shift_conflicts(
    case_no: str,
    service_time: ServiceTimeTerms | None,
    assignments: tuple[AssignmentCandidate, ...],
    occupancy: tuple[StaffOccupancyFact, ...],
    *, service_day_quotas: tuple[ServiceDayQuota, ...] = (), confirmed_shortening: bool = False,
) -> tuple[ShiftConflictDetail, ...]:
    """Collect every conflicting shift day without stopping at the first conflict."""
    nominal = candidate_nominal_hours(assignments, service_day_quotas, confirmed_shortening=confirmed_shortening)
    by_staff: dict[int, list[StaffOccupancyFact]] = {}
    for fact in occupancy:
        if not fact.reservation_only and (fact.source_case_no != case_no or not fact.source_confirmed):
            by_staff.setdefault(fact.staff_id, []).append(fact)
    seen: dict[tuple[date, int, str, ShiftOccupancyConflict], ShiftConflictDetail] = {}
    for assignment in assignments:
        overrides = dict(assignment.service_hours_overrides)
        for day in assignment.service_dates:
            for fact in by_staff.get(assignment.staff_id, ()):
                if day in overrides and fact.all_day:
                    if fact.occupancy_date <= day <= (fact.block_end or date.max):
                        detail = ShiftConflictDetail(
                            day, assignment.staff_id, fact, ShiftOccupancyConflict.BLOCKING
                        )
                        seen.setdefault(
                            (day, assignment.staff_id, fact.source_case_no, ShiftOccupancyConflict.BLOCKING),
                            detail,
                        )
                    continue
                conflict = shift_occupancy_conflict(day, None if day in overrides else service_time.for_daily_hours(nominal[day]) if service_time is not None and day in nominal else service_time, fact)
                if conflict is not None:
                    detail = ShiftConflictDetail(day, assignment.staff_id, fact, conflict)
                    seen.setdefault(
                        (day, assignment.staff_id, fact.source_case_no, conflict),
                        detail,
                    )
    return tuple(
        sorted(
            seen.values(),
            key=lambda item: (item.date, item.staff_id, item.fact.source_case_no, item.classification.value),
        )
    )


def first_shift_conflict(
    case_no: str,
    service_time: ServiceTimeTerms | None,
    assignments: tuple[AssignmentCandidate, ...],
    occupancy: tuple[StaffOccupancyFact, ...],
    *, service_day_quotas: tuple[ServiceDayQuota, ...] = (), confirmed_shortening: bool = False,
) -> StaffOccupancyFact | None:
    result = _first_shift_conflict(case_no, service_time, assignments, occupancy,
        service_day_quotas=service_day_quotas, confirmed_shortening=confirmed_shortening)
    return result[0] if result is not None else None


def _first_shift_conflict(
    case_no: str,
    service_time: ServiceTimeTerms | None,
    assignments: tuple[AssignmentCandidate, ...],
    occupancy: tuple[StaffOccupancyFact, ...],
    *, service_day_quotas: tuple[ServiceDayQuota, ...] = (), confirmed_shortening: bool = False,
) -> tuple[StaffOccupancyFact, ShiftOccupancyConflict] | None:
    nominal = candidate_nominal_hours(assignments, service_day_quotas, confirmed_shortening=confirmed_shortening)
    by_staff: dict[int, list[StaffOccupancyFact]] = {}
    for fact in occupancy:
        if not fact.reservation_only and (fact.source_case_no != case_no or not fact.source_confirmed):
            by_staff.setdefault(fact.staff_id, []).append(fact)
    review = None
    for assignment in assignments:
        overrides = dict(assignment.service_hours_overrides)
        for day in assignment.service_dates:
            for fact in by_staff.get(assignment.staff_id, ()):
                if day in overrides and fact.all_day:
                    if fact.occupancy_date <= day <= (fact.block_end or date.max):
                        return fact, ShiftOccupancyConflict.BLOCKING
                    continue
                conflict = shift_occupancy_conflict(day, None if day in overrides else service_time.for_daily_hours(nominal[day]) if service_time is not None and day in nominal else service_time, fact)
                if conflict is ShiftOccupancyConflict.BLOCKING:
                    return fact, conflict
                if conflict is ShiftOccupancyConflict.REQUIRES_REVIEW and review is None:
                    review = (fact, conflict)
    return review


def shift_occupancy_conflict(
    service_date: date,
    service_time: ServiceTimeTerms | None,
    occupied: StaffOccupancyFact,
    *,
    block_unknown_shift: bool = False,
) -> ShiftOccupancyConflict | None:
    if occupied.reservation_only:
        return None
    comparable = replace(occupied, coordinated=False) if occupied.coordinated else occupied
    if not service_shift_may_overlap(service_date, service_time, comparable):
        return None
    wanted = service_time.service_interval(service_date) if service_time else None
    if occupied.all_day:
        if not occupied.source_confirmed:
            return ShiftOccupancyConflict.REQUIRES_REVIEW
        if wanted is not None or occupied.occupancy_date <= service_date <= (occupied.block_end or date.max):
            return ShiftOccupancyConflict.BLOCKING
        return ShiftOccupancyConflict.REQUIRES_REVIEW
    if occupied.coordinated:
        return ShiftOccupancyConflict.REQUIRES_REVIEW
    if block_unknown_shift:
        return ShiftOccupancyConflict.BLOCKING
    if not occupied.source_confirmed or wanted is None or occupied.service_time is None:
        return ShiftOccupancyConflict.REQUIRES_REVIEW
    if occupied.service_time.service_interval(occupied.occupancy_date) is None:
        return ShiftOccupancyConflict.REQUIRES_REVIEW
    return ShiftOccupancyConflict.BLOCKING


def service_shift_may_overlap(service_date, service_time, occupied: StaffOccupancyFact) -> bool:
    """Keep ambiguous occupancy closed; compare known windows as half-open."""
    if occupied.coordinated:
        return False
    if occupied.block_end is not None and not occupied.all_day and occupied.service_time:
        return any(
            service_shift_may_overlap(service_date, service_time, replace(occupied, occupancy_date=day, block_end=None))
            for offset in (-1, 0, 1)
            if occupied.occupancy_date <= (day := service_date + timedelta(days=offset)) <= occupied.block_end
        )
    delta = (occupied.occupancy_date - service_date).days
    wanted = service_time.service_interval(service_date) if service_time else None
    if occupied.possible_end is not None:
        last_touched = (wanted[1] - timedelta(microseconds=1)).date() if wanted else service_date
        return occupied.occupancy_date <= last_touched and service_date <= occupied.possible_end
    if occupied.all_day:
        first = occupied.occupancy_date
        last = occupied.block_end or date.max
        if wanted is None:
            return first <= service_date + timedelta(days=1) and service_date <= last
        last_touched = (wanted[1] - timedelta(microseconds=1)).date()
        return first <= last_touched and service_date <= last
    if abs(delta) > 1:
        return False
    existing = occupied.service_time.service_interval(occupied.occupancy_date) if occupied.service_time else None
    if wanted is not None and existing is not None:
        return wanted[0] < existing[1] and existing[0] < wanted[1]
    if delta == 0:
        return True
    if delta > 0 and wanted is not None:
        return wanted[1] > wanted[0].replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    if delta < 0 and existing is not None:
        return existing[1] > existing[0].replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return False


def _claim_dates(
    occupied: set[tuple[int, date]],
    staff_id: int,
    dates: tuple[date, ...],
) -> None:
    for occupied_date in dates:
        identity = (staff_id, occupied_date)
        if identity in occupied:
            _raise_occupancy("one caregiver has overlapping occupancy")
        occupied.add(identity)


def _build_generation(
    facts: AssignmentPlanFacts,
    assignments: tuple[AssignmentCandidate, ...],
    buffers: tuple[BufferCandidate, ...],
) -> SchedulingGenerationCandidate:
    return SchedulingGenerationCandidate(
        case_no=facts.case_no,
        generation_number=facts.scheduling_generation + 1,
        expected_aggregate_version=facts.scheduling_version,
        resulting_aggregate_version=facts.scheduling_version + 1,
        cancelled_assignment_ids=_cancelled_assignment_ids(facts),
        assignments=assignments,
        buffers=buffers,
    )


def _cancelled_assignment_ids(
    facts: AssignmentPlanFacts,
) -> tuple[int, ...]:
    ordered = sorted(
        facts.effective_assignments,
        key=lambda item: item.sequence,
    )
    return tuple(item.assignment_id for item in ordered)


def _candidate_payload(
    facts: AssignmentPlanFacts,
    intent: AssignmentPlanIntent,
    scheduling: SchedulingGenerationCandidate,
) -> dict[str, object]:
    return {
        "case_no": facts.case_no,
        **({"office_schedule": True} if facts.office_schedule else {}),
        **({"automatic_first_schedule": True} if facts.automatic_first_schedule else {}),
        "versions": _version_payload(facts),
        "service_started": facts.service_started,
        "contracted_service_days": facts.contracted_service_days,
        "service_hours_per_day": facts.service_hours_per_day,
        **({"service_day_quotas": tuple({"service_days": quota.service_days, "daily_hours": quota.daily_hours}
                                       for quota in facts.service_day_quotas)} if facts.service_day_quotas else {}),
        "current_waiting_lock_ids": facts.current_waiting_lock_ids,
        "explicit_service_start_result": facts.explicit_service_start_result,
        "segments": tuple(_segment_payload(item) for item in intent.segments),
        "generation": _generation_payload(scheduling),
    }


def _version_payload(facts: AssignmentPlanFacts) -> dict[str, int]:
    return {
        "order": facts.order_version,
        "scheduling": facts.scheduling_version,
        "client_finance": facts.client_finance_version,
        "payroll": facts.payroll_version,
    }


def _segment_payload(segment: AssignmentPlanSegmentIntent) -> dict[str, object]:
    return {
        "staff_id": segment.staff_id,
        "assigned_start_date": segment.assigned_start_date.isoformat(),
        "assigned_end_date": segment.assigned_end_date.isoformat(),
        "official_service_dates": tuple(
            value.isoformat() for value in segment.official_service_dates
        ),
    }


def _generation_payload(
    candidate: SchedulingGenerationCandidate,
) -> dict[str, object]:
    return {
        "generation_number": candidate.generation_number,
        "cancelled_assignment_ids": candidate.cancelled_assignment_ids,
        "assignments": tuple(
            _assignment_payload(item) for item in candidate.assignments
        ),
        "buffers": tuple(
            _buffer_payload(item) for item in candidate.buffers
        ),
    }


def _assignment_payload(assignment: AssignmentCandidate) -> dict[str, object]:
    return {
        "key": assignment.candidate_key,
        "staff_id": assignment.staff_id,
        "sequence": assignment.sequence,
        "actual_hours": assignment.actual_hours,
        **({"service_hours_overrides": tuple((day.isoformat(), hours) for day, hours in assignment.service_hours_overrides)}
           if assignment.service_hours_overrides else {}),
        **({"nominal_service_hours_by_date": tuple((day.isoformat(), hours) for day, hours in assignment.nominal_service_hours_by_date)}
           if assignment.nominal_service_hours_by_date else {}),
        "lineage": assignment.lineage_source_assignment_ids,
    }


def _buffer_payload(buffer: BufferCandidate) -> dict[str, object]:
    return {
        "key": buffer.candidate_key,
        "staff_id": buffer.staff_id,
        "dates": tuple(value.isoformat() for value in buffer.dates),
        "active": buffer.active,
    }


def _validate_fact_versions(facts: AssignmentPlanFacts) -> None:
    require_nonnegative_integer(facts.order_version, "order version")
    require_nonnegative_integer(facts.scheduling_version, "scheduling version")
    require_nonnegative_integer(
        facts.scheduling_generation,
        "scheduling generation",
    )
    require_nonnegative_integer(
        facts.client_finance_version,
        "client finance version",
    )
    require_nonnegative_integer(facts.payroll_version, "payroll version")


def _validate_fact_collections(facts: AssignmentPlanFacts) -> None:
    if not isinstance(facts.service_started, bool):
        raise TypeError("service started must be bool")
    if not isinstance(facts.effective_assignments, tuple):
        raise TypeError("effective assignments must be a tuple")
    if not isinstance(facts.external_occupancy, tuple):
        raise TypeError("external occupancy must be a tuple")
    lock_ids = facts.current_waiting_lock_ids
    if not isinstance(lock_ids, tuple):
        raise TypeError("waiting lock ids must be a tuple")
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value <= 0
        for value in lock_ids
    ):
        raise ValueError("waiting lock ids must be positive integers")
    if lock_ids != tuple(sorted(set(lock_ids))):
        raise ValueError("waiting lock ids must be canonical")


def _assignment_interval(
    assignment: AssignmentCandidate,
) -> tuple[date, ...]:
    day_count = (assignment.assigned_end_date - assignment.assigned_start_date).days
    return tuple(
        assignment.assigned_start_date + timedelta(days=offset)
        for offset in range(day_count + 1)
    )


def _date_is_within_segment(
    service_date: date,
    segment: AssignmentPlanSegmentIntent,
) -> bool:
    return segment.assigned_start_date <= service_date <= segment.assigned_end_date


def _require_calendar_date(value: object, field_name: str) -> None:
    if type(value) is not date:
        _raise_invalid(f"{field_name} must be a full calendar date")


def _raise_invalid(message: str) -> None:
    raise AssignmentPlanDomainError(AssignmentPlanIssue.INVALID_INTENT, message)


def _raise_coverage(message: str) -> None:
    raise AssignmentPlanDomainError(
        AssignmentPlanIssue.COVERAGE_INCOMPLETE,
        message,
    )


def _raise_ownership(message: str) -> None:
    raise AssignmentPlanDomainError(
        AssignmentPlanIssue.SERVICE_OWNERSHIP_CONFLICT,
        message,
    )


def _raise_occupancy(message: str) -> None:
    raise AssignmentPlanDomainError(
        AssignmentPlanIssue.STAFF_OCCUPANCY_CONFLICT,
        message,
    )
