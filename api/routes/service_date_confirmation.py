"""
File: service_date_confirmation.py
Description: 提供服務日期確認的 Query、Preview 與 Apply HTTP 端點，支援冪等與型別化錯誤。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from functools import partial
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pymysql.err import OperationalError

from api.dependencies.admin_auth import require_line_matching_override
from api.dependencies.service_date_confirmation import (
    get_historical_restart_arrangement_workflow,
    get_historical_restart_schedule_save,
    get_office_schedule_save,
    get_office_schedule_preview,
    get_service_date_confirmation_workflow,
    get_service_date_adjustment_workflow,
    get_service_date_adjustment_history,
)
from api.schemas.base import BaseResponse
from domains.scheduling.service_start import ServiceStartConflict
from domains.scheduling.service_date_adjustment import AdjustmentTarget
from api.schemas.service_date_confirmation import (
    ServiceDateConfirmationPreviewView,
    ServiceDateConfirmationQueryView,
    ServiceDateConfirmationReceiptView,
    HistoricalArrangementPreviewView,
    HistoricalArrangementReceiptView,
    OfficeScheduleQuoteView,
    ServiceDateAdjustmentHistoryView,
    ServiceDateAdjustmentPreviewView,
    ServiceDateAdjustmentReceiptView,
)
from subsystems.orders.historical_restart_arrangement import ArrangementSegmentIntent
from subsystems.orders.actual_start_workflow import ActualStartWorkflowError
from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanWorkflowError
from subsystems.scheduling.service_date_adjustment import (
    ServiceDateAdjustmentHistoryEntry, ServiceDateAdjustmentIntent, service_day_payload,
)
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from subsystems.access.authentication_session import AdminPrincipal

router = APIRouter(prefix="/api/v1/orders", tags=["Confirmed Service Dates"])
_RETRYABLE_MYSQL_CODES = frozenset({1205, 1213})


class ServiceDatePreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_dates: list[date] = Field(min_length=1)


class ServiceDateApplyBody(ServiceDatePreviewBody):
    expected_order_version: int = Field(ge=0)
    expected_scheduling_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        trimmed = value.strip()
        if len(trimmed) > 500:
            raise ValueError("reason must be at most 500 characters")
        return trimmed


class HistoricalArrangementSegmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    staff_id: int = Field(gt=0)
    service_dates: list[date] = Field(min_length=1)


class HistoricalArrangementPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segments: list[HistoricalArrangementSegmentBody] = Field(min_length=1, max_length=4)


class HistoricalArrangementApplyBody(HistoricalArrangementPreviewBody):
    expected_order_version: int = Field(ge=0)
    expected_scheduling_version: int = Field(ge=0)
    expected_confirmed_version: int = Field(gt=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)

    @field_validator("reason")
    @classmethod
    def validate_arrangement_reason(cls, value: str) -> str:
        trimmed = value.strip()
        return trimmed


class HistoricalScheduleSaveBody(HistoricalArrangementPreviewBody):
    actual_start_date: date
    expected_order_version: int = Field(ge=0)
    expected_scheduling_version: int = Field(ge=0)
    expected_confirmed_version: int | None = Field(ge=1)
    reason: str = Field(default="", max_length=500)


class OfficeScheduleSaveBody(HistoricalScheduleSaveBody):
    preview_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ServiceDateAdjustmentTargetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_date: date
    staff_id: int = Field(gt=0)


class ServiceDateAdjustmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_dates: list[date] = Field(min_length=1, max_length=2)
    targets: list[ServiceDateAdjustmentTargetBody] = Field(default_factory=list, max_length=2)
    reverse_receipt_id: int | None = Field(default=None, gt=0)
    initial_dates: list[date] = Field(default_factory=list)

    def intent(self) -> ServiceDateAdjustmentIntent:
        return ServiceDateAdjustmentIntent(
            tuple(self.source_dates), tuple(AdjustmentTarget(item.service_date, item.staff_id) for item in self.targets),
            self.reverse_receipt_id, tuple(self.initial_dates),
        )


class ServiceDateAdjustmentApplyBody(ServiceDateAdjustmentBody):
    expected_order_version: int = Field(ge=0)
    expected_scheduling_version: int = Field(ge=0)
    expected_confirmed_version: int | None = Field(ge=1)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


def _adjustment_history_payload(entries: tuple[ServiceDateAdjustmentHistoryEntry, ...]) -> dict:
    by_id = {entry.receipt_id: entry for entry in entries}
    basis = {"merge": (4, 8), "split": (8, 4)}
    rows = []
    for entry in entries:
        if entry.operation == "reverse":
            original = by_id.get(entry.reverse_receipt_id) if entry.reverse_receipt_id is not None else None
            before, after = basis.get(original.operation, (None, None)) if original else (None, None)
            before, after = after, before
        else:
            before, after = basis[entry.operation]
        row = asdict(entry)
        # Original contractual defaults can change later. Merge/split
        # receipts prove the duration required by the original command,
        # independent of today's contract; a reversal inherits its receipt.
        row["source"] = [
            {**payload, "service_hours": day.hours_override or before}
            for day, payload in zip(entry.source, row["source"], strict=True)
        ]
        row["target"] = [
            {**payload, "service_hours": day.hours_override or after}
            for day, payload in zip(entry.target, row["target"], strict=True)
        ]
        rows.append(row)
    return {"service_date_adjustment_history": rows}


@router.get(
    "/{case_no}/service-dates/adjustment/history",
    response_model=BaseResponse[ServiceDateAdjustmentHistoryView],
)
def query_service_date_adjustment_history(
    case_no: Annotated[str, Path(min_length=1, max_length=50)],
    principal: Annotated[AdminPrincipal, Depends(require_line_matching_override)],
    read_history: Annotated[
        Callable[[str], tuple[ServiceDateAdjustmentHistoryEntry, ...]],
        Depends(get_service_date_adjustment_history),
    ],
):
    del principal
    return _call_endpoint(
        lambda: _adjustment_history_payload(read_history(case_no)),
        "成功取得服務日期調整紀錄", CorrelationId(f"service-date-adjustment-history:{case_no}"),
    )


@router.post("/{case_no}/service-dates/adjustment/preview", response_model=BaseResponse[ServiceDateAdjustmentPreviewView])
def preview_service_date_adjustment(
    body: ServiceDateAdjustmentBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_line_matching_override),
    workflow=Depends(get_service_date_adjustment_workflow),
):
    del principal
    return _call_endpoint(
        lambda: _adjustment_preview_payload(workflow.preview(case_no, body.intent())),
        "已預覽服務日期調整", CorrelationId(f"service-date-adjustment-preview:{case_no}"),
    )


@router.post("/{case_no}/service-dates/adjustment/apply", response_model=BaseResponse[ServiceDateAdjustmentReceiptView])
def apply_service_date_adjustment(
    body: ServiceDateAdjustmentApplyBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_line_matching_override),
    workflow=Depends(get_service_date_adjustment_workflow),
):
    return _call_endpoint(
        lambda: workflow.apply(
            case_no, body.intent(),
            versions=(body.expected_order_version, body.expected_scheduling_version, body.expected_confirmed_version),
            preview_fingerprint=body.preview_fingerprint, key=idempotency_key, actor=str(principal.username or "").strip(),
        ),
        "服務日期調整已儲存", CorrelationId(correlation_id),
    )


@router.get(
    "/{case_no}/service-dates",
    response_model=BaseResponse[ServiceDateConfirmationQueryView],
)
def query_service_dates(
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_line_matching_override),
    workflow=Depends(get_service_date_confirmation_workflow),
):
    del principal
    return _call_endpoint(
        lambda: _query_payload(workflow.query(case_no)),
        "成功取得服務日期確認狀態",
        CorrelationId(f"service-dates-query:{case_no}"),
    )


@router.post(
    "/{case_no}/service-dates/arrangement/preview",
    response_model=BaseResponse[HistoricalArrangementPreviewView],
)
def preview_historical_arrangement(
    body: HistoricalArrangementPreviewBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_line_matching_override),
    workflow=Depends(get_historical_restart_arrangement_workflow),
):
    del principal
    return _call_endpoint(
        lambda: _arrangement_preview_payload(workflow.preview(case_no, _arrangement_segments(body))),
        "成功產生歷史正式安排預覽",
        CorrelationId(f"historical-arrangement-preview:{case_no}"),
    )


@router.post(
    "/{case_no}/service-dates/arrangement/apply",
    response_model=BaseResponse[HistoricalArrangementReceiptView],
)
def apply_historical_arrangement(
    body: HistoricalArrangementApplyBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_line_matching_override),
    workflow=Depends(get_historical_restart_arrangement_workflow),
):
    identity = CorrelationId(correlation_id)
    return _call_endpoint(
        lambda: _arrangement_receipt_payload(workflow.apply(
            case_no,
            _arrangement_segments(body),
            expected_order_version=body.expected_order_version,
            expected_scheduling_version=body.expected_scheduling_version,
            expected_confirmed_version=body.expected_confirmed_version,
            preview_fingerprint=body.preview_fingerprint,
            idempotency_key=idempotency_key,
            actor=str(principal.username or "").strip(),
            reason=body.reason.strip(),
            correlation_id=correlation_id,
        )),
        "歷史正式安排已建立",
        identity,
    )


@router.post(
    "/{case_no}/service-dates/schedule/apply",
    response_model=BaseResponse[HistoricalArrangementReceiptView],
)
def save_historical_restart_schedule(
    body: HistoricalScheduleSaveBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_line_matching_override),
    save=Depends(get_historical_restart_schedule_save),
):
    return _call_endpoint(
        lambda: _arrangement_receipt_payload(save(
            case_no, _arrangement_segments(body),
            actual_start_date=body.actual_start_date,
            expected_order_version=body.expected_order_version,
            expected_scheduling_version=body.expected_scheduling_version,
            expected_confirmed_version=body.expected_confirmed_version,
            idempotency_key=idempotency_key,
            actor=str(principal.username or "").strip(),
            reason=body.reason.strip(),
            correlation_id=correlation_id,
        )),
        "正式班表已儲存",
        CorrelationId(correlation_id),
    )


@router.post("/{case_no}/service-dates/office-schedule/preview", response_model=BaseResponse[OfficeScheduleQuoteView])
def preview_office_schedule(
    body: HistoricalScheduleSaveBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_line_matching_override),
    preview=Depends(get_office_schedule_preview),
):
    del principal
    return _call_endpoint(
        lambda: preview(case_no, _arrangement_segments(body), actual_start_date=body.actual_start_date, reason=body.reason),
        "已預覽首次正式班表", CorrelationId("office-schedule-preview"),
    )


@router.post(
    "/{case_no}/service-dates/office-schedule/apply",
    response_model=BaseResponse[HistoricalArrangementReceiptView],
)
def save_office_schedule(
    body: OfficeScheduleSaveBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_line_matching_override),
    save=Depends(get_office_schedule_save),
):
    operation = save if body.preview_fingerprint is None else partial(save, preview_fingerprint=body.preview_fingerprint)
    return save_historical_restart_schedule(body, case_no, idempotency_key, correlation_id, principal, operation)


@router.post(
    "/{case_no}/service-dates/preview",
    response_model=BaseResponse[ServiceDateConfirmationPreviewView],
)
def preview_service_dates(
    body: ServiceDatePreviewBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    correlation_id: Annotated[
        str,
        Header(alias="X-Correlation-ID", min_length=1, max_length=191),
    ] = "service-dates-preview",
    principal: AdminPrincipal = Depends(require_line_matching_override),
    workflow=Depends(get_service_date_confirmation_workflow),
):
    del principal
    identity = CorrelationId(correlation_id)
    return _call_endpoint(
        lambda: _preview_payload(
            workflow.preview(case_no, tuple(body.service_dates))
        ),
        "成功產生服務日期確認 Preview",
        identity,
    )


@router.post(
    "/{case_no}/service-dates/apply",
    response_model=BaseResponse[ServiceDateConfirmationReceiptView],
)
def apply_service_dates(
    body: ServiceDateApplyBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=1, max_length=191),
    ] = ...,
    correlation_id: Annotated[
        str,
        Header(alias="X-Correlation-ID", min_length=1, max_length=191),
    ] = ...,
    principal: AdminPrincipal = Depends(require_line_matching_override),
    workflow=Depends(get_service_date_confirmation_workflow),
):
    identity = CorrelationId(correlation_id)
    return _call_endpoint(
        lambda: _apply_payload(
            workflow.apply(
                case_no,
                tuple(body.service_dates),
                expected_order_version=body.expected_order_version,
                expected_scheduling_version=body.expected_scheduling_version,
                preview_fingerprint=body.preview_fingerprint,
                actor=str(principal.username or "").strip(),
                reason=body.reason.strip(),
                idempotency_key=idempotency_key,
            )
        ),
        "服務日期已確認",
        identity,
    )


def _query_payload(facts) -> dict[str, Any]:
    return {
        "case_no": facts.case_no,
        "order_version": facts.order_version,
        "scheduling_version": facts.scheduling_version,
        "contracted_service_days": facts.contracted_service_days,
        "suggested_dates": facts.suggested_dates,
        "selectable_dates": facts.selectable_dates,
        "current_version": facts.current_version,
        "current_dates": facts.current_dates,
        "effective_service_dates": facts.effective_service_dates,
        "bound_staff": [
            {
                "staff_id": assignment.staff_id,
                "staff_name": assignment.staff_name,
            }
            for assignment in facts.restart_assignments
            if assignment.staff_name is not None
        ],
        "arrangement_pending": (
            facts.restart_generation_number is not None
            and facts.current_version is not None
        ),
        "historical_schedule_pending": facts.restart_generation_number is not None,
        "date_adjustment": _adjustment_query_payload(facts.date_adjustment) if facts.date_adjustment else None,
    }


def _adjusted_days(facts, days):
    return [{**service_day_payload(day), "service_hours": facts.service_hours(day)} for day in days]


def _adjustment_query_payload(facts):
    from dataclasses import asdict
    from domains.orders.service_day_quota import quota_daily_hours
    nominal = quota_daily_hours(facts.service_day_quotas)[:facts.contracted_days] if facts.service_day_quotas else ()
    return {
        "accounting_result": asdict(facts.accounting_result) if facts.accounting_result is not None else None,
        "days": _adjusted_days(facts, facts.days),
        "staff": [{"staff_id": staff_id, "staff_name": name} for staff_id, name in facts.staff],
        "pairs": [
            {"receipt_id": pair.receipt_id, "removed": _adjusted_days(facts, pair.change.removed),
             "inserted": _adjusted_days(facts, pair.change.inserted)}
            for pair in facts.pairs
        ],
        "total_hours": sum(facts.service_hours(day) for day in facts.days),
        "contracted_daily_hours": facts.daily_hours,
        **({"nominal_daily_hours": nominal} if len(set(nominal)) > 1 else {}),
        "first_schedule_days": _adjusted_days(facts, facts.first_schedule_days),
    }


def _adjustment_preview_payload(preview):
    return {
        "order_version": preview.facts.order_version, "scheduling_version": preview.facts.scheduling_version,
        "confirmed_version": preview.facts.confirmed_version, "preview_fingerprint": preview.fingerprint,
        "removed": _adjusted_days(preview.facts, preview.change.removed),
        "inserted": _adjusted_days(preview.facts, preview.change.inserted),
    }


def _arrangement_segments(body):
    return tuple(
        ArrangementSegmentIntent(item.staff_id, tuple(item.service_dates))
        for item in body.segments
    )


def _arrangement_preview_payload(preview):
    return {
        "case_no": preview.candidate.case_no,
        "order_version": preview.order_version,
        "scheduling_version": preview.candidate.expected_aggregate_version,
        "confirmed_version": preview.confirmed_version,
        "segments": [
            {
                "staff_id": item.staff_id,
                "assigned_start_date": item.assigned_start_date,
                "assigned_end_date": item.assigned_end_date,
                "service_dates": item.service_dates,
            }
            for item in preview.candidate.assignments
        ],
        "preview_fingerprint": preview.fingerprint.value,
    }


def _arrangement_receipt_payload(receipt):
    return {
        "case_no": receipt.case_no,
        "scheduling_version": receipt.scheduling_version,
        "generation_number": receipt.generation_number,
        "assignment_ids": receipt.assignment_ids,
        "preview_fingerprint": receipt.preview_fingerprint.value,
    }


def _preview_payload(preview) -> dict[str, Any]:
    candidate = preview.candidate
    return {
        "case_no": candidate.case_no,
        "order_version": candidate.order_version,
        "scheduling_version": candidate.scheduling_version,
        "current_version": preview.current_version,
        "service_dates": candidate.service_dates,
        "weeks": preview.weeks,
        "preview_fingerprint": candidate.fingerprint.value,
    }


def _apply_payload(receipt) -> dict[str, Any]:
    return {
        "case_no": receipt.case_no,
        "confirmed_version": receipt.confirmed_version,
        "order_version": receipt.order_version,
        "scheduling_version": receipt.scheduling_version,
        "service_dates": receipt.service_dates,
        "preview_fingerprint": receipt.fingerprint.value,
        "matching_plan_sync": asdict(receipt.matching_plan_sync) if receipt.matching_plan_sync is not None else None,
        "accounting_freeze_reminder": receipt.accounting_freeze_reminder,
        "accounting_due_date_account_version": receipt.accounting_due_date_account_version,
    }


def _call_endpoint(command, message: str, correlation_id: CorrelationId):
    try:
        return BaseResponse(data=command(), message=message)
    except OperationalError as error:
        _raise_mysql_error(error, correlation_id)
    except (ActualStartWorkflowError, AssignmentPlanWorkflowError) as error:
        _raise_typed_error(error.error)
    except ServiceStartConflict as error:
        _raise_typed_error(TypedError(ErrorCategory.CONFLICT, error.code, error.message, correlation_id))
    except ValueError as error:
        _raise_value_error(error, correlation_id)
    except HTTPException:
        raise
    except Exception as error:
        raise _internal_error(correlation_id) from error


def _raise_typed_error(error: TypedError) -> None:
    status_code = {
        ErrorCategory.VALIDATION: 422,
        ErrorCategory.FORBIDDEN: 403,
        ErrorCategory.NOT_FOUND: 404,
        ErrorCategory.DOMAIN_BLOCKED: 409,
        ErrorCategory.CONFLICT: 409,
        ErrorCategory.IDEMPOTENCY_MISMATCH: 409,
        ErrorCategory.UNAVAILABLE: 503,
        ErrorCategory.INTERNAL: 500,
    }[error.category]
    headers = {"Retry-After": "1"} if error.retryable else None
    raise _http_error(status_code, error, headers=headers)


def _raise_mysql_error(
    error: OperationalError, correlation_id: CorrelationId
) -> None:
    mysql_code = int(error.args[0]) if error.args else 0
    if mysql_code in _RETRYABLE_MYSQL_CODES:
        typed = TypedError(
            ErrorCategory.UNAVAILABLE,
            "service_date_confirmation_transaction_temporarily_unavailable",
            "可使用相同冪等鍵重試這次服務日期確認。",
            correlation_id,
            retryable=True,
        )
        raise _http_error(503, typed, headers={"Retry-After": "1"}) from error
    raise _http_error(
        500,
        TypedError(
            ErrorCategory.INTERNAL,
            "service_date_confirmation_database_error",
            "服務日期確認寫入失敗。",
            correlation_id,
        ),
    ) from error


def _raise_value_error(
    error: ValueError, correlation_id: CorrelationId
) -> None:
    code = str(error) or "service_date_confirmation_validation_error"
    if code == "automatic_waiting_deposit_occupancy_conflict":
        category = ErrorCategory.DOMAIN_BLOCKED
        status_code = 409
        message = "月嫂檔期衝突，無法自動保留，請更換月嫂或調整服務日期。"
    elif "not_found" in code:
        category = ErrorCategory.NOT_FOUND
        status_code = 404
        message = "找不到指定的訂單。"
    elif "idempotency_conflict" in code or "idempotency_mismatch" in code:
        category = ErrorCategory.IDEMPOTENCY_MISMATCH
        status_code = 409
        message = "相同冪等鍵已被不同內容的請求使用。"
    elif code == "historical_arrangement_occupancy_conflict":
        category = ErrorCategory.CONFLICT
        status_code = 409
        message = "月嫂檔期衝突，無法儲存班表。請核對月嫂的檔期並調整服務日期。"
    elif code in {"service_date_adjustment_cross_plan_merge_not_allowed", "service_date_adjustment_plan_boundary_shift_not_allowed", "service_date_adjustment_financial_slice_lineage_invalid"}:
        category = ErrorCategory.VALIDATION
        status_code = 422
        message = {
            "service_date_adjustment_cross_plan_merge_not_allowed": "不同計價段的服務日不可合併，請重新選取同一計價段的日期。",
            "service_date_adjustment_plan_boundary_shift_not_allowed": "調整後的日期會跨越原計價段的工時界線，請將日期保留在同一計價段。",
            "service_date_adjustment_financial_slice_lineage_invalid": "無法核對原服務日及受款歸屬，請先還原原本的合併或重新核對服務日期。",
        }[code]
    elif code == "historical_service_date_adjustment_blocked":
        category = ErrorCategory.DOMAIN_BLOCKED
        status_code = 409
        message = "歷史案件的正式班表請從原案的多月嫂排班核對或更正。"
    elif "stale" in code or "conflict" in code:
        category = ErrorCategory.CONFLICT
        status_code = 409
        message = "版本或預覽已過期，請重新查詢後重試。"
    elif code == "historical_arrangement_case_policy_missing_blocked":
        category = ErrorCategory.DOMAIN_BLOCKED
        status_code = 409
        message = "本案缺少已核定的月嫂費率政策，無法建立正式安排；已確認的服務日期不受影響。"
    elif code == "office_schedule_assignment_ownership_blocked":
        category = ErrorCategory.DOMAIN_BLOCKED
        status_code = 409
        message = "本案的舊月嫂指派未連到本案的有效班表。請先核對原指派及相關核銷，再建立班表。"
    elif code in {
        "office_schedule_contract_completion_blocked", "office_schedule_accepted_plan_blocked",
        "office_schedule_signed_archive_blocked", "office_schedule_confirmed_dates_blocked",
    }:
        category = ErrorCategory.DOMAIN_BLOCKED
        status_code = 409
        message = {
            "office_schedule_contract_completion_blocked": "請先完成本案完約與訂單成立，再儲存班表。",
            "office_schedule_accepted_plan_blocked": "請先確認客戶已接受目前的推薦方案，再儲存班表。",
            "office_schedule_signed_archive_blocked": "請先歸檔客戶與目前推薦月嫂的完整已簽 PDF，再儲存班表。",
            "office_schedule_confirmed_dates_blocked": "請先保存與目前推薦方案一致的完整預計服務日期，再儲存班表。",
        }[code]
    elif "blocked" in code:
        category = ErrorCategory.DOMAIN_BLOCKED
        status_code = 409
        message = "目前狀態無法執行服務日期確認。"
    else:
        category = ErrorCategory.VALIDATION
        status_code = 422
        message = "服務日期確認請求未通過驗證。"
    typed = TypedError(
        category=category,
        code=code,
        message=message,
        correlation_id=correlation_id,
    )
    raise _http_error(status_code, typed) from error


def _internal_error(correlation_id: CorrelationId) -> HTTPException:
    return _http_error(
        500,
        TypedError(
            ErrorCategory.INTERNAL,
            "service_date_confirmation_internal_error",
            "服務日期確認處理失敗。",
            correlation_id,
        ),
    )


def _http_error(
    status_code: int,
    error: TypedError,
    *,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"error": _materialize(error)},
        headers=headers,
    )


def _materialize(value):
    if isinstance(
        value,
        (CorrelationId, ExpectedVersion, IdempotencyKey, PreviewFingerprint),
    ):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _materialize(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _materialize(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_materialize(item) for item in value]
    return value
