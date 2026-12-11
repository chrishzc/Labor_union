"""
File: finance_reports.py
Description: 提供受控Finance唯讀報表與既有XLSX輸出端點。
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from api.dependencies.accounts_payable_export import (
    AccountsPayableExportApplication,
    CashRequirementsApplication,
    get_accounts_payable_export_application,
    get_cash_requirements_application,
)
from api.dependencies.admin_auth import require_admin
from api.dependencies.client_subsidy_return_query import (
    get_subsidy_return_query_repository,
)
from api.error_contracts import (
    internal_query_error,
    query_correlation_id,
    typed_http_error,
)
from api.schemas.accounts_payable_export import (
    AccountsPayableArchiveView,
    AccountsPayablePreflightView,
    AccountsPayablePreviewView,
    CaseStaffPayableAuditView,
    CashRequirementsPageView,
    HistoricalStaffPayableAuditItemView,
)
from api.schemas.base import BaseResponse
from api.schemas.client_subsidy_return_query import ClientSubsidyReturnPageView
from api.schemas.government_subsidy_report import (
    GovernmentSubsidyReportPartitionView,
    GovernmentSubsidyReportPreviewView,
    GovernmentSubsidyReportRowView,
)
from infrastructure.mysql.mysql_adapter import get_connection
from shared_kernel.clock import TAIPEI_TIME_ZONE
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_finance.subsidy_return_query import (
    SubsidyReturnQueryRepository,
    query_subsidy_returns,
)
from subsystems.government_subsidy import reconciliation_register_query

router = APIRouter(prefix="/api/v1/finance-reports", tags=["Finance Reports"])
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get("/accounts-payable/cash-requirements", response_model=BaseResponse[CashRequirementsPageView])
def query_accounts_payable_cash_requirements(
    request: Request,
    page_size: int = Query(100, ge=1, le=200),
    after_case_no: str | None = Query(None, min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_admin),
    application: CashRequirementsApplication = Depends(get_cash_requirements_application),
):
    """Read estimates and existing unpaid amounts; no accounting or payment writes."""
    del principal
    try:
        page = application.query(page_size=page_size, after_case_no=after_case_no)
        return BaseResponse(data=CashRequirementsPageView.model_validate({
            "rows": [asdict(row) for row in page.rows],
            "next_cursor": page.next_cursor,
        }), message="預估資金需求查詢")
    except (TypeError, ValueError) as exc:
        raise typed_http_error(400, "validation", "cash_requirements_query_invalid",
            "預估資金需求查詢條件或來源資料無效。", "cash-requirements-query") from exc
    except Exception as exc:
        raise internal_query_error("cash_requirements_query_failed",
            "預估資金需求暫時無法取得。", query_correlation_id(request)) from exc


@router.get('/client-subsidy-returns', response_model=BaseResponse[ClientSubsidyReturnPageView])
def query_client_subsidy_returns(
    request: Request,
    page_size: int = Query(100, ge=1, le=200),
    after_case_no: str | None = Query(None, min_length=1, max_length=50),
    case_no: str | None = Query(None, min_length=1, max_length=50),
    search: str | None = Query(None, min_length=1, max_length=100),
    target_month: str | None = Query(None, pattern=r'^\d{4}-(0[1-9]|1[0-2])$'),
    principal: AdminPrincipal = Depends(require_admin),
    repository: SubsidyReturnQueryRepository = Depends(get_subsidy_return_query_repository),
):
    """Include eligible cases even before a payable has been posted."""
    del principal
    try:
        result = query_subsidy_returns(repository, page_size=page_size,
            after_case_no=after_case_no, case_no=case_no, search=search, target_month=target_month)
        return BaseResponse(data=ClientSubsidyReturnPageView(
            rows=[dict(case_no=row.case_no, client_name=row.client_name, order_status=row.order_status,
                       amount_ntd=row.amount_ntd, due_date=row.due_date, is_estimate=row.is_estimate)
                  for row in result.rows], next_cursor=result.next_cursor),
            message='客戶補助退款案件查詢')
    except (TypeError, ValueError) as exc:
        raise typed_http_error(400, 'validation', 'client_subsidy_return_query_invalid',
                               '補助退款查詢條件或案件資料無效。', 'client-subsidy-return-query') from exc
    except Exception as exc:
        raise internal_query_error('client_subsidy_return_query_failed',
                                   '補助退款查詢暫時無法取得。', query_correlation_id(request)) from exc


class XlsxStreamingResponse(StreamingResponse):
    media_type = XLSX_MEDIA_TYPE


def _xlsx_response(workbook_bytes: bytes, filename: str) -> XlsxStreamingResponse:
    return XlsxStreamingResponse(
        iter([workbook_bytes]),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/accounts-payable",
    response_model=BaseResponse[AccountsPayablePreviewView],
)
def preview_accounts_payable(
    request: Request,
    target_month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    view: str = Query("summary", pattern=r"^(summary|export)$"),
    principal: AdminPrincipal = Depends(require_admin),
    application: AccountsPayableExportApplication = Depends(
        get_accounts_payable_export_application
    ),
):
    """Return unpaid balances, including partially paid staff, for the selected payment date."""
    del view, principal
    try:
        target_payment_date = _target_payment_date(target_month)
        rows, preflight = application.preview(target_payment_date)
        preview = _accounts_payable_preview(target_payment_date, rows, preflight)
        return BaseResponse(
            data=preview,
            message="Accounts payable export preview",
        )
    except (TypeError, ValueError) as exc:
        raise typed_http_error(
            400,
            "validation",
            "accounts_payable_query_invalid",
            "應付帳款查詢條件無效。",
            "accounts-payable-query",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "accounts_payable_query_internal_error",
            "應付帳款查詢失敗。",
            query_correlation_id(request),
        ) from exc


@router.get(
    "/accounts-payable/historical-lookup",
    response_model=BaseResponse[list[HistoricalStaffPayableAuditItemView]],
)
def query_historical_staff_payables(
    request: Request,
    keyword: str = Query(..., min_length=1, max_length=50),
    target_month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    principal: AdminPrincipal = Depends(require_admin),
    application: AccountsPayableExportApplication = Depends(get_accounts_payable_export_application),
):
    del principal
    try:
        items = application.query_historical_cases(keyword.strip(), _target_payment_date(target_month))
        return BaseResponse(data=[
            HistoricalStaffPayableAuditItemView(
                case_no=item.case_no, staff_id=item.staff_id, recipient_name=item.recipient_name,
                obligation_identity=item.obligation_identity, order_due_date=item.order_due_date,
                effective_due_date=item.effective_due_date, source=item.source,
                amount_due_ntd=item.amount_due.amount if item.amount_due is not None else None,
                balance_ntd=item.balance.amount if item.balance is not None else None,
                disposition=item.disposition, reason=item.reason, current_event_id=item.current_event_id,
            )
            for item in items
        ])
    except ValueError as exc:
        raise typed_http_error(
            400, "validation", "historical_payable_lookup_invalid",
            "請確認案號或月嫂完整姓名。若結果過多，請改用案號或公會編號。", query_correlation_id(request),
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "historical_payable_lookup_internal_error", "暫時無法查核未列入原因。", query_correlation_id(request),
        ) from exc


@router.get(
    "/accounts-payable/cases/{case_no}",
    response_model=BaseResponse[CaseStaffPayableAuditView],
)
def query_case_staff_payables(
    request: Request,
    case_no: str,
    target_month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    principal: AdminPrincipal = Depends(require_admin),
    application: AccountsPayableExportApplication = Depends(
        get_accounts_payable_export_application
    ),
):
    del principal
    try:
        target_payment_date = _target_payment_date(target_month)
        items = application.query_case(case_no, target_payment_date)
        return BaseResponse(
            data=CaseStaffPayableAuditView(
                case_no=case_no,
                target_payment_date=target_payment_date,
                items=[
                    {
                        "case_no": item.case_no,
                        "staff_id": item.staff_id,
                        "recipient_name": item.recipient_name,
                        "obligation_identity": item.obligation_identity,
                        "amount_due_ntd": None if item.amount_due is None else item.amount_due.amount,
                        "balance_ntd": None if item.balance is None else item.balance.amount,
                        "order_due_date": item.order_due_date,
                        "effective_due_date": item.effective_due_date,
                        "source": item.source,
                        "disposition": item.disposition,
                        "reason": item.reason,
                    }
                    for item in items
                ],
            ),
            message="Case staff payables audit",
        )
    except (TypeError, ValueError) as exc:
        raise typed_http_error(
            400,
            "validation",
            "case_staff_payables_query_invalid",
            "本案月嫂應付款查核條件無效。",
            "case-staff-payables-query",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "case_staff_payables_query_internal_error",
            "本案月嫂應付款查核失敗。",
            query_correlation_id(request),
        ) from exc


@router.get("/accounts-payable-summary", response_model=BaseResponse[None])
def preview_accounts_payable_summary(
    target_month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    view: str = Query("summary", pattern=r"^(summary|export)$"),
):
    """Return accounts-payable output.\n\n    - view=summary (default): completed-case summary rows for payment status overview.\n    - view=export: transfer export rows in the fixed 9-column specification.\n    """
    del target_month, view
    raise HTTPException(
        status_code=410,
        detail="legacy_accounts_payable_summary_removed",
    )


@router.get("/accounts-payable/export", response_class=XlsxStreamingResponse)
def export_accounts_payable(
    request: Request,
    target_month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    principal: AdminPrincipal = Depends(require_admin),
    application: AccountsPayableExportApplication = Depends(
        get_accounts_payable_export_application
    ),
):
    """Archive and download the exact same accounts-payable workbook bytes."""
    del principal
    try:
        receipt = application.export(_target_payment_date(target_month))
    except (TypeError, ValueError) as exc:
        raise typed_http_error(
            400,
            "validation",
            "accounts_payable_export_invalid",
            "應付帳款匯出條件無效。",
            "accounts-payable-export",
        ) from exc
    except (FileExistsError, OSError, RuntimeError) as exc:
        raise typed_http_error(
            503,
            "unavailable",
            "accounts_payable_archive_failed",
            "應付帳款檔案暫時無法封存，請稍後以相同條件重試。",
            "accounts-payable-export",
            retryable=True,
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "accounts_payable_export_internal_error",
            "應付帳款匯出失敗。",
            query_correlation_id(request),
        ) from exc
    return _xlsx_response(receipt.workbook_bytes, receipt.filename)


@router.get(
    "/accounts-payable/archive",
    response_model=BaseResponse[AccountsPayableArchiveView],
)
def query_accounts_payable_archive(
    request: Request,
    year: int = Query(..., ge=2000, le=9999),
    principal: AdminPrincipal = Depends(require_admin),
    application: AccountsPayableExportApplication = Depends(
        get_accounts_payable_export_application
    ),
):
    del principal
    try:
        records = application.query_archive(year)
        return BaseResponse(
            data=_archive_view(year, records),
            message="Accounts payable archive",
        )
    except Exception as exc:
        raise internal_query_error(
            "accounts_payable_archive_query_internal_error",
            "應付帳款封存檔查詢失敗。",
            query_correlation_id(request),
        ) from exc


def _archive_view(year, records) -> AccountsPayableArchiveView:
    return AccountsPayableArchiveView(
        year=year,
        records=[
            {
                "filename": item.filename,
                "sha256": item.sha256,
                "size_bytes": item.size_bytes,
            }
            for item in records
        ],
    )


def _target_payment_date(target_month: str) -> date:
    return date.fromisoformat(f"{target_month}-15")


def _accounts_payable_preview(target_payment_date, rows, preflight):
    return AccountsPayablePreviewView(
        target_payment_date=target_payment_date,
        row_count=len(rows),
        total_amount_ntd=sum(row.amount.amount for row in rows),
        rows=[_accounts_payable_row(row) for row in rows],
        preflight=AccountsPayablePreflightView.model_validate(asdict(preflight)),
    )


def _accounts_payable_row(row) -> dict[str, object]:
    return {
        "payment_date": row.payment_date,
        "payment_type": row.payment_type,
        "recipient_name": row.recipient_name,
        "bank_code": row.bank_code,
        "bank_account": _canonical_bank_account(row.bank_account),
        "amount_ntd": row.amount.amount,
        "obligation_identities": list(row.obligation_identities),
        "case_numbers": list(row.case_numbers),
        "recipient_identity_card": _canonical_identity_card(
            row.recipient_identity_card
        ),
    }


def _canonical_bank_account(value: object) -> str:
    return str(value or "").strip() or "—"

def _canonical_identity_card(value: object) -> str:
    return str(value or "").strip() or "—"

def _canonical_name(value: object) -> str:
    return str(value or "").strip() or "—"

def _canonical_address(value: object) -> str:
    return str(value or "").strip() or "—"

def _subsidy_report_row(row: dict[str, object]) -> GovernmentSubsidyReportRowView:
    return GovernmentSubsidyReportRowView(
        serial_number=int(row["序號"]),
        case_no=str(row["市府訂單號碼"]),
        eligibility=str(row["補助資格"]),
        service_start=row["服務開始"],
        service_end=row["服務結束"],
        subsidy_hours=Decimal(row["補助時數"]),
        subsidy_days=Decimal(row["補助天數"]),
        service_days=int(row["服務天數"]),
        subsidy_amount_ntd=int(Decimal(row["補助款金額"])),
        unit_price_ntd=int(Decimal(row["單價"])),
        employer_name=_canonical_name(row.get("雇主")),
        staff_name=_canonical_name(row.get("服務人員")),
        staff_union_no=row.get("公會編號"),
        identity_card=_canonical_identity_card(row.get("身分證字號")),
        address=_canonical_address(row.get("地址")),
    )


def _subsidy_partition(kind: str, rows: list[dict[str, object]]):
    views = [_subsidy_report_row(row) for row in rows]
    return GovernmentSubsidyReportPartitionView(
        citizen_kind=kind,
        row_count=len(views),
        total_amount_ntd=sum(item.subsidy_amount_ntd for item in views),
        rows=views,
    )


def _subsidy_report_view(report, application_year, quarter):
    partitions = [
        _subsidy_partition("general", report["general_citizen_rows"]),
        _subsidy_partition("subsidized", report["subsidized_citizen_rows"]),
    ]
    return GovernmentSubsidyReportPreviewView(
        period_kind="quarterly" if quarter is not None else "annual",
        application_year=application_year,
        quarter=quarter,
        generated_at=datetime.now(TAIPEI_TIME_ZONE),
        source_revision="reconciliation_register_query_v2",
        total_row_count=sum(item.row_count for item in partitions),
        total_amount_ntd=sum(item.total_amount_ntd for item in partitions),
        partitions=partitions,
    )


@router.get(
    "/subsidy-reconciliation/quarterly",
    response_model=BaseResponse[GovernmentSubsidyReportPreviewView],
)
def preview_quarterly_reconciliation(
    request: Request,
    application_year: int = Query(..., ge=1912),
    quarter: int = Query(..., ge=1, le=4),
    principal: AdminPrincipal = Depends(require_admin),
):
    """Return the selected quarterly reconciliation register without workbook bytes."""
    try:
        del principal
        report = reconciliation_register_query.build_quarterly_subsidy_register(
            application_year, quarter, get_connection,
        )
    except ValueError as exc:
        if str(exc) not in {
            "application_year must be a Gregorian year",
            "quarter must be 1, 2, 3, or 4",
        }:
            raise internal_query_error(
                "quarterly_subsidy_report_source_invalid",
                "季度補助核銷來源資料不完整。",
                query_correlation_id(request),
            ) from exc
        raise typed_http_error(
            400,
            "validation",
            "quarterly_subsidy_report_invalid",
            "季度補助核銷查詢條件無效。",
            "quarterly-subsidy-report",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "quarterly_subsidy_report_internal_error",
            "季度補助核銷查詢失敗。",
            query_correlation_id(request),
        ) from exc
    return BaseResponse(
        data=_subsidy_report_view(report, application_year, quarter),
        message="Quarterly subsidy reconciliation preview",
    )


@router.get("/subsidy-reconciliation/quarterly/export", response_class=XlsxStreamingResponse)
def export_quarterly_reconciliation(
    request: Request,
    application_year: int = Query(..., ge=1912),
    quarter: int = Query(..., ge=1, le=4),
    principal: AdminPrincipal = Depends(require_admin),
):
    """Download the selected quarterly reconciliation register."""
    try:
        del principal
        report = reconciliation_register_query.build_quarterly_subsidy_register(
            application_year, quarter, get_connection,
        )
    except ValueError as exc:
        if str(exc) not in {
            "application_year must be a Gregorian year",
            "quarter must be 1, 2, 3, or 4",
        }:
            raise internal_query_error(
                "quarterly_subsidy_export_source_invalid",
                "季度補助核銷來源資料不完整。",
                query_correlation_id(request),
            ) from exc
        raise typed_http_error(
            400,
            "validation",
            "quarterly_subsidy_export_invalid",
            "季度補助核銷匯出條件無效。",
            "quarterly-subsidy-export",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "quarterly_subsidy_export_internal_error",
            "季度補助核銷匯出失敗。",
            query_correlation_id(request),
        ) from exc
    return _xlsx_response(report["xlsx_bytes"], f"subsidy-reconciliation-{application_year}-Q{quarter}.xlsx")


@router.get(
    "/subsidy-reconciliation/annual",
    response_model=BaseResponse[GovernmentSubsidyReportPreviewView],
)
def preview_annual_reconciliation(
    request: Request,
    application_year: int = Query(..., ge=1912),
    principal: AdminPrincipal = Depends(require_admin),
):
    """Return the selected annual subsidy summary without workbook bytes."""
    try:
        del principal
        report = reconciliation_register_query.build_annual_subsidy_summary(
            application_year, get_connection
        )
    except ValueError as exc:
        if str(exc) != "application_year must be a Gregorian year":
            raise internal_query_error(
                "annual_subsidy_report_source_invalid",
                "年度補助核銷來源資料不完整。",
                query_correlation_id(request),
            ) from exc
        raise typed_http_error(
            400,
            "validation",
            "annual_subsidy_report_invalid",
            "年度補助核銷查詢條件無效。",
            "annual-subsidy-report",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "annual_subsidy_report_internal_error",
            "年度補助核銷查詢失敗。",
            query_correlation_id(request),
        ) from exc
    return BaseResponse(
        data=_subsidy_report_view(report, application_year, None),
        message="Annual subsidy reconciliation preview",
    )


@router.get("/subsidy-reconciliation/annual/export", response_class=XlsxStreamingResponse)
def export_annual_reconciliation(
    request: Request,
    application_year: int = Query(..., ge=1912),
    principal: AdminPrincipal = Depends(require_admin),
):
    """Download the selected annual subsidy summary."""
    try:
        del principal
        report = reconciliation_register_query.build_annual_subsidy_summary(
            application_year, get_connection
        )
    except ValueError as exc:
        if str(exc) != "application_year must be a Gregorian year":
            raise internal_query_error(
                "annual_subsidy_export_source_invalid",
                "年度補助核銷來源資料不完整。",
                query_correlation_id(request),
            ) from exc
        raise typed_http_error(
            400,
            "validation",
            "annual_subsidy_export_invalid",
            "年度補助核銷匯出條件無效。",
            "annual-subsidy-export",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "annual_subsidy_export_internal_error",
            "年度補助核銷匯出失敗。",
            query_correlation_id(request),
        ) from exc
    return _xlsx_response(report["xlsx_bytes"], f"subsidy-reconciliation-{application_year}.xlsx")


@router.get("/subsidy-reconciliation/combined/export", response_class=XlsxStreamingResponse)
def export_combined_reconciliation(
    request: Request,
    application_year: int = Query(..., ge=1912),
    quarter: int = Query(..., ge=1, le=4),
    principal: AdminPrincipal = Depends(require_admin),
):
    """Download the combined subsidy reconciliation workbook with quarterly and annual sheets."""
    try:
        del principal
        report = reconciliation_register_query.build_combined_subsidy_register(
            application_year, quarter, get_connection
        )
    except ValueError as exc:
        if str(exc) not in {
            "application_year must be a Gregorian year",
            "quarter must be 1, 2, 3, or 4",
        }:
            raise internal_query_error(
                "combined_subsidy_export_source_invalid",
                "核銷清冊來源資料不完整。",
                query_correlation_id(request),
            ) from exc
        raise typed_http_error(
            400,
            "validation",
            "combined_subsidy_export_invalid",
            "核銷清冊匯出條件無效。",
            "combined-subsidy-export",
        ) from exc
    except Exception as exc:
        raise internal_query_error(
            "combined_subsidy_export_internal_error",
            "核銷清冊匯出失敗。",
            query_correlation_id(request),
        ) from exc
    filename = f"reconciliation-and-register-{application_year}-Q{quarter}.xlsx"
    return _xlsx_response(report["xlsx_bytes"], filename)
