"""
File: weekly_operations_report_query.py
Description: 協調營運週報三分頁根事實、遮罩、彙總與資料品質結果。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from domains.orders.lifecycle import OrderLifecycleStatus
from domains.client_finance.subsidy_coverage import normalize_subsidy_policy_identity

from subsystems.reporting.weekly_report_metrics_service import (
    WeeklyReportMetric,
    monday_of,
    sunday_of,
    week_label,
    week_starts_between,
)


SCHEMA_VERSION = "operations-report.v3"
SOURCE_REVISION = "operations_report_query_v9"
TIMEZONE = "Asia/Taipei"
_STATUS_COUNT_GROUPS = {
    OrderLifecycleStatus.ESTABLISHED_UNSERVED.value: OrderLifecycleStatus.ESTABLISHED.value,
    OrderLifecycleStatus.HISTORICAL_UNSERVED.value: OrderLifecycleStatus.ESTABLISHED.value,
    OrderLifecycleStatus.HISTORICAL_IN_SERVICE.value: OrderLifecycleStatus.IN_SERVICE.value,
    OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED.value: OrderLifecycleStatus.COMPLETED.value,
    OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED.value: OrderLifecycleStatus.COMPLETED.value,
}
ORDER_STATUS_LABELS = tuple(status.value for status in OrderLifecycleStatus if status.value not in _STATUS_COUNT_GROUPS)
MISSING_ORDER_STATUS = "無訂單／狀態缺值"
GENERAL_CITIZEN = "一般市民"
SUBSIDIZED_CITIZEN = "補助市民"
INDIGENOUS_CITIZEN = "原住民"
_SERVICE_COMPLETED_STATUSES = frozenset({
    "訂單完成",
    "歷史訂單－服務完成",
    "歷史訂單－帳務完成",
})


@dataclass(frozen=True, slots=True)
class WeeklyCaseFact:
    client_id: int
    case_no: str | None
    created_at: datetime | None
    applicant_name: str | None
    identity_status: str | None
    hcm_review_status: str | None
    district: str | None
    order_status: str | None
    service_days: int | None
    service_hours_per_day: float | int | None
    planned_start_date: date | None
    planned_end_date: date | None
    seq_num: int | None = None
    case_category: str | None = None
    cancel_reason: str | None = None
    has_establishment_evidence: bool = False


@dataclass(frozen=True, slots=True)
class WeeklyServiceFact:
    assignment_id: int
    case_no: str
    client_name: str | None
    staff_name: str | None
    service_start_date: date | None
    service_end_date: date | None
    service_hours_per_day: float | int | None
    weekly_work_days: int
    week_start_date: date
    week_end_date: date
    order_status: str
    assignment_status: str
    weekly_rest_days: list[int] | None = None
    staff_union_no: str | None = None
    weekly_hours: float | int | None = None
    case_last_service_date: date | None = None


@dataclass(frozen=True, slots=True)
class SubsidyFact:
    serial_number: int
    case_no: str
    eligibility: str
    service_start: date
    service_end: date
    subsidy_hours: Decimal
    subsidy_days: Decimal
    service_days: int
    subsidy_amount_ntd: int
    unit_price_ntd: int
    employer_name: str | None
    staff_name: str | None
    identity_card: str | None
    address: str | None
    application_roc_year: int | None = None
    claim_period_label: str = ""
    reconciliation_status: str = ""
    notes: str = ""
    staff_union_no: str | None = None
    district: str | None = None
    assigned_staff_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SubsidyFacts:
    general: tuple[SubsidyFact, ...]
    subsidized: tuple[SubsidyFact, ...]
    indigenous: tuple[SubsidyFact, ...] = ()


class WeeklyOperationsReportFacts(Protocol):
    def list_non_citizen_case_years(self) -> list[int]: ...
    def list_non_citizen_case_statistics_facts(self, start_date: date, end_date: date) -> list[WeeklyCaseFact]: ...
    def list_case_years(self) -> list[int]: ...
    def list_case_statistics_facts(self, start_date: date, end_date: date) -> list[WeeklyCaseFact]: ...
    def list_case_facts(self, start_date: date, end_date: date) -> list[WeeklyCaseFact]: ...

    def list_service_facts(self, start_date: date, end_date: date) -> list[WeeklyServiceFact]: ...

    def list_subsidy_facts(self, start_date: date, end_date: date) -> SubsidyFacts: ...

    def list_weekly_metrics(self, start_date: date, end_date: date) -> list[WeeklyReportMetric]: ...


@dataclass(frozen=True, slots=True)
class DataQualityIssue:
    code: str
    field: str
    row_count: int
    message: str


@dataclass(frozen=True, slots=True)
class CaseStatisticsSummary:
    application_count: int
    general_eligible_count: int
    general_ineligible_count: int | None
    subsidized_eligible_count: int
    subsidized_ineligible_count: int | None
    indigenous_eligible_count: int
    indigenous_ineligible_count: int | None
    order_status_counts: dict[str, int]
    unclassified_qualification_count: int
    other_status_count: int
    order_established_count: int
    negotiating_count: int
    cancelled_count: int
    review_rejected_count: int


@dataclass(frozen=True, slots=True)
class CaseStatistics:
    year: int
    quarter: int | None
    month: int | None
    start_date: date
    end_date: date
    timezone: str
    available_years: tuple[int, ...]
    annual_application_count: int
    summary: CaseStatisticsSummary
    generated_at: datetime
    case_category: str = "subsidy"


@dataclass(frozen=True, slots=True)
class WeeklyCaseRow:
    case_no: str
    applicant_name: str
    application_date: date | None
    identity_status: str | None
    review_result: str
    order_status: str | None
    service_days: int | None
    service_hours_per_day: float | int | None
    planned_start_date: date | None
    planned_end_date: date | None
    district: str | None
    data_quality_codes: tuple[str, ...]
    serial_number: int = 1
    month_label: str = ""
    application_date_roc: str = ""
    week_start_date: date | None = None
    week_end_date: date | None = None
    week_label: str = ""
    general_eligible: int = 0
    general_ineligible: int = 0
    subsidized_eligible: int = 0
    subsidized_ineligible: int = 0
    order_established: int = 0
    negotiating: int = 0
    cancelled: int = 0
    review_rejected: int = 0
    service_status: str = ""
    notes: str = ""
    indigenous_eligible: int = 0
    indigenous_ineligible: int = 0
    cancel_reason: str | None = None


@dataclass(frozen=True, slots=True)
class WeeklySubsidyRow:
    serial_number: int
    case_no: str
    eligibility: str
    service_start: date
    service_end: date
    subsidy_hours: Decimal
    subsidy_days: Decimal
    service_days: int
    subsidy_amount_ntd: int
    unit_price_ntd: int
    employer_name: str
    staff_name: str
    identity_card: str
    address: str
    application_roc_year: int | None = None
    claim_period_label: str = ""
    reconciliation_status: str = ""
    notes: str = ""
    staff_union_no: str | None = None
    district: str | None = None
    assigned_staff_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WeeklySubsidyPartition:
    citizen_kind: str
    rows: tuple[WeeklySubsidyRow, ...]


@dataclass(frozen=True, slots=True)
class WeeklyServiceRow:
    assignment_id: int
    case_no: str
    client_name: str
    staff_name: str
    service_start_date: date | None
    service_end_date: date | None
    period_start_date: date
    period_end_date: date
    service_hours_per_day: float | int | None
    weekly_work_days: int
    weekly_hours: float | int | None
    order_status: str
    completed: bool
    data_quality_codes: tuple[str, ...]
    week_label: str = ""
    week_serial: int = 1
    rest_mode: str = "周休二日"
    rest_days_count: int = 0
    special_rest: str = ""
    is_closed: str = ""
    staff_union_no: str | None = None


@dataclass(frozen=True, slots=True)
class WeeklySummary:
    application_count: int
    general_eligible_count: int
    general_ineligible_count: int | None
    subsidized_eligible_count: int
    subsidized_ineligible_count: int | None
    indigenous_eligible_count: int
    indigenous_ineligible_count: int | None
    rejection_unpartitioned_count: int
    order_established_count: int
    negotiating_count: int
    cancelled_count: int
    incomplete_count: int


@dataclass(frozen=True, slots=True)
class WeeklyCaseTotals(WeeklySummary):
    year: int
    month: int | None
    start_date: date
    end_date: date
    promotion_count: int | None
    inquiry_count: int | None
    review_rejected_count: int
    order_status_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class WeeklyOperationsReport:
    schema_version: str
    start_date: date
    end_date: date
    timezone: str
    period_label: str
    generated_at: datetime
    source_revision: str
    summary: WeeklySummary
    case_rows: tuple[WeeklyCaseRow, ...]
    subsidy_partitions: tuple[WeeklySubsidyPartition, ...]
    service_rows: tuple[WeeklyServiceRow, ...]
    data_quality_issues: tuple[DataQualityIssue, ...]
    weekly_metrics: tuple[WeeklyReportMetric, ...]
    annual_totals: tuple[WeeklyCaseTotals, ...]
    monthly_subtotals: tuple[WeeklyCaseTotals, ...]


def _roc_date(d: date | None) -> str:
    if d is None:
        return ""
    return f"{d.year - 1911}/{d.month:02d}/{d.day:02d}"


def _service_status(order_status: str | None) -> str:
    if not order_status:
        return ""
    if order_status in _SERVICE_COMPLETED_STATUSES:
        return "服務中結案"
    if order_status in ("訂單成立", "待補件", "歷史訂單－未服務"):
        return "等待服務"
    if order_status in ("服務中", "歷史訂單－服務中"):
        return "服務中"
    if order_status in ("訂單取消",):
        return "取消"
    if order_status in ("洽談中",):
        return "洽談中"
    return order_status


def reporting_order_status(order_status: str | None) -> str:
    """只合併報表分類，保留 Orders 原始生命週期根事實。"""
    return _STATUS_COUNT_GROUPS.get(order_status, order_status) or MISSING_ORDER_STATUS


def _order_status_counts(rows: tuple[WeeklyCaseRow, ...]) -> dict[str, int]:
    counts = dict.fromkeys((*ORDER_STATUS_LABELS, MISSING_ORDER_STATUS), 0)
    for row in rows:
        status = reporting_order_status(row.order_status)
        counts[status] = counts.get(status, 0) + 1
    return counts


def _is_non_citizen(fact: WeeklyCaseFact) -> bool:
    return fact.case_category == "non_citizen" if fact.case_category is not None else fact.identity_status == "非市民"


class WeeklyOperationsReportQuery:
    def __init__(self, facts: WeeklyOperationsReportFacts, now) -> None:
        self._facts = facts
        self._now = now

    def query_case_statistics(self, year: int, quarter: int | None = None, month: int | None = None, case_category: str = "subsidy") -> CaseStatistics:
        if case_category not in {"subsidy", "non_citizen"}:
            raise ValueError("case_statistics_period_invalid")
        if not 1 <= year <= 9998 or (quarter is not None and not 1 <= quarter <= 4) or (month is not None and not 1 <= month <= 12):
            raise ValueError("case_statistics_period_invalid")
        if quarter is not None and month is not None and (month - 1) // 3 + 1 != quarter:
            raise ValueError("case_statistics_period_invalid")
        first_month = month or ((quarter - 1) * 3 + 1 if quarter else 1)
        last_month = month or (quarter * 3 if quarter else 12)
        start_date = date(year, first_month, 1)
        end_date = date(year + (last_month == 12), last_month % 12 + 1, 1) - timedelta(days=1)
        annual_start, annual_end = date(year, 1, 1), date(year, 12, 31)
        non_citizen = case_category == "non_citizen"
        loader = self._facts.list_non_citizen_case_statistics_facts if non_citizen else self._facts.list_case_statistics_facts
        years = self._facts.list_non_citizen_case_years if non_citizen else self._facts.list_case_years
        annual_rows = tuple(
            self._case_row(fact)
            for fact in loader(annual_start, annual_end)
            if fact.created_at is not None and annual_start <= fact.created_at.date() <= annual_end
            and _is_non_citizen(fact) == non_citizen
        )
        rows = tuple(row for row in annual_rows if start_date <= row.application_date <= end_date)
        status_counts = _order_status_counts(rows)
        qualifications = tuple(sum(getattr(row, field) for row in rows) for field in (
            "general_eligible", "general_ineligible",
            "subsidized_eligible", "subsidized_ineligible",
            "indigenous_eligible", "indigenous_ineligible",
        ))
        qualification_summary = self._summary(rows)
        generated_at = self._now()
        return CaseStatistics(
            year=year, quarter=quarter, month=month, start_date=start_date, end_date=end_date,
            timezone=TIMEZONE,
            available_years=tuple(sorted({generated_at.year, year, *years()}, reverse=True)),
            annual_application_count=len(annual_rows),
            summary=CaseStatisticsSummary(
                application_count=len(rows),
                general_eligible_count=qualifications[0], general_ineligible_count=qualification_summary.general_ineligible_count,
                subsidized_eligible_count=qualifications[2], subsidized_ineligible_count=qualification_summary.subsidized_ineligible_count,
                indigenous_eligible_count=qualifications[4], indigenous_ineligible_count=qualification_summary.indigenous_ineligible_count,
                order_status_counts={status: status_counts[status] for status in ORDER_STATUS_LABELS},
                unclassified_qualification_count=0 if non_citizen else len(rows) - sum(qualifications),
                other_status_count=len(rows) - sum(status_counts[status] for status in ORDER_STATUS_LABELS),
                order_established_count=qualification_summary.order_established_count,
                negotiating_count=qualification_summary.negotiating_count,
                cancelled_count=qualification_summary.cancelled_count,
                review_rejected_count=sum(row.review_rejected for row in rows),
            ),
            generated_at=generated_at,
            case_category=case_category,
        )

    def query(
        self,
        start_date: date,
        end_date: date,
    ) -> WeeklyOperationsReport:
        if start_date > end_date:
            raise ValueError("operations_report_date_range_invalid")
        facts_cases = [fact for fact in self._facts.list_case_facts(start_date, end_date) if not _is_non_citizen(fact)]
        facts_cases_sorted = sorted(
            facts_cases,
            key=lambda f: (f.created_at or datetime.min, f.client_id)
        )
        case_rows = []
        last_month = None
        for idx, fact in enumerate(facts_cases_sorted, start=1):
            app_dt = fact.created_at.date() if fact.created_at is not None else None
            week_start = monday_of(app_dt) if app_dt else None
            month_key = (week_start.year, week_start.month) if week_start else None
            month_str = f"{week_start.month}月" if week_start and month_key != last_month else ""
            if week_start:
                last_month = month_key
            case_rows.append(self._case_row(fact, serial_number=idx, month_label=month_str))
        case_rows_tuple = tuple(case_rows)

        service_facts = tuple(self._facts.list_service_facts(start_date, end_date))
        service_rows = tuple(
            self._service_row(fact, idx)
            for idx, fact in enumerate(service_facts, start=1)
        )
        service_end_by_case = {
            fact.case_no: fact.case_last_service_date
            for fact in service_facts
            if fact.case_last_service_date is not None
        }
        incomplete_service_count = sum(bool(row.data_quality_codes) for row in service_rows)
        subsidies = self._facts.list_subsidy_facts(start_date, end_date)
        subsidy_partitions = (
            self._subsidy_partition("general", subsidies.general, end_date, service_end_by_case),
            self._subsidy_partition("subsidized", subsidies.subsidized, end_date, service_end_by_case),
            self._subsidy_partition("indigenous", subsidies.indigenous, end_date, service_end_by_case),
        )
        weekly_metrics = tuple(self._facts.list_weekly_metrics(start_date, end_date))

        # 月小計只加總目前顯示的週資料；跨月／跨年皆按星期一歸屬。
        weeks = week_starts_between(start_date, end_date)
        monthly_subtotals = []
        for year, month in dict.fromkeys((week.year, week.month) for week in weeks):
            month_weeks = tuple(week for week in weeks if (week.year, week.month) == (year, month))
            rows = tuple(row for row in case_rows_tuple if row.week_start_date in month_weeks)
            monthly_subtotals.append(self._case_totals(
                year, month, max(start_date, month_weeks[0]),
                min(end_date, sunday_of(month_weeks[-1])), rows, weekly_metrics,
            ))

        # 年度累計另讀年初至迄日，不把自選期間的小計誤當成年度累計。
        # 案件年度按曆年，自 1 月 1 日起算；週指標仍使用實際星期一鍵。
        annual_totals = []
        for year in range(start_date.year, end_date.year + 1):
            annual_start = date(year, 1, 1)
            annual_end = min(end_date, date(year, 12, 31))
            annual_rows = tuple(
                self._case_row(fact)
                for fact in self._facts.list_case_facts(annual_start, annual_end)
                if fact.created_at is not None
                and annual_start <= fact.created_at.date() <= annual_end
                and not _is_non_citizen(fact)
            )
            annual_metrics = tuple(self._facts.list_weekly_metrics(annual_start, annual_end))
            annual_totals.append(self._case_totals(
                year, None, annual_start, annual_end, annual_rows, annual_metrics,
            ))

        issues = self._issues(case_rows_tuple, subsidy_partitions, incomplete_service_count)
        return WeeklyOperationsReport(
            schema_version=SCHEMA_VERSION,
            start_date=start_date,
            end_date=end_date,
            timezone=TIMEZONE,
            period_label=f"{start_date.isoformat()} ~ {end_date.isoformat()}",
            generated_at=self._now(),
            source_revision=SOURCE_REVISION,
            summary=self._summary(case_rows_tuple),
            case_rows=case_rows_tuple,
            subsidy_partitions=subsidy_partitions,
            service_rows=service_rows,
            data_quality_issues=issues,
            weekly_metrics=weekly_metrics,
            annual_totals=tuple(annual_totals),
            monthly_subtotals=tuple(monthly_subtotals),
        )

    def _case_totals(
        self,
        year: int,
        month: int | None,
        start_date: date,
        end_date: date,
        rows: tuple[WeeklyCaseRow, ...],
        metrics: tuple[WeeklyReportMetric, ...],
    ) -> WeeklyCaseTotals:
        by_week = {metric.week_start_date: metric for metric in metrics}

        def metric_total(field: str) -> int | None:
            total = 0
            for week in week_starts_between(start_date, end_date):
                if month is None and week.year != year:
                    continue  # Annual case dates are calendar-based; weekly metrics belong to their Monday year.
                metric = by_week.get(week)
                value = getattr(metric, field) if metric is not None else None
                if value is None:
                    return None  # 未登錄不是零，也不能將部分合計標成完整合計。
                total += value
            return total

        # 訂單狀態逐一精確計數，不以「已成立」生命週期群組代替目前狀態。
        # 缺值獨立列示；來源若含額外狀態，保留原值，不悄悄漏算或猜分類。
        status_counts = _order_status_counts(rows)

        return WeeklyCaseTotals(
            **asdict(self._summary(rows)),
            year=year,
            month=month,
            start_date=start_date,
            end_date=end_date,
            promotion_count=metric_total("promotion_count"),
            inquiry_count=metric_total("inquiry_count"),
            review_rejected_count=sum(row.review_rejected for row in rows),
            order_status_counts=status_counts,
        )

    @staticmethod
    def _case_row(fact: WeeklyCaseFact, serial_number: int = 1, month_label: str = "") -> WeeklyCaseRow:
        quality_codes: list[str] = []
        if fact.created_at is None:
            quality_codes.append("application_date_missing")
        if not fact.case_no:
            quality_codes.append("case_no_missing")
        if fact.order_status is None:
            quality_codes.append("order_missing")
        established_unserved = fact.order_status == OrderLifecycleStatus.ESTABLISHED_UNSERVED
        if fact.service_days is None and not established_unserved:
            quality_codes.append("service_days_missing")
        if fact.service_hours_per_day is None:
            quality_codes.append("service_hours_per_day_missing")
        if fact.planned_start_date is None or fact.planned_end_date is None:
            quality_codes.append("planned_service_period_missing")

        identity = normalize_subsidy_policy_identity(fact.identity_status or "")
        is_general = identity == GENERAL_CITIZEN
        is_subsidized = identity == SUBSIDIZED_CITIZEN
        is_indigenous = identity == INDIGENOUS_CITIZEN
        is_rejected = fact.hcm_review_status == "不符合"
        is_eligible = fact.hcm_review_status == "符合"
        gen_inelig = int(is_rejected and (is_general or identity == "非市民"))
        ind_inelig = int(is_rejected and is_indigenous)

        if is_rejected:
            review_result = "rejected_unpartitioned"
        elif is_general and is_eligible:
            review_result = "general_eligible"
        elif is_subsidized and is_eligible:
            review_result = "subsidized_eligible"
        elif is_indigenous and is_eligible:
            review_result = "indigenous_eligible"
        else:
            review_result = "pending"
            if not _is_non_citizen(fact):
                quality_codes.append("review_result_pending")

        app_date = fact.created_at.date() if fact.created_at is not None else None

        order_status = reporting_order_status(fact.order_status)
        status = "審核不符合" if is_rejected else order_status
        counts_as_established = (
            not is_rejected
            and status != OrderLifecycleStatus.CANCELLED
            and fact.has_establishment_evidence
        )

        week_start_date = monday_of(app_date) if app_date else None
        week_end_date = sunday_of(app_date) if app_date else None
        roc_date_str = _roc_date(app_date)
        serv_status = _service_status(fact.order_status)
        seq = fact.seq_num if fact.seq_num is not None else serial_number

        return WeeklyCaseRow(
            case_no=fact.case_no or "—",
            applicant_name=_canonical_name(fact.applicant_name),
            application_date=app_date,
            identity_status=fact.identity_status,
            review_result=review_result,
            order_status=fact.order_status,
            service_days=0 if established_unserved else _positive_or_none(fact.service_days),
            service_hours_per_day=_positive_or_none(fact.service_hours_per_day),
            planned_start_date=fact.planned_start_date,
            planned_end_date=fact.planned_end_date,
            district=fact.district,
            data_quality_codes=tuple(quality_codes),
            serial_number=seq,
            month_label=month_label,
            application_date_roc=roc_date_str,
            week_start_date=week_start_date,
            week_end_date=week_end_date,
            week_label=week_label(app_date) if app_date else "",
            general_eligible=int(review_result == "general_eligible"),
            general_ineligible=gen_inelig,
            subsidized_eligible=int(review_result == "subsidized_eligible"),
            subsidized_ineligible=0,
            indigenous_eligible=int(review_result == "indigenous_eligible"),
            indigenous_ineligible=ind_inelig,
            order_established=int(counts_as_established),
            negotiating=int(status == OrderLifecycleStatus.DISCUSSION and not counts_as_established),
            cancelled=int(status == "訂單取消"),
            review_rejected=int(is_rejected),
            service_status=serv_status,
            notes="",
            cancel_reason=fact.cancel_reason if established_unserved or order_status == OrderLifecycleStatus.CANCELLED else None,
        )

    @staticmethod
    def _service_row(
        fact: WeeklyServiceFact,
        serial: int = 1,
    ) -> WeeklyServiceRow:
        hours_per_day = _positive_or_none(fact.service_hours_per_day)
        quality_codes: list[str] = []
        if hours_per_day is None and fact.weekly_hours is None:
            quality_codes.append("service_hours_per_day_missing")
        if fact.service_start_date is None or fact.service_end_date is None:
            quality_codes.append("service_period_missing")
        rest_days = fact.weekly_rest_days or [0, 6]
        rest_mode = "周休二日" if len(rest_days) >= 2 else "休周日"
        rest_count = max(0, 7 - fact.weekly_work_days)
        is_final_week = (
            fact.case_last_service_date is not None
            and fact.week_start_date <= fact.case_last_service_date <= fact.week_end_date
        )
        period_end_date = fact.case_last_service_date if is_final_week else fact.week_end_date
        completed = is_final_week

        return WeeklyServiceRow(
            assignment_id=fact.assignment_id,
            case_no=fact.case_no,
            client_name=_canonical_name(fact.client_name),
            staff_name=_canonical_name(fact.staff_name),
            staff_union_no=fact.staff_union_no,
            service_start_date=fact.service_start_date,
            service_end_date=fact.service_end_date,
            period_start_date=fact.week_start_date,
            period_end_date=period_end_date,
            service_hours_per_day=hours_per_day,
            weekly_work_days=fact.weekly_work_days,
            weekly_hours=(
                fact.weekly_hours if fact.weekly_hours is not None
                else fact.weekly_work_days * hours_per_day if hours_per_day is not None else None
            ),
            order_status=fact.order_status,
            completed=completed,
            data_quality_codes=tuple(quality_codes),
            week_label=week_label(fact.week_start_date),
            week_serial=serial,
            rest_mode=rest_mode,
            rest_days_count=rest_count,
            special_rest="",
            is_closed="結案" if completed else "",
        )

    @staticmethod
    def _subsidy_partition(
        kind: str,
        facts: tuple[SubsidyFact, ...],
        report_end_date: date,
        service_end_by_case: dict[str, date],
    ) -> WeeklySubsidyPartition:
        rows: list[WeeklySubsidyRow] = []
        for fact in facts:
            # 成立後未服務（ESTABLISHED_UNSERVED）直接顯示「結案」
            # 其餘案件同源最後服務日：優先取每週服務中與工時的 case_last_service_date，無則取 fact.service_end
            last_service_date = service_end_by_case.get(fact.case_no) or fact.service_end
            is_closed = (
                fact.reconciliation_status == OrderLifecycleStatus.ESTABLISHED_UNSERVED
                or (last_service_date is not None and last_service_date <= report_end_date)
            )
            reconciliation_status = "結案" if is_closed else ""
            rows.append(
                WeeklySubsidyRow(
                    serial_number=fact.serial_number,
                    case_no=fact.case_no,
                    eligibility=fact.eligibility,
                    service_start=fact.service_start,
                    service_end=fact.service_end,
                    subsidy_hours=fact.subsidy_hours,
                    subsidy_days=fact.subsidy_days,
                    service_days=fact.service_days,
                    subsidy_amount_ntd=fact.subsidy_amount_ntd,
                    unit_price_ntd=fact.unit_price_ntd,
                    employer_name=_canonical_name(fact.employer_name),
                    staff_name=_canonical_name(fact.staff_name),
                    assigned_staff_names=_canonical_staff_names(fact.assigned_staff_names, fact.staff_name),
                    staff_union_no=fact.staff_union_no,
                    identity_card=_canonical_identity_card(fact.identity_card),
                    address=str(fact.address or "").strip() or "—",
                    application_roc_year=fact.application_roc_year,
                    claim_period_label=fact.claim_period_label or "",
                    reconciliation_status=reconciliation_status,
                    notes=fact.notes or "",
                    district=fact.district,
                )
            )
        return WeeklySubsidyPartition(
            citizen_kind=kind,
            rows=tuple(rows),
        )

    @staticmethod
    def _summary(
        rows: tuple[WeeklyCaseRow, ...],
    ) -> WeeklySummary:
        general_ineligible = sum(row.general_ineligible for row in rows)
        subsidized_ineligible = sum(row.subsidized_ineligible for row in rows)
        indigenous_ineligible = sum(row.indigenous_ineligible for row in rows)
        unclassified_rejection = sum(
            row.review_rejected and not row.general_ineligible and not row.indigenous_ineligible
            for row in rows
        )
        return WeeklySummary(
            application_count=len(rows),
            general_eligible_count=sum(row.general_eligible for row in rows),
            general_ineligible_count=general_ineligible if general_ineligible or not unclassified_rejection else None,
            subsidized_eligible_count=sum(row.subsidized_eligible for row in rows),
            subsidized_ineligible_count=subsidized_ineligible if subsidized_ineligible or not unclassified_rejection else None,
            indigenous_eligible_count=sum(row.indigenous_eligible for row in rows),
            indigenous_ineligible_count=indigenous_ineligible if indigenous_ineligible or not unclassified_rejection else None,
            rejection_unpartitioned_count=unclassified_rejection,
            order_established_count=sum(row.order_established for row in rows),
            negotiating_count=sum(row.negotiating for row in rows),
            cancelled_count=sum(row.cancelled for row in rows),
            incomplete_count=sum(row.order_status is None or bool(row.data_quality_codes) for row in rows),
        )

    @staticmethod
    def _issues(
        case_rows: tuple[WeeklyCaseRow, ...],
        partitions: tuple[WeeklySubsidyPartition, ...],
        incomplete_service_count: int,
    ) -> tuple[DataQualityIssue, ...]:
        issues = []
        issues.append(
            DataQualityIssue(
                "rejection_partition_unknown",
                "general_ineligible_count,subsidized_ineligible_count,indigenous_ineligible_count",
                sum(row.review_rejected and not row.general_ineligible and not row.indigenous_ineligible for row in case_rows),
                "不符合案件尚無一般／補助／原住民 canonical 分類。",
            )
        )
        for code in sorted({code for row in case_rows for code in row.data_quality_codes}):
            issues.append(DataQualityIssue(code, "case_rows", sum(code in row.data_quality_codes for row in case_rows), "歷史案件根事實待補正。"))
        subsidy_count = sum(len(partition.rows) for partition in partitions)
        invalid_case_year_count = sum(
            row.application_roc_year is None
            for partition in partitions
            for row in partition.rows
        )
        if invalid_case_year_count:
            issues.append(DataQualityIssue("subsidy_case_no_invalid", "case_no", invalid_case_year_count, "案件編號不是年度＋000＋序號的 9 碼格式，無法判定申請年度。"))
        if subsidy_count and not any(row.claim_period_label for p in partitions for row in p.rows):
            issues.append(DataQualityIssue("subsidy_reconciliation_month_not_recorded", "subsidy_partitions", subsidy_count, "核銷月份 root fact 尚未登錄。"))
        if incomplete_service_count:
            issues.append(DataQualityIssue("service_row_incomplete", "service_rows", incomplete_service_count, "正式排班缺少起訖或每日服務時數；已保留可得明細，無法計算欄位留空。"))
        return tuple(issues)


def _positive_or_none(value: int | None) -> int | None:
    return value if value is not None and value > 0 else None


def _canonical_name(value: str | None) -> str:
    return str(value or "").strip() or "—"


def _canonical_staff_names(values: tuple[str, ...], fallback: str | None) -> tuple[str, ...]:
    names: list[str] = []
    for item in values:
        cleaned = str(item or "").strip()
        if cleaned and cleaned != "—" and cleaned not in names:
            names.append(cleaned)
    if not names:
        cleaned_fallback = str(fallback or "").strip()
        if cleaned_fallback and cleaned_fallback != "—":
            names.append(cleaned_fallback)
    return tuple(names)

def _canonical_identity_card(value: str | None) -> str:
    return str(value or "").strip() or "—"

__all__ = [
    "DataQualityIssue",
    "SubsidyFact",
    "SubsidyFacts",
    "WeeklyCaseFact",
    "WeeklyOperationsReport",
    "WeeklyOperationsReportFacts",
    "WeeklyOperationsReportQuery",
    "WeeklyServiceFact",
]
