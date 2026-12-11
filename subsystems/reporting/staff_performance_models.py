"""Immutable read models shared by the staff performance query and export."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from types import MappingProxyType
from typing import Literal

PeriodKind = Literal["month", "quarter", "year"]
PerformanceDataSource = Literal["formal", "historical_estimate"]
STAFF_PERFORMANCE_SCHEMA_VERSION = "staff-performance.v3"
DATA_SOURCE_LABELS: Mapping[PerformanceDataSource, str] = MappingProxyType({
    "formal": "正式排班細算",
    "historical_estimate": "歷史訂單粗估",
})


def normalized_performance_hours(value: object) -> float | None:
    """Return a native positive finite half-hour value or an unknown value."""
    if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
        return None
    try:
        hours = float(value)
    except (OverflowError, ValueError):
        return None
    if not isfinite(hours) or hours <= 0 or not isfinite(hours * 2) or not (hours * 2).is_integer():
        return None
    if isinstance(value, Decimal):
        numerator, denominator = value.as_integer_ratio()
        if (numerator * 2) % denominator:
            return None
    return hours


@dataclass(frozen=True, slots=True)
class PerformanceStaff:
    staff_id: int
    union_no: str | None
    staff_name: str


@dataclass(frozen=True, slots=True)
class PerformanceServiceDay:
    staff_id: int
    case_no: str
    work_date: date
    hours: float | None
    work_days: int = 1
    data_source: PerformanceDataSource = "formal"


@dataclass(frozen=True, slots=True)
class PerformanceHistoricalAssignment:
    staff_id: int
    case_no: str
    start_date: date
    end_date: date
    service_mode: str | None
    hours_per_day: float | None
    registered_days: int
    confirmed_days: int | None


@dataclass(frozen=True, slots=True)
class PerformanceCaseOpening:
    case_no: str
    actual_start_date: date | None
    primary_staff_id: int | None
    data_source: PerformanceDataSource = "formal"


@dataclass(frozen=True, slots=True)
class SourceTotals:
    case_count: int = 0
    service_hours: float = 0.0
    total_amount_ntd: int = 0

    def __add__(self, other: SourceTotals) -> SourceTotals:
        return SourceTotals(
            self.case_count + other.case_count,
            self.service_hours + other.service_hours,
            self.total_amount_ntd + other.total_amount_ntd,
        )


ZERO_SOURCE_TOTALS = SourceTotals()


@dataclass(frozen=True, slots=True)
class PerformanceTotals(SourceTotals):
    formal: SourceTotals = ZERO_SOURCE_TOTALS
    historical_estimate: SourceTotals = ZERO_SOURCE_TOTALS
    missing_amount_case_count: int = 0
    missing_hours_case_count: int = 0
    pending_opening_case_count: int = 0

    @classmethod
    def from_sources(
        cls,
        formal: SourceTotals,
        historical_estimate: SourceTotals,
        *,
        missing_amount_case_count: int,
        missing_hours_case_count: int,
        pending_opening_case_count: int,
    ) -> PerformanceTotals:
        combined = formal + historical_estimate
        return cls(
            combined.case_count, combined.service_hours, combined.total_amount_ntd,
            formal, historical_estimate,
            missing_amount_case_count, missing_hours_case_count, pending_opening_case_count,
        )


@dataclass(frozen=True, slots=True)
class PerformanceTrend:
    start_date: date
    end_date: date
    label: str
    totals: PerformanceTotals


@dataclass(frozen=True, slots=True)
class PerformanceCase:
    case_no: str
    service_start: date | None
    service_end: date | None
    work_days: int
    service_hours: float | None
    total_amount_ntd: int | None
    actual_start_date: date | None
    primary_staff_id: int | None
    recognized_case_count: int | None
    recognized_amount_ntd: int | None
    data_source: PerformanceDataSource = "formal"


@dataclass(frozen=True, slots=True)
class StaffPerformanceRow:
    staff_id: int
    union_no: str | None
    staff_name: str
    totals: PerformanceTotals
    previous_totals: PerformanceTotals
    cases: tuple[PerformanceCase, ...]
    trend: tuple[PerformanceTrend, ...]


@dataclass(frozen=True, slots=True)
class StaffPerformanceReport:
    schema_version: str
    period: PeriodKind
    year: int
    month: int | None
    quarter: int | None
    start_date: date
    end_date: date
    through_date: date
    previous_start_date: date
    previous_end_date: date
    generated_at: datetime
    selected_staff_id: int | None
    available_years: tuple[int, ...]
    staff_options: tuple[PerformanceStaff, ...]
    service_staff_count: int
    totals: PerformanceTotals
    rows: tuple[StaffPerformanceRow, ...]
    trend: tuple[PerformanceTrend, ...]
    excluded_anomaly_count: int = 0
