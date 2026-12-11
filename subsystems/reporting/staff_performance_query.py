"""Read-only staff performance composition from scheduling and pricing owners."""
from __future__ import annotations

import logging
from calendar import monthrange
from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Protocol

from domains.orders.actual_start import calculate_service_dates
from domains.orders.terms import canonical_service_mode
from shared_kernel.clock import TAIPEI_TIME_ZONE
from subsystems.reporting.staff_performance_models import (
    STAFF_PERFORMANCE_SCHEMA_VERSION,
    PerformanceCase,
    PerformanceCaseOpening,
    PerformanceDataSource,
    PerformanceHistoricalAssignment,
    PerformanceServiceDay,
    PerformanceStaff,
    PerformanceTotals,
    PerformanceTrend,
    PeriodKind,
    SourceTotals,
    StaffPerformanceReport,
    StaffPerformanceRow,
    normalized_performance_hours,
)

# Keep the historical import surface while concrete consumers can use the models.
__all__ = [
    "PerformanceCase",
    "PerformanceCaseOpening",
    "PerformanceHistoricalAssignment",
    "PerformanceServiceDay",
    "PerformanceStaff",
    "PerformanceTotals",
    "PerformanceTrend",
    "PeriodKind",
    "StaffPerformanceFacts",
    "StaffPerformanceQuery",
    "StaffPerformanceReport",
    "StaffPerformanceRow",
]

_logger = logging.getLogger(__name__)


class StaffPerformanceFacts(Protocol):
    def list_staff(self) -> tuple[PerformanceStaff, ...]: ...
    def list_years(self) -> tuple[int, ...]: ...
    def list_service_days(self, start: date, end: date) -> tuple[PerformanceServiceDay, ...]: ...
    def list_historical_assignments(self, start: date, end: date) -> tuple[PerformanceHistoricalAssignment, ...]: ...
    def list_case_openings(self, start: date, end: date, service_cases: tuple[str, ...]) -> tuple[PerformanceCaseOpening, ...]: ...
    def case_amounts(self, case_nos: tuple[str, ...]) -> dict[str, int | None]: ...


def _bounds(year: int, first_month: int, months: int) -> tuple[date, date]:
    last_month = first_month + months - 1
    return date(year, first_month, 1), date(year, last_month, monthrange(year, last_month)[1])


def _historical_service_days(
    assignments: tuple[PerformanceHistoricalAssignment, ...], start: date, end: date,
    note_anomaly: Callable[..., None],
) -> tuple[PerformanceServiceDay, ...]:
    registered_candidates: dict[str, list[tuple[date, int]]] = defaultdict(list)
    allocation: dict[tuple[str, int, date], int] = defaultdict(int)
    case_terms: dict[str, tuple[float | None, int]] = {}

    def distribute(case_no: str, candidates: list[tuple[date, int]], total: int) -> None:
        # Differences of rounded cumulative shares preserve the total across report periods.
        size = len(candidates)
        previous = 0
        for index, (day, staff_id) in enumerate(candidates, 1):
            cumulative = (2 * total * index + size) // (2 * size)
            if cumulative > previous and start <= day <= end:
                allocation[case_no, staff_id, day] += cumulative - previous
            previous = cumulative

    for item in sorted(assignments, key=lambda x: (x.case_no, x.start_date, x.end_date, x.staff_id)):
        if item.start_date > item.end_date or item.registered_days < 0 or (item.confirmed_days is not None and item.confirmed_days < 0):
            note_anomaly("historical_assignment_invalid", item.case_no, item.staff_id)
            continue
        span = (item.end_date - item.start_date).days + 1
        mode = canonical_service_mode(item.service_mode) or "連續服務"
        try:
            dates = [day for day in calculate_service_dates(item.start_date, span, mode, ()) if day <= item.end_date]
        except (ValueError, OverflowError):
            note_anomaly("historical_assignment_dates_invalid", item.case_no, item.staff_id)
            continue
        candidates = [(day, item.staff_id) for day in dates or [item.start_date]]
        case_terms[item.case_no] = (normalized_performance_hours(item.hours_per_day), item.registered_days)
        if item.confirmed_days is None:
            registered_candidates[item.case_no].extend(candidates)
        else:
            distribute(item.case_no, candidates, item.confirmed_days)

    for case_no, candidates in registered_candidates.items():
        distinct = sorted(set(candidates))
        distribute(case_no, distinct, case_terms[case_no][1] or len(distinct))

    return tuple(
        PerformanceServiceDay(
            staff_id, case_no, day,
            None if (hours := case_terms[case_no][0]) is None else hours * count,
            work_days=count, data_source="historical_estimate",
        )
        for (case_no, staff_id, day), count in allocation.items()
    )


def _recognition(opening: PerformanceCaseOpening, start: date, end: date, served_cases: set[str]) -> int | None:
    if opening.actual_start_date is None:
        return None if opening.case_no in served_cases else 0
    return int(start <= opening.actual_start_date <= end)


def _aggregate_totals(
    days: tuple[PerformanceServiceDay, ...],
    amounts: dict[str, int | None],
    openings: tuple[PerformanceCaseOpening, ...],
    start: date,
    end: date,
    served_cases: set[str],
    staff_id: int | None = None,
) -> PerformanceTotals:
    """Attribute hours by workday evidence and case/amount by opening evidence."""
    case_counts: dict[PerformanceDataSource, int] = defaultdict(int)
    hours: dict[PerformanceDataSource, float] = defaultdict(float)
    money: dict[PerformanceDataSource, int] = defaultdict(int)
    missing_amount = pending_opening = 0
    missing_hours: set[str] = set()
    own_served = {day.case_no for day in days}
    for day in days:
        if day.hours is None:
            missing_hours.add(day.case_no)
        else:
            hours[day.data_source] += day.hours
    for opening in openings:
        if (staff_id is not None and opening.primary_staff_id != staff_id
                and (opening.primary_staff_id is not None or opening.case_no not in own_served)):
            continue
        recognized = _recognition(opening, start, end, served_cases)
        if recognized is None:
            pending_opening += 1
        elif recognized == 1 and opening.primary_staff_id is not None:
            case_counts[opening.data_source] += 1
            amount = amounts.get(opening.case_no)
            if amount is None:
                missing_amount += 1
            else:
                money[opening.data_source] += amount

    def source_totals(source: PerformanceDataSource) -> SourceTotals:
        return SourceTotals(case_counts[source], hours[source], money[source])

    return PerformanceTotals.from_sources(
        source_totals("formal"), source_totals("historical_estimate"),
        missing_amount_case_count=missing_amount,
        missing_hours_case_count=len(missing_hours),
        pending_opening_case_count=pending_opening,
    )


def _consistent_service_days(
    days: tuple[PerformanceServiceDay, ...], known_staff: set[int], note_anomaly: Callable[..., None],
) -> tuple[PerformanceServiceDay, ...]:
    groups: dict[tuple[int, str, date], list[PerformanceServiceDay]] = defaultdict(list)
    for item in days:
        if item.staff_id not in known_staff:
            note_anomaly("service_staff_missing", item.case_no, item.staff_id, item.work_date)
            continue
        hours = normalized_performance_hours(item.hours)
        groups[item.staff_id, item.case_no, item.work_date].append(replace(item, hours=hours))
    unique = []
    for key, evidence in sorted(groups.items()):
        formal = [item for item in evidence if item.data_source == "formal"]
        candidates = formal or evidence
        # Same-source duplicates are not extra shifts. Prefer valid evidence and
        # conservatively take the smaller amount of time if valid duplicates differ.
        if len({(item.hours, item.work_days) for item in candidates}) > 1:
            note_anomaly("service_day_inconsistent", key[1], key[0], key[2])
        item = min(candidates, key=lambda day: (day.hours is None, day.hours or 0.0, day.work_days))
        if item.hours is None:
            note_anomaly("hours_invalid", item.case_no, item.staff_id, item.work_date)
        unique.append(item)
    return tuple(unique)


def _consistent_openings(
    openings: tuple[PerformanceCaseOpening, ...], days: tuple[PerformanceServiceDay, ...],
    known_staff: set[int], note_anomaly: Callable[..., None],
) -> tuple[PerformanceCaseOpening, ...]:
    groups: dict[str, list[PerformanceCaseOpening]] = defaultdict(list)
    for opening in openings:
        groups[opening.case_no].append(opening)

    sources: dict[str, PerformanceDataSource] = {}
    for day in days:
        if day.case_no not in sources or day.data_source == "formal":
            sources[day.case_no] = day.data_source

    resolved = []
    for case_no in sorted(groups.keys() | sources.keys()):
        candidates = groups.get(case_no, [])
        if not candidates:
            note_anomaly("opening_facts_incomplete", case_no)
            resolved.append(PerformanceCaseOpening(case_no, None, None, sources[case_no]))
            continue

        formal = [item for item in candidates if item.data_source == "formal"]
        preferred = formal or candidates
        item = preferred[0]
        if len(set(preferred)) > 1:
            # Conflicting opening attribution cannot be inferred from service
            # hours. Keep service rows but withhold the opening/amount credit.
            note_anomaly("opening_facts_incomplete", case_no)
            resolved.append(PerformanceCaseOpening(case_no, None, None, item.data_source))
            continue
        if item.primary_staff_id not in known_staff:
            note_anomaly("opening_staff_missing", case_no, item.primary_staff_id)
        resolved.append(item)
    return tuple(resolved)


def _trend(start: date, end: date, days: tuple[PerformanceServiceDay, ...], amounts: dict[str, int | None],
           openings: tuple[PerformanceCaseOpening, ...], all_days: tuple[PerformanceServiceDay, ...],
           staff_id: int | None = None) -> tuple[PerformanceTrend, ...]:
    points = []
    cursor = start
    while cursor <= end:
        stop = min(date(cursor.year, cursor.month, monthrange(cursor.year, cursor.month)[1]), end)
        selected = tuple(day for day in days if cursor <= day.work_date <= stop)
        served_cases = {day.case_no for day in all_days if cursor <= day.work_date <= stop}
        points.append(PerformanceTrend(cursor, stop, f"{cursor.month}月", _aggregate_totals(selected, amounts, openings, cursor, stop, served_cases, staff_id)))
        cursor = stop + timedelta(days=1)
    return tuple(points)


class StaffPerformanceQuery:
    def __init__(self, facts: StaffPerformanceFacts, now: Callable[[], datetime]):
        self._facts, self._now = facts, now

    def query(self, year: int, period: PeriodKind = "month", month: int | None = None,
              quarter: int | None = None, staff_id: int | None = None) -> StaffPerformanceReport:
        if (type(year) is not int or not 2 <= year <= 9998 or period not in ("month", "quarter", "year")
                or (period == "month" and (type(month) is not int or not 1 <= month <= 12 or quarter is not None))
                or (period == "quarter" and (type(quarter) is not int or not 1 <= quarter <= 4 or month is not None))
                or (period == "year" and (month is not None or quarter is not None))):
            raise ValueError("staff_performance_period_invalid")
        if period == "month":
            assert month is not None  # validated above
            first = month
        elif period == "quarter":
            assert quarter is not None
            first = (quarter - 1) * 3 + 1
        else:
            first = 1
        months = {"month": 1, "quarter": 3, "year": 12}[period]
        start, end = _bounds(year, first, months)
        previous_month = first - months
        previous_start, previous_end = _bounds(year if previous_month > 0 else year - 1, previous_month if previous_month > 0 else previous_month + 12, months)
        now = self._now().astimezone(TAIPEI_TIME_ZONE)
        through = min(end, now.date())
        if through < end:
            previous_end = min(previous_end, previous_start + max(timedelta(days=-1), through - start))
        options = self._facts.list_staff()
        known_staff = {staff.staff_id for staff in options}
        if staff_id is not None and staff_id not in known_staff:
            raise ValueError("staff_performance_staff_not_found")
        excluded_anomaly_count = 0
        adapter_anomalies_before = getattr(self._facts, "excluded_anomaly_count", 0)

        def note_anomaly(
            reason: str, case_no: str, staff_id: int | None = None, work_date: date | None = None,
        ) -> None:
            nonlocal excluded_anomaly_count
            excluded_anomaly_count += 1
            _logger.warning("staff_performance_%s case_no=%s staff_id=%s work_date=%s",
                            reason, case_no, staff_id, work_date)

        service_days = ()
        if previous_start <= through:
            service_days = self._facts.list_service_days(previous_start, through) + _historical_service_days(
                self._facts.list_historical_assignments(previous_start, through), previous_start, through, note_anomaly,
            )
        all_days = _consistent_service_days(service_days, known_staff, note_anomaly)
        service_cases = tuple(sorted({day.case_no for day in all_days}))
        openings = _consistent_openings(
            self._facts.list_case_openings(previous_start, through, service_cases),
            all_days, known_staff, note_anomaly,
        )
        opening_index = {opening.case_no: opening for opening in openings}
        # Missing roster identity must not earn credit. Retain the referenced ID
        # in case detail for diagnostics (and a fallback label in the export).
        openings = tuple(
            opening if opening.primary_staff_id in known_staff else replace(opening, primary_staff_id=None)
            for opening in openings
        )
        days = tuple(item for item in all_days if staff_id is None or item.staff_id == staff_id)
        current = tuple(item for item in days if start <= item.work_date <= through)
        previous = tuple(item for item in days if previous_start <= item.work_date <= previous_end)
        current_served = {day.case_no for day in all_days if start <= day.work_date <= through}
        previous_served = {day.case_no for day in all_days if previous_start <= day.work_date <= previous_end}
        amounts = self._facts.case_amounts(tuple(sorted(set(service_cases) | {opening.case_no for opening in openings})))
        rows = []
        for staff in options:
            if staff_id is not None and staff.staff_id != staff_id:
                continue
            own = tuple(item for item in current if item.staff_id == staff.staff_id)
            prior = tuple(item for item in previous if item.staff_id == staff.staff_id)
            cases = []
            credited = {opening.case_no for opening in openings if opening.primary_staff_id == staff.staff_id
                        and _recognition(opening, start, through, current_served) in (1, None)}
            for case_no in sorted({item.case_no for item in own} | credited):
                case_days = tuple(item for item in own if item.case_no == case_no)
                opening = opening_index[case_no]
                recognition = (
                    None if opening.primary_staff_id not in known_staff else
                    _recognition(opening, start, through, current_served) if opening.primary_staff_id == staff.staff_id else 0
                )
                data_source = (
                    "formal" if any(item.data_source == "formal" for item in case_days)
                    else "historical_estimate" if case_days
                    else opening.data_source
                )
                hours = None if any(item.hours is None for item in case_days) else sum(item.hours or 0 for item in case_days)
                recognized_amount = 0 if recognition == 0 else amounts.get(case_no) if recognition == 1 else None
                cases.append(PerformanceCase(case_no, min((item.work_date for item in case_days), default=None),
                    max((item.work_date for item in case_days), default=None), sum(item.work_days for item in case_days), hours, amounts.get(case_no),
                    opening.actual_start_date, opening.primary_staff_id, recognition, recognized_amount, data_source))
            rows.append(StaffPerformanceRow(staff.staff_id, staff.union_no, staff.staff_name,
                _aggregate_totals(own, amounts, openings, start, through, current_served, staff.staff_id),
                _aggregate_totals(prior, amounts, openings, previous_start, previous_end, previous_served, staff.staff_id), tuple(cases),
                _trend(start, through, own, amounts, openings, all_days, staff.staff_id)))
        return StaffPerformanceReport(STAFF_PERFORMANCE_SCHEMA_VERSION, period, year, month, quarter, start, end, through,
            previous_start, previous_end, now, staff_id, tuple(sorted({*self._facts.list_years(), now.year, year}, reverse=True)),
            options, len({day.staff_id for day in current}),
            _aggregate_totals(current, amounts, openings, start, through, current_served, staff_id), tuple(rows),
            _trend(start, through, current, amounts, openings, all_days, staff_id),
            excluded_anomaly_count + max(0, getattr(self._facts, "excluded_anomaly_count", 0) - adapter_anomalies_before),
        )
