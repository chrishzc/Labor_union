from datetime import date
from datetime import timedelta
from decimal import Decimal

from domains.orders.service_day_quota import ServiceDayQuota

from subsystems.scheduling.proposed_weekly_service_projection import (
    ProposedServiceSegment,
    project_proposed_weekly_service,
    project_order_weekly_service,
)


def test_proposed_weekly_service_clips_monday_week_to_segment_start():
    rows = project_proposed_weekly_service((ProposedServiceSegment(
        segment_id=1, staff_id=100,
        start_date=date(2026, 9, 9), end_date=date(2026, 9, 13),
        weekly_rest_days=frozenset({5, 6}), service_hours_per_day=8,
    ),))

    assert [(row.week_start_date, row.week_end_date, row.weekly_work_days, row.weekly_hours) for row in rows] == [
        (date(2026, 9, 9), date(2026, 9, 13), 3, 24),
    ]


def test_proposed_weekly_service_splits_cross_week_and_honours_special_rest_date():
    rows = project_proposed_weekly_service((ProposedServiceSegment(
        segment_id=1, staff_id=100,
        start_date=date(2026, 12, 29), end_date=date(2027, 1, 5),
        weekly_rest_days=frozenset({6}), service_hours_per_day=8,
        special_rest_dates=frozenset({date(2027, 1, 1)}),
    ),))

    assert [(row.week_start_date, row.weekly_work_days, row.weekly_hours) for row in rows] == [
        (date(2026, 12, 29), 4, 32),
        (date(2027, 1, 4), 2, 16),
    ]


def test_fifteen_calendar_days_with_weekends_are_only_eleven_service_days():
    rows = project_proposed_weekly_service((ProposedServiceSegment(
        1, 100, date(2026, 9, 1), date(2026, 9, 15), frozenset({5, 6}), 8.5,
    ),))
    assert sum(row.weekly_work_days for row in rows) == 11
    assert sum(row.weekly_hours for row in rows) == 93.5


def test_confirmed_manual_weekend_service_dates_override_staff_rest_preference():
    dates = frozenset(date(2026, 9, 1) + timedelta(days=index) for index in range(15))
    rows = project_proposed_weekly_service((ProposedServiceSegment(
        1, 100, min(dates), max(dates), frozenset({5, 6}), 8.5, service_dates=dates,
    ),))
    assert sum(row.weekly_work_days for row in rows) == 15
    assert sum(row.weekly_hours for row in rows) == 127.5



def test_single_segment_clips_first_and_last_week_but_order_preview_keeps_natural_weeks():
    start, end = date(2027, 1, 14), date(2027, 1, 22)
    dates = frozenset(
        start + timedelta(days=offset) for offset in range((end - start).days + 1)
        if (start + timedelta(days=offset)).weekday() < 5
    )
    rows = project_proposed_weekly_service((ProposedServiceSegment(
        1, 100, start, end, frozenset({5, 6}), 8, service_dates=dates,
    ),))
    assert [(row.week_start_date, row.week_end_date, row.weekly_work_days,
             row.weekly_hours) for row in rows] == [
        (start, date(2027, 1, 17), 2, 16),
        (date(2027, 1, 18), end, 5, 40),
    ]
    order_rows = project_order_weekly_service(dates, 8)
    assert [(row["week_start_date"], row["week_end_date"],
             row["weekly_work_days"], row["weekly_hours"]) for row in order_rows] == [
        ("2027-01-11", "2027-01-17", 2, 16),
        ("2027-01-18", "2027-01-24", 5, 40),
    ]


def test_multi_segment_clips_each_segment_while_ordered_quotas_split_shared_week():
    start, end = date(2027, 1, 14), date(2027, 1, 22)
    segments = (
        ProposedServiceSegment(1, 100, start, date(2027, 1, 18), frozenset({5, 6}), 8),
        ProposedServiceSegment(2, 200, date(2027, 1, 19), end, frozenset({5, 6}), 8),
    )
    rows = project_proposed_weekly_service(
        segments, service_day_quotas=(ServiceDayQuota(4, Decimal(13)), ServiceDayQuota(3, Decimal(8))),
    )
    assert [(row.segment_id, row.staff_id, row.week_start_date, row.week_end_date,
             row.weekly_work_days, row.service_hours_per_day, row.weekly_hours) for row in rows] == [
        (1, 100, start, date(2027, 1, 17), 2, 13, 26),
        (1, 100, date(2027, 1, 18), date(2027, 1, 18), 1, 13, 13),
        (2, 200, date(2027, 1, 19), end, 1, 13, 13),
        (2, 200, date(2027, 1, 19), end, 3, 8, 24),
    ]
    assert sum(row.weekly_work_days for row in rows) == 7
    assert sum(row.weekly_hours for row in rows) == 76
