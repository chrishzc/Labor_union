"""A Terms shortening may retain complete, verified original pricing days."""
from dataclasses import dataclass, replace
from decimal import Decimal

from domains.orders.financial_service_slices import FinancialServiceSlice, validate_financial_service_slices
from domains.orders.service_day_quota import quota_daily_hours
from shared_kernel.money import MoneyNTD
from domains.scheduling.generation import (
    SchedulingGenerationCandidate, _build_assignment, _build_buffer, _validate_candidate_occupancy,
)


_ERROR = "ordered_adjusted_shortening_requires_complete_source_days"


@dataclass(frozen=True, slots=True)
class AdjustedShortening:
    scheduling: SchedulingGenerationCandidate
    slices: tuple[FinancialServiceSlice, ...]
    before_slices: tuple[FinancialServiceSlice, ...]
    original_assignment_floor_fees: tuple[tuple[str, MoneyNTD], ...] = ()


def build_adjusted_shortening(facts, proposed, dates, allocations, assignment_dates, slices):
    """Only a proven, unchanged physical subset of a complete original-day prefix."""
    current = facts.order.terms
    if (not slices or not current.ordered_pricing_choices or not proposed.ordered_pricing_choices
            or proposed.service_days >= current.service_days
            or proposed.service_time != current.service_time
            or proposed.service_hours_per_day != current.service_hours_per_day):
        raise ValueError(_ERROR)
    remaining = proposed.service_days
    expected = []
    for choice in current.ordered_pricing_choices:
        if remaining <= 0:
            break
        count = min(remaining, choice.service_days)
        expected.append(replace(choice, service_days=count))
        remaining -= count
    if remaining or tuple(expected) != proposed.ordered_pricing_choices:
        raise ValueError(_ERROR)
    before = validate_financial_service_slices(slices)
    if tuple(parts[0].source_day_hours for parts in before.values()) != quota_daily_hours(current.service_day_quotas):
        raise ValueError(_ERROR)
    if not dates or dates != tuple(sorted(set(dates))) or not set(dates).issubset(
        part.effective_date for part in slices
    ):
        raise ValueError(_ERROR)
    retained = tuple(part for part in slices if part.effective_date in dates)
    after = validate_financial_service_slices(retained)
    if (tuple(after) != tuple(before)[:proposed.service_days]
            or tuple(parts[0].source_day_hours for parts in after.values()) != quota_daily_hours(proposed.service_day_quotas)):
        raise ValueError(_ERROR)
    segments = facts.scheduling.segments
    counts = dict(allocations)
    selected = dict(assignment_dates)
    if (len(counts) != len(allocations) or len(selected) != len(assignment_dates)
            or counts.keys() != selected.keys() or counts.keys() != {s.assignment_id for s in segments}
            or any(type(value) is not int or value <= 0 or len(selected[key]) != value for key, value in counts.items())
            or tuple(sorted(day for group in selected.values() for day in group)) != dates):
        raise ValueError(_ERROR)
    owner = {}
    for segment in segments:
        for day in segment.official_service_dates:
            if day in owner:
                raise ValueError(_ERROR)
            owner[day] = segment
    actual = {}
    for part in slices:
        segment = owner.get(part.effective_date)
        # No new financial ownership choice: all retained payees are the
        # effective assignment's existing exact principal, including staff.
        if (segment is None or segment.staff_id != part.effective_staff_id
                or part.payee_assignment_identity != f"assignment:{segment.assignment_id}"
                or part.payee_staff_id != segment.staff_id):
            raise ValueError(_ERROR)
        actual[part.effective_date] = actual.get(part.effective_date, Decimal(0)) + part.hours
    if set(actual) != set(owner) or min(dates) != min(owner):
        raise ValueError(_ERROR)
    for segment in segments:
        overrides = dict(segment.service_hours_overrides)
        if any(day not in owner or actual[day] != hours for day, hours in overrides.items()):
            raise ValueError(_ERROR)
        if any(day not in segment.official_service_dates for day in selected[segment.assignment_id]):
            raise ValueError(_ERROR)
    assignments = []
    for segment in sorted(segments, key=lambda item: item.sequence):
        selected_dates = selected[segment.assignment_id]
        target = replace(segment, service_day_count=len(selected_dates),
                         assigned_start_date=selected_dates[0], assigned_end_date=selected_dates[-1],
                         official_service_dates=selected_dates,
                         service_hours_overrides=tuple((day, hour) for day, hour in segment.service_hours_overrides if day in selected_dates))
        assignments.append(_build_assignment(facts.scheduling, proposed, target, selected_dates, actual))
    assignments = tuple(assignments)
    _validate_candidate_occupancy(assignments)
    owner_by_day = {day: item for item in assignments for day in item.service_dates}
    after_slices = tuple(replace(part, payee_assignment_identity=owner_by_day[part.effective_date].candidate_key)
                         for part in retained)
    validate_financial_service_slices(after_slices)
    scheduling = SchedulingGenerationCandidate(
        facts.order.case_no, facts.scheduling.generation_number + 1, facts.scheduling.aggregate_version,
        facts.scheduling.aggregate_version + 1, tuple(item.assignment_id for item in segments),
        assignments, tuple(_build_buffer(item, active=False) for item in assignments),
    )
    return AdjustedShortening(scheduling, after_slices, slices)
