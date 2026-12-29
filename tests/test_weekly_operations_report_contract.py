"""
File: test_weekly_operations_report_contract.py
Description: 驗證營運週報週界、彙總、遮罩、正式工時、strict API 與三分頁 XLSX。
"""

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api.dependencies.admin_auth import require_admin
from api.dependencies.operations_reports import (
    get_weekly_operations_report_query,
    get_weekly_report_metrics_service,
)
from api.exception_handlers import CorrelationBoundaryMiddleware, install_typed_error_handlers
from api.routes import operations_reports
from shared_kernel.clock import TAIPEI_TIME_ZONE
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.reporting.weekly_operations_report_query import (
    SubsidyFact,
    SubsidyFacts,
    WeeklyCaseFact,
    WeeklyOperationsReportQuery,
    WeeklyServiceFact,
)
from subsystems.reporting.weekly_report_metrics_service import (
    WeeklyReportMetric,
    WeeklyReportMetricsService,
    week_starts_between,
)
from domains.clients.profile import derive_citizen_district
from infrastructure.mysql import weekly_operations_report_query_adapter as report_adapter
from infrastructure.mysql.weekly_operations_report_query_adapter import (
    _CASE_FACTS_SQL,
    _CASE_STATISTICS_FACTS_SQL,
    _SERVICE_FACTS_SQL,
    _case_application_roc_year,
)


class _CaseStatisticsFacts:
    def __init__(self):
        seed = _Facts().list_case_facts(date(2026, 8, 20), date(2026, 8, 26))[0]
        entries = [
            ("2026-01-01", "一般市民", "符合", "訂單成立"),
            ("2026-01-04", "補助市民", "符合", "歷史訂單－未服務"),
            ("2026-03-31", "一般市民", "符合", "服務中"),
            ("2026-04-01", "補助市民", "符合", "歷史訂單－服務中"),
            ("2026-04-02", "一般市民", "符合", "訂單完成"),
            ("2026-04-03", "補助市民", "符合", "歷史訂單－服務完成"),
            ("2026-04-04", "一般市民", "符合", "歷史訂單－帳務完成"),
            ("2026-05-31", "一般市民", "不符合", "訂單取消"),
            ("2026-06-30", "補助市民", "不符合", "訂單取消"),
            ("2026-07-01", None, None, "待補件"),
            ("2026-12-31", "一般市民", "符合", "洽談中"),
            ("2026-06-15", None, None, None),
            ("2025-12-31", "一般市民", "符合", "服務中"),
            ("2027-01-01", "一般市民", "符合", "服務中"),
        ]
        self.rows = [replace(seed, client_id=index, case_no=f"115000{index:03d}", created_at=datetime.fromisoformat(day),
                             identity_status=identity, hcm_review_status=review_status, order_status=status,
                             has_establishment_evidence=index in {1, 2, 3, 4, 5, 6, 7, 13, 14})
                     for index, (day, identity, review_status, status) in enumerate(entries, start=1)]
        self.reads = []

    def list_case_facts(self, start_date, end_date):
        self.reads.append((start_date, end_date))
        return [row for row in self.rows if start_date <= row.created_at.date() <= end_date]

    def list_case_statistics_facts(self, start_date, end_date):
        return self.list_case_facts(start_date, end_date)

    def list_case_years(self):
        return [2027, 2026, 2025]

    def list_service_facts(self, *_args):
        raise AssertionError("案件統計不得查詢服務工時")

    def list_subsidy_facts(self, *_args):
        raise AssertionError("案件統計不得查詢補助")

    def list_weekly_metrics(self, *_args):
        raise AssertionError("案件統計不得查詢週指標")


def test_case_statistics_calendar_periods_merge_history_and_preserve_unknowns():
    facts = _CaseStatisticsFacts()
    query = WeeklyOperationsReportQuery(facts, lambda: datetime(2026, 10, 13, tzinfo=TAIPEI_TIME_ZONE))
    annual = query.query_case_statistics(2026)
    assert annual.start_date == date(2026, 1, 1)
    assert annual.end_date == date(2026, 12, 31)
    assert annual.annual_application_count == annual.summary.application_count == 12
    assert annual.summary.order_status_counts == {"待補件": 1, "洽談中": 1, "訂單成立": 2, "服務中": 2, "訂單完成": 3, "訂單取消": 2}
    assert annual.summary.other_status_count == 1
    assert (annual.summary.order_established_count, annual.summary.negotiating_count,
            annual.summary.cancelled_count, annual.summary.review_rejected_count) == (7, 1, 0, 2)
    assert (annual.summary.general_eligible_count, annual.summary.general_ineligible_count,
            annual.summary.subsidized_eligible_count, annual.summary.subsidized_ineligible_count) == (5, 1, 3, None)
    assert annual.summary.unclassified_qualification_count == 3
    assert sum(query.query_case_statistics(2026, quarter=q).summary.application_count for q in range(1, 5)) == 12
    april = query.query_case_statistics(2026, quarter=2, month=4)
    assert april.summary.application_count == 4
    assert april.annual_application_count == 12
    assert april.summary.order_status_counts["訂單完成"] == 3
    assert all(bounds == (date(2026, 1, 1), date(2026, 12, 31)) for bounds in facts.reads)
    empty = query.query_case_statistics(2024, month=2)
    assert empty.end_date == date(2024, 2, 29)
    assert empty.summary.application_count == 0
    assert all(count == 0 for count in empty.summary.order_status_counts.values())


def test_case_statistics_api_is_authenticated_strict_and_rejects_conflicting_filters(monkeypatch):
    monkeypatch.setenv("ACCESS_CONTROL_PROFILE", "production")
    monkeypatch.setenv("ENABLE_ADMIN_AUTH", "true")
    facts = _CaseStatisticsFacts()
    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = lambda: WeeklyOperationsReportQuery(
        facts, lambda: datetime(2026, 10, 13, tzinfo=TAIPEI_TIME_ZONE))
    client = TestClient(app)
    response = client.get("/api/v1/operations-reports/case-statistics", params={"year": 2026, "quarter": 2, "month": 4})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"]["application_count"] == 4
    assert data["annual_application_count"] == 12
    assert tuple(data["summary"][field] for field in (
        "order_established_count", "negotiating_count", "cancelled_count", "review_rejected_count",
    )) == (4, 0, 0, 0)
    assert data["available_years"] == [2027, 2026, 2025]
    assert (data["start_date"], data["end_date"]) == ("2026-04-01", "2026-04-30")
    assert "王小美" not in response.text and "115000" not in response.text
    assert client.get("/api/v1/operations-reports/case-statistics", params={"year": 2026, "quarter": 2, "month": 8}).status_code == 400
    assert client.get("/api/v1/operations-reports/case-statistics", params={"year": 2026, "identity": "一般市民"}).status_code == 400
    assert client.get("/api/v1/operations-reports/case-statistics", params={"year": 2026, "quarter": 5}).status_code in {400, 422}
    del app.dependency_overrides[require_admin]
    assert client.get("/api/v1/operations-reports/case-statistics", params={"year": 2026}).status_code in {401, 403}


def test_weekly_json_and_xlsx_merge_historical_statuses_without_mutating_facts():
    class Facts(_CaseStatisticsFacts):
        def list_service_facts(self, *_args): return []
        def list_subsidy_facts(self, *_args): return SubsidyFacts((), ())
        def list_weekly_metrics(self, *_args): return []

    facts = Facts()
    report = WeeklyOperationsReportQuery(facts, lambda: datetime(2026, 10, 13, tzinfo=TAIPEI_TIME_ZONE)).query(date(2026, 1, 1), date(2026, 12, 31))
    assert report.annual_totals[0].order_status_counts["訂單成立"] == 2
    assert report.annual_totals[0].order_status_counts["服務中"] == 2
    assert report.annual_totals[0].order_status_counts["訂單完成"] == 3
    assert not any("歷史訂單" in key for key in report.annual_totals[0].order_status_counts)
    assert any(row.order_status == "歷史訂單－帳務完成" for row in report.case_rows)
    from subsystems.reporting.weekly_operations_report_export import export_weekly_operations_report
    worksheet = load_workbook(BytesIO(export_weekly_operations_report(report)), data_only=True)["週報案件受理總表"]
    headers = [cell.value for cell in worksheet[3]]
    assert not any("歷史訂單" in str(value) for value in headers)
    assert worksheet.cell(4, headers.index("訂單成立") + 1).value == 7
    established_column = headers.index("訂單成立") + 1
    assert sum(worksheet.cell(row, established_column).value == 1 for row in range(5, worksheet.max_row + 1)) == 7


def test_workbench_and_weekly_have_identical_known_counts_for_same_calendar_period():
    class Facts(_CaseStatisticsFacts):
        def list_service_facts(self, *_args): return []
        def list_subsidy_facts(self, *_args): return SubsidyFacts((), ())
        def list_weekly_metrics(self, *_args): return []

    facts = Facts()
    # 確定沒有不符合案件時，零不得在週報變成「未登錄」。
    facts.rows = [replace(row, hcm_review_status="符合") for row in facts.rows]
    query = WeeklyOperationsReportQuery(facts, lambda: datetime(2026, 10, 13, tzinfo=TAIPEI_TIME_ZONE))
    for quarter, month in ((None, None), (2, None), (2, 4), (4, 11)):
        statistics = query.query_case_statistics(2026, quarter, month)
        report = query.query(statistics.start_date, statistics.end_date)
        for field in (
            "application_count", "general_eligible_count", "general_ineligible_count",
            "subsidized_eligible_count", "subsidized_ineligible_count",
            "indigenous_eligible_count", "indigenous_ineligible_count",
            "order_established_count", "negotiating_count", "cancelled_count",
        ):
            assert getattr(statistics.summary, field) == getattr(report.summary, field)
        statuses = query._case_totals(2026, month, statistics.start_date, statistics.end_date, report.case_rows, ()).order_status_counts
        assert statistics.summary.order_status_counts == {status: statuses[status] for status in statistics.summary.order_status_counts}
        assert statistics.summary.review_rejected_count == sum(row.review_rejected for row in report.case_rows)
        assert report.summary.general_ineligible_count == report.summary.subsidized_ineligible_count == report.summary.indigenous_ineligible_count == 0

    # 尚有未能判定身分的不符合案件時，兩處共同保留未知，不猜成零。
    facts.rows[11] = replace(facts.rows[11], hcm_review_status="不符合")
    statistics = query.query_case_statistics(2026)
    report = query.query(statistics.start_date, statistics.end_date)
    assert statistics.summary.general_ineligible_count is report.summary.general_ineligible_count is None
    assert statistics.summary.subsidized_ineligible_count is report.summary.subsidized_ineligible_count is None
    assert statistics.summary.indigenous_ineligible_count is report.summary.indigenous_ineligible_count is None
    assert statistics.summary.unclassified_qualification_count == 2


class _Facts:
    def list_case_years(self):
        return [2026]

    def list_case_facts(self, start_date, end_date):
        assert (start_date, end_date) in {
            (date(2026, 8, 20), date(2026, 8, 26)),
            (date(2026, 1, 1), date(2026, 8, 26)),
        }
        return [
            WeeklyCaseFact(
                7, "115000007", datetime(2026, 8, 20, 9), "王小美", "一般市民", "符合",
                "東區", "服務中", 20, 8, date(2026, 8, 10), date(2026, 9, 4),
                has_establishment_evidence=True,
            ),
            WeeklyCaseFact(
                8, "115000008", datetime(2026, 8, 24, 10), "林大華", None, "不符合",
                "北區", None, None, None, None, None,
            ),
        ]

    def list_service_facts(self, start_date, end_date):
        return [
            WeeklyServiceFact(
                31, "115000007", "王小美", "陳月嫂", date(2026, 8, 10), date(2026, 9, 4),
                8, 5, date(2026, 8, 17), date(2026, 8, 23), "服務中", "active",
            ),
            WeeklyServiceFact(
                32, "115000009", "林大華", "吳月嫂", date(2026, 8, 17), date(2026, 9, 11),
                7, 4, date(2026, 8, 17), date(2026, 8, 23), "服務中", "active",
            ),
            WeeklyServiceFact(
                33, "115000010", "陳美玲", "周月嫂", date(2026, 8, 24), date(2026, 9, 18),
                4, 5, date(2026, 8, 24), date(2026, 8, 30), "服務中", "active",
            ),
        ]

    def list_subsidy_facts(self, start_date, end_date):
        assert (start_date, end_date) == (date(2026, 8, 20), date(2026, 8, 26))
        return SubsidyFacts(
            general=(
                SubsidyFact(
                    1, "114000007", "一般市民", date(2026, 8, 10), date(2026, 8, 20),
                    Decimal("40"), Decimal("5"), 20, 12000, 300,
                    "王小美", "陳月嫂", "A123456789", "完整地址",
                    application_roc_year=114,
                    claim_period_label="2026年第三季",
                ),
            ),
            subsidized=(),
        )

    def list_weekly_metrics(self, start_date, end_date):
        assert (start_date, end_date) in {
            (date(2026, 8, 20), date(2026, 8, 26)),
            (date(2026, 1, 1), date(2026, 8, 26)),
        }
        return [
            WeeklyReportMetric(date(2026, 8, 17), date(2026, 8, 23), 12, 34),
            WeeklyReportMetric(date(2026, 8, 24), date(2026, 8, 30), 5, 6),
        ]


class _QuarterlySubsidyFacts(_Facts):
    def list_subsidy_facts(self, start_date, end_date):
        def subsidy_fact(case_no, service_end, amount, application_roc_year, eligibility):
            return SubsidyFact(
                1, case_no, eligibility, date(2026, 1, 1), service_end,
                Decimal("40"), Decimal("5"), 20, amount, 300,
                "王小美", "陳月嫂", None, None,
                application_roc_year=application_roc_year,
                claim_period_label=f"{service_end.year}年{('第一季', '第二季', '第三季', '第四季')[(service_end.month - 1) // 3]}",
            )

        return SubsidyFacts(
            general=(
                subsidy_fact("115000001", date(2026, 3, 20), 12000, 115, "一般市民"),
                subsidy_fact("115000002", date(2026, 3, 22), 6000, 115, "一般市民"),
                subsidy_fact("115000003", date(2026, 9, 20), 42000, 115, "一般市民"),
                subsidy_fact("114000005", date(2026, 5, 10), 10000, 114, "一般市民"),
            ),
            subsidized=(
                subsidy_fact("115000004", date(2027, 1, 15), 18000, 115, "補助市民"),
            ),
        )


class _MetricsService:
    def __init__(self):
        self.saved = []

    def list_metrics(self, start_date, end_date):
        return _Facts().list_weekly_metrics(start_date, end_date)

    def save_metric(self, week_start_date, promotion_count, inquiry_count):
        self.saved.append((week_start_date, promotion_count, inquiry_count))
        if week_start_date.weekday() != 0:
            raise ValueError("weekly_report_metric_start_must_be_monday")
        return WeeklyReportMetric(
            week_start_date,
            date.fromordinal(week_start_date.toordinal() + 6),
            promotion_count,
            inquiry_count,
            datetime(2026, 8, 24, 9, tzinfo=TAIPEI_TIME_ZONE),
        )


_METRICS_SERVICE = _MetricsService()


def _query():
    return WeeklyOperationsReportQuery(
        _Facts(),
        lambda: datetime(2026, 8, 23, 12, tzinfo=TAIPEI_TIME_ZONE),
    )


def _app():
    app = FastAPI()
    app.include_router(operations_reports.router)
    app.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(app)
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(7, "reports", "Reports", "admin")
    app.dependency_overrides[get_weekly_operations_report_query] = _query
    app.dependency_overrides[get_weekly_report_metrics_service] = lambda: _METRICS_SERVICE
    return app


def test_weekly_query_is_redacted_and_uses_official_work_days():
    response = TestClient(_app()).get(
        "/api/v1/operations-reports/weekly",
        params={"start_date": "2026-08-20", "end_date": "2026-08-26", "schema_version": "operations-report.v4"},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["schema_version"] == "operations-report.v4"
    assert data["period"] == {
        "start_date": "2026-08-20",
        "end_date": "2026-08-26",
        "timezone": "Asia/Taipei",
        "period_label": "2026-08-20 ~ 2026-08-26",
    }
    assert data["annual_totals"][0]["year"] == 2026
    assert data["annual_totals"][0]["start_date"] == "2026-01-01"
    assert data["annual_totals"][0]["application_count"] == 2
    assert data["annual_totals"][0]["promotion_count"] is None
    assert data["monthly_subtotals"][0]["month"] == 8
    assert data["monthly_subtotals"][0]["promotion_count"] == 17
    assert data["monthly_subtotals"][0]["inquiry_count"] == 40
    status_counts = data["monthly_subtotals"][0]["order_status_counts"]
    assert status_counts["服務中"] == status_counts["無訂單／狀態缺值"] == 1
    assert status_counts["訂單成立"] == 0
    assert sum(status_counts.values()) == 2
    assert data["summary"]["application_count"] == 2
    assert data["summary"]["general_eligible_count"] == 1
    assert data["summary"]["rejection_unpartitioned_count"] == 1
    assert data["case_rows"][0]["serial_number"] == 1
    assert data["case_rows"][0]["application_date_roc"] == "115/08/20"
    assert tuple(data["case_rows"][0][field] for field in (
        "general_eligible", "general_ineligible", "subsidized_eligible", "subsidized_ineligible",
        "order_established", "negotiating", "cancelled", "review_rejected",
    )) == (1, 0, 0, 0, 1, 0, 0, 0)
    assert data["case_rows"][0]["service_status"] == "服務中"
    assert data["case_rows"][0]["notes"] == ""
    assert [(item["week_start_date"], item["promotion_count"]) for item in data["weekly_metrics"]] == [
        ("2026-08-17", 12),
        ("2026-08-24", 5),
    ]
    assert data["service_rows"][0]["weekly_work_days"] == 5
    assert data["service_rows"][0]["weekly_hours"] == 40
    assert data["service_rows"][0]["staff_name"] == "陳月嫂"
    assert data["case_rows"][0]["applicant_name"] == "王小美"
    assert data["subsidy_partitions"][0]["rows"][0]["identity_card"] == "A123456789"
    assert data["subsidy_partitions"][0]["rows"][0]["application_roc_year"] == 114
    assert data["subsidy_partitions"][0]["rows"][0]["claim_period_label"] == "2026年第三季"
    assert data["subsidy_partitions"][0]["rows"][0]["reconciliation_status"] == "結案"
    assert data["subsidy_partitions"][0]["rows"][0]["notes"] == ""
    assert "王小美" in response.text
    assert "A123456789" in response.text
    assert "完整地址" in response.text


def test_operations_report_rejects_inverted_date_range():
    response = TestClient(_app()).get(
        "/api/v1/operations-reports/weekly",
        params={"start_date": "2026-08-26", "end_date": "2026-08-20"},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "weekly_operations_report_invalid"


def test_weekly_report_projects_order_cancellation_reasons_in_v5_and_excel():
    reason = '= "改由家人照顧"'

    class CancellationFacts(_Facts):
        def list_case_facts(self, start_date, end_date):
            active, rejected = super().list_case_facts(start_date, end_date)
            return [
                replace(active, seq_num=7, order_status="訂單取消", cancel_reason=reason),
                replace(rejected, seq_num=8, cancel_reason="不應顯示"),
                replace(active, seq_num=9, client_id=9, case_no="115000009", order_status="訂單取消"),
            ]

    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = lambda: WeeklyOperationsReportQuery(
        CancellationFacts(), lambda: datetime(2026, 8, 23, 12, tzinfo=TAIPEI_TIME_ZONE),
    )
    client = TestClient(app)
    base = "/api/v1/operations-reports/weekly"
    params = {"start_date": "2026-08-20", "end_date": "2026-08-26"}
    response = client.get(base, params={**params, "schema_version": "operations-report.v5"})
    assert response.status_code == 200
    rows = {row["case_no"]: row for row in response.json()["data"]["case_rows"]}
    assert rows["115000007"]["cancel_reason"] == reason
    assert rows["115000008"]["cancel_reason"] is None
    assert rows["115000009"]["cancel_reason"] is None
    for version in ("operations-report.v3", "operations-report.v4"):
        legacy = client.get(base, params={**params, "schema_version": version})
        assert legacy.status_code == 200
        assert all("cancel_reason" not in row for row in legacy.json()["data"]["case_rows"])

    export = client.get(f"{base}/export", params=params)
    assert export.status_code == 200
    sheet = load_workbook(BytesIO(export.content))["週報案件受理總表"]
    assert tuple(sheet.cell(2, col).value for col in (24, 25, 26)) == ("區域", "取消原因", "備註")
    case_rows = {row[0].value: row for row in sheet.iter_rows(min_row=4) if isinstance(row[0].value, int)}
    assert case_rows[7][24].value == reason
    assert case_rows[7][24].data_type == "s"
    assert all(case_rows[serial][24].value is None for serial in (8, 9))


def test_weekly_service_keeps_partial_rows_and_uses_case_last_service_date():
    class PartialFacts(_Facts):
        def list_service_facts(self, _start_date, _end_date):
            return [
                WeeklyServiceFact(
                    41, "115000041", "缺時數雇主", "甲月嫂", None, None,
                    None, 3, date(2026, 8, 17), date(2026, 8, 23), "服務中", "completed",
                    case_last_service_date=date(2026, 8, 28),
                ),
                WeeklyServiceFact(
                    42, "115000042", "已完成雇主", "乙月嫂", date(2026, 8, 1), date(2026, 8, 31),
                    8, 2, date(2026, 8, 17), date(2026, 8, 23), "歷史訂單－服務完成", "active",
                    case_last_service_date=date(2026, 8, 21),
                ),
            ]

    query = WeeklyOperationsReportQuery(
        PartialFacts(),
        lambda: datetime(2026, 8, 23, 12, tzinfo=TAIPEI_TIME_ZONE),
    )
    report = query.query(date(2026, 8, 20), date(2026, 8, 26))

    assert len(report.service_rows) == 2
    partial, completed = report.service_rows
    assert partial.weekly_work_days == 3
    assert partial.service_hours_per_day is None
    assert partial.weekly_hours is None
    assert partial.period_end_date == date(2026, 8, 23)
    assert partial.completed is False
    assert partial.is_closed == ""
    assert partial.data_quality_codes == (
        "service_hours_per_day_missing",
        "service_period_missing",
    )
    assert completed.period_end_date == date(2026, 8, 21)
    assert completed.completed is True
    assert completed.is_closed == "結案"
    assert any(issue.code == "service_row_incomplete" and issue.row_count == 1 for issue in report.data_quality_issues)


def test_weekly_service_export_keeps_partial_row_blank_and_adds_reminder():
    class PartialFacts(_Facts):
        def list_service_facts(self, _start_date, _end_date):
            return [
                WeeklyServiceFact(
                    51, "115000051", "缺時數雇主", "甲月嫂", None, None,
                    None, 3, date(2026, 8, 17), date(2026, 8, 23), "服務中", "active",
                ),
            ]

    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = lambda: WeeklyOperationsReportQuery(
        PartialFacts(),
        lambda: datetime(2026, 8, 23, 12, tzinfo=TAIPEI_TIME_ZONE),
    )
    response = TestClient(app).get(
        "/api/v1/operations-reports/weekly/export",
        params={"start_date": "2026-08-20", "end_date": "2026-08-26"},
    )

    assert response.status_code == 200
    worksheet = load_workbook(BytesIO(response.content))["每周服務中說明"]
    assert worksheet.cell(row=3, column=5).value == "甲月嫂"
    assert worksheet.cell(row=3, column=8).value is None
    assert worksheet.cell(row=3, column=9).value == 3
    assert worksheet.cell(row=3, column=10).value is None
    assert worksheet.cell(row=3, column=8).comment is not None
    assert "無法計算" in worksheet.cell(row=3, column=8).comment.text
    assert worksheet.cell(row=3, column=3).comment is not None
    assert "正式服務期間缺值" in worksheet.cell(row=3, column=3).comment.text


def test_valid_date_range_does_not_misreport_invalid_source_as_date_error():
    class InvalidSourceQuery:
        def query(self, _start_date, _end_date):
            raise ValueError("government_subsidy_payroll_rate_snapshot_missing")

    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = lambda: InvalidSourceQuery()
    response = TestClient(app).get(
        "/api/v1/operations-reports/weekly",
        params={"start_date": "2026-09-14", "end_date": "2026-10-22"},
    )

    assert response.status_code == 500
    assert response.json()["detail"]["error"]["code"] == "weekly_operations_report_source_invalid"
    assert response.json()["detail"]["error"]["message"] == "營運報表來源資料不完整。"


def test_operations_report_rejects_legacy_week_start_parameter():
    response = TestClient(_app()).get(
        "/api/v1/operations-reports/weekly",
        params={"start_date": "2026-08-20", "end_date": "2026-08-26", "week_start": "2026-08-20"},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "weekly_operations_report_invalid"


def test_weekly_query_retains_missing_application_date_as_typed_quality_issue():
    class MissingDateFacts(_Facts):
        def list_case_facts(self, start_date, end_date):
            return [
                WeeklyCaseFact(
                    9, "OPS96-WEEKLY-D-MISSING-DATE", None, "林大華", "一般市民", None,
                    "北區", "洽談中", None, None, None, None,
                ),
            ]

    def query():
        return WeeklyOperationsReportQuery(
            MissingDateFacts(),
            lambda: datetime(2026, 8, 23, 12, tzinfo=TAIPEI_TIME_ZONE),
        )

    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = query
    response = TestClient(app).get(
        "/api/v1/operations-reports/weekly",
        params={"start_date": "2026-08-20", "end_date": "2026-08-26"},
    )
    assert response.status_code == 200
    row = response.json()["data"]["case_rows"][0]
    assert row["application_date"] is None
    assert "application_date_missing" in row["data_quality_codes"]


def test_case_source_keeps_date_scoped_rows_inside_requested_window_only():
    assert "OR c.created_at IS NULL" not in _CASE_FACTS_SQL
    assert "c.created_at >= %s AND c.created_at < %s" in _CASE_FACTS_SQL
    assert "c.city,c.district,c.address" in _CASE_FACTS_SQL
    assert "order_cancellation_events" in _CASE_FACTS_SQL
    assert "cancel_reason" not in _CASE_STATISTICS_FACTS_SQL
    assert "order_cancellation_events" not in _CASE_STATISTICS_FACTS_SQL
    for source in (_CASE_FACTS_SQL, _CASE_STATISTICS_FACTS_SQL):
        assert "c.hcm_review_status" in source
        assert "reject_reason" not in source


def test_historical_unserved_is_an_established_order_waiting_for_service():
    row = WeeklyOperationsReportQuery._case_row(WeeklyCaseFact(
        9, "115000009", datetime(2026, 8, 24, 9), "歷史客戶", "一般市民", None,
        "香山", "歷史訂單－未服務", 20, 8, date(2026, 9, 1), date(2026, 9, 20),
        has_establishment_evidence=True,
    ))

    assert row.order_established == 1
    assert row.service_status == "等待服務"


def test_hsinchu_district_uses_three_business_labels_and_returns_none_when_unknown():
    assert derive_citizen_district("新竹市", "新竹市東區中央路一段 1 號") == "東區"
    assert derive_citizen_district("新竹市", "新竹市北區中正路 2 號") == "北區"
    assert derive_citizen_district("新竹市", "新竹市香山區中華路 3 號") == "香山"
    assert derive_citizen_district("新竹市", "新竹市未分區測試路 4 號") is None
    assert derive_citizen_district("新竹市", "新竹市東區中央路一段 1 號", identity_status="非市民") is None
    assert derive_citizen_district("", "東區光復路一段100號", identity_status="一般市民") == "東區"
    assert derive_citizen_district("新竹", "香山區中華路") == "香山"
    assert derive_citizen_district("台南市", "東區中華東路") is None
    assert derive_citizen_district("新竹縣", "竹北市東區...") is None
    assert derive_citizen_district("", "新竹市東區光復路", identity_status="非市民") is None
    assert "c.district" in _CASE_FACTS_SQL


def test_subsidy_application_year_only_accepts_year_000_sequence_case_number():
    assert _case_application_roc_year("114000007") == 114
    assert _case_application_roc_year("114100007") is None
    assert _case_application_roc_year("14000007") is None


def test_weekly_subsidy_uses_end_date_calendar_year_for_annual_candidate(monkeypatch):
    requested = []

    def build(report_year, connection_factory):
        requested.append((report_year, connection_factory))
        return {"general_citizen_rows": [], "subsidized_citizen_rows": []}

    monkeypatch.setattr(
        report_adapter.reconciliation_register_query,
        "build_operations_report_annual_subsidy_rows",
        build,
    )

    result = report_adapter.MySqlWeeklyOperationsReportQueryAdapter(None).list_subsidy_facts(
        date(2025, 12, 29),
        date(2026, 1, 4),
    )

    assert requested == [(2026, report_adapter.get_connection)]
    assert result == SubsidyFacts(general=(), subsidized=())


def test_weekly_service_source_excludes_unrestarted_historical_overlays():
    assert "JOIN scheduling_generations g" in _SERVICE_FACTS_SQL
    assert "g.effective_marker=1" in _SERVICE_FACTS_SQL
    assert "JOIN staff_schedule ss" in _SERVICE_FACTS_SQL
    assert "ss.effective_marker=1 AND ss.is_work_day=1" in _SERVICE_FACTS_SQL
    assert "historical_order" not in _SERVICE_FACTS_SQL
    assert "historical_stage" not in _SERVICE_FACTS_SQL


def test_weekly_export_has_fixed_three_sheets_and_summary_without_pii():
    response = TestClient(_app()).get(
        "/api/v1/operations-reports/weekly/export",
        params={"start_date": "2026-08-20", "end_date": "2026-08-26"},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "2026-08-20_2026-08-26" in response.headers["content-disposition"]
    workbook = load_workbook(BytesIO(response.content), read_only=True, data_only=True)
    assert workbook.sheetnames == ["週報案件受理總表", "補助案件統計表", "每周服務中說明"]
    case_values = list(workbook["週報案件受理總表"].values)
    assert case_values[0][:2] == ("報表期間", "2026-08-20 ~ 2026-08-26")
    # 年度累計置頂，月小計置底；訂單狀態各自成欄，原週資料保留。
    assert "平台序號" in case_values[1]
    assert "一般市民符合" in case_values[2]
    assert case_values[3][0] == "115年度累計"
    assert case_values[4][3] == "2026-08-17 ~ 2026-08-23"
    assert case_values[4][5:7] == (12, 34)
    assert case_values[4][7:14] == (1, 1, None, None, None, None, None)
    assert case_values[2][14:18] == ("訂單成立", "洽談中", "取消", "審核不符合")
    assert case_values[4][14:18] == (1, None, None, None)
    assert case_values[5][14:18] == (None, None, None, 1)
    assert case_values[5][3] == "2026-08-24 ~ 2026-08-30"
    assert case_values[6][0] == "115年8月小計"
    assert case_values[6][5:8] == (17, 40, 2)
    workbook_text = " ".join(str(value) for sheet in workbook for row in sheet.values for value in row if value is not None)
    assert "王小美" in workbook_text
    # 補助案件統計表對齊模板：經費統計格式，不包含身分證字號與地址個資
    assert "A123456789" not in workbook_text
    subsidy_sheet = workbook["補助案件統計表"]
    assert subsidy_sheet.cell(row=8, column=2).value == "114000007"
    assert subsidy_sheet.cell(row=8, column=3).value == "(114)一般市民"
    assert subsidy_sheet.cell(row=8, column=5).value == "114000007"
    assert subsidy_sheet.cell(row=7, column=14).value == "年度季度"
    assert subsidy_sheet.cell(row=7, column=15).value == "區域"
    assert subsidy_sheet.cell(row=7, column=16).value == "客戶姓名"
    assert subsidy_sheet.cell(row=7, column=17).value == "綁定的月嫂姓名"
    assert subsidy_sheet.cell(row=8, column=14).value == "2026年第三季"
    assert subsidy_sheet.cell(row=8, column=16).value == "王小美"
    assert subsidy_sheet.cell(row=8, column=17).value == "陳月嫂"
    assert subsidy_sheet.cell(row=8, column=2).number_format == "@"
    assert subsidy_sheet.cell(row=8, column=5).number_format == "@"
    assert subsidy_sheet.cell(row=1, column=6).value == "114市民總計:"
    assert subsidy_sheet.cell(row=1, column=7).value == 1
    assert subsidy_sheet.cell(row=1, column=11).value == 12000
    assert subsidy_sheet.cell(row=2, column=6).value == "115市民總計:"
    assert subsidy_sheet.cell(row=2, column=7).value == 0
    assert subsidy_sheet.cell(row=2, column=11).value == 0
    assert subsidy_sheet.cell(row=5, column=6).value == "114原住民總計:"
    assert subsidy_sheet.cell(row=6, column=6).value == "115原住民總計:"

    # 每周服務中說明：在既有範例加入每列對應的服務人員。
    service_values = list(workbook["每周服務中說明"].values)
    assert service_values[0][0] == "服務總表-案件服務中說明(每周)"
    expected_headers = (
        "週數", "序號", "市府案號", "雇主", "服務人員", "每週起始日",
        "每週結束日", "服務時數", "每周工作日數", "每周工時", "結案",
    )
    assert service_values[1][:11] == expected_headers
    assert service_values[2][0] == "8-3"
    assert service_values[2][1:11] == (1, "115000007", "王小美", "陳月嫂", "2026/8/17", "2026/8/23", 8, 5, 40, None)
    assert service_values[3][0] is None
    assert service_values[3][1:11] == (2, "115000009", "林大華", "吳月嫂", "2026/8/17", "2026/8/23", 7, 4, 28, None)
    assert service_values[4][:11] == expected_headers
    assert service_values[5][0:2] == ("8-4", 1)
    styled_service_sheet = load_workbook(BytesIO(response.content), data_only=True)["每周服務中說明"]
    assert str(styled_service_sheet["K2"].fill.fgColor.rgb).endswith("F4B6C2")
    assert "A3:A4" in {str(cell_range) for cell_range in styled_service_sheet.merged_cells.ranges}
    assert styled_service_sheet.page_setup.orientation == "landscape"
    assert styled_service_sheet.page_setup.fitToWidth == 1


def test_weekly_subsidy_established_unserved_increases_count_not_amount_in_json_and_xlsx():
    class EstablishedUnservedFacts(_Facts):
        def list_subsidy_facts(self, start_date, end_date):
            facts = super().list_subsidy_facts(start_date, end_date)
            served = replace(facts.general[0], case_no="115000007", application_roc_year=115)
            unserved = replace(
                served, serial_number=2, case_no="115000099",
                subsidy_hours=Decimal(0), subsidy_days=Decimal(0), service_days=0,
                subsidy_amount_ntd=0, unit_price_ntd=0, reconciliation_status="成立後未服務",
            )
            carried_in = replace(
                unserved, serial_number=1, case_no="114000098", application_roc_year=114,
                eligibility="補助市民",
            )
            return replace(facts, general=(served, unserved), subsidized=(carried_in,))

    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = lambda: WeeklyOperationsReportQuery(
        EstablishedUnservedFacts(), lambda: datetime(2026, 8, 23, 12, tzinfo=TAIPEI_TIME_ZONE),
    )
    client = TestClient(app)
    params = {"start_date": "2026-08-20", "end_date": "2026-08-26"}
    response = client.get("/api/v1/operations-reports/weekly", params=params)
    assert response.status_code == 200
    partitions = response.json()["data"]["subsidy_partitions"]
    general, subsidized, _ = partitions
    assert (general["row_count"], general["total_amount_ntd"]) == (2, 12000)
    row = next(row for row in general["rows"] if row["case_no"] == "115000099")
    assert isinstance(row["subsidy_hours"], str) and Decimal(row["subsidy_hours"]) == 0
    assert isinstance(row["subsidy_days"], str) and Decimal(row["subsidy_days"]) == 0
    assert (row["service_days"], row["subsidy_amount_ntd"], row["unit_price_ntd"]) == (0, 0, 0)
    assert row["reconciliation_status"] == "結案"
    assert (subsidized["row_count"], subsidized["total_amount_ntd"]) == (1, 0)
    carried_in, = subsidized["rows"]
    assert (carried_in["case_no"], carried_in["application_roc_year"], carried_in["claim_period_label"]) == (
        "114000098", 114, "2026年第三季",
    )

    export = client.get("/api/v1/operations-reports/weekly/export", params=params)
    assert export.status_code == 200
    sheet = load_workbook(BytesIO(export.content), data_only=True)["補助案件統計表"]
    assert (sheet["G2"].value, sheet["K2"].value) == (2, 12000)
    assert (sheet["G3"].value, sheet["K3"].value) == (1, 0)
    for case_no in ("115000099", "114000098"):
        exported_row, = (row for row in sheet.values if row[1] == case_no)
        assert (exported_row[7], exported_row[8], exported_row[10], exported_row[12]) == (0, 0, 0, "結案")
        assert exported_row[13] == "2026年第三季"

    repeated = client.get("/api/v1/operations-reports/weekly", params=params)
    assert repeated.status_code == 200
    assert repeated.json()["data"]["subsidy_partitions"] == partitions


def test_weekly_export_appends_all_subsidy_rows_quarter_amount_summary():
    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = lambda: WeeklyOperationsReportQuery(
        _QuarterlySubsidyFacts(),
        lambda: datetime(2026, 8, 23, 12, tzinfo=TAIPEI_TIME_ZONE),
    )

    response = TestClient(app).get(
        "/api/v1/operations-reports/weekly/export",
        params={"start_date": "2026-08-20", "end_date": "2026-08-26"},
    )

    assert response.status_code == 200
    worksheet = load_workbook(BytesIO(response.content), data_only=False)["補助案件統計表"]
    footer_title_row = next(
        row for row in range(1, worksheet.max_row + 1)
        if worksheet.cell(row=row, column=1).value == "季度金額統計"
    )
    last_detail_row = max(
        row for row in range(1, worksheet.max_row + 1)
        if worksheet.cell(row=row, column=2).value in {
            "115000001", "115000002", "115000003", "115000004", "114000005",
        }
    )
    assert footer_title_row > last_detail_row
    assert worksheet.cell(row=last_detail_row, column=14).value == "2027年第一季"
    assert worksheet.cell(row=last_detail_row - 1, column=14).value == "年度季度"
    assert worksheet.cell(row=last_detail_row - 1, column=15).value == "區域"
    assert worksheet.cell(row=last_detail_row - 1, column=16).value == "客戶姓名"
    assert worksheet.cell(row=last_detail_row - 1, column=17).value == "綁定的月嫂姓名"
    first_quarter_row = footer_title_row + 1
    last_quarter_row = worksheet.max_row - 1
    total_row = worksheet.max_row
    footer_amounts = {
        worksheet.cell(row=row, column=1).value: worksheet.cell(row=row, column=11).value
        for row in range(first_quarter_row, last_quarter_row + 1)
    }
    assert footer_amounts == {
        "115年第1季": 18000,
        "115年第2季": 10000,
        "115年第3季": 42000,
        "115年第4季": 0,
        "116年第1季": 18000,
    }
    assert worksheet.cell(row=total_row, column=1).value == "合計"
    assert worksheet.cell(row=total_row, column=11).value == f"=SUM(K{first_quarter_row}:K{last_quarter_row})"
    assert sum(footer_amounts.values()) == 88000
    assert sum(worksheet.cell(row=r, column=11).value for r in range(1, 7)) == 88000


def test_weekly_export_rejects_retired_query_level_metrics():
    response = TestClient(_app()).get(
        "/api/v1/operations-reports/weekly/export",
        params={
            "start_date": "2026-08-20",
            "end_date": "2026-08-26",
            "promotion_count": 12,
            "inquiry_count": 34,
        },
    )
    assert response.status_code == 400


def test_weekly_metrics_list_and_save_are_monday_keyed():
    client = TestClient(_app())
    listed = client.get(
        "/api/v1/operations-reports/weekly/metrics",
        params={"start_date": "2026-08-20", "end_date": "2026-08-26"},
    )
    assert listed.status_code == 200
    assert [row["week_start_date"] for row in listed.json()["data"]] == ["2026-08-17", "2026-08-24"]

    saved = client.put(
        "/api/v1/operations-reports/weekly/metrics/2026-08-24",
        json={"promotion_count": 0, "inquiry_count": None},
    )
    assert saved.status_code == 200
    assert saved.json()["data"]["promotion_count"] == 0
    assert saved.json()["data"]["inquiry_count"] is None

    rejected = client.put(
        "/api/v1/operations-reports/weekly/metrics/2026-08-25",
        json={"promotion_count": 1, "inquiry_count": 1},
    )
    assert rejected.status_code == 400


def test_weekly_metric_storage_preserves_null_zero_and_rejects_non_monday_key():
    class Cursor:
        def __init__(self, connection):
            self.connection = connection
            self.rows = []
            self.row = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params):
            normalized = " ".join(sql.split()).lower()
            if normalized.startswith("insert into weekly_report_metrics"):
                week_start, promotion, inquiry = params
                self.connection.values[week_start] = {
                    "week_start_date": week_start,
                    "promotion_count": promotion,
                    "inquiry_count": inquiry,
                    "updated_at": datetime(2026, 8, 24, 9),
                }
            elif "where week_start_date = %s" in normalized:
                if self.connection.fail_read:
                    raise RuntimeError("readback failed")
                self.row = self.connection.values.get(params[0])
            else:
                start, end = params
                self.rows = [value for key, value in sorted(self.connection.values.items()) if start <= key <= end]

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.row

    class Connection:
        def __init__(self):
            self.values = {}
            self.commits = 0
            self.rollbacks = 0
            self.fail_read = False

        def cursor(self):
            return Cursor(self)

        def commit(self):
            self.commits += 1

        def rollback(self):
            self.rollbacks += 1

    connection = Connection()
    service = WeeklyReportMetricsService(connection)
    saved = service.save_metric(date(2026, 8, 24), None, 0)
    assert (saved.promotion_count, saved.inquiry_count) == (None, 0)
    assert saved.updated_at.tzinfo == TAIPEI_TIME_ZONE
    assert connection.commits == 1

    connection.fail_read = True
    try:
        service.save_metric(date(2026, 8, 31), 2, 3)
    except RuntimeError:
        pass
    else:
        raise AssertionError("failed readback must fail the mutation")
    assert connection.rollbacks == 1
    assert week_starts_between(date(2026, 12, 31), date(2027, 1, 4)) == (
        date(2026, 12, 28),
        date(2027, 1, 4),
    )

    try:
        service.save_metric(date(2026, 8, 25), 1, 1)
    except ValueError:
        pass
    else:
        raise AssertionError("non-Monday week start must be rejected")
    assert connection.commits == 1


def test_weekly_staff_union_number_survives_typed_service_and_subsidy_views():
    class NumberedFacts(_Facts):
        def list_service_facts(self, start_date, end_date):
            return [replace(row, staff_union_no="A002") for row in super().list_service_facts(start_date, end_date)]

        def list_subsidy_facts(self, start_date, end_date):
            facts = super().list_subsidy_facts(start_date, end_date)
            return replace(facts, general=tuple(replace(row, staff_union_no="A010") for row in facts.general), subsidized=tuple(replace(row, staff_union_no="A010") for row in facts.subsidized))

    report = WeeklyOperationsReportQuery(NumberedFacts(), lambda: datetime(2026, 8, 26, 12, tzinfo=TAIPEI_TIME_ZONE)).query(date(2026, 8, 20), date(2026, 8, 26))
    view = operations_reports._weekly_report_view(report)
    assert view.service_rows[0].staff_union_no == "A002"
    assert view.subsidy_partitions[0].rows[0].staff_union_no == "A010"
    assert view.service_rows[0].staff_name == "陳月嫂"


def test_weekly_export_handles_service_row_with_missing_period_dates():
    from subsystems.reporting.weekly_operations_report_export import export_weekly_operations_report

    report = WeeklyOperationsReportQuery(_Facts(), lambda: datetime(2026, 8, 26, 12, tzinfo=TAIPEI_TIME_ZONE)).query(
        date(2026, 8, 20), date(2026, 8, 26),
    )
    missing_period_row = replace(
        report.service_rows[0],
        period_start_date=None,
        period_end_date=None,
        data_quality_codes=("service_period_missing",),
    )
    workbook = load_workbook(
        BytesIO(export_weekly_operations_report(replace(report, service_rows=(missing_period_row,))))
    )
    worksheet = workbook["每周服務中說明"]
    assert worksheet.cell(row=3, column=1).value in (None, "")
    assert worksheet.cell(row=3, column=3).value == missing_period_row.case_no
    assert worksheet.cell(row=3, column=6).value in (None, "")
    assert worksheet.cell(row=3, column=7).value in (None, "")
    assert "正式服務期間缺值" in worksheet.cell(row=3, column=3).comment.text


def test_weekly_service_final_week_and_non_final_week_rules_with_export():
    from subsystems.reporting.weekly_operations_report_export import export_weekly_operations_report

    class MultiWeekFacts(_Facts):
        def list_case_facts(self, _start_date, _end_date):
            return []

        def list_subsidy_facts(self, _start_date, _end_date):
            return SubsidyFacts((), ())

        def list_weekly_metrics(self, _start_date, _end_date):
            return []

        def list_service_facts(self, _start_date, _end_date):
            return [
                # 案件 A：最後一週提前於 12/04 結束，訂單仍為「服務中」
                WeeklyServiceFact(
                    101, "115000101", "提前結束雇主", "甲月嫂", date(2026, 11, 30), date(2026, 12, 4),
                    8, 5, date(2026, 11, 30), date(2026, 12, 6), "服務中", "active",
                    case_last_service_date=date(2026, 12, 4),
                ),
                # 案件 B：訂單已完成，第 1、2 週非最後一週，僅第 3 週為最後一週
                WeeklyServiceFact(
                    102, "115000102", "歷史完成雇主", "乙月嫂", date(2026, 11, 16), date(2026, 11, 22),
                    9, 5, date(2026, 11, 16), date(2026, 11, 22), "訂單完成", "completed",
                    case_last_service_date=date(2026, 12, 2),
                ),
                WeeklyServiceFact(
                    103, "115000102", "歷史完成雇主", "乙月嫂", date(2026, 11, 23), date(2026, 11, 29),
                    9, 5, date(2026, 11, 23), date(2026, 11, 29), "訂單完成", "completed",
                    case_last_service_date=date(2026, 12, 2),
                ),
                WeeklyServiceFact(
                    104, "115000102", "歷史完成雇主", "丙月嫂", date(2026, 11, 30), date(2026, 12, 2),
                    9, 3, date(2026, 11, 30), date(2026, 12, 6), "訂單完成", "completed",
                    case_last_service_date=date(2026, 12, 2),
                ),
                # 案件 C：11/30–12/06 之後仍有排班（最後一天在 12/10），本週不應判為最後一週
                WeeklyServiceFact(
                    105, "115000103", "跨週續服雇主", "丁月嫂", date(2026, 11, 30), date(2026, 12, 6),
                    8, 5, date(2026, 11, 30), date(2026, 12, 6), "服務中", "active",
                    case_last_service_date=date(2026, 12, 10),
                ),
            ]

    report = WeeklyOperationsReportQuery(
        MultiWeekFacts(),
        lambda: datetime(2026, 12, 3, 12, tzinfo=TAIPEI_TIME_ZONE),
    ).query(date(2026, 11, 16), date(2026, 12, 6))

    by_id = {row.assignment_id: row for row in report.service_rows}
    # 案件 A 最後一週提前結束，訂單仍為服務中 -> 12/04 + 結案
    assert by_id[101].period_end_date == date(2026, 12, 4)
    assert by_id[101].completed is True
    assert by_id[101].is_closed == "結案"
    # 案件 B 非最後一週即使訂單完成 -> 維持週日 + ""
    assert by_id[102].period_end_date == date(2026, 11, 22)
    assert by_id[102].completed is False
    assert by_id[102].is_closed == ""
    assert by_id[103].period_end_date == date(2026, 11, 29)
    assert by_id[103].completed is False
    assert by_id[103].is_closed == ""
    # 案件 B 第 3 週（最後一週） -> 12/02 + 結案
    assert by_id[104].period_end_date == date(2026, 12, 2)
    assert by_id[104].completed is True
    assert by_id[104].is_closed == "結案"
    # 案件 C 仍有後續週排班 -> 維持週日 + ""
    assert by_id[105].period_end_date == date(2026, 12, 6)
    assert by_id[105].completed is False
    assert by_id[105].is_closed == ""

    workbook = load_workbook(BytesIO(export_weekly_operations_report(report)), data_only=True)
    sheet = workbook["每周服務中說明"]
    exported_rows = {
        row[2]: (row[6], row[10] or "")
        for row in sheet.iter_rows(min_row=2, values_only=True)
        if row[2] in {"115000101", "115000103"}
    }
    assert exported_rows["115000101"] == ("2026/12/4", "結案")
    assert exported_rows["115000103"] == ("2026/12/6", "")


def test_subsidy_daily_service_hours_adapter_and_export_consistency():
    from infrastructure.mysql.weekly_operations_report_query_adapter import _subsidy_fact
    from subsystems.government_subsidy.reconciliation_register_query import _register_row
    from subsystems.reporting.weekly_operations_report_export import export_weekly_operations_report

    register_row = _register_row(
        {
            "case_no": "115000201",
            "identity_status": "一般市民",
            "employer_name": "王雇主",
            "staff_name": "陳月嫂",
            "service_hours_per_day": Decimal("9.0"),
            "order_status": "訂單完成",
        },
        date(2026, 8, 1),
        date(2026, 8, 20),
        Decimal("40"),
        Decimal("4.44"),
        20,
        Decimal("300"),
    )
    assert register_row["每日服務時數"] == Decimal("9.0")

    base_row = {
        "序號": 1,
        "市府訂單號碼": "115000201",
        "補助資格": "一般市民",
        "服務開始": date(2026, 8, 1),
        "服務結束": date(2026, 8, 20),
        "補助時數": Decimal("40"),
        "補助天數": Decimal("5"),
        "服務天數": 20,
        "補助款金額": 12000,
        "單價": 300,
        "雇主": "王雇主",
        "服務人員": "陳月嫂",
        "核銷月份": "2026年第三季",
        "核銷狀態": "結案",
    }
    assert _subsidy_fact({**base_row, "工會編號": "E001"}).staff_union_no == "E001"
    assert _subsidy_fact({**base_row, "每日服務時數": Decimal("9.0")}).notes == "9"
    assert _subsidy_fact({**base_row, "每日服務時數": Decimal("8.50")}).notes == "8.5"
    assert _subsidy_fact({**base_row, "每日服務時數": 10.0}).notes == "10"
    assert _subsidy_fact({**base_row, "每日服務時數": None}).notes == ""

    class SubsidyHoursFacts(_Facts):
        def list_subsidy_facts(self, _start_date, _end_date):
            return SubsidyFacts(
                general=(
                    _subsidy_fact({**base_row, "每日服務時數": Decimal("9.0")}),
                ),
                subsidized=(
                    _subsidy_fact({**base_row, "序號": 2, "市府訂單號碼": "115000202", "每日服務時數": Decimal("8.50")}),
                ),
                indigenous=(
                    _subsidy_fact({**base_row, "序號": 3, "市府訂單號碼": "115000203", "每日服務時數": None}),
                ),
            )

    report = WeeklyOperationsReportQuery(
        SubsidyHoursFacts(),
        lambda: datetime(2026, 8, 26, 12, tzinfo=TAIPEI_TIME_ZONE),
    ).query(date(2026, 8, 20), date(2026, 8, 26))

    workbook = load_workbook(BytesIO(export_weekly_operations_report(report)), data_only=True)
    subsidy_sheet = workbook["補助案件統計表"]
    assert subsidy_sheet.cell(row=7, column=10).value == "每日服務時數"
    hours_by_case = {
        row[1]: (row[9] if row[9] is not None else "")
        for row in subsidy_sheet.iter_rows(min_row=8, values_only=True)
        if row[1] in {"115000201", "115000202", "115000203"}
    }
    assert hours_by_case == {
        "115000201": "9",
        "115000202": "8.5",
        "115000203": "",
    }


def test_service_facts_sql_computes_untruncated_case_last_service_date():
    from infrastructure.mysql.weekly_operations_report_query_adapter import _SERVICE_FACTS_SQL

    assert "case_last_service_date" in _SERVICE_FACTS_SQL
    assert "MAX(ss2.work_date) AS case_last_service_date" in _SERVICE_FACTS_SQL
    assert "g2.effective_marker=1" in _SERVICE_FACTS_SQL
    assert "ss2.effective_marker=1 AND ss2.is_work_day=1" in _SERVICE_FACTS_SQL
    assert "a2.status NOT IN ('cancelled','replaced')" in _SERVICE_FACTS_SQL
    assert "GROUP BY a2.case_no" in _SERVICE_FACTS_SQL
    assert "ss2.work_date >=" not in _SERVICE_FACTS_SQL
    assert "ss2.work_date <=" not in _SERVICE_FACTS_SQL


def test_weekly_subsidy_reconciliation_status_follows_report_end_date_and_export_header():
    class PeriodClosingFacts(_Facts):
        def list_case_facts(self, _start_date, _end_date):
            return []

        def list_weekly_metrics(self, _start_date, _end_date):
            return []

        def list_service_facts(self, _start_date, _end_date):
            return [
                WeeklyServiceFact(
                    201, "115000302", "週內結束雇主", "甲月嫂", date(2026, 11, 23), date(2026, 12, 10),
                    8, 5, date(2026, 11, 30), date(2026, 12, 6), "服務中", "active",
                    case_last_service_date=date(2026, 12, 4),
                ),
            ]

        def list_subsidy_facts(self, _start_date, _end_date):
            def row(
                serial: int,
                case_no: str,
                start: date | None,
                end: date | None,
                *,
                hours: Decimal = Decimal("40"),
                days: Decimal = Decimal("5"),
                service_days: int = 5,
                amount: int = 12000,
                unit_price: int = 300,
                status: str = "",
                eligibility: str = "一般市民",
            ) -> SubsidyFact:
                return SubsidyFact(
                    serial, case_no, eligibility, start, end,
                    hours, days, service_days, amount, unit_price,
                    "王小美", "陳月嫂", "A123456789", "完整地址",
                    application_roc_year=115,
                    claim_period_label="2026年第四季",
                    reconciliation_status=status,
                )

            return SubsidyFacts(
                general=(
                    row(1, "115000301", date(2026, 3, 1), date(2026, 3, 21)),
                    row(2, "115000302", date(2026, 11, 23), date(2026, 12, 10)),
                    row(3, "115000303", date(2026, 11, 30), date(2026, 12, 20)),
                    row(4, "115000304", date(2026, 12, 10), date(2026, 12, 25)),
                ),
                subsidized=(
                    row(
                        1, "115000306", date(2026, 11, 30), date(2026, 11, 30),
                        hours=Decimal(0), days=Decimal(0), service_days=0,
                        amount=0, unit_price=0, status="成立後未服務", eligibility="補助市民",
                    ),
                ),
            )

    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = lambda: WeeklyOperationsReportQuery(
        PeriodClosingFacts(), lambda: datetime(2026, 12, 3, 12, tzinfo=TAIPEI_TIME_ZONE),
    )
    client = TestClient(app)
    params = {"start_date": "2026-11-30", "end_date": "2026-12-06"}

    response = client.get("/api/v1/operations-reports/weekly", params=params)
    assert response.status_code == 200
    partitions = response.json()["data"]["subsidy_partitions"]
    status_by_case = {
        row["case_no"]: row["reconciliation_status"]
        for partition in partitions
        for row in partition["rows"]
    }
    assert status_by_case == {
        "115000301": "結案",
        "115000302": "結案",
        "115000303": "",
        "115000304": "",
        "115000306": "結案",
    }

    # 無結束日情境在 Query 層也應留空
    no_end_partition = WeeklyOperationsReportQuery._subsidy_partition(
        "general",
        (
            SubsidyFact(
                5, "115000305", "一般市民", date(2026, 12, 1), None,
                Decimal("40"), Decimal("5"), 5, 12000, 300,
                "王小美", "陳月嫂", "A123456789", "完整地址",
            ),
        ),
        date(2026, 12, 6),
        {},
    )
    assert no_end_partition.rows[0].reconciliation_status == ""

    export = client.get("/api/v1/operations-reports/weekly/export", params=params)
    assert export.status_code == 200
    sheet = load_workbook(BytesIO(export.content), data_only=True)["補助案件統計表"]
    assert sheet.cell(row=7, column=13).value == "結案"
    all_cells = [str(cell) for row in sheet.iter_rows(values_only=True) for cell in row if cell is not None]
    assert "結案/核銷" not in all_cells
    subtotal_row, = (row for row in sheet.iter_rows(values_only=True) if row[5] == "社福市民總計:")
    assert subtotal_row[12] == "結案"
    exported_status = {
        row[1]: (row[12] if row[12] is not None else "")
        for row in sheet.iter_rows(min_row=8, values_only=True)
        if row[1] in status_by_case
    }
    assert exported_status == status_by_case


def test_weekly_subsidy_multiple_bound_staff_names_without_union_no_in_json_and_xlsx():
    from subsystems.government_subsidy.reconciliation_register_query import _assigned_staff_names

    assert _assigned_staff_names({
        "assigned_staff_names": '[[2, 20, "陳月嫂"], [1, 10, "王月嫂"], [3, 30, "王月嫂"]]',
        "staff_name": "陳月嫂",
    }) == ("王月嫂", "陳月嫂")
    assert _assigned_staff_names({"assigned_staff_names": None, "staff_name": "歷史月嫂"}) == ("歷史月嫂",)

    class MultiStaffFacts(_Facts):
        def list_subsidy_facts(self, start_date, end_date):
            facts = super().list_subsidy_facts(start_date, end_date)
            multi = replace(
                facts.general[0],
                employer_name="林小美",
                staff_name="王月嫂",
                staff_union_no="U-009",
                assigned_staff_names=("王月嫂", "陳月嫂", "王月嫂"),
            )
            return replace(facts, general=(multi,))

    app = _app()
    app.dependency_overrides[get_weekly_operations_report_query] = lambda: WeeklyOperationsReportQuery(
        MultiStaffFacts(), lambda: datetime(2026, 8, 23, 12, tzinfo=TAIPEI_TIME_ZONE),
    )
    client = TestClient(app)
    params = {"start_date": "2026-08-20", "end_date": "2026-08-26"}

    res = client.get("/api/v1/operations-reports/weekly", params=params)
    assert res.status_code == 200
    row = res.json()["data"]["subsidy_partitions"][0]["rows"][0]
    assert row["employer_name"] == "林小美"
    assert row["assigned_staff_names"] == ["王月嫂", "陳月嫂"]

    export = client.get("/api/v1/operations-reports/weekly/export", params=params)
    assert export.status_code == 200
    sheet = load_workbook(BytesIO(export.content), data_only=True)["補助案件統計表"]
    assert sheet.cell(row=7, column=16).value == "客戶姓名"
    assert sheet.cell(row=7, column=17).value == "綁定的月嫂姓名"
    assert sheet.cell(row=8, column=16).value == "林小美"
    assert sheet.cell(row=8, column=17).value == "王月嫂、陳月嫂"
    assert "U-009" not in str(sheet.cell(row=8, column=17).value)
