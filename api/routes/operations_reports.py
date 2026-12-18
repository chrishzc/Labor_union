"""
File: operations_reports.py
Description: 提供自選期間營運報表 strict JSON Query 與同 candidate 的三分頁 XLSX 匯出。
"""

from __future__ import annotations

from datetime import date
from dataclasses import asdict
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse

from api.dependencies.admin_auth import require_admin
from api.dependencies.operations_reports import (
    get_weekly_operations_report_query,
    get_weekly_report_metrics_service,
    get_staff_performance_query,
)
from api.error_contracts import internal_query_error, query_correlation_id, typed_http_error
from api.schemas.base import BaseResponse
from api.schemas.operations_reports import (
    CaseStatisticsView,
    SaveWeeklyReportMetricRequest,
    WeeklyOperationsReportCancellationView,
    WeeklyOperationsReportView,
    WeeklyOperationsReportTotalsView,
    WeeklyOperationsReportSchemaVersion,
    WeeklyReportMetricView,
)
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.reporting.weekly_operations_report_export import export_weekly_operations_report
from subsystems.reporting.weekly_operations_report_query import WeeklyOperationsReportQuery
from subsystems.reporting.weekly_report_metrics_service import WeeklyReportMetricsService
from subsystems.reporting.staff_performance_query import StaffPerformanceQuery
from subsystems.reporting.staff_performance_export import export_staff_performance
from api.schemas.staff_performance import StaffPerformanceReportView


router = APIRouter(prefix="/api/v1/operations-reports", tags=["Operations Reports"])
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get("/case-statistics", response_model=BaseResponse[CaseStatisticsView])
def query_case_statistics(
    request: Request,
    year: int = Query(..., ge=1, le=9998),
    quarter: int | None = Query(None, ge=1, le=4),
    month: int | None = Query(None, ge=1, le=12),
    case_category: Literal["subsidy", "non_citizen"] = Query("subsidy"),
    principal: AdminPrincipal = Depends(require_admin),
    query: WeeklyOperationsReportQuery = Depends(get_weekly_operations_report_query),
):
    del principal
    try:
        if set(request.query_params) - {"year", "quarter", "month", "case_category"}:
            raise ValueError("case_statistics_period_invalid")
        report = query.query_case_statistics(year, quarter, month, case_category=case_category)
        view = CaseStatisticsView.model_validate({**_slots_dict(report), "summary": _slots_dict(report.summary)})
    except ValueError as exc:
        if str(exc) == "case_statistics_period_invalid":
            raise typed_http_error(400, "validation", "case_statistics_period_invalid", "年度、季度或月份篩選無效。", "case-statistics") from exc
        raise internal_query_error(
            "case_statistics_source_invalid", "案件統計來源資料不完整。", query_correlation_id(request),
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "case_statistics_query_failed", "案件統計查詢失敗。", query_correlation_id(request),
        ) from exc
    return BaseResponse(data=view, message="Case intake statistics")


@router.get(
    "/weekly",
    response_model=BaseResponse[
        WeeklyOperationsReportView | WeeklyOperationsReportTotalsView | WeeklyOperationsReportCancellationView
    ],
)
def query_weekly_operations_report(
    request: Request,
    start_date: date = Query(...),
    end_date: date = Query(...),
    schema_version: WeeklyOperationsReportSchemaVersion = Query("operations-report.v3"),
    principal: AdminPrincipal = Depends(require_admin),
    query: WeeklyOperationsReportQuery = Depends(get_weekly_operations_report_query),
):
    del principal
    try:
        _reject_retired_weekly_parameters(request)
        report = query.query(start_date, end_date)
        view = _weekly_report_view(report, schema_version)
    except ValueError as exc:
        if str(exc) in {
            "operations_report_date_range_invalid",
            "weekly_operations_report_retired_parameter",
        }:
            raise typed_http_error(
                400,
                "validation",
                "weekly_operations_report_invalid",
                "起日不得晚於迄日。",
                "weekly-operations-report",
            ) from exc
        raise internal_query_error(
            "weekly_operations_report_source_invalid",
            "營運報表來源資料不完整。",
            query_correlation_id(request),
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "weekly_operations_report_internal_error",
            "營運報表查詢失敗。",
            query_correlation_id(request),
        ) from exc
    return BaseResponse(data=view, message="Weekly operations report")


@router.get("/weekly/export")
def export_weekly_operations_report_xlsx(
    request: Request,
    start_date: date = Query(...),
    end_date: date = Query(...),
    principal: AdminPrincipal = Depends(require_admin),
    query: WeeklyOperationsReportQuery = Depends(get_weekly_operations_report_query),
):
    del principal
    try:
        _reject_retired_weekly_parameters(request)
        report = query.query(start_date, end_date)
        workbook_bytes = export_weekly_operations_report(report)
    except ValueError as exc:
        if str(exc) in {
            "operations_report_date_range_invalid",
            "weekly_operations_report_retired_parameter",
        }:
            raise typed_http_error(
                400,
                "validation",
                "weekly_operations_report_export_invalid",
                "起日不得晚於迄日。",
                "weekly-operations-report-export",
            ) from exc
        raise internal_query_error(
            "weekly_operations_report_export_source_invalid",
            "營運報表來源資料不完整。",
            query_correlation_id(request),
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "weekly_operations_report_export_internal_error",
            "營運報表匯出失敗。",
            query_correlation_id(request),
        ) from exc
    filename = f"operations-report-{report.start_date}_{report.end_date}.xlsx"
    return StreamingResponse(
        iter([workbook_bytes]),
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Operations-Report-Version": "operations-report.v4",
        },
    )


def _case_row_view_dict(row, *, include_cancel_reason: bool) -> dict[str, object]:
    data = {
        "serial_number": row.serial_number,
        "month_label": row.month_label,
        "application_date_roc": row.application_date_roc,
        "general_eligible": row.general_eligible,
        "general_ineligible": row.general_ineligible,
        "subsidized_eligible": row.subsidized_eligible,
        "subsidized_ineligible": row.subsidized_ineligible,
        "indigenous_eligible": row.indigenous_eligible,
        "indigenous_ineligible": row.indigenous_ineligible,
        "order_established": row.order_established,
        "negotiating": row.negotiating,
        "cancelled": row.cancelled,
        "review_rejected": row.review_rejected,
        "service_status": row.service_status,
        "notes": row.notes,
        "case_no": row.case_no,
        "applicant_name": row.applicant_name,
        "application_date": row.application_date,
        "identity_status": row.identity_status,
        "review_result": row.review_result,
        "order_status": row.order_status,
        "service_days": row.service_days,
        "service_hours_per_day": row.service_hours_per_day,
        "planned_start_date": row.planned_start_date,
        "planned_end_date": row.planned_end_date,
        "district": row.district,
        "data_quality_codes": list(row.data_quality_codes),
        "week_start_date": row.week_start_date,
        "week_end_date": row.week_end_date,
        "week_label": row.week_label,
    }
    if include_cancel_reason:
        data["cancel_reason"] = row.cancel_reason
    return data


def _subsidy_row_view_dict(row) -> dict[str, object]:
    return {
        "serial_number": row.serial_number,
        "case_no": row.case_no,
        "eligibility": row.eligibility,
        "service_start": row.service_start,
        "service_end": row.service_end,
        "subsidy_hours": row.subsidy_hours,
        "subsidy_days": row.subsidy_days,
        "service_days": row.service_days,
        "subsidy_amount_ntd": row.subsidy_amount_ntd,
        "unit_price_ntd": row.unit_price_ntd,
        "employer_name": row.employer_name,
        "staff_name": row.staff_name,
        "assigned_staff_names": list(row.assigned_staff_names),
        "staff_union_no": row.staff_union_no,
        "identity_card": row.identity_card,
        "address": row.address,
        "application_roc_year": row.application_roc_year,
        "claim_period_label": row.claim_period_label,
        "reconciliation_status": row.reconciliation_status,
        "notes": row.notes,
        "district": row.district,
    }


def _service_row_view_dict(row) -> dict[str, object]:
    return {
        "assignment_id": row.assignment_id,
        "case_no": row.case_no,
        "client_name": row.client_name,
        "staff_name": row.staff_name,
        "staff_union_no": row.staff_union_no,
        "service_start_date": row.service_start_date,
        "service_end_date": row.service_end_date,
        "period_start_date": row.period_start_date,
        "period_end_date": row.period_end_date,
        "service_hours_per_day": row.service_hours_per_day,
        "weekly_work_days": row.weekly_work_days,
        "weekly_hours": row.weekly_hours,
        "order_status": row.order_status,
        "completed": row.completed,
        "data_quality_codes": list(row.data_quality_codes),
    }


def _weekly_report_view(
    report,
    schema_version: WeeklyOperationsReportSchemaVersion = "operations-report.v4",
) -> WeeklyOperationsReportView | WeeklyOperationsReportTotalsView | WeeklyOperationsReportCancellationView:
    include_cancel_reason = schema_version == "operations-report.v5"
    data = {
        "schema_version": schema_version,
        "period": {
            "start_date": report.start_date,
            "end_date": report.end_date,
            "timezone": report.timezone,
            "period_label": report.period_label,
        },
        "generated_at": report.generated_at,
        "source_revision": report.source_revision,
        "summary": _slots_dict(report.summary),
        "case_rows": [
            _case_row_view_dict(row, include_cancel_reason=include_cancel_reason)
            for row in report.case_rows
        ],
        "subsidy_partitions": [
            {
                "citizen_kind": partition.citizen_kind,
                "row_count": len(partition.rows),
                "total_amount_ntd": sum(row.subsidy_amount_ntd for row in partition.rows),
                "rows": [_subsidy_row_view_dict(row) for row in partition.rows],
            }
            for partition in report.subsidy_partitions
        ],
        "service_rows": [_service_row_view_dict(row) for row in report.service_rows],
        "weekly_metrics": [_slots_dict(metric) for metric in report.weekly_metrics],
        "data_quality_issues": [_slots_dict(issue) for issue in report.data_quality_issues],
    }
    if schema_version == "operations-report.v3":
        return WeeklyOperationsReportView.model_validate(data)
    data["annual_totals"] = [_slots_dict(total) for total in report.annual_totals]
    data["monthly_subtotals"] = [_slots_dict(total) for total in report.monthly_subtotals]
    if include_cancel_reason:
        return WeeklyOperationsReportCancellationView.model_validate(data)
    return WeeklyOperationsReportTotalsView.model_validate(data)


def _reject_retired_weekly_parameters(request: Request) -> None:
    retired = {"week_start", "promotion_count", "inquiry_count", "annual_ytd"}
    if retired.intersection(request.query_params):
        raise ValueError("weekly_operations_report_retired_parameter")


def _slots_dict(value) -> dict[str, object]:
    return {
        field: list(item) if isinstance(item := getattr(value, field), tuple) else item
        for field in value.__dataclass_fields__
    }


@router.get(
    "/weekly/metrics",
    response_model=BaseResponse[list[WeeklyReportMetricView]],
)
def list_weekly_report_metrics(
    request: Request,
    start_date: date = Query(...),
    end_date: date = Query(...),
    principal: AdminPrincipal = Depends(require_admin),
    service: WeeklyReportMetricsService = Depends(get_weekly_report_metrics_service),
):
    del principal
    try:
        return BaseResponse(
            data=[WeeklyReportMetricView.model_validate(_slots_dict(metric)) for metric in service.list_metrics(start_date, end_date)]
        )
    except ValueError as exc:
        raise typed_http_error(
            400,
            "validation",
            "weekly_report_metric_range_invalid",
            "起日不得晚於迄日。",
            "weekly-report-metrics",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "weekly_report_metrics_query_failed",
            "每週推廣與詢問數值查詢失敗。",
            query_correlation_id(request),
        ) from exc


@router.put(
    "/weekly/metrics/{week_start_date}",
    response_model=BaseResponse[WeeklyReportMetricView],
)
def save_weekly_report_metric(
    request: Request,
    week_start_date: date,
    payload: SaveWeeklyReportMetricRequest,
    principal: AdminPrincipal = Depends(require_admin),
    service: WeeklyReportMetricsService = Depends(get_weekly_report_metrics_service),
):
    del principal
    try:
        metric = service.save_metric(
            week_start_date=week_start_date,
            promotion_count=payload.promotion_count,
            inquiry_count=payload.inquiry_count,
        )
        return BaseResponse(data=WeeklyReportMetricView.model_validate(_slots_dict(metric)))
    except ValueError as exc:
        raise typed_http_error(
            400,
            "validation",
            "weekly_report_metric_invalid",
            "週起日必須是星期一，且數值不得小於零。",
            "weekly-report-metrics",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "weekly_report_metric_save_failed",
            "每週推廣與詢問數值儲存失敗。",
            query_correlation_id(request),
        ) from exc


def _performance_candidate(request, query, year, period, month, quarter, staff_id):
    allowed = {"year", "period", "month", "quarter", "staff_id"}
    if request.url.path.endswith("/export"):
        allowed.add("sort_by")
    if set(request.query_params) - allowed:
        raise ValueError("staff_performance_period_invalid")
    return query.query(year, period, month, quarter, staff_id)


def _performance_error(request: Request, exc: Exception, *, exporting: bool = False):
    correlation_id = query_correlation_id(request)
    if isinstance(exc, ValueError) and str(exc) in {"staff_performance_period_invalid", "staff_performance_sort_invalid", "staff_performance_staff_not_found"}:
        return typed_http_error(400, "validation", str(exc), "請確認統計期間及月嫂篩選。", correlation_id)
    operation = "export" if exporting else "query"
    message = "月嫂表現分析匯出失敗，請重試。" if exporting else "月嫂表現分析載入失敗，請重新查詢。"
    return internal_query_error(f"staff_performance_{operation}_failed", message, correlation_id)


@router.get("/staff-performance", response_model=BaseResponse[StaffPerformanceReportView])
def query_staff_performance(
    request: Request,
    response: Response,
    year: int = Query(..., ge=2, le=9998),
    period: Literal["month", "quarter", "year"] = Query("month"),
    month: int | None = Query(None, ge=1, le=12),
    quarter: int | None = Query(None, ge=1, le=4),
    staff_id: int | None = Query(None, gt=0),
    principal: AdminPrincipal = Depends(require_admin),
    query: StaffPerformanceQuery = Depends(get_staff_performance_query),
):
    del principal
    try:
        report = _performance_candidate(request, query, year, period, month, quarter, staff_id)
        response.headers["X-Staff-Performance-Version"] = report.schema_version
        return BaseResponse(data=StaffPerformanceReportView.model_validate(asdict(report)))
    except Exception as exc:
        raise _performance_error(request, exc) from exc


@router.get("/staff-performance/export")
def export_staff_performance_xlsx(
    request: Request,
    year: int = Query(..., ge=2, le=9998),
    period: Literal["month", "quarter", "year"] = Query("month"),
    month: int | None = Query(None, ge=1, le=12),
    quarter: int | None = Query(None, ge=1, le=4),
    staff_id: int | None = Query(None, gt=0),
    sort_by: Literal["case_count", "service_hours", "total_amount_ntd"] = Query("service_hours"),
    principal: AdminPrincipal = Depends(require_admin),
    query: StaffPerformanceQuery = Depends(get_staff_performance_query),
):
    del principal
    try:
        report = _performance_candidate(request, query, year, period, month, quarter, staff_id)
        content = export_staff_performance(report, sort_by)
    except Exception as exc:
        raise _performance_error(request, exc, exporting=True) from exc
    return StreamingResponse(iter([content]), media_type=XLSX_MEDIA_TYPE, headers={
        "Content-Disposition": f'attachment; filename="staff-performance-{report.start_date}_{report.end_date}.xlsx"',
        "X-Staff-Performance-Version": report.schema_version,
    })


__all__ = ["router"]
