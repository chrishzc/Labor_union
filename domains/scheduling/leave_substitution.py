"""Pure multi-day leave and substitution planning for Scheduling."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum

from domains.orders.financial_service_slices import FinancialServiceSlice, validate_financial_service_slices
from domains.orders.service_day_quota import resolve_service_day_quotas, quota_daily_hours
from domains.scheduling.assignment_plan import (
    AssignmentPlanFacts,
    first_shift_conflict,
)
from domains.scheduling.generation import (
    AssignmentCandidate,
    BufferCandidate,
    SchedulingGenerationCandidate,
)
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.validation import require_positive_integer
from shared_kernel.money import MoneyNTD


_BUFFER_DAY_COUNT = 7
_MAXIMUM_EFFECTIVE_ASSIGNMENTS = 4


class LeaveResolutionType(StrEnum):
    DEFER_FOLLOWING_ASSIGNMENTS = "defer_following_assignments"
    SUBSTITUTE = "substitute"


class LeaveSubstitutionIssue(StrEnum):
    INVALID_INTENT = "invalid_scheduling_intent"
    SERVICE_DATA_LOCKED = "service_data_locked"
    ASSIGNMENT_NOT_FOUND = "assignment_not_found"
    SERVICE_OWNERSHIP_CONFLICT = "service_ownership_conflict"
    COVERAGE_INCOMPLETE = "coverage_incomplete"
    STAFF_OCCUPANCY_CONFLICT = "staff_occupancy_conflict"
    ASSIGNMENT_LIMIT_EXCEEDED = "assignment_limit_exceeded"


class LeaveSubstitutionDomainError(ValueError):
    def __init__(self, issue: LeaveSubstitutionIssue, message: str) -> None:
        super().__init__(message)
        self.issue = issue


@dataclass(frozen=True, slots=True)
class OfficialScheduleFact:
    schedule_id: int
    assignment_id: int
    staff_id: int
    work_date: date
    is_double_pay: bool = False
    service_hours_override: int | None = None

    def __post_init__(self) -> None:
        require_positive_integer(self.schedule_id, "schedule id")
        require_positive_integer(self.assignment_id, "assignment id")
        require_positive_integer(self.staff_id, "staff id")
        _require_date(self.work_date, "work date")
        if not isinstance(self.is_double_pay, bool):
            raise TypeError("double-pay marker must be bool")


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionItem:
    original_schedule_id: int
    work_date: date
    resolution_type: LeaveResolutionType
    substitute_staff_id: int | None = None
    is_double_pay: bool = False
    replacement_work_date: date | None = None

    def __post_init__(self) -> None:
        require_positive_integer(self.original_schedule_id, "original schedule id")
        _require_date(self.work_date, "leave work date")
        if self.replacement_work_date is not None:
            _require_date(self.replacement_work_date, "replacement work date")
        _validate_resolution(self)


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionBatchIntent:
    original_assignment_id: int
    items: tuple[LeaveSubstitutionItem, ...]
    handover_date: date | None = None

    def __post_init__(self) -> None:
        require_positive_integer(
            self.original_assignment_id,
            "original assignment id",
        )
        _validate_batch_items(self.items)
        if self.handover_date is not None:
            _require_date(self.handover_date, "handover date")


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionFacts:
    assignment_plan: AssignmentPlanFacts
    official_schedules: tuple[OfficialScheduleFact, ...]
    service_data_locked: bool
    fixed_rest_weekdays: tuple[int, ...] = ()
    approved_holiday_work_dates: tuple[date, ...] = ()
    business_date: date | None = None
    ordered_adjustments_require_restore: bool = False
    financial_service_slices: tuple[FinancialServiceSlice, ...] = ()
    preserve_financial_payee: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.official_schedules, tuple):
            raise TypeError("official schedules must be a tuple")
        if not isinstance(self.service_data_locked, bool):
            raise TypeError("service-data lock marker must be bool")
        if self.fixed_rest_weekdays != tuple(sorted(set(self.fixed_rest_weekdays))):
            raise ValueError("fixed rest weekdays must be canonical")
        if any(type(value) is not int or not 0 <= value <= 6 for value in self.fixed_rest_weekdays):
            raise TypeError("fixed rest weekdays must be weekday integers")
        if self.approved_holiday_work_dates != tuple(sorted(set(self.approved_holiday_work_dates))):
            raise ValueError("approved holiday work dates must be canonical")
        if any(type(value) is not date for value in self.approved_holiday_work_dates):
            raise TypeError("approved holiday work dates must be calendar dates")
        _validate_schedule_facts(self)


@dataclass(frozen=True, slots=True)
class LeaveOutcomeCandidate:
    item_index: int
    original_schedule_id: int
    original_assignment_id: int
    original_staff_id: int
    original_work_date: date
    resolution_type: LeaveResolutionType
    leave_occupancy_date: date
    resulting_service_date: date
    resulting_staff_id: int
    resulting_assignment_key: str
    is_double_pay: bool


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionCandidate:
    scheduling: SchedulingGenerationCandidate
    outcomes: tuple[LeaveOutcomeCandidate, ...]
    impacted_staff_ids: tuple[int, ...]
    fingerprint: PreviewFingerprint
    financial_service_slices: tuple[FinancialServiceSlice, ...] = ()
    original_assignment_floor_fees: tuple[tuple[str, MoneyNTD], ...] = ()


@dataclass(frozen=True, slots=True)
class _ServiceOwner:
    service_date: date
    staff_id: int
    source_assignment_id: int
    source_schedule_id: int
    is_double_pay: bool
    service_hours_override: int | None
    nominal_hours: Decimal | None = None


# The invariant order is visible here so validation cannot drift between callers.
def build_leave_substitution_candidate(
    facts: LeaveSubstitutionFacts,
    intent: LeaveSubstitutionBatchIntent,
    holiday_rest_dates: tuple[date, ...] = (),
) -> LeaveSubstitutionCandidate:
    if facts.service_data_locked:
        raise LeaveSubstitutionDomainError(
            LeaveSubstitutionIssue.SERVICE_DATA_LOCKED,
            "service data is permanently locked",
        )
    _validate_ordered_transition_source(facts)
    selected = _selected_schedule_facts(facts, intent)
    _validate_handover(facts, intent)
    transformed = _transform_service_ownership(
        facts,
        intent,
        selected,
        () if intent.handover_date is not None else _canonical_holiday_rest_dates(holiday_rest_dates),
    )
    assignments = _build_assignments(facts, intent, transformed)
    buffers = _build_buffers(assignments, facts.assignment_plan.service_started)
    conflict = first_shift_conflict(
        facts.assignment_plan.case_no,
        facts.assignment_plan.service_time,
        assignments,
        facts.assignment_plan.external_occupancy,
        service_day_quotas=facts.assignment_plan.service_day_quotas,
    )
    if conflict is not None:
        _raise_occupancy(f"staff {conflict.staff_id}: {conflict.source_case_no} on {conflict.occupancy_date}")
    scheduling = _build_generation(facts.assignment_plan, assignments, buffers)
    outcomes = _build_outcomes(intent, selected, transformed, assignments)
    slices = _transformed_financial_slices(facts, assignments, transformed)
    fingerprint = fingerprint_payload({
        **_candidate_payload(facts, intent, scheduling, outcomes),
        **({"financial_service_slices": [item.canonical_payload() for item in slices]}
           if slices else {}),
    })
    return LeaveSubstitutionCandidate(
        scheduling=scheduling,
        outcomes=outcomes,
        impacted_staff_ids=_impacted_staff_ids(facts, intent),
        fingerprint=fingerprint,
        financial_service_slices=slices,
    )


def _transformed_financial_slices(facts, assignments, transformed):
    if not facts.financial_service_slices:
        return ()
    validate_financial_service_slices(facts.financial_service_slices)
    before = {row.work_date: row for row in facts.official_schedules}
    after_by_source = {row.source_schedule_id: row for row in transformed}
    target = {day: assignment for assignment in assignments for day in assignment.service_dates}
    actual_before = {}
    result = []
    for item in facts.financial_service_slices:
        original = before.get(item.effective_date)
        if original is None or original.staff_id != item.effective_staff_id:
            _raise_coverage("leave_financial_slice_lineage_invalid")
        actual_before[item.effective_date] = actual_before.get(item.effective_date, Decimal(0)) + item.hours
        if not facts.preserve_financial_payee and item.payee_staff_id != item.effective_staff_id:
            # A prior frozen ordinary leave can deliberately retain a different
            # financial payee. A later financial transition needs its historical
            # obligation owner before it may transfer that protected balance.
            _raise_coverage("leave_financial_slice_lineage_invalid")
        changed = after_by_source[original.schedule_id]
        owner = target[changed.service_date]
        if owner.staff_id != changed.staff_id:
            _raise_coverage("leave_financial_slice_lineage_invalid")
        result.append(replace(
            item, effective_date=changed.service_date, effective_staff_id=changed.staff_id,
            payee_assignment_identity=(item.payee_assignment_identity if facts.preserve_financial_payee
                                       else owner.candidate_key),
            payee_staff_id=(item.payee_staff_id if facts.preserve_financial_payee else owner.staff_id),
            double_pay=item.double_pay if changed.service_date == item.effective_date else False,
        ))
    expected = {item.work_date: _source_day_hours(facts, item) for item in facts.official_schedules}
    if actual_before != expected:
        _raise_coverage("leave_financial_slice_lineage_invalid")
    rows = tuple(sorted(result, key=lambda item: (item.effective_date, item.source_date, item.offset)))
    validate_financial_service_slices(rows)
    return rows


def _source_day_hours(facts, row):
    if row.service_hours_override is not None:
        return Decimal(row.service_hours_override)
    if facts.assignment_plan.service_day_quotas:
        return next(item.nominal_hours for item in _source_quota_membership(facts)
                    if item.occurred_on == row.work_date)
    return Decimal(str(facts.assignment_plan.service_hours_per_day))


def _validate_handover(facts, intent):
    if intent.handover_date is None:
        return
    if not facts.assignment_plan.service_started:
        _raise_invalid("handover_service_not_started")
    if facts.business_date is None or intent.handover_date < facts.business_date:
        _raise_invalid("handover_date_in_past")
    remaining = tuple(row for row in facts.official_schedules
                      if row.assignment_id == intent.original_assignment_id
                      and row.work_date >= intent.handover_date)
    if not remaining:
        _raise_invalid("handover_remaining_service_missing")
    if tuple(item.original_schedule_id for item in intent.items) != tuple(row.schedule_id for row in remaining):
        _raise_invalid("handover_remaining_service_changed")
    if len({item.substitute_staff_id for item in intent.items}) != 1:
        _raise_invalid("handover_requires_one_successor")
    if any(item.resolution_type is not LeaveResolutionType.SUBSTITUTE for item in intent.items):
        _raise_invalid("handover_must_preserve_service_terms")


def _validate_resolution(item: LeaveSubstitutionItem) -> None:
    if not isinstance(item.resolution_type, LeaveResolutionType):
        raise TypeError("leave resolution type is invalid")
    if not isinstance(item.is_double_pay, bool):
        raise TypeError("double-pay marker must be bool")
    if item.resolution_type is LeaveResolutionType.SUBSTITUTE:
        require_positive_integer(item.substitute_staff_id, "substitute staff id")
        return
    if item.substitute_staff_id is not None:
        _raise_invalid("deferred leave cannot specify substitute staff")
    if item.is_double_pay:
        _raise_invalid("deferred leave cannot create a double-pay event")
    if item.replacement_work_date == item.work_date:
        _raise_invalid("replacement work date must differ from the original work date")


def _validate_batch_items(items: tuple[LeaveSubstitutionItem, ...]) -> None:
    if not isinstance(items, tuple):
        _raise_invalid("leave batch items must be a tuple")
    if any(not isinstance(item, LeaveSubstitutionItem) for item in items):
        raise TypeError("leave batch contains an invalid item")
    ordered = tuple(sorted(items, key=lambda item: (item.work_date, item.original_schedule_id)))
    if items != ordered:
        _raise_invalid("leave batch items must be canonically ordered")
    schedule_ids = tuple(item.original_schedule_id for item in items)
    work_dates = tuple(item.work_date for item in items)
    if len(schedule_ids) != len(set(schedule_ids)):
        _raise_invalid("leave batch repeats an original schedule")
    if len(work_dates) != len(set(work_dates)):
        _raise_invalid("leave batch repeats a work date")
    if any(item.replacement_work_date is not None for item in items) and any(
        item.resolution_type is LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS
        and item.replacement_work_date is None
        for item in items
    ):
        _raise_invalid("specified replacement dates cannot be mixed with automatic deferral")


def _validate_schedule_facts(facts: LeaveSubstitutionFacts) -> None:
    schedules = facts.official_schedules
    if any(not isinstance(item, OfficialScheduleFact) for item in schedules):
        raise TypeError("official schedules contain an invalid value")
    ordered = tuple(sorted(schedules, key=lambda item: (item.work_date, item.schedule_id)))
    if schedules != ordered:
        raise ValueError("official schedules must be canonically ordered")
    if len({item.schedule_id for item in schedules}) != len(schedules):
        raise ValueError("official schedule identity is duplicated")
    if len({item.work_date for item in schedules}) != len(schedules):
        _raise_ownership("one service date has multiple official owners")
    expected_days = facts.assignment_plan.contracted_service_days
    daily_hours = facts.assignment_plan.service_hours_per_day
    if (not facts.assignment_plan.service_day_quotas
            and sum(item.service_hours_override or daily_hours for item in schedules) != expected_days * daily_hours):
        _raise_coverage("official service days do not conserve the contract")
    _validate_schedule_assignment_ownership(facts)


def _validate_ordered_transition_source(facts: LeaveSubstitutionFacts) -> None:
    quotas = facts.assignment_plan.service_day_quotas
    if not quotas:
        return
    if facts.ordered_adjustments_require_restore:
        _raise_coverage("leave_ordered_date_adjustment_requires_restore")
    nominal = {row.occurred_on: row.nominal_hours for row in _source_quota_membership(facts)}
    if sum((item.service_hours_override or nominal[item.work_date] for item in facts.official_schedules),
           Decimal(0)) != sum(quota_daily_hours(quotas), Decimal(0)):
        _raise_coverage("official service days do not conserve the contract")


def _source_quota_membership(facts: LeaveSubstitutionFacts):
    quotas = facts.assignment_plan.service_day_quotas
    days = tuple(sorted(item.work_date for item in facts.official_schedules))
    overrides = {
        item.work_date: Decimal(item.service_hours_override)
        for item in facts.official_schedules if item.service_hours_override is not None
    }
    try:
        if facts.financial_service_slices:
            hours = {}
            for item in facts.financial_service_slices:
                hours[item.effective_date] = hours.get(item.effective_date, Decimal(0)) + item.hours
            if set(hours) != set(days) or any(hours[day] != value for day, value in overrides.items()):
                _raise_coverage("leave_financial_slice_lineage_invalid")
            resolved = resolve_service_day_quotas(quotas, days, day_hours=hours, allocate_by_hours=True)
            origin = validate_financial_service_slices(facts.financial_service_slices)
            source = {row.occurred_on: row.quota_index for row in resolve_service_day_quotas(
                quotas, tuple(origin), day_hours={day: pieces[0].source_day_hours for day, pieces in origin.items()},
                allocate_by_hours=False,
            )}
            physical = {row.occurred_on: row.quota_index for row in resolved}
            if any(source[item.source_date] != physical[item.effective_date]
                   for item in facts.financial_service_slices):
                _raise_coverage("pricing_service_plan_boundary_split_not_allowed")
            return resolved
        return resolve_service_day_quotas(quotas, days, day_hours=overrides)
    except ValueError as error:
        _raise_coverage(str(error))


def _validate_schedule_assignment_ownership(facts: LeaveSubstitutionFacts) -> None:
    assignments = {
        item.assignment_id: item
        for item in facts.assignment_plan.effective_assignments
    }
    for schedule in facts.official_schedules:
        assignment = assignments.get(schedule.assignment_id)
        if assignment is None or assignment.staff_id != schedule.staff_id:
            _raise_ownership("official schedule owner is not effective")
        if schedule.work_date not in assignment.official_service_dates:
            _raise_ownership("official schedule date is absent from its assignment")


def _selected_schedule_facts(
    facts: LeaveSubstitutionFacts,
    intent: LeaveSubstitutionBatchIntent,
) -> dict[date, OfficialScheduleFact]:
    by_id = {item.schedule_id: item for item in facts.official_schedules}
    selected: dict[date, OfficialScheduleFact] = {}
    for item in intent.items:
        schedule = by_id.get(item.original_schedule_id)
        if schedule is None or schedule.work_date != item.work_date:
            _raise_ownership("leave item does not match an official schedule")
        if schedule.assignment_id != intent.original_assignment_id:
            _raise_assignment("leave item belongs to another assignment")
        if item.substitute_staff_id == schedule.staff_id:
            _raise_invalid("substitute staff must differ from the original owner")
        selected[item.work_date] = schedule
    return selected


def _transform_service_ownership(
    facts: LeaveSubstitutionFacts,
    intent: LeaveSubstitutionBatchIntent,
    selected: dict[date, OfficialScheduleFact],
    holiday_rest_dates: tuple[date, ...],
) -> tuple[_ServiceOwner, ...]:
    intent_by_date = {item.work_date: item for item in intent.items}
    deferred_dates = tuple(
        item.work_date
        for item in intent.items
        if item.resolution_type is LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS
    )
    specified_replacements = {
        item.work_date: item.replacement_work_date
        for item in intent.items
        if item.replacement_work_date is not None
    }
    recalculate_existing_dates = not specified_replacements and bool(
        deferred_dates or holiday_rest_dates
    )
    transformed = []
    previous_service_date = None
    for row in facts.official_schedules:
        item = intent_by_date.get(row.work_date)
        if row.work_date in specified_replacements:
            service_date = specified_replacements[row.work_date]
            if _is_rest_date(service_date, holiday_rest_dates, facts):
                _raise_invalid("specified replacement date is a rest date")
        elif recalculate_existing_dates and (
            not deferred_dates or row.work_date >= deferred_dates[0]
        ):
            base_date = row.work_date + timedelta(
                days=sum(deferred_date <= row.work_date for deferred_date in deferred_dates)
            )
            service_date = _next_service_date(
                base_date,
                previous_service_date,
                holiday_rest_dates,
                facts,
            )
        else:
            service_date = row.work_date
        transformed.append(
            _ServiceOwner(
                service_date,
                row.staff_id if item is None or item.resolution_type is not LeaveResolutionType.SUBSTITUTE else item.substitute_staff_id,
                row.assignment_id,
                row.schedule_id,
                False,
                row.service_hours_override,
            )
        )
        if recalculate_existing_dates and (
            not deferred_dates or row.work_date >= deferred_dates[0]
        ):
            previous_service_date = service_date
    transformed = tuple(sorted(transformed, key=lambda value: (value.service_date, value.source_schedule_id)))
    quotas = facts.assignment_plan.service_day_quotas
    if quotas:
        dates = tuple(item.service_date for item in transformed)
        if dates != tuple(sorted(set(dates))):
            _raise_ownership("leave transition creates duplicate service ownership")
        source = {row.occurred_on: row for row in _source_quota_membership(facts)}
        source_date_by_schedule = {row.schedule_id: row.work_date for row in facts.official_schedules}
        source_by_target = {
            row.service_date: source[source_date_by_schedule[row.source_schedule_id]]
            for row in transformed
        }
        overrides = {row.service_date: Decimal(row.service_hours_override)
                     for row in transformed if row.service_hours_override is not None}
        try:
            if facts.financial_service_slices:
                target = resolve_service_day_quotas(
                    quotas, dates,
                    day_hours={day: item.nominal_hours for day, item in source_by_target.items()},
                    allocate_by_hours=True,
                )
            else:
                target = resolve_service_day_quotas(quotas, dates, day_hours=overrides)
        except ValueError as error:
            _raise_coverage(str(error))
        # Do not let a leave move reclassify the financial plan of existing
        # service, including an adjusted date whose real duration is 4 hours.
        if any(source_by_target[row.occurred_on].quota_index != row.quota_index
               or source_by_target[row.occurred_on].nominal_hours != row.nominal_hours
               for row in target):
            _raise_coverage("pricing_service_plan_boundary_split_not_allowed")
        transformed = tuple(replace(item, nominal_hours=source_by_target[item.service_date].nominal_hours)
                            for item in transformed)
    _validate_transformed_service_rows(facts, transformed, selected)
    return transformed


def _canonical_holiday_rest_dates(values: tuple[date, ...]) -> tuple[date, ...]:
    if not isinstance(values, tuple) or any(not isinstance(value, date) for value in values):
        raise TypeError("holiday rest dates must be a tuple of dates")
    if values != tuple(sorted(set(values))):
        raise ValueError("holiday rest dates must be canonically ordered")
    return values


def _next_service_date(base_date, previous_service_date, holiday_rest_dates, facts):
    service_date = base_date
    if previous_service_date is not None:
        service_date = max(service_date, previous_service_date + timedelta(days=1))
    while _is_rest_date(service_date, holiday_rest_dates, facts):
        service_date += timedelta(days=1)
    return service_date


def _is_rest_date(service_date, holiday_rest_dates, facts):
    if service_date in facts.approved_holiday_work_dates:
        return False
    return (
        service_date in holiday_rest_dates
        or service_date.weekday() in facts.fixed_rest_weekdays
    )


# One row owns the defer offset and substitution ownership decision together.
def _transform_service_row(
    row: OfficialScheduleFact,
    item: LeaveSubstitutionItem | None,
    deferred_dates: tuple[date, ...],
) -> _ServiceOwner:
    offset = sum(deferred_date <= row.work_date for deferred_date in deferred_dates)
    resulting_date = row.work_date + timedelta(days=offset)
    if item is None or item.resolution_type is not LeaveResolutionType.SUBSTITUTE:
        return _ServiceOwner(
            resulting_date,
            row.staff_id,
            row.assignment_id,
            row.schedule_id,
            row.is_double_pay,
            row.service_hours_override,
        )
    return _ServiceOwner(
        resulting_date,
        item.substitute_staff_id,
        row.assignment_id,
        row.schedule_id,
        item.is_double_pay,
        row.service_hours_override,
    )


def _validate_transformed_service_rows(
    facts: LeaveSubstitutionFacts,
    transformed: tuple[_ServiceOwner, ...],
    selected: dict[date, OfficialScheduleFact],
) -> None:
    del selected
    dates = tuple(item.service_date for item in transformed)
    if dates != tuple(sorted(set(dates))):
        _raise_ownership("leave transition creates duplicate service ownership")
    daily_hours = facts.assignment_plan.service_hours_per_day
    quotas = facts.assignment_plan.service_day_quotas
    expected_hours = sum(quota_daily_hours(quotas), Decimal(0)) if quotas else (
        facts.assignment_plan.contracted_service_days * daily_hours
    )
    if sum(_row_hours(item, daily_hours) for item in transformed) != expected_hours:
        _raise_coverage("leave transition changes contracted service quantity")


def _build_assignments(
    facts: LeaveSubstitutionFacts,
    intent: LeaveSubstitutionBatchIntent,
    rows: tuple[_ServiceOwner, ...],
) -> tuple[AssignmentCandidate, ...]:
    assignments = _source_assignment_candidates(facts, intent, rows)
    assignments += _substitute_assignment_candidates(facts, intent, rows)
    ordered = tuple(sorted(assignments, key=_assignment_sort_key))
    if len(ordered) > _MAXIMUM_EFFECTIVE_ASSIGNMENTS:
        raise LeaveSubstitutionDomainError(
            LeaveSubstitutionIssue.ASSIGNMENT_LIMIT_EXCEEDED,
            "leave transition would exceed four effective assignments",
        )
    resequenced = tuple(
        _resequence_assignment(facts.assignment_plan, assignment, index + 1)
        for index, assignment in enumerate(ordered)
    )
    _validate_assignment_intervals(resequenced)
    return resequenced


def _source_assignment_candidates(
    facts: LeaveSubstitutionFacts,
    intent: LeaveSubstitutionBatchIntent,
    rows: tuple[_ServiceOwner, ...],
) -> tuple[AssignmentCandidate, ...]:
    result = []
    for assignment in facts.assignment_plan.effective_assignments:
        assignment_rows = tuple(
            row
            for row in rows
            if row.source_assignment_id == assignment.assignment_id
            and row.staff_id == assignment.staff_id
        )
        if not assignment_rows:
            continue
        result.append(
            _build_source_assignment(facts, intent, assignment, assignment_rows)
        )
    return tuple(result)


# All source-family conservation fields must be constructed from one snapshot.
def _build_source_assignment(
    facts: LeaveSubstitutionFacts,
    intent: LeaveSubstitutionBatchIntent,
    assignment,
    rows: tuple[_ServiceOwner, ...],
) -> AssignmentCandidate:
    if assignment.assigned_start_date is None or assignment.assigned_end_date is None:
        _raise_assignment("effective assignment interval is incomplete")
    return AssignmentCandidate(
        candidate_key="pending-sequence",
        source_assignment_id=assignment.assignment_id,
        staff_id=assignment.staff_id,
        sequence=1,
        assigned_start_date=min(row.service_date for row in rows),
        assigned_end_date=max(row.service_date for row in rows),
        service_dates=tuple(row.service_date for row in rows),
        actual_hours=sum(_row_hours(row, facts.assignment_plan.service_hours_per_day) for row in rows),
        lineage_source_assignment_ids=(assignment.assignment_id,),
        double_pay_dates=tuple(
            row.service_date for row in rows if row.is_double_pay
        ),
        service_hours_overrides=_service_hour_overrides(rows),
        nominal_service_hours_by_date=_nominal_hours(rows),
    )


# Consecutive substitute service rows share one assignment; each outcome keeps its own schedule lineage.
def _substitute_assignment_candidates(
    facts: LeaveSubstitutionFacts,
    intent: LeaveSubstitutionBatchIntent,
    rows: tuple[_ServiceOwner, ...],
) -> tuple[AssignmentCandidate, ...]:
    if intent.handover_date is not None:
        selected_ids = {item.original_schedule_id for item in intent.items}
        selected = tuple(row for row in rows if row.source_schedule_id in selected_ids)
        return (AssignmentCandidate(
            candidate_key="pending-sequence",
            source_assignment_id=intent.original_assignment_id,
            staff_id=intent.items[0].substitute_staff_id,
            sequence=1,
            assigned_start_date=selected[0].service_date,
            assigned_end_date=selected[-1].service_date,
            service_dates=tuple(row.service_date for row in selected),
            actual_hours=sum(_row_hours(row, facts.assignment_plan.service_hours_per_day) for row in selected),
            lineage_source_assignment_ids=(intent.original_assignment_id,),
            double_pay_dates=tuple(row.service_date for row in selected if row.is_double_pay),
            service_hours_overrides=_service_hour_overrides(selected),
            nominal_service_hours_by_date=_nominal_hours(selected),
        ),)
    selected_ids={item.original_schedule_id for item in intent.items
                  if item.resolution_type is LeaveResolutionType.SUBSTITUTE}
    runs=[]
    current=[]
    for row in rows:
        if row.source_schedule_id not in selected_ids:
            if current:runs.append(tuple(current));current=[]
            continue
        if current and (current[-1].staff_id,current[-1].source_assignment_id)!=(row.staff_id,row.source_assignment_id):
            runs.append(tuple(current));current=[]
        current.append(row)
    if current:runs.append(tuple(current))
    return tuple(AssignmentCandidate(
        candidate_key="pending-sequence",
        source_assignment_id=run[0].source_assignment_id,
        staff_id=run[0].staff_id,
        sequence=1,
        assigned_start_date=run[0].service_date,
        assigned_end_date=run[-1].service_date,
        service_dates=tuple(row.service_date for row in run),
        actual_hours=sum(_row_hours(row, facts.assignment_plan.service_hours_per_day) for row in run),
        lineage_source_assignment_ids=(run[0].source_assignment_id,),
        double_pay_dates=tuple(row.service_date for row in run if row.is_double_pay),
        service_hours_overrides=_service_hour_overrides(run),
        nominal_service_hours_by_date=_nominal_hours(run),
    ) for run in runs)


def _row_hours(row, default_hours):
    return row.service_hours_override or row.nominal_hours or default_hours


def _nominal_hours(rows):
    return tuple((row.service_date, row.nominal_hours) for row in rows if row.nominal_hours is not None)


def _service_hour_overrides(rows):
    return tuple((row.service_date, row.service_hours_override) for row in rows if row.service_hours_override is not None)


def _assignment_sort_key(assignment: AssignmentCandidate):
    return (
        assignment.assigned_start_date,
        assignment.service_dates[0],
        assignment.assigned_end_date,
        assignment.staff_id,
    )


def _resequence_assignment(
    facts: AssignmentPlanFacts,
    assignment: AssignmentCandidate,
    sequence: int,
) -> AssignmentCandidate:
    return AssignmentCandidate(
        candidate_key=f"{facts.case_no}:g{facts.scheduling_generation + 1}:a{sequence}",
        source_assignment_id=assignment.source_assignment_id,
        staff_id=assignment.staff_id,
        sequence=sequence,
        assigned_start_date=assignment.assigned_start_date,
        assigned_end_date=assignment.assigned_end_date,
        service_dates=assignment.service_dates,
        actual_hours=assignment.actual_hours,
        lineage_source_assignment_ids=assignment.lineage_source_assignment_ids,
        double_pay_dates=assignment.double_pay_dates,
        service_hours_overrides=assignment.service_hours_overrides,
        nominal_service_hours_by_date=assignment.nominal_service_hours_by_date,
    )


def _validate_assignment_intervals(
    assignments: tuple[AssignmentCandidate, ...],
) -> None:
    occupied: set[tuple[int, date]] = set()
    for assignment in assignments:
        for occupied_date in _inclusive_dates(
            assignment.assigned_start_date,
            assignment.assigned_end_date,
        ):
            identity = (assignment.staff_id, occupied_date)
            if identity in occupied:
                _raise_occupancy("one caregiver has overlapping assignment intervals")
            occupied.add(identity)


def _build_buffers(
    assignments: tuple[AssignmentCandidate, ...],
    service_started: bool,
) -> tuple[BufferCandidate, ...]:
    return tuple(
        BufferCandidate(
            candidate_key=f"{assignment.candidate_key}:buffer",
            staff_id=assignment.staff_id,
            dates=tuple(
                assignment.assigned_end_date + timedelta(days=offset)
                for offset in range(1, _BUFFER_DAY_COUNT + 1)
            ),
            active=not service_started,
        )
        for assignment in assignments
    )


def _build_generation(
    facts: AssignmentPlanFacts,
    assignments: tuple[AssignmentCandidate, ...],
    buffers: tuple[BufferCandidate, ...],
) -> SchedulingGenerationCandidate:
    cancelled_ids = tuple(
        item.assignment_id
        for item in sorted(facts.effective_assignments, key=lambda item: item.sequence)
    )
    return SchedulingGenerationCandidate(
        case_no=facts.case_no,
        generation_number=facts.scheduling_generation + 1,
        expected_aggregate_version=facts.scheduling_version,
        resulting_aggregate_version=facts.scheduling_version + 1,
        cancelled_assignment_ids=cancelled_ids,
        assignments=assignments,
        buffers=buffers,
    )


def _build_outcomes(
    intent: LeaveSubstitutionBatchIntent,
    selected: dict[date, OfficialScheduleFact],
    transformed: tuple[_ServiceOwner, ...],
    assignments: tuple[AssignmentCandidate, ...],
) -> tuple[LeaveOutcomeCandidate, ...]:
    transformed_by_schedule = {item.source_schedule_id: item for item in transformed}
    deferred_dates = _deferred_dates(intent)
    return tuple(
        _build_outcome(
            index,
            item,
            selected[item.work_date],
            transformed_by_schedule[item.original_schedule_id],
            assignments,
            deferred_dates,
        )
        for index, item in enumerate(intent.items)
    )


# Outcome lineage and resulting assignment ownership must be emitted together.
def _build_outcome(
    index,
    item,
    original,
    resulting,
    assignments,
    deferred_dates,
):
    assignment_key = next(
        assignment.candidate_key
        for assignment in assignments
        if resulting.service_date in assignment.service_dates
    )
    return LeaveOutcomeCandidate(
        item_index=index,
        original_schedule_id=original.schedule_id,
        original_assignment_id=original.assignment_id,
        original_staff_id=original.staff_id,
        original_work_date=original.work_date,
        resolution_type=item.resolution_type,
        leave_occupancy_date=(
            item.work_date
            + timedelta(
                days=sum(
                    value < item.work_date for value in deferred_dates
                )
            )
        ),
        resulting_service_date=resulting.service_date,
        resulting_staff_id=resulting.staff_id,
        resulting_assignment_key=assignment_key,
        is_double_pay=resulting.is_double_pay,
    )


def _deferred_dates(
    intent: LeaveSubstitutionBatchIntent,
) -> tuple[date, ...]:
    return tuple(
        item.work_date
        for item in intent.items
        if item.resolution_type is LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS
        and item.replacement_work_date is None
    )


def _impacted_staff_ids(
    facts: LeaveSubstitutionFacts,
    intent: LeaveSubstitutionBatchIntent,
) -> tuple[int, ...]:
    staff_ids = {
        item.staff_id for item in facts.assignment_plan.effective_assignments
    }
    staff_ids.update(
        item.substitute_staff_id
        for item in intent.items
        if item.substitute_staff_id is not None
    )
    return tuple(sorted(staff_ids))


def _candidate_payload(facts, intent, scheduling, outcomes):
    return {
        **({"handover_date": intent.handover_date.isoformat()} if intent.handover_date else {}),
        "case_no": facts.assignment_plan.case_no,
        "versions": {
            "order": facts.assignment_plan.order_version,
            "scheduling": facts.assignment_plan.scheduling_version,
            "client_finance": facts.assignment_plan.client_finance_version,
            "payroll": facts.assignment_plan.payroll_version,
        },
        "original_assignment_id": intent.original_assignment_id,
        "calendar_policy": {
            "fixed_rest_weekdays": facts.fixed_rest_weekdays,
            "approved_holiday_work_dates": tuple(
                value.isoformat() for value in facts.approved_holiday_work_dates
            ),
        },
        "items": tuple(_item_payload(item) for item in intent.items),
        "generation": _generation_payload(scheduling),
        "outcomes": tuple(_outcome_payload(item) for item in outcomes),
    }


def _item_payload(item: LeaveSubstitutionItem) -> dict[str, object]:
    return {
        "original_schedule_id": item.original_schedule_id,
        "work_date": item.work_date.isoformat(),
        "resolution_type": item.resolution_type.value,
        "substitute_staff_id": item.substitute_staff_id,
        "is_double_pay": item.is_double_pay,
        "replacement_work_date": (
            None
            if item.replacement_work_date is None
            else item.replacement_work_date.isoformat()
        ),
    }


# The complete generation projection participates in one deterministic fingerprint.
def _generation_payload(candidate: SchedulingGenerationCandidate):
    return {
        "number": candidate.generation_number,
        "cancelled_assignment_ids": candidate.cancelled_assignment_ids,
        "assignments": tuple(
            {
                "key": item.candidate_key,
                "staff_id": item.staff_id,
                "sequence": item.sequence,
                "start": item.assigned_start_date.isoformat(),
                "end": item.assigned_end_date.isoformat(),
                "service_dates": tuple(value.isoformat() for value in item.service_dates),
                "actual_hours": item.actual_hours,
                "lineage": item.lineage_source_assignment_ids,
                "double_pay_dates": tuple(
                    value.isoformat() for value in item.double_pay_dates
                ),
                **({"daily_hours": tuple((day.isoformat(), hours) for day, hours in item.service_hours_overrides)}
                   if item.service_hours_overrides else {}),
                **({"nominal_hours": tuple((day.isoformat(), hours) for day, hours in item.nominal_service_hours_by_date)}
                   if item.nominal_service_hours_by_date else {}),
            }
            for item in candidate.assignments
        ),
    }


def _outcome_payload(item: LeaveOutcomeCandidate):
    return {
        "item_index": item.item_index,
        "original_schedule_id": item.original_schedule_id,
        "original_assignment_id": item.original_assignment_id,
        "original_work_date": item.original_work_date.isoformat(),
        "resolution_type": item.resolution_type.value,
        "leave_occupancy_date": item.leave_occupancy_date.isoformat(),
        "resulting_service_date": item.resulting_service_date.isoformat(),
        "resulting_staff_id": item.resulting_staff_id,
        "resulting_assignment_key": item.resulting_assignment_key,
        "is_double_pay": item.is_double_pay,
    }


def _inclusive_dates(start_date: date, end_date: date) -> tuple[date, ...]:
    return tuple(
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
    )


def _require_date(value: object, field_name: str) -> None:
    if type(value) is not date:
        raise TypeError(f"{field_name} must be a calendar date")


def _raise_invalid(message: str) -> None:
    raise LeaveSubstitutionDomainError(
        LeaveSubstitutionIssue.INVALID_INTENT,
        message,
    )


def _raise_assignment(message: str) -> None:
    raise LeaveSubstitutionDomainError(
        LeaveSubstitutionIssue.ASSIGNMENT_NOT_FOUND,
        message,
    )


def _raise_ownership(message: str) -> None:
    raise LeaveSubstitutionDomainError(
        LeaveSubstitutionIssue.SERVICE_OWNERSHIP_CONFLICT,
        message,
    )


def _raise_coverage(message: str) -> None:
    raise LeaveSubstitutionDomainError(
        LeaveSubstitutionIssue.COVERAGE_INCOMPLETE,
        message,
    )


def _raise_occupancy(message: str) -> None:
    raise LeaveSubstitutionDomainError(
        LeaveSubstitutionIssue.STAFF_OCCUPANCY_CONFLICT,
        message,
    )
