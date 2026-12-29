"""Canonical Monday--Sunday projection for a not-yet-effective matching plan.

The operations report counts effective ``staff_schedule`` work dates.  Before
acceptance that table must not be fabricated, so this projection applies the
same work-date definition to the plan's authoritative segments and staff
rest-day facts.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from collections.abc import Iterable
from itertools import groupby
from domains.orders.service_day_quota import ServiceDayQuota, assign_service_day_quotas

from subsystems.reporting.weekly_report_metrics_service import monday_of, sunday_of


def matching_service_date_bounds(
    service_dates: Iterable[date], required_days: int,
) -> tuple[date, date]:
    """Resolve the saved Orders date set shared by confirmation and reservation."""
    dates = tuple(service_dates)
    if any(value.__class__ is not date for value in dates):
        raise ValueError("invalid current confirmed service dates")
    if not dates or len(dates) != required_days or len(set(dates)) != len(dates):
        raise ValueError("current confirmed service dates mismatch")
    return min(dates), max(dates)


def inquiry_confirmed_service_date_bounds(
    raw_dates: Iterable[dict[str, object]], service_days: object,
) -> tuple[date, date] | None:
    """Only a complete, unique saved set may replace planned inquiry dates."""
    if isinstance(service_days, bool) or not isinstance(service_days, int) or service_days <= 0:
        return None
    parsed = []
    try:
        for row in raw_dates:
            value = row["service_date"]
            if isinstance(value, datetime):
                value = value.date()
            elif isinstance(value, str):
                if len(value) != 10 or value[4] != "-" or value[7] != "-":
                    return None
                value = datetime.strptime(value, "%Y-%m-%d").date()
            if type(value) is not date:
                return None
            parsed.append(value)
        return matching_service_date_bounds(parsed, service_days)
    except (ValueError, KeyError, TypeError):
        return None


@dataclass(frozen=True, slots=True)
class ProposedServiceSegment:
    segment_id: int
    staff_id: int
    start_date: date
    end_date: date
    weekly_rest_days: frozenset[int]
    service_hours_per_day: float | int
    special_rest_dates: frozenset[date] = frozenset()
    service_dates: frozenset[date] | None = None

    def __post_init__(self) -> None:
        if self.segment_id <= 0 or self.staff_id <= 0:
            raise ValueError("proposed service segment identity is invalid")
        if self.start_date > self.end_date or self.service_hours_per_day <= 0:
            raise ValueError("proposed service segment facts are invalid")
        if any(day < 0 or day > 6 for day in self.weekly_rest_days):
            raise ValueError("weekly rest days are invalid")
        if self.service_dates is not None and any(
            value < self.start_date or value > self.end_date for value in self.service_dates
        ):
            raise ValueError("confirmed service dates are outside the segment")


@dataclass(frozen=True, slots=True)
class ProposedWeeklyServiceRow:
    segment_id: int
    staff_id: int
    week_start_date: date
    week_end_date: date
    weekly_work_days: int
    weekly_hours: float | int


def project_proposed_weekly_service(
    segments: Iterable[ProposedServiceSegment],
) -> tuple[ProposedWeeklyServiceRow, ...]:
    """Count only actual proposed work dates in each calendar week."""
    rows: list[ProposedWeeklyServiceRow] = []
    for segment in segments:
        for week_start in _week_starts(segment.start_date, segment.end_date):
            week_end = sunday_of(week_start)
            start, end = max(segment.start_date, week_start), min(segment.end_date, week_end)
            work_days = sum(
                1 for value in _dates_between(start, end)
                if (value in segment.service_dates if segment.service_dates is not None
                    else value.weekday() not in segment.weekly_rest_days
                    and value not in segment.special_rest_dates)
            )
            rows.append(ProposedWeeklyServiceRow(
                segment.segment_id, segment.staff_id, week_start, week_end,
                work_days, work_days * segment.service_hours_per_day,
            ))
    return tuple(rows)


def _week_starts(start: date, end: date) -> tuple[date, ...]:
    current, result = monday_of(start), []
    while current <= end:
        result.append(current)
        current += timedelta(days=7)
    return tuple(result)


def project_order_weekly_service(
    service_dates: frozenset[date], hours_per_day: float, *, service_start_date: date | None = None,
    service_day_quotas: tuple[ServiceDayQuota, ...] = (),
) -> tuple[dict[str, object], ...]:
    """Project saved Orders dates without inventing a staff or segment identity."""
    if not service_dates:
        return ()
    if hours_per_day <= 0 or hours_per_day > 24 or hours_per_day * 2 != int(hours_per_day * 2):
        raise ValueError("order_service_hours_invalid")
    first_work_date = min(service_dates)
    start_date = min(service_start_date, first_work_date) if service_start_date is not None else first_work_date
    if service_day_quotas:
        # The draft/saved set can be an incomplete prefix; its existing warning
        # still prevents sending. Never invent hours for days beyond the quotas.
        allocation = assign_service_day_quotas(
            service_day_quotas, tuple(sorted(service_dates)), confirmed_shortening=True,
        )
        hours_by_date = {day.occurred_on: float(day.nominal_hours) for day in allocation}
    else:
        hours_by_date = dict.fromkeys(service_dates, hours_per_day)

    rows = []
    current_hours = float(service_day_quotas[0].daily_hours) if service_day_quotas else hours_per_day
    for start in _week_starts(start_date, max(service_dates)):
        end = sunday_of(start)
        work_hours = (hours_by_date[day] for day in sorted(hours_by_date) if start <= day <= end)
        # Keep the existing scalar-hours row contract: a mixed-duration week
        # has one row per consecutive duration, not an invented average.
        groups = [(hours, sum(1 for _ in members)) for hours, members in groupby(work_hours)]
        for hours, days in groups or [(current_hours, 0)]:
            rows.append({
                "serial_number": len(rows) + 1,
                "week_start_date": start.isoformat(),
                "week_end_date": end.isoformat(),
                "service_hours_per_day": hours,
                "weekly_work_days": days,
                "weekly_hours": days * hours,
            })
            current_hours = hours
    return tuple(rows)


def _dates_between(start: date, end: date):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


__all__ = [
    "ProposedServiceSegment", "ProposedWeeklyServiceRow",
    "project_proposed_weekly_service",
]
