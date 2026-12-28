"""Pure Actual Start roots and deterministic shift candidate builder."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from decimal import Decimal

from domains.orders.terms import ServiceTimeTerms
from domains.orders.service_day_quota import ServiceDayQuota, assign_service_day_quotas
from domains.scheduling.generation import (
    AssignmentCandidate,
    BufferCandidate,
    SchedulingGenerationCandidate,
)
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.validation import (
    require_canonical_text,
    require_nonnegative_integer,
    require_positive_half_hour,
    require_positive_integer,
)

_CASE_NUMBER_MAXIMUM_LENGTH = 50
_POST_SERVICE_BUFFER_DAYS = 7


class ActualStartCandidateKind(StrEnum):
    FIRST_CONFIRMATION = "first_confirmation"
    CORRECTION = "correction"


class ActualStartReconfirmationState(StrEnum):
    NOT_REQUIRED = "not_required"
    ACTIVE = "active"
    CLEARED = "cleared"


class ActualStartReconfirmationAction(StrEnum):
    NO_OP = "no_op"
    CONFIRM_ACTIVE = "confirm_active"


class ActualStartBlocker(StrEnum):
    SERVICE_DATA_LOCKED = "service_data_locked"
    SERVICE_TIME_TERMS_INCOMPLETE = "service_time_terms_incomplete"
    SCHEDULING_ASSIGNMENTS_REQUIRED = "scheduling_assignments_required"
    SCHEDULING_CASE_MISMATCH = "scheduling_case_mismatch"
    SCHEDULING_ROOT_MISMATCH = "scheduling_root_mismatch"
    SCHEDULING_SERVICE_DATES_INVALID = "scheduling_service_dates_invalid"
    RECONFIRMATION_PROJECTION_MISSING = (
        "actual_start_reconfirmation_projection_missing"
    )
    RECONFIRMATION_DEPOSIT_UNSETTLED = (
        "actual_start_reconfirmation_deposit_unsettled"
    )
    RECONFIRMATION_SETTLEMENT_IDENTITY_MISSING = (
        "actual_start_reconfirmation_settlement_identity_missing"
    )
    RECONFIRMATION_SETTLEMENT_IDENTITY_MISMATCH = (
        "actual_start_reconfirmation_settlement_identity_mismatch"
    )


class ActualStartCandidateError(ValueError):
    def __init__(self, blocker: ActualStartBlocker) -> None:
        self.blocker = blocker
        super().__init__(blocker.value)


@dataclass(frozen=True, slots=True)
class ActualStartReconfirmationFacts:
    state: ActualStartReconfirmationState
    required_settlement_identity: PreviewFingerprint | None
    current_settlement_identity: PreviewFingerprint | None
    deposit_settled: bool

    def __post_init__(self) -> None:
        if not isinstance(self.state, ActualStartReconfirmationState):
            raise TypeError("actual start reconfirmation state is invalid")
        _validate_optional_fingerprint(
            self.required_settlement_identity,
            "required settlement identity",
        )
        _validate_optional_fingerprint(
            self.current_settlement_identity,
            "current settlement identity",
        )
        if not isinstance(self.deposit_settled, bool):
            raise TypeError("deposit settled must be bool")


@dataclass(frozen=True, slots=True)
class ActualStartReconfirmationCandidate:
    state: ActualStartReconfirmationState
    action: ActualStartReconfirmationAction
    settlement_identity: PreviewFingerprint | None
    fingerprint: PreviewFingerprint


@dataclass(frozen=True, slots=True)
class ActualStartOrderFacts:
    case_no: str
    aggregate_version: int
    actual_start_date: date | None
    service_data_locked: bool
    service_time: ServiceTimeTerms

    def __post_init__(self) -> None:
        require_canonical_text(
            self.case_no,
            "case number",
            _CASE_NUMBER_MAXIMUM_LENGTH,
        )
        require_nonnegative_integer(self.aggregate_version, "order version")
        if self.actual_start_date is not None:
            _require_date(self.actual_start_date, "actual start date")
        if not isinstance(self.service_data_locked, bool):
            raise TypeError("service data locked must be bool")
        if not isinstance(self.service_time, ServiceTimeTerms):
            raise TypeError("service time must be ServiceTimeTerms")


@dataclass(frozen=True, slots=True)
class ActualStartAssignmentFacts:
    assignment_id: int
    staff_id: int
    sequence: int
    assigned_start_date: date
    assigned_end_date: date
    service_dates: tuple[date, ...]
    service_hours_overrides: tuple[tuple[date, int], ...] = ()
    date_adjusted: bool = False

    def __post_init__(self) -> None:
        require_positive_integer(self.assignment_id, "assignment id")
        require_positive_integer(self.staff_id, "staff id")
        require_positive_integer(self.sequence, "assignment sequence")
        _require_date(self.assigned_start_date, "assigned start date")
        _require_date(self.assigned_end_date, "assigned end date")
        if self.assigned_end_date < self.assigned_start_date:
            raise ValueError("assigned interval is inverted")
        _validate_assignment_service_dates(self)


@dataclass(frozen=True, slots=True)
class ActualStartSchedulingFacts:
    case_no: str
    aggregate_version: int
    generation_number: int
    root_date: date
    assignments: tuple[ActualStartAssignmentFacts, ...]

    def __post_init__(self) -> None:
        require_canonical_text(
            self.case_no,
            "case number",
            _CASE_NUMBER_MAXIMUM_LENGTH,
        )
        require_nonnegative_integer(
            self.aggregate_version,
            "scheduling aggregate version",
        )
        require_nonnegative_integer(
            self.generation_number,
            "scheduling generation number",
        )
        _require_date(self.root_date, "scheduling root date")
        _validate_scheduling_assignments_type(self.assignments)


def _validate_scheduling_assignments_type(
    assignments: object,
) -> None:
    if not isinstance(assignments, tuple):
        raise TypeError("scheduling assignments must be a tuple")
    if any(
        not isinstance(assignment, ActualStartAssignmentFacts)
        for assignment in assignments
    ):
        raise TypeError("scheduling assignments contain an invalid value")


@dataclass(frozen=True, slots=True)
class ActualStartAssignmentCandidate:
    source_assignment_id: int | None
    staff_id: int
    sequence: int
    assigned_start_date: date
    assigned_end_date: date
    service_dates: tuple[date, ...]
    actual_hours: float | int
    service_hours_overrides: tuple[tuple[date, int], ...] = ()
    lineage_source_assignment_ids: tuple[int, ...] = ()
    nominal_service_hours_by_date: tuple[tuple[date, Decimal], ...] = ()


@dataclass(frozen=True, slots=True)
class ActualStartCandidate:
    case_no: str
    kind: ActualStartCandidateKind
    expected_order_version: int
    expected_scheduling_version: int
    source_generation_number: int
    original_actual_start_date: date | None
    original_scheduling_root_date: date
    new_actual_start_date: date
    shift_days: int
    assignments: tuple[ActualStartAssignmentCandidate, ...]
    official_service_dates: tuple[date, ...]
    actual_end_date: date
    fingerprint: PreviewFingerprint

    @property
    def actual_start_date(self) -> date:
        return self.official_service_dates[0]


def build_actual_start_reconfirmation_candidate(
    facts: ActualStartReconfirmationFacts | None,
) -> ActualStartReconfirmationCandidate:
    if facts is None:
        raise ActualStartCandidateError(
            ActualStartBlocker.RECONFIRMATION_PROJECTION_MISSING
        )
    if facts.state is not ActualStartReconfirmationState.ACTIVE:
        return _reconfirmation_candidate(
            facts,
            ActualStartReconfirmationAction.NO_OP,
            None,
        )
    _validate_active_reconfirmation(facts)
    return _reconfirmation_candidate(
        facts,
        ActualStartReconfirmationAction.CONFIRM_ACTIVE,
        facts.required_settlement_identity,
    )


def build_actual_start_candidate(
    order: ActualStartOrderFacts,
    scheduling: ActualStartSchedulingFacts,
    new_actual_start_date: date,
    service_hours_per_day: float | int,
    recalculated_service_dates: tuple[date, ...] | None = None,
    date_staff_overrides: tuple[tuple[date, int], ...] = (),
    *, service_day_quotas: tuple[ServiceDayQuota, ...] = (),
) -> ActualStartCandidate:
    _validate_candidate_roots(order, scheduling, new_actual_start_date)
    require_positive_half_hour(service_hours_per_day, "service hours per day")
    shift_days = (new_actual_start_date - scheduling.root_date).days
    assignments = (
        _recalculate_assignments(
            scheduling, new_actual_start_date, recalculated_service_dates,
            service_hours_per_day,
        )
        if recalculated_service_dates is not None
        else _shift_assignments(scheduling, shift_days, service_hours_per_day)
    )
    if date_staff_overrides:
        assignments = _apply_date_staff_overrides(
            assignments,
            new_actual_start_date,
            service_hours_per_day,
            date_staff_overrides,
        )
    service_dates = _official_service_dates(assignments)
    if service_day_quotas:
        nominal = {row.occurred_on: row.nominal_hours
                   for row in assign_service_day_quotas(service_day_quotas, service_dates)}
        assignments = tuple(replace(
            item,
            actual_hours=float(sum((dict(item.service_hours_overrides).get(day, nominal[day])
                                    for day in item.service_dates), Decimal(0))),
            nominal_service_hours_by_date=tuple((day, nominal[day]) for day in item.service_dates),
        ) for item in assignments)
    return _build_candidate(
        order, scheduling, new_actual_start_date,
        shift_days, assignments, service_dates,
    )


def _validate_active_reconfirmation(
    facts: ActualStartReconfirmationFacts,
) -> None:
    if not facts.deposit_settled:
        raise ActualStartCandidateError(
            ActualStartBlocker.RECONFIRMATION_DEPOSIT_UNSETTLED
        )
    required = facts.required_settlement_identity
    current = facts.current_settlement_identity
    if required is None or current is None:
        raise ActualStartCandidateError(
            ActualStartBlocker.RECONFIRMATION_SETTLEMENT_IDENTITY_MISSING
        )
    if required != current:
        raise ActualStartCandidateError(
            ActualStartBlocker.RECONFIRMATION_SETTLEMENT_IDENTITY_MISMATCH
        )


def _reconfirmation_candidate(
    facts: ActualStartReconfirmationFacts,
    action: ActualStartReconfirmationAction,
    settlement_identity: PreviewFingerprint | None,
) -> ActualStartReconfirmationCandidate:
    payload = _reconfirmation_payload(facts, action)
    return ActualStartReconfirmationCandidate(
        facts.state,
        action,
        settlement_identity,
        fingerprint_payload(payload),
    )


def _reconfirmation_payload(
    facts: ActualStartReconfirmationFacts,
    action: ActualStartReconfirmationAction,
) -> dict[str, object]:
    return {
        "state": facts.state.value,
        "action": action.value,
        "required_settlement_identity": _fingerprint_value(
            facts.required_settlement_identity
        ),
        "current_settlement_identity": _fingerprint_value(
            facts.current_settlement_identity
        ),
        "deposit_settled": facts.deposit_settled,
    }


def to_scheduling_generation_candidate(
    actual_start: ActualStartCandidate,
    *,
    cancelled_assignment_ids: tuple[int, ...] | None = None,
) -> SchedulingGenerationCandidate:
    generation_number = actual_start.source_generation_number + 1
    assignments = tuple(
        _to_scheduling_assignment(actual_start, assignment, generation_number)
        for assignment in actual_start.assignments
    )
    buffers = tuple(_inactive_buffer(assignment) for assignment in assignments if assignment.service_dates)
    if cancelled_assignment_ids is None:
        cancelled_assignment_ids = tuple(
            dict.fromkeys(
                source_id
                for assignment in assignments
                for source_id in (
                    assignment.lineage_source_assignment_ids
                    or (
                        (assignment.source_assignment_id,)
                        if assignment.source_assignment_id is not None
                        else ()
                    )
                )
            )
        )
    return SchedulingGenerationCandidate(
        case_no=actual_start.case_no,
        generation_number=generation_number,
        expected_aggregate_version=actual_start.expected_scheduling_version,
        resulting_aggregate_version=actual_start.expected_scheduling_version + 1,
        cancelled_assignment_ids=cancelled_assignment_ids,
        assignments=assignments,
        buffers=buffers,
    )


def _shift_assignments(
    scheduling: ActualStartSchedulingFacts,
    shift_days: int,
    service_hours_per_day: float | int,
) -> tuple[ActualStartAssignmentCandidate, ...]:
    return tuple(
        _shift_assignment(assignment, shift_days, service_hours_per_day)
        for assignment in _ordered_assignments(scheduling)
    )


def _to_scheduling_assignment(
    actual_start: ActualStartCandidate,
    assignment: ActualStartAssignmentCandidate,
    generation_number: int,
) -> AssignmentCandidate:
    return AssignmentCandidate(
        candidate_key=(
            f"{actual_start.case_no}:g{generation_number}:a{assignment.sequence}"
        ),
        source_assignment_id=assignment.source_assignment_id,
        staff_id=assignment.staff_id,
        sequence=assignment.sequence,
        assigned_start_date=assignment.assigned_start_date,
        assigned_end_date=assignment.assigned_end_date,
        service_dates=assignment.service_dates,
        actual_hours=assignment.actual_hours,
        lineage_source_assignment_ids=assignment.lineage_source_assignment_ids,
        service_hours_overrides=assignment.service_hours_overrides,
        nominal_service_hours_by_date=assignment.nominal_service_hours_by_date,
    )


def _inactive_buffer(assignment: AssignmentCandidate) -> BufferCandidate:
    dates = tuple(
        assignment.assigned_end_date + timedelta(days=offset)
        for offset in range(1, _POST_SERVICE_BUFFER_DAYS + 1)
    )
    return BufferCandidate(
        candidate_key=f"{assignment.candidate_key}:buffer",
        staff_id=assignment.staff_id,
        dates=dates,
        active=False,
    )


def _validate_candidate_roots(
    order: ActualStartOrderFacts,
    scheduling: ActualStartSchedulingFacts,
    new_actual_start_date: date,
) -> None:
    _require_date(new_actual_start_date, "new actual start date")
    if order.service_data_locked:
        raise ActualStartCandidateError(ActualStartBlocker.SERVICE_DATA_LOCKED)
    if order.case_no != scheduling.case_no:
        raise ActualStartCandidateError(ActualStartBlocker.SCHEDULING_CASE_MISMATCH)
    if not scheduling.assignments:
        raise ActualStartCandidateError(
            ActualStartBlocker.SCHEDULING_ASSIGNMENTS_REQUIRED
        )


def _ordered_assignments(
    scheduling: ActualStartSchedulingFacts,
) -> tuple[ActualStartAssignmentFacts, ...]:
    assignments = tuple(
        sorted(scheduling.assignments, key=lambda assignment: assignment.sequence)
    )
    _validate_assignment_identities(assignments)
    if (not any(assignment.date_adjusted or assignment.service_hours_overrides for assignment in assignments)
            and not _first_assignment_starts_at_root(assignments, scheduling.root_date)):
        raise ActualStartCandidateError(
            ActualStartBlocker.SCHEDULING_ROOT_MISMATCH
        )
    return assignments


def _first_assignment_starts_at_root(
    assignments: tuple[ActualStartAssignmentFacts, ...],
    root_date: date,
) -> bool:
    first_assignment = assignments[0]
    return (
        first_assignment.assigned_start_date == root_date
    )


def _validate_assignment_identities(
    assignments: tuple[ActualStartAssignmentFacts, ...],
) -> None:
    sequences = tuple(assignment.sequence for assignment in assignments)
    assignment_ids = tuple(assignment.assignment_id for assignment in assignments)
    if sequences != tuple(range(1, len(assignments) + 1)):
        raise ActualStartCandidateError(
            ActualStartBlocker.SCHEDULING_SERVICE_DATES_INVALID
        )
    if len(set(assignment_ids)) != len(assignment_ids):
        raise ActualStartCandidateError(
            ActualStartBlocker.SCHEDULING_SERVICE_DATES_INVALID
        )


def _shift_assignment(
    assignment: ActualStartAssignmentFacts,
    shift_days: int,
    service_hours_per_day: float | int,
) -> ActualStartAssignmentCandidate:
    shift = timedelta(days=shift_days)
    service_dates = tuple(
        service_date + shift for service_date in assignment.service_dates
    )
    return _replacement_assignment(
        assignment, assignment.assigned_start_date + shift, assignment.assigned_end_date + shift,
        service_dates, service_hours_per_day,
    )


def calculate_service_dates(
    actual_start_date: date,
    service_days: int,
    service_mode: str,
    holiday_dates: tuple[date, ...],
    unavailable_dates: tuple[date, ...] = (),
    manual_work_dates: tuple[date, ...] = (),
    manual_rest_dates: tuple[date, ...] = (),
) -> tuple[date, ...]:
    """Calculate official work days from one order's rest mode and holidays."""

    _require_date(actual_start_date, "actual start date")
    require_positive_integer(service_days, "service days")
    if service_mode not in {"休周六", "休周日", "週休2日", "連續服務"}:
        raise ValueError("service mode is unsupported")
    if holiday_dates != tuple(sorted(set(holiday_dates))):
        raise ValueError("holiday dates must be canonically ordered")
    if any(type(value) is not date for value in holiday_dates):
        raise TypeError("holiday dates must contain dates")
    if unavailable_dates != tuple(sorted(set(unavailable_dates))):
        raise ValueError("unavailable dates must be canonically ordered")
    if any(type(value) is not date for value in unavailable_dates):
        raise TypeError("unavailable dates must contain dates")
    for label, values in (("manual work", manual_work_dates), ("manual rest", manual_rest_dates)):
        if values != tuple(sorted(set(values))):
            raise ValueError(f"{label} dates must be canonically ordered")
        if any(type(value) is not date for value in values):
            raise TypeError(f"{label} dates must contain dates")
    if set(manual_work_dates) & set(manual_rest_dates):
        raise ValueError("manual work and rest dates overlap")
    rest_weekdays = {
        "休周六": {5},
        "休周日": {6},
        "週休2日": {5, 6},
        "連續服務": set(),
    }[service_mode]
    holidays = set(holiday_dates)
    unavailable = set(unavailable_dates)
    manual_work = set(manual_work_dates)
    manual_rest = set(manual_rest_dates)
    service_dates: list[date] = []
    current = actual_start_date
    while len(service_dates) < service_days:
        if current not in unavailable and current not in manual_rest and (
            current in manual_work
            or (current.weekday() not in rest_weekdays and current not in holidays)
        ):
            service_dates.append(current)
        current += timedelta(days=1)
    return tuple(service_dates)


def calculate_progressive_segment_service_dates(
    new_actual_start_date: date,
    assignments: tuple[ActualStartAssignmentFacts, ...],
    service_mode: str,
    holiday_dates: tuple[date, ...],
    unavailable_staff_dates: tuple[tuple[int, date], ...] = (),
    manual_work_staff_dates: tuple[tuple[int, date], ...] = (),
    manual_rest_staff_dates: tuple[tuple[int, date], ...] = (),
) -> tuple[date, ...]:
    """Recalculate each existing segment from its own consecutive interval."""

    if not assignments:
        raise ActualStartCandidateError(
            ActualStartBlocker.SCHEDULING_ASSIGNMENTS_REQUIRED
        )
    for label, values in (
        ("unavailable", unavailable_staff_dates),
        ("manual work", manual_work_staff_dates),
        ("manual rest", manual_rest_staff_dates),
    ):
        if values != tuple(sorted(set(values))):
            raise ValueError(f"{label} staff dates must be canonically ordered")
        if any(type(staff_id) is not int or staff_id <= 0 or type(day) is not date for staff_id, day in values):
            raise TypeError(f"{label} staff dates are invalid")
    if set(manual_work_staff_dates) & set(manual_rest_staff_dates):
        raise ValueError("manual work and rest staff dates overlap")
    cursor = new_actual_start_date
    result: list[date] = []
    for assignment in assignments:
        if not assignment.service_dates:
            continue
        segment_dates = calculate_service_dates(
            cursor,
            len(assignment.service_dates),
            service_mode,
            holiday_dates,
            tuple(day for staff_id, day in unavailable_staff_dates if staff_id == assignment.staff_id),
            tuple(day for staff_id, day in manual_work_staff_dates if staff_id == assignment.staff_id),
            tuple(day for staff_id, day in manual_rest_staff_dates if staff_id == assignment.staff_id),
        )
        result.extend(segment_dates)
        cursor = segment_dates[-1] + timedelta(days=1)
    return tuple(result)


def date_bound_manual_overrides(
    assignments: tuple[ActualStartAssignmentFacts, ...],
    service_mode: str,
    holiday_dates: tuple[date, ...],
    confirmed_service_dates: tuple[date, ...],
    from_date: date,
    to_date: date,
) -> tuple[tuple[tuple[int, date], ...], tuple[tuple[int, date], ...]]:
    """Retain confirmed official-day choices only for the same date and staff."""

    if from_date > to_date:
        raise ValueError("manual override date range is invalid")
    rest_weekdays = {
        "休周六": {5},
        "休周日": {6},
        "週休2日": {5, 6},
        "連續服務": set(),
    }[service_mode]
    holidays = set(holiday_dates)
    if confirmed_service_dates != tuple(sorted(set(confirmed_service_dates))):
        raise ValueError("confirmed service dates must be canonically ordered")
    confirmed = set(confirmed_service_dates)
    manual_work: set[tuple[int, date]] = set()
    manual_rest: set[tuple[int, date]] = set()
    for assignment in assignments:
        official = set(assignment.service_dates)
        if not official:
            continue
        adjusted_days = dict(assignment.service_hours_overrides)
        current = max(assignment.assigned_start_date, from_date)
        end = min(assignment.assigned_end_date, to_date)
        while current <= end:
            identity = (assignment.staff_id, current)
            default_rest = current.weekday() in rest_weekdays or current in holidays
            if current in official and default_rest:
                if current not in confirmed and current not in adjusted_days:
                    raise ValueError("actual_start_manual_work_confirmation_required")
                manual_work.add(identity)
            elif current not in official and current not in confirmed and not default_rest and confirmed:
                manual_rest.add(identity)
            current += timedelta(days=1)
    return tuple(sorted(manual_work)), tuple(sorted(manual_rest))


def _recalculate_assignments(
    scheduling: ActualStartSchedulingFacts,
    new_actual_start_date: date,
    service_dates: tuple[date, ...],
    service_hours_per_day: float | int,
) -> tuple[ActualStartAssignmentCandidate, ...]:
    assignments = _ordered_assignments(scheduling)
    if service_dates != tuple(sorted(set(service_dates))) or not service_dates:
        raise ActualStartCandidateError(
            ActualStartBlocker.SCHEDULING_SERVICE_DATES_INVALID
        )
    expected_count = sum(len(item.service_dates) for item in assignments)
    if len(service_dates) != expected_count:
        raise ActualStartCandidateError(
            ActualStartBlocker.SCHEDULING_SERVICE_DATES_INVALID
        )
    offset = 0
    segment_start = new_actual_start_date
    result: list[ActualStartAssignmentCandidate] = []
    for assignment in assignments:
        count = len(assignment.service_dates)
        assigned_dates = service_dates[offset:offset + count]
        offset += count
        if assigned_dates and assigned_dates[0] < segment_start:
            raise ActualStartCandidateError(
                ActualStartBlocker.SCHEDULING_SERVICE_DATES_INVALID
            )
        result.append(
            _replacement_assignment(
                assignment,
                segment_start if assigned_dates else assignment.assigned_start_date,
                assigned_dates[-1] if assigned_dates else assignment.assigned_end_date,
                assigned_dates,
                service_hours_per_day,
            )
        )
        if assigned_dates:
            segment_start = assigned_dates[-1] + timedelta(days=1)
    return tuple(result)


def _replacement_assignment(assignment, start, end, service_dates, service_hours_per_day):
    source_hours = dict(assignment.service_hours_overrides)
    overrides = {new: source_hours[old] for old, new in zip(assignment.service_dates, service_dates) if old in source_hours}
    return ActualStartAssignmentCandidate(
        source_assignment_id=assignment.assignment_id,
        staff_id=assignment.staff_id,
        sequence=assignment.sequence,
        assigned_start_date=start,
        assigned_end_date=end,
        service_dates=service_dates,
        actual_hours=sum(overrides.get(day, service_hours_per_day) for day in service_dates),
        service_hours_overrides=tuple(overrides.items()),
        lineage_source_assignment_ids=(assignment.assignment_id,),
    )


def _apply_date_staff_overrides(
    assignments: tuple[ActualStartAssignmentCandidate, ...],
    new_actual_start_date: date,
    service_hours_per_day: float | int,
    date_staff_overrides: tuple[tuple[date, int], ...],
) -> tuple[ActualStartAssignmentCandidate, ...]:
    if not isinstance(date_staff_overrides, tuple):
        raise TypeError("date staff overrides must be a tuple")
    for item in date_staff_overrides:
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or not _is_date(item[0])
            or isinstance(item[1], bool)
            or not isinstance(item[1], int)
            or item[1] <= 0
        ):
            raise ValueError("actual_start_date_staff_overrides_invalid")
    override_days = [day for day, _ in date_staff_overrides]
    if override_days != sorted(set(override_days)):
        raise ValueError("actual_start_date_staff_overrides_invalid")
    override_map = dict(date_staff_overrides)
    all_service_dates = _official_service_dates(assignments)
    if not set(override_map).issubset(all_service_dates):
        raise ValueError("actual_start_date_staff_overrides_invalid")

    day_entries: list[tuple[date, int, int | None, int, int | None]] = []
    for assignment in assignments:
        hours_map = dict(assignment.service_hours_overrides)
        for day in assignment.service_dates:
            effective_staff_id = override_map.get(day, assignment.staff_id)
            day_entries.append((
                day,
                effective_staff_id,
                assignment.source_assignment_id,
                assignment.staff_id,
                hours_map.get(day),
            ))
    day_entries.sort(key=lambda item: item[0])

    groups: list[list[tuple[date, int, int | None, int, int | None]]] = []
    for entry in day_entries:
        if groups and groups[-1][0][1] == entry[1]:
            groups[-1].append(entry)
        else:
            groups.append([entry])

    claimed_primary_ids: set[int] = set()
    result: list[ActualStartAssignmentCandidate] = []
    for sequence, group in enumerate(groups, start=1):
        staff_id = group[0][1]
        segment_dates = tuple(entry[0] for entry in group)
        origin_ids = tuple(sorted({entry[2] for entry in group if entry[2] is not None}))
        same_origin = len(origin_ids) == 1 and all(entry[3] == staff_id for entry in group)
        if same_origin and origin_ids[0] not in claimed_primary_ids:
            claimed_primary_ids.add(origin_ids[0])
            source_assignment_id: int | None = origin_ids[0]
        else:
            source_assignment_id = None
        assigned_start_date = (
            min(new_actual_start_date, segment_dates[0])
            if sequence == 1
            else segment_dates[0]
        )
        assigned_end_date = segment_dates[-1]
        overrides = tuple(
            (entry[0], entry[4])
            for entry in group
            if entry[4] is not None
        )
        actual_hours = sum(
            entry[4] if entry[4] is not None else service_hours_per_day
            for entry in group
        )
        result.append(
            ActualStartAssignmentCandidate(
                source_assignment_id=source_assignment_id,
                staff_id=staff_id,
                sequence=sequence,
                assigned_start_date=assigned_start_date,
                assigned_end_date=assigned_end_date,
                service_dates=segment_dates,
                actual_hours=actual_hours,
                service_hours_overrides=overrides,
                lineage_source_assignment_ids=origin_ids,
            )
        )
    return tuple(result)


def _official_service_dates(
    assignments: tuple[ActualStartAssignmentCandidate, ...],
) -> tuple[date, ...]:
    service_dates = tuple(
        service_date
        for assignment in assignments
        for service_date in assignment.service_dates
    )
    if not service_dates or service_dates != tuple(sorted(set(service_dates))):
        raise ActualStartCandidateError(
            ActualStartBlocker.SCHEDULING_SERVICE_DATES_INVALID
        )
    return service_dates


# Kept cohesive so the fingerprint and returned facts cannot drift.
def _build_candidate(
    order: ActualStartOrderFacts,
    scheduling: ActualStartSchedulingFacts,
    new_actual_start_date: date,
    shift_days: int,
    assignments: tuple[ActualStartAssignmentCandidate, ...],
    service_dates: tuple[date, ...],
) -> ActualStartCandidate:
    kind = _candidate_kind(order.actual_start_date)
    fingerprint = fingerprint_payload(
        _fingerprint_payload(order, scheduling, new_actual_start_date, assignments)
    )
    return ActualStartCandidate(
        order.case_no,
        kind,
        order.aggregate_version,
        scheduling.aggregate_version,
        scheduling.generation_number,
        order.actual_start_date,
        scheduling.root_date,
        new_actual_start_date,
        shift_days,
        assignments,
        service_dates,
        service_dates[-1],
        fingerprint,
    )


def _fingerprint_payload(
    order: ActualStartOrderFacts,
    scheduling: ActualStartSchedulingFacts,
    new_actual_start_date: date,
    assignments: tuple[ActualStartAssignmentCandidate, ...],
) -> dict[str, object]:
    return {
        "case_no": order.case_no,
        "kind": _candidate_kind(order.actual_start_date).value,
        "expected_order_version": order.aggregate_version,
        "expected_scheduling_version": scheduling.aggregate_version,
        "source_generation_number": scheduling.generation_number,
        "original_actual_start_date": _iso_date(order.actual_start_date),
        "original_scheduling_root_date": scheduling.root_date.isoformat(),
        "new_actual_start_date": new_actual_start_date.isoformat(),
        "service_time": order.service_time.canonical_payload(),
        "assignments": tuple(_assignment_payload(item) for item in assignments),
    }


def _assignment_payload(
    assignment: ActualStartAssignmentCandidate,
) -> dict[str, object]:
    expected_default_lineage = (
        (assignment.source_assignment_id,)
        if assignment.source_assignment_id is not None
        else ()
    )
    return {
        "source_assignment_id": assignment.source_assignment_id,
        "staff_id": assignment.staff_id,
        "sequence": assignment.sequence,
        "assigned_start_date": assignment.assigned_start_date.isoformat(),
        "assigned_end_date": assignment.assigned_end_date.isoformat(),
        "service_dates": tuple(
            service_date.isoformat() for service_date in assignment.service_dates
        ),
        "actual_hours": assignment.actual_hours,
        **({"nominal_service_hours_by_date": tuple((day.isoformat(), hours) for day, hours in assignment.nominal_service_hours_by_date)}
           if assignment.nominal_service_hours_by_date else {}),
        **({"service_hours_overrides": tuple((day.isoformat(), hours) for day, hours in assignment.service_hours_overrides)}
           if assignment.service_hours_overrides else {}),
        **({"lineage_source_assignment_ids": assignment.lineage_source_assignment_ids}
           if assignment.lineage_source_assignment_ids
           and assignment.lineage_source_assignment_ids != expected_default_lineage
           else {}),
    }


def _validate_assignment_service_dates(
    assignment: ActualStartAssignmentFacts,
) -> None:
    service_dates = assignment.service_dates
    if not isinstance(service_dates, tuple) or (not service_dates and not assignment.date_adjusted):
        raise ValueError("assignment service dates must be a nonempty tuple")
    if any(not _is_date(service_date) for service_date in service_dates):
        raise TypeError("assignment service dates must contain dates")
    if service_dates != tuple(sorted(set(service_dates))):
        raise ValueError("assignment service dates must be sorted and unique")
    if any(
        service_date < assignment.assigned_start_date
        or service_date > assignment.assigned_end_date
        for service_date in service_dates
    ):
        raise ValueError("assignment service date is outside its interval")
    if (len(dict(assignment.service_hours_overrides)) != len(assignment.service_hours_overrides)
            or any(day not in service_dates or hours not in (4, 8) for day, hours in assignment.service_hours_overrides)):
        raise ValueError("invalid actual start assignment daily service hours")


def _candidate_kind(actual_start_date: date | None) -> ActualStartCandidateKind:
    if actual_start_date is None:
        return ActualStartCandidateKind.FIRST_CONFIRMATION
    return ActualStartCandidateKind.CORRECTION


def _iso_date(value: date | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _fingerprint_value(value: PreviewFingerprint | None) -> str | None:
    if value is None:
        return None
    return value.value


def _validate_optional_fingerprint(value: object, field_name: str) -> None:
    if value is not None and not isinstance(value, PreviewFingerprint):
        raise TypeError(f"{field_name} must be PreviewFingerprint")


def _is_date(value: object) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


def _require_date(value: object, field_name: str) -> None:
    if not _is_date(value):
        raise TypeError(f"{field_name} must be a date")


__all__ = [
    "ActualStartAssignmentCandidate",
    "ActualStartAssignmentFacts",
    "ActualStartBlocker",
    "ActualStartCandidate",
    "ActualStartCandidateError",
    "ActualStartCandidateKind",
    "ActualStartOrderFacts",
    "ActualStartReconfirmationAction",
    "ActualStartReconfirmationCandidate",
    "ActualStartReconfirmationFacts",
    "ActualStartReconfirmationState",
    "ActualStartSchedulingFacts",
    "build_actual_start_candidate",
    "calculate_service_dates",
    "build_actual_start_reconfirmation_candidate",
    "to_scheduling_generation_candidate",
]
