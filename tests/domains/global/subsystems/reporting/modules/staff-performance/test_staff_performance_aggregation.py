"""Independent numerical oracles for both evidence sources and failure isolation."""
from datetime import date, datetime
from decimal import Decimal

import pytest

from shared_kernel.clock import TAIPEI_TIME_ZONE
from subsystems.reporting.staff_performance_models import (
    PerformanceCaseOpening,
    PerformanceHistoricalAssignment,
    PerformanceServiceDay,
    PerformanceStaff,
    SourceTotals,
    normalized_performance_hours,
)
from subsystems.reporting.staff_performance_query import StaffPerformanceQuery


def _day(day: int) -> date:
    return date(2026, 10, day)


class _Facts:
    excluded_anomaly_count = 0

    def __init__(self):
        self.service_days = (
            PerformanceServiceDay(1, "FORMAL", _day(1), 4),
            PerformanceServiceDay(1, "FORMAL", _day(2), 8),
            PerformanceServiceDay(2, "NO-PRICE", _day(3), 4),
            PerformanceServiceDay(1, "PRIOR", date(2026, 9, 1), 4),
        )
        self.historical = (
            PerformanceHistoricalAssignment(2, "HIST", _day(7), _day(8), None, 6, 2, 2),
            PerformanceHistoricalAssignment(2, "HIST-PRIOR", date(2026, 9, 1), date(2026, 9, 1), None, 8, 1, 1),
            # The first ordered formal day must win over this estimate.
            PerformanceHistoricalAssignment(1, "FORMAL", _day(1), _day(1), None, 8, 1, 1),
        )
        self.openings = (
            PerformanceCaseOpening("FORMAL", _day(1), 1),
            PerformanceCaseOpening("HIST", _day(7), 2, "historical_estimate"),
            PerformanceCaseOpening("NO-PRICE", _day(3), 2),
            PerformanceCaseOpening("PRIOR", date(2026, 9, 1), 1),
            PerformanceCaseOpening("HIST-PRIOR", date(2026, 9, 1), 2, "historical_estimate"),
        )
        self.amounts = {"FORMAL": 36_000, "HIST": 12_000, "PRIOR": 1_000, "HIST-PRIOR": 2_000}

    def list_staff(self):
        return (PerformanceStaff(1, "001", "測試甲"), PerformanceStaff(2, "002", "測試乙"))

    def list_years(self):
        return (2026,)

    def list_service_days(self, start, end):
        return tuple(day for day in self.service_days if start <= day.work_date <= end)

    def list_historical_assignments(self, start, end):
        return tuple(item for item in self.historical if item.start_date <= end and item.end_date >= start)

    def list_case_openings(self, start, end, service_cases):
        return self.openings

    def case_amounts(self, case_nos):
        return {case: self.amounts.get(case) for case in case_nos}


def _query(facts, *, period="month", staff_id=None):
    return StaffPerformanceQuery(facts, lambda: datetime(2026, 12, 11, tzinfo=TAIPEI_TIME_ZONE)).query(
        2026, period, month=10 if period == "month" else None,
        quarter=4 if period == "quarter" else None, staff_id=staff_id,
    )


def test_dual_source_totals_are_additive_for_period_staff_prior_and_trend():
    report = _query(_Facts())
    assert report.schema_version == "staff-performance.v3"
    assert report.totals.formal == SourceTotals(2, 16.0, 36_000)
    assert report.totals.historical_estimate == SourceTotals(1, 12.0, 12_000)
    assert report.totals.missing_amount_case_count == 1
    assert report.rows[0].previous_totals.formal == SourceTotals(1, 4.0, 1_000)
    assert report.rows[1].previous_totals.historical_estimate == SourceTotals(1, 8.0, 2_000)
    assert report.rows[1].cases[0].data_source == "historical_estimate"
    assert report.rows[0].cases[0].data_source == "formal"
    assert report.rows[1].cases[1].recognized_amount_ntd is None
    quarter = _query(_Facts(), period="quarter")
    for totals in [report.totals, quarter.totals, *(row.totals for row in report.rows),
                   *(row.previous_totals for row in report.rows), *(point.totals for point in quarter.trend)]:
        combined = totals.formal + totals.historical_estimate
        assert (totals.case_count, totals.service_hours, totals.total_amount_ntd) == (
            combined.case_count, combined.service_hours, combined.total_amount_ntd,
        )
        assert type(totals.service_hours) is float
    assert quarter.trend[0].totals == report.totals
    assert _query(_Facts(), staff_id=2).totals == report.rows[1].totals


def test_single_fact_errors_keep_other_metrics_and_are_order_independent(caplog):
    facts = _Facts()
    facts.service_days += (
        PerformanceServiceDay(1, "FORMAL", _day(2), 7.5),  # conservative winner
        PerformanceServiceDay(1, "MISSING-OPENING", _day(4), float("nan")),
        PerformanceServiceDay(2, "UNKNOWN-STAFF", _day(7), 4),
    )
    facts.openings += (PerformanceCaseOpening("UNKNOWN-STAFF", _day(6), 999),)
    report = _query(facts)
    assert report.excluded_anomaly_count == 4
    assert report.totals.missing_hours_case_count == 1
    assert report.totals.pending_opening_case_count == 1
    assert report.totals.service_hours == 31.5
    assert report.totals.total_amount_ntd == 48_000
    assert report.totals.case_count == 3
    cases = {case.case_no: case for row in report.rows for case in row.cases}
    assert cases["UNKNOWN-STAFF"].primary_staff_id == 999
    assert cases["UNKNOWN-STAFF"].recognized_case_count is None
    assert cases["MISSING-OPENING"].primary_staff_id is None
    assert cases["MISSING-OPENING"].service_hours is None
    assert {
        "staff_performance_service_day_inconsistent",
        "staff_performance_hours_invalid",
        "staff_performance_opening_facts_incomplete",
        "staff_performance_opening_staff_missing",
    }.issubset({record.getMessage().split()[0] for record in caplog.records})
    facts.service_days = tuple(reversed(facts.service_days))
    assert _query(facts) == report


@pytest.mark.parametrize("value", [-8, True, float("inf"), Decimal("4.000000000000001"), Decimal("sNaN")])
def test_hour_validation_rejects_non_positive_or_non_half_hour_values(value):
    assert normalized_performance_hours(value) is None
    assert normalized_performance_hours(Decimal("4.5")) == 4.5
