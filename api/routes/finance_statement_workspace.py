"""Authenticated bank archive downloads and bounded case accounting commands."""
from dataclasses import asdict
from io import BytesIO
from typing import Annotated, Literal
from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService, ManualSupplementConflict
from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
from subsystems.client_finance.reconciliation_workflow import ClientReconciliationError
from subsystems.client_finance.client_refund_reversal_workflow import ClientRefundReversalError
from subsystems.staff_payables.payout_reconciliation import StaffPayoutReconciliationError
from shared_kernel.errors import ErrorCategory

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from pymysql import MySQLError

from api.dependencies.admin_auth import require_admin, require_root, require_system_admin
from api.dependencies.finance_import import get_accounting_workspace, get_statement_archive_application, get_monthly_accounting_query, get_finance_case_list_query
from api.error_contracts import typed_http_error
from api.schemas.base import BaseResponse
from api.schemas.finance_import import (
    AccountingWarningBody, CaseAccountingView, ManualSupplementReceiptView,
    StatementCommandReceiptView, StatementDuplicateBody, ArrangementBody, CaseArrangementView, ArrangementApplyView,
    CaseSubsidyPlanView, SubsidyPlanBody, SubsidyPlanApplyView,
    FinanceCaseListPageView, MonthlyAccountingReportView, ReceivableAccountingListView,
)
from domains.finance_import.statement_archive import STATEMENT_COLUMNS
from subsystems.finance_import.accounting_workspace import AccountingConflict, AccountingWarning, ArrangementNotReady
from subsystems.finance_import.accounting_workspace import HistoricalAccountingMarker
from api.schemas.finance_import import SubsidyPlanPayableView, SubsidyPlanPreviewView
from subsystems.finance_import.case_list_query import CaseListFilter, OrderStatusFilter
from subsystems.finance_import.monthly_accounting import MonthlyAccountingUnavailable
from subsystems.finance_import.monthly_accounting_export import _excel_ntd, build_due_monthly_accounting_workbook
from subsystems.finance_import.statement_archive import StatementCommandConflict

router = APIRouter()


def _error(error):
    if isinstance(error, ManualSupplementConflict):
        return typed_http_error(409, "idempotency_mismatch", "manual_supplement_idempotency_conflict", "此操作鍵已用於其他補登內容，請核對原操作結果。", "finance-workspace")
    if isinstance(error, (ClientReconciliationError, ClientRefundReversalError, StaffPayoutReconciliationError)):
        detail = error.error
        status = {ErrorCategory.CONFLICT:409, ErrorCategory.IDEMPOTENCY_MISMATCH:409,
                  ErrorCategory.UNAVAILABLE:503, ErrorCategory.INTERNAL:500,
                  ErrorCategory.FORBIDDEN:403, ErrorCategory.NOT_FOUND:404}.get(detail.category, 422)
        return typed_http_error(status, detail.category.value, detail.code, "補登未完成，請依核銷原因確認原款項與差額處置。", "finance-workspace")
    if isinstance(error, MonthlyAccountingUnavailable):
        return typed_http_error(503, "unavailable", "accounting_scope_unavailable", "部分銀行款跨統計範圍，尚缺正式分配金額，無法提供正確合計。請調整案件類別或核對原始款項。", "finance-workspace")
    if isinstance(error, ValueError) and str(error).startswith("invalid_accounting_"):
        return typed_http_error(422, "validation", "invalid_accounting_range", "請選擇有效的起訖月份、案件類別及統計口徑，起始月份不可晚於結束月份。", "finance-workspace")
    if isinstance(error, ArrangementNotReady):
        if str(error) == "subsidy_plan_not_required":
            return typed_http_error(422, "validation", str(error), "本案無政府補助，不需設定補助方案。", "finance-workspace")
        if str(error) == "zero_subsidy_funding_conflict":
            return typed_http_error(422, "validation", str(error), "本案政府補助金額為零，但仍有既有補助紀錄。請先核對該筆原始立帳或核銷。", "finance-workspace")
        if str(error) == "direct_arrangement_pending_subsidy_return":
            return typed_http_error(422, "validation", str(error), "本案仍有待付補助退款。若確定未曾出款，請由案件帳務的差額處理確認不用再補付／退款，再重新預檢方案三。", "finance-workspace")
        if str(error) == "full_subsidy_advance_not_allowed":
            return typed_http_error(422, "validation", str(error), "全額免自備案件僅可選方案 1 或方案 3。", "finance-workspace")
        if str(error) in {"full_subsidy_scheme_source_conflict", "full_subsidy_direct_not_ready"}:
            return typed_http_error(422, "validation", str(error), "請先核對本案既有款項與補助流向。", "finance-workspace")
        return typed_http_error(422, "validation", str(error), "請核對已核銷客戶實收、案件總額和補助流向。直付的確認與撤回均使用逐案直付安排。", "finance-workspace")
    if isinstance(error, AccountingConflict) and str(error).startswith("arrangement_"):
        return typed_http_error(409, "conflict", "arrangement_source_changed", "安排已由其他人更正，或原操作內容不同。請重新讀取並保留本次輸入後核對。", "finance-workspace")
    if isinstance(error, AccountingConflict) and str(error).startswith("historical_accounting_"):
        return typed_http_error(409, "conflict", str(error), "本案不符合歷史無佐證結案條件，請核對案件狀態與銀行核銷紀錄。", "finance-workspace")
    if isinstance(error, ValueError) and str(error).startswith("historical_accounting_"):
        return typed_http_error(422, "validation", str(error), "本案不符合歷史無佐證結案條件，請核對案件狀態與銀行核銷紀錄。", "finance-workspace")
    if isinstance(error, StatementCommandConflict) and str(error) == "statement_duplicate_requires_reversal":
        return typed_http_error(409, "conflict", str(error), "已入帳的重複明細須先由原帳務流程沖正；此處只能排除尚未核銷的明細。", "finance-workspace")
    if isinstance(error, (AccountingConflict, StatementCommandConflict)):
        return typed_http_error(409, "conflict", "accounting_source_changed", "資料已變更，請重新整理後再確認。", "finance-workspace")
    if isinstance(error, LookupError):
        return typed_http_error(404, "not_found", "accounting_case_not_found", "找不到案件。", "finance-workspace")
    if isinstance(error, MySQLError):
        return typed_http_error(503, "unavailable", "accounting_unavailable", "帳務資料暫時無法取得，請稍後重試。", "finance-workspace")
    return typed_http_error(422, "validation", "invalid_statement_command", "請檢查交易日、單一收支金額、銷帳編號或備註及指定的明細。", "finance-workspace")


def _actor(principal):
    return f"admin_user_id:{principal.id}" if principal.id is not None else principal.username


def _arrangement_view(arrangement):
    payload = asdict(arrangement)
    payload["events"] = list(payload["events"])
    return CaseArrangementView(**payload)


def _subsidy_plan_view(plan):
    payload = asdict(plan)
    payload["events"] = list(payload["events"])
    return CaseSubsidyPlanView(**payload)


def _case_view(case):
    payload = asdict(case)
    payload.pop("funding")
    payload.pop("customer_paid_ntd")
    payload.pop("reconciled_subsidy_evidence")
    payload.pop("full_subsidy_client_cash")
    payload["case_total_ntd"] = payload.pop("scheme_case_total_ntd")
    customer_collection = {row["identity"]: row for row in payload.pop("customer_collection")}
    payload["scheme_evidence_identities"] = list(payload["scheme_evidence_identities"])
    payload["zero_stages"] = list(payload["zero_stages"])
    payload["accounting_pending_reasons"] = list(payload["accounting_pending_reasons"])
    payload["stale_payment_evidence_identities"] = list(payload["stale_payment_evidence_identities"])
    payload["pending_bank_row_identities"] = list(payload["pending_bank_row_identities"])
    for field in ("client_items", "staff_items", "transactions", "warnings", "bank_memos", "subsidy_payments", "staff_accounting_availability"):
        payload[field] = list(payload[field])
    for availability in payload["staff_accounting_availability"]:
        availability["obligation_identities"] = list(availability["obligation_identities"])
        availability["pending_reasons"] = list(availability["pending_reasons"])
    for field in ("client_items", "staff_items"):
        for item, projected in zip(getattr(case, field), payload[field]):
            projected.update(remaining_ntd=item.remaining_ntd, noncash_ntd=item.noncash_ntd)
            if field == "staff_items":
                projected["funding_portions"] = list(projected["funding_portions"])
            elif amount := customer_collection.get(item.identity):
                projected.update(collection_expected_ntd=amount["expected_ntd"],
                                 collection_remaining_ntd=amount["remaining_ntd"])
    payload["bank_facts"] = [
        {**bank, "cases": list(bank["cases"])} for bank in payload["bank_facts"]
    ]
    if payload["historical_marker"] is not None:
        payload["historical_marker"]["amounts"] = list(payload["historical_marker"]["amounts"])
    if case.arrangement is not None:
        payload["arrangement"] = _arrangement_view(case.arrangement)
    if case.subsidy_plan is not None:
        payload["subsidy_plan"] = _subsidy_plan_view(case.subsidy_plan)
    return CaseAccountingView(**payload)


class HistoricalAccountingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed_unverifiable: StrictBool
    reason: str = Field(default="", max_length=500)
    source_versions: dict[str, str]
    allow_existing_bank_evidence: StrictBool = False


@router.get("/accounting/case-list", response_model=BaseResponse[FinanceCaseListPageView])
def finance_case_list(
    sub_tab: Literal["ongoing", "all"] = "ongoing",
    stage: Literal["deposit", "first", "second", "scheme"] | None = None,
    timing: Literal["all", "action", "future"] = "all",
    page_size: int = Query(20, ge=1, le=100),
    query_text: str | None = Query(None, min_length=1, max_length=100),
    after_case_no: str | None = Query(None, min_length=1, max_length=50),
    order_status: OrderStatusFilter | None = None,
    principal=Depends(require_system_admin), application=Depends(get_finance_case_list_query),
):
    from shared_kernel.clock import SystemBusinessClock

    del principal
    try:
        page = application(
            CaseListFilter(sub_tab, stage, timing, SystemBusinessClock().today(), order_status),
            query_text=query_text, after_case_no=after_case_no, page_size=page_size,
        )
        payload = asdict(page)
        payload["unresolved_accounting_case_nos"] = list(page.unresolved_accounting_case_nos)
        return BaseResponse(data=FinanceCaseListPageView.model_validate(payload), message="成功取得案件帳務清單")
    except (ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/accounting/receivables", response_model=BaseResponse[ReceivableAccountingListView])
def receivable_items(due_month: str | None = None, category: str = "subsidy", undated_only: bool = False,
                     principal=Depends(require_admin), application=Depends(get_monthly_accounting_query)):
    del principal
    try:
        return BaseResponse(data=asdict(application.receivables(due_month, category, undated_only=undated_only)), message="成功取得應收款項")
    except (ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/accounting/monthly", response_model=BaseResponse[MonthlyAccountingReportView])
def monthly_accounting(start_month: str, end_month: str, category: str = "subsidy",
                       principal=Depends(require_admin), application=Depends(get_monthly_accounting_query)):
    del principal
    try:
        return BaseResponse(data=asdict(application.query(start_month, end_month, category)), message="成功取得每月帳務")
    except (ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/accounting/monthly/export")
def export_monthly_accounting(start_month: str, end_month: str, category: str = "subsidy", basis: str = "due",
                              principal=Depends(require_admin), application=Depends(get_monthly_accounting_query)):
    del principal
    try:
        if basis not in {"due", "cash"}:
            raise ValueError("invalid_accounting_basis")
        report = application.query(start_month, end_month, category)
        if basis == "due":
            book = build_due_monthly_accounting_workbook(report)
            content = BytesIO()
            book.save(content)
            month_range = report.start_month if report.start_month == report.end_month else f"{report.start_month}_{report.end_month}"
            return Response(content.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            headers={"Content-Disposition": f'attachment; filename="monthly-accounting-{month_range}.xlsx"', "Cache-Control": "no-store"})
        if basis == "cash" and report.cash_unavailable_reason:
            raise MonthlyAccountingUnavailable(report.cash_unavailable_reason)
        book = Workbook()
        sheet = book.active
        assert isinstance(sheet, Worksheet)
        sheet.title = "實際收支"
        sheet.append(["月份", "實際入款", "實際出款", "收支差額"])
        totals = [0] * 3
        for row in report.rows:
            values = [row.cash_in_ntd, row.cash_out_ntd, row.cash_in_ntd - row.cash_out_ntd]
            sheet.append([row.month, *map(_excel_ntd, values)])
            totals = [left + right for left, right in zip(totals, values)]
        sheet.append(["合計", *map(_excel_ntd, totals)])
        if basis == "cash":
            classified = book.create_sheet("已核銷六項")
            classified.append(["交易月份", "永豐客戶入款", "台新政府入款", "永豐付月嫂", "台新轉交月嫂", "永豐退客戶", "台新退先墊補助"])
            for row in report.rows:
                classified.append([row.month, *[_excel_ntd(row.cash_by_flow.get(flow)) if row.cash_by_flow is not None else None for flow in ("C", "G", "PS", "PT", "RS", "RT")]])
            classified.append(["空白分類表示來源不足或特殊款；原總收付及銀行證據仍保留。"])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        sheet.column_dimensions['A'].width = 18
        for column_index, column in enumerate(sheet.iter_cols(min_col=2), start=2):
            sheet.column_dimensions[get_column_letter(column_index)].width = 18
            for cell in column[1:]:
                cell.number_format = '#,##0'
        scope = book.create_sheet("統計口徑")
        for row in (("起始月份", report.start_month), ("結束月份", report.end_month),
                    ("案件類別", {"subsidy":"補助案件","non_citizen":"非市民案件","all":"全部案件"}[report.category]),
                    ("資料截至", report.as_of),
                    ("統計方式", "依已正式核銷的銀行收付月份，單筆銀行來源只計一次；代墊回收不重複列收入。"),
                    ("歷史人工核銷", f"{len(report.excluded_cases)} 案；不計歷史應收及銀行收付，保留正式應付"),
                    ("未定撥款日待付項目", f"{report.undated_item_count} 筆，未分入月份")):
            scope.append(row)
        scope.column_dimensions['A'].width = 24
        scope.column_dimensions['B'].width = 95
        recognized=book.create_sheet('差額認列（確認月份）')
        recognized.append(['確認月份','關聯案件','處理方式','認列金額'])
        labels={'loss':'確認收不回，記錄損失','reduce_service_fee':'同意減收服務費','union_bank_fee':'由工會負擔手續費','absorb_overpayment':'工會承擔超付款，不再追回','cancellation_fee_revenue':'取消違約金營收','cancellation_fee_reversal':'取消違約金營收沖正'}
        if report.recognition_unavailable_reason:
            recognized.append(['部分月份跨統計範圍，尚缺正式分配金額；僅列可確認月份'])
        for event in report.recognitions:
            amount = -event.amount_ntd if event.action == 'cancellation_fee_reversal' else event.amount_ntd
            recognized.append([event.confirmed_on[:7], '、'.join(event.cases),
                               labels.get(event.action, event.action), _excel_ntd(amount)])
        for column in ('A','B','C','D'):recognized.column_dimensions[column].width=32
        scope.append(['差額認列月份','依人員實際確認處理的月份列示，與原到期月份、銀行實收付月份分開，不增加銀行現金。'])
        content = BytesIO()
        book.save(content)
        return Response(content.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="monthly-accounting.xlsx"', "Cache-Control": "no-store"})
    except (ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/cases/{case_no}/accounting/subsidy-plan", response_model=BaseResponse[CaseSubsidyPlanView])
def subsidy_plan_history(case_no: str, principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    del principal
    try:
        return BaseResponse(data=_subsidy_plan_view(application.subsidy_plan_history(case_no)))
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.post("/cases/{case_no}/accounting/subsidy-plan/preview", response_model=BaseResponse[SubsidyPlanPreviewView])
def preview_subsidy_plan(case_no: str, body: SubsidyPlanBody,
                         principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    del principal
    try:
        preview = application.preview_subsidy_plan(case_no, body.scheme, body.expected_version)
        return BaseResponse(data=SubsidyPlanPreviewView(case_no=preview.case_no,scheme=preview.scheme,
            plan_version=preview.plan_version,subsidy_ntd=preview.subsidy_ntd,total_ntd=preview.total_ntd,
            confirmation_only=preview.confirmation_only,payables=[SubsidyPlanPayableView.model_validate(asdict(p)) for p in preview.payables],
            blocker=preview.blocker,preview_fingerprint=preview.fingerprint.value,
            manual_adjustment_reminder=preview.manual_adjustment_reminder,
            original_unpaid_refund_ntd=preview.original_unpaid_refund_ntd))
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.post("/cases/{case_no}/accounting/subsidy-plan", response_model=BaseResponse[SubsidyPlanApplyView])
def save_subsidy_plan(case_no: str, body: SubsidyPlanBody,
                      idempotency_key: Annotated[str, Header(min_length=1, max_length=191)],
                      principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    try:
        arguments = {'preview_fingerprint': body.preview_fingerprint} if body.preview_fingerprint is not None else {}
        result = application.save_subsidy_plan(case_no, body.scheme, body.expected_version, idempotency_key, _actor(principal), **arguments)
        return BaseResponse(data=SubsidyPlanApplyView(case_no=result.case_no, applied_version=result.applied_version,
            plan=_subsidy_plan_view(result.plan), manual_adjustment_reminder=result.manual_adjustment_reminder),
            message=result.manual_adjustment_reminder or "人工方案已保存；原各期金額及實際收付不變")
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/cases/{case_no}/accounting/arrangement", response_model=BaseResponse[CaseArrangementView])
def arrangement_history(case_no: str, principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    del principal
    try:
        return BaseResponse(data=_arrangement_view(application.arrangement_history(case_no)), message="已取得逐案直付安排與更正歷史")
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.post("/cases/{case_no}/accounting/arrangement", response_model=BaseResponse[ArrangementApplyView])
def confirm_arrangement(case_no: str, body: ArrangementBody,
                        idempotency_key: Annotated[str, Header(min_length=1, max_length=191)],
                        principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    try:
        result = application.confirm_arrangement(case_no, body.action, body.reason, body.expected_version, idempotency_key, _actor(principal))
        return BaseResponse(data=ArrangementApplyView(case_no=result.case_no, applied_version=result.applied_version, arrangement=_arrangement_view(result.arrangement)), message="安排已記錄；實際分類及收付款仍依目前事實查核")
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/cases/{case_no}/accounting/historical-marker", response_model=BaseResponse[HistoricalAccountingMarker | None])
def historical_marker(case_no: str, principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    del principal
    try:
        application.state.case_client(case_no)
        return BaseResponse(data=application.state.marker(case_no), message="成功取得案件人工核銷標記")
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.post("/cases/{case_no}/accounting/historical-marker", response_model=BaseResponse[HistoricalAccountingMarker])
def mark_historical_accounting(case_no: str, body: HistoricalAccountingBody,
                               idempotency_key: Annotated[str, Header(min_length=1, max_length=191)],
                               principal=Depends(require_root), application=Depends(get_accounting_workspace)):
    try:
        if body.confirmed_unverifiable is not True:
            raise ValueError("historical_accounting_confirmation_required")
        marker = application.mark_historical(
            case_no, body.reason, body.source_versions, idempotency_key, _actor(principal),
            allow_existing_bank_evidence=body.allow_existing_bank_evidence,
        )
        return BaseResponse(data=marker, message="案件已標記帳務結案；原始交易與銀行紀錄保留")
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/statements/export")
def export_statements(principal=Depends(require_admin), application=Depends(get_statement_archive_application)):
    del principal
    try:
        return _statement_export_response(application.export_rows())
    except (ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/statements/manual/export")
def export_legacy_statement_references(principal=Depends(require_admin), application=Depends(get_statement_archive_application)):
    del principal
    try:
        return _statement_export_response(application.legacy_reference_rows(), reference=True)
    except (ValueError, MySQLError) as error:
        raise _error(error) from None


def _statement_export_response(rows, *, reference=False):
    workbook = Workbook()
    workbook.remove(workbook.worksheets[0])
    banks = sorted({row.bank for row in rows}) or ["manual"]
    labels = {"sinopac": "永豐", "taishin": "台新", "legacy": "歷史格式", "manual": "歷史人工備查"}
    for bank in banks:
        selected = [row for row in rows if row.bank == bank]
        columns = list(STATEMENT_COLUMNS) if bank in {"sinopac", "manual"} else []
        for row in selected:
            for name, _ in row.fields:
                if name not in columns:
                    columns.append(name)
        metadata = []
        extra_columns = ("明細識別", "資料來源", "關聯案件") if reference else ("款項用途", "關聯案件")
        for name in extra_columns:
            while name in columns:
                name = "_" + name
            metadata.append(name)
        sheet = workbook.create_sheet(labels.get(bank, bank) if rows else ("無歷史備查（0筆）" if reference else "無成功明細（0筆）"))
        sheet.append([*columns, *metadata])
        for cell in sheet[1]:
            if isinstance(cell.value, str):
                cell.data_type = "s"
        for row in selected:
            fields = dict(row.fields)
            extra_values = (
                [row.identity, "歷史人工備查（不代表已核銷）", ",".join(row.cases)]
                if reference
                else [row.purpose or "已核銷款項", ",".join(row.cases)]
            )
            values = [fields.get(column) for column in columns] + extra_values
            sheet.append(values)
            # Bank text is untrusted spreadsheet content, never a formula.
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
    content = BytesIO()
    workbook.save(content)
    return Response(content.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={
        "Content-Disposition": 'attachment; filename="manual-statement-references.xlsx"' if reference else 'attachment; filename="bank-statements.xlsx"',
        "X-Statement-Count": str(len(rows)), "Cache-Control": "no-store",
    })

@router.post("/statements/manual", deprecated=True)
def create_manual_statement(principal=Depends(require_admin)):
    del principal
    raise typed_http_error(410, "validation", "legacy_manual_statement_retired",
        "無案件人工新增已停用，請從案件帳務選擇正式款項進行補登；既有備查紀錄可另行查閱。", "finance-workspace")


@router.post("/statements/duplicates", response_model=BaseResponse[StatementCommandReceiptView])
def exclude_statement_duplicate(
    body: StatementDuplicateBody,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=191)],
    principal=Depends(require_admin), application=Depends(get_statement_archive_application),
):
    try:
        result = application.exclude_duplicate(body.candidate_identity, body.kept_identity, idempotency_key, _actor(principal))
        return BaseResponse(data=StatementCommandReceiptView(**asdict(result)), message="重複明細已排除，保留既存明細")
    except (ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/cases/{case_no}/accounting", response_model=BaseResponse[CaseAccountingView])
def case_accounting(case_no: str, principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    del principal
    try:
        return BaseResponse(data=_case_view(application.query(case_no)), message="成功取得案件帳務")
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.get("/accounting/warnings", response_model=BaseResponse[list[CaseAccountingView]])
def accounting_warnings(principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    del principal
    try:
        return BaseResponse(data=[_case_view(case) for case in application.warnings()], message="成功取得帳務警示")
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None


@router.post("/cases/{case_no}/accounting/dismiss", response_model=BaseResponse[CaseAccountingView])
def dismiss_accounting_warning(body: AccountingWarningBody, case_no: str, principal=Depends(require_admin), application=Depends(get_accounting_workspace)):
    try:
        result = application.dismiss(case_no, AccountingWarning(**body.model_dump()), _actor(principal))
        return BaseResponse(data=_case_view(result), message="帳務警示已解除")
    except (LookupError, ValueError, MySQLError) as error:
        raise _error(error) from None

class CaseManualSupplementBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bank: Literal["sinopac", "taishin"]
    direction: Literal["client_receipt", "staff_salary", "client_refund", "government_subsidy"]
    target_item: str = Field(min_length=1, max_length=191)
    amount_ntd: int = Field(gt=0)
    transaction_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    reason: str | None = Field(default=None, max_length=500)
    settlement_mode: Literal["exact", "partial", "overage"] = "exact"


@router.post("/cases/{case_no}/manual-supplement", response_model=BaseResponse[CaseAccountingView])
def create_case_manual_supplement(
    body: CaseManualSupplementBody,
    case_no: str,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=191)],
    principal=Depends(require_admin),
    application=Depends(get_accounting_workspace),
):
    try:
        service = CaseManualSupplementService(MySqlCaseManualSupplementRepository(application.state.connection))
        receipt = service.execute(
            case_no=case_no,
            bank=body.bank,
            direction=body.direction,
            target_item=body.target_item,
            amount_ntd=body.amount_ntd,
            transaction_date=body.transaction_date,
            reason=body.reason,
            idempotency_key=idempotency_key,
            actor=_actor(principal),
            settlement_mode=body.settlement_mode,
        )
        view = _case_view(application.query(case_no))
        view.manual_supplement_receipt = ManualSupplementReceiptView(**asdict(receipt))
        response = BaseResponse(data=view, message="人工補登已完成本次核銷，餘額依正式結果更新")
        application.state.connection.commit()
        return response
    except Exception as error:
        try:
            application.state.connection.rollback()
        except Exception:
            pass
        if isinstance(error, (LookupError, ValueError, MySQLError, ClientReconciliationError,
                              ClientRefundReversalError, StaffPayoutReconciliationError)):
            if isinstance(error, ValueError) and str(error) == "client_refund_recipient_snapshot_missing":
                raise typed_http_error(422, "domain_blocked", str(error), "超收另列退款前，請先補齊本案退款帳戶。", "finance-workspace") from None
            raise _error(error) from None
        raise
