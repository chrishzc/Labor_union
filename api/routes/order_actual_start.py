"""Typed Query, Preview, and Apply endpoints for Actual Start."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pymysql.err import OperationalError

from api.scheduling_preview_projection import scheduling_preview_payload
from api.dependencies.admin_auth import require_line_matching_override
from api.dependencies.order_actual_start import (
    ActualStartApplication,
    get_actual_start_application,
)
from api.schemas.base import BaseResponse
from api.schemas.order_actual_start import (
    ActualStartPreviewView,
    ActualStartQueryView,
    ActualStartReceiptView,
)
from domains.orders.actual_start import ActualStartCandidateError
from subsystems.access.authentication_session import AdminPrincipal
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from subsystems.orders.actual_start_workflow import (
    ActualStartApplyRequest,
    ActualStartDateOnlyApplyRequest,
    ActualStartDateOnlyPreview,
    ActualStartDateOnlyResult,
    ActualStartRescheduleReceipt,
    ActualStartServiceDateAdjustmentReset,
    ActualStartWorkflowError,
)

router = APIRouter(prefix="/api/v1/orders", tags=["Actual Start"])
_LOGGER = logging.getLogger(__name__)
_RETRYABLE_MYSQL_CODES = frozenset({1205, 1213})


class ActualStartPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_actual_start_date: date
    selected_service_dates: tuple[date, ...] | None = Field(default=None, min_length=1)
    date_staff_overrides: dict[date, Annotated[int, Field(gt=0)]] | None = None


class ActualStartApplyBody(ActualStartPreviewBody):
    operation: Literal["date_only", "reschedule"] = "reschedule"
    expected_order_version: int = Field(ge=0)
    expected_scheduling_version: int | None = Field(default=None, ge=0)
    # Rolling-upgrade compatibility only. Actual Start no longer validates or
    # writes these owners, and the fields are excluded from the command.
    expected_client_finance_version: int | None = Field(
        default=None,
        ge=0,
        exclude=True,
    )
    expected_payroll_version: int | None = Field(
        default=None,
        ge=0,
        exclude=True,
    )
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str | None = Field(default=None, max_length=500)
    reset_service_date_adjustments: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_operation_shape(self):
        downstream = (self.expected_scheduling_version,)
        if self.operation == "date_only":
            legacy_downstream = (
                self.expected_client_finance_version,
                self.expected_payroll_version,
            )
            if (
                any(value is not None for value in downstream + legacy_downstream)
                or self.reason is not None
                or self.selected_service_dates is not None
                or self.date_staff_overrides is not None
            ):
                raise ValueError("date_only_actual_start_has_downstream_fields")
            return self
        if any(value is None for value in downstream):
            raise ValueError("reschedule_actual_start_fields_required")
        if self.reset_service_date_adjustments and (
            self.selected_service_dates is not None or self.date_staff_overrides is not None
        ):
            raise ValueError("actual_start_manual_dates_require_normal_reschedule")
        return self


@router.get(
    "/{case_no}/actual-start",
    response_model=BaseResponse[ActualStartQueryView],
)
def query_actual_start(
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_line_matching_override),
    application: ActualStartApplication = Depends(get_actual_start_application),
):
    del principal
    return _call_endpoint(
        lambda: _query_payload(application.query(case_no)),
        "成功取得實際開工日狀態",
        CorrelationId(f"query:{case_no}"),
    )


@router.post(
    "/{case_no}/actual-start/preview",
    response_model=BaseResponse[ActualStartPreviewView],
    response_model_exclude_unset=True,
)
def preview_actual_start(
    body: ActualStartPreviewBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    correlation_id: Annotated[
        str,
        Header(alias="X-Correlation-ID", min_length=1, max_length=191),
    ] = "actual-start-preview",
    principal: AdminPrincipal = Depends(require_line_matching_override),
    application: ActualStartApplication = Depends(get_actual_start_application),
):
    del principal
    identity = CorrelationId(correlation_id)
    overrides = (
        tuple(sorted(body.date_staff_overrides.items()))
        if body.date_staff_overrides
        else ()
    )
    return _call_endpoint(
        lambda: _preview_payload(
            application.preview(
                case_no,
                body.new_actual_start_date,
                selected_service_dates=body.selected_service_dates,
                date_staff_overrides=overrides,
            )
            if body.selected_service_dates is not None or overrides
            else application.preview(case_no, body.new_actual_start_date)
        ),
        "成功產生實際開工日預覽",
        identity,
    )


@router.post(
    "/{case_no}/actual-start/apply",
    response_model=BaseResponse[ActualStartReceiptView],
    response_model_exclude_unset=True,
)
# FastAPI requires the complete HTTP contract on this callable for OpenAPI generation.
def apply_actual_start(
    body: ActualStartApplyBody,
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
    application: ActualStartApplication = Depends(get_actual_start_application),
):
    request = _apply_request(
        case_no,
        body,
        idempotency_key,
        correlation_id,
        principal,
    )
    return _call_endpoint(
        lambda: _apply_payload(application.apply(request)),
        "成功套用實際開工日",
        request.correlation_id,
    )


def _apply_request(case_no, body, key, correlation, principal):
    actor_id = str(principal.username or "").strip()
    if body.operation == "date_only":
        return ActualStartDateOnlyApplyRequest(
            case_no,
            body.new_actual_start_date,
            ExpectedVersion(body.expected_order_version),
            PreviewFingerprint(body.preview_fingerprint),
            CorrelationId(correlation),
            reset_service_date_adjustments=body.reset_service_date_adjustments,
            idempotency_key=IdempotencyKey(key) if body.reset_service_date_adjustments else None,
            actor=ActorContext(actor_id) if body.reset_service_date_adjustments else None,
        )
    return ActualStartApplyRequest(
        case_no,
        body.new_actual_start_date,
        ExpectedVersion(body.expected_order_version),
        ExpectedVersion(body.expected_scheduling_version),
        PreviewFingerprint(body.preview_fingerprint),
        IdempotencyKey(key),
        ActorContext(actor_id),
        body.reason or "",
        CorrelationId(correlation),
        reset_service_date_adjustments=body.reset_service_date_adjustments,
        selected_service_dates=body.selected_service_dates,
        date_staff_overrides=(
            tuple(sorted(body.date_staff_overrides.items()))
            if body.date_staff_overrides
            else ()
        ),
    )


def _query_payload(facts) -> dict[str, Any]:
    return {
        "case_no": facts.case_no,
        "current_actual_start_date": facts.current_actual_start_date,
        "planned_start_date": facts.planned_start_date,
        "service_data_locked": facts.service_data_locked,
        "order_version": facts.order_version,
        "scheduling_version": facts.scheduling_version,
        "scheduling_generation": facts.scheduling_generation,
        "client_finance_version": facts.client_finance_version,
        "payroll_version": facts.payroll_version,
        "has_formal_assignments": facts.has_formal_assignments,
    }


def _preview_payload(preview) -> dict[str, Any]:
    reset = _adjustment_reset_payload(preview.service_date_adjustment_reset)
    if isinstance(preview, ActualStartDateOnlyPreview):
        return {
            "operation": "date_only",
            "case_no": preview.case_no,
            "before_actual_start_date": preview.before_actual_start_date,
            "after_actual_start_date": preview.after_actual_start_date,
            "order_version": preview.order_version,
            "scheduling_version": preview.scheduling_version,
            "scheduling_generation": preview.scheduling_generation,
            "client_finance_version": preview.client_finance_version,
            "payroll_version": preview.payroll_version,
            "preview_fingerprint": preview.fingerprint.value,
            **reset,
        }
    actual_start_payload = _materialize(preview.actual_start)
    for item in actual_start_payload.get("assignments", ()):
        item.pop("lineage_source_assignment_ids", None)
        item.pop("nominal_service_hours_by_date", None)
    return {
        "operation": "reschedule",
        "before_actual_start_date": preview.before_actual_start_date,
        "after_actual_start_date": preview.after_actual_start_date,
        "actual_end_date": preview.actual_start.actual_end_date,
        "order_version": preview.order_version,
        "scheduling_version": preview.scheduling_version,
        "scheduling_generation": preview.scheduling_generation,
        "actual_start": actual_start_payload,
        "scheduling": scheduling_preview_payload(preview.scheduling, _materialize),
        "lifecycle_impact": _materialize(preview.lifecycle_impact),
        "can_apply": getattr(preview, "can_apply", True),
        "conflicts": _materialize(getattr(preview, "conflicts", ())),
        "preview_fingerprint": (
            preview.fingerprint.value if preview.fingerprint is not None else None
        ),
        **reset,
        **(
            {"accounting_freeze_reminder": preview.accounting_freeze_reminder}
            if getattr(preview, "accounting_freeze_reminder", None) is not None
            else {}
        ),
    }


def _apply_payload(result) -> dict[str, Any]:
    if isinstance(result, ActualStartDateOnlyResult):
        return {
            "operation": "date_only",
            "case_no": result.case_no,
            "actual_start_date": result.actual_start_date,
            "order_version": result.order_version,
            "scheduling_version": result.scheduling_version,
            "scheduling_generation": result.scheduling_generation,
            "client_finance_version": result.client_finance_version,
            "payroll_version": result.payroll_version,
            "preview_fingerprint": result.preview_fingerprint.value,
            "changed": result.changed,
            **_adjustment_reset_payload(result.service_date_adjustment_reset),
        }
    return {
        "operation": "reschedule",
        "case_no": result.case_no,
        "order_version": result.order_version,
        "scheduling_version": result.scheduling_version,
        "scheduling_generation": result.scheduling_generation,
        "lifecycle_status": result.lifecycle_status,
        "service_data_lock_formed": result.service_data_lock_formed,
        "cancelled_assignment_ids": result.cancelled_assignment_ids,
        "created_assignment_keys": result.created_assignment_keys,
        "official_service_day_count": result.official_service_day_count,
        "official_service_hours": result.official_service_hours,
        "preview_fingerprint": result.preview_fingerprint.value,
        **_adjustment_reset_payload(
            result.service_date_adjustment_reset
            if isinstance(result, ActualStartRescheduleReceipt) else None
        ),
        **(
            {"accounting_freeze_reminder": result.accounting_freeze_reminder}
            if getattr(result, "accounting_freeze_reminder", None) is not None
            else {}
        ),
    }


def _adjustment_reset_payload(
    reset: ActualStartServiceDateAdjustmentReset | None,
) -> dict[str, object]:
    if reset is None:
        return {}
    return {
        "service_date_adjustment_reset": {
            "service_dates": reset.service_dates,
            "contracted_daily_hours": reset.contracted_daily_hours,
            "confirmed_version": reset.confirmed_version,
            **({"nominal_daily_hours": reset.nominal_daily_hours} if reset.nominal_daily_hours else {}),
        },
    }


def _call_endpoint(command, message, correlation_id):
    try:
        payload = command()
        return BaseResponse(data=payload, message=message, success=True, error=None)
    except ActualStartWorkflowError as error:
        _raise_typed_error(error.error)
    except ActualStartCandidateError as error:
        _raise_candidate_error(error, correlation_id)
    except OperationalError as error:
        _raise_mysql_error(error, correlation_id)
    except ValueError as error:
        _raise_value_error(error, correlation_id)
    except HTTPException:
        raise
    except Exception as error:
        _LOGGER.exception("Unexpected actual-start workflow failure")
        raise _internal_error(correlation_id) from error


def _raise_candidate_error(error, correlation_id):
    typed = TypedError(
        ErrorCategory.DOMAIN_BLOCKED,
        error.blocker.value,
        "實際開工日變更需要人員先處理阻擋原因。",
        correlation_id,
        domain_blockers=(error.blocker.value,),
    )
    raise _http_error(409, typed) from error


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


def _raise_mysql_error(error, correlation_id):
    mysql_code = int(error.args[0]) if error.args else 0
    if mysql_code == 3819:
        typed = TypedError(
            ErrorCategory.VALIDATION,
            "actual_start_persistence_constraint_violation",
            "實際開始日資料未通過寫入檢查，本次未套用，請重新讀取並確認。",
            correlation_id,
        )
        raise _http_error(422, typed) from error
    if mysql_code in _RETRYABLE_MYSQL_CODES:
        typed = TypedError(
            ErrorCategory.UNAVAILABLE,
            "actual_start_transaction_temporarily_unavailable",
            "可使用相同冪等鍵重試這次交易。",
            correlation_id,
            retryable=True,
        )
        raise _http_error(503, typed, headers={"Retry-After": "1"}) from error
    typed = TypedError(
        ErrorCategory.INTERNAL,
        "actual_start_database_error",
        "實際開工日交易寫入失敗。",
        correlation_id,
    )
    raise _http_error(500, typed) from error


def _raise_value_error(error, correlation_id):
    code = str(error)
    if code == "actual_start_adjustment_reset_idempotency_mismatch":
        raise _http_error(409, TypedError(
            ErrorCategory.IDEMPOTENCY_MISMATCH,
            code,
            "此冪等鍵已用於其他合併／分裂取消重排操作。",
            correlation_id,
        )) from error
    if code in {
        "actual_start_rate_snapshot_lineage_invalid",
        "actual_start_rate_snapshot_missing_or_ambiguous",
        "actual_start_calendar_horizon_exceeded",
        "actual_start_attendance_rules_missing",
        "actual_start_staff_schedule_conflict",
        "actual_start_staff_ineligible_blocked",
        "actual_start_leave_outcome_conflict",
        "actual_start_manual_work_confirmation_required",
        "actual_start_confirmed_dates_invalid",
        "actual_start_adjustment_reset_basis_invalid",
        "service_date_adjustment_stale_first_schedule",
    }:
        typed = TypedError(
            ErrorCategory.DOMAIN_BLOCKED,
            code,
            (
                "既有請假或代班無法在新排班中完整保留，請先處理請假／代班後重新預覽。"
                if code == "actual_start_leave_outcome_conflict"
                else "新日期涉及尚未確認的假日上班，請先核對正式服務日期後重新預覽。"
                if code == "actual_start_manual_work_confirmation_required"
                else "實際開工日重排需要先處理正式排班或費率來源。"
            ),
            correlation_id,
            domain_blockers=(code,),
        )
        raise _http_error(409, typed) from error
    category = ErrorCategory.NOT_FOUND if code == "order_not_found" else ErrorCategory.VALIDATION
    status_code = 404 if category is ErrorCategory.NOT_FOUND else 422
    
    if code == "scheduling_generation_conflict":
        message = "此案件尚未完成正式排班指派，暫無法進行實際開工日確認。"
    elif code == "scheduling_effective_generation_invalid":
        message = "此案件的排班資料無效，無法進行實際開工日確認。"
    elif code == "actual_start_manual_dates_require_normal_reschedule":
        message = "請重新預覽。本次操作須先確認正式排班或取消合併／分裂結果。"
    elif code == "actual_start_date_staff_overrides_invalid":
        message = "代班月嫂日期指派格式或服務日期範圍無效，請重新檢查後再試。"
    else:
        message = "實際開工日請求未通過驗證。"
        
    typed = TypedError(
        category,
        code or "actual_start_validation_error",
        message,
        correlation_id,
    )
    raise _http_error(status_code, typed) from error


def _internal_error(correlation_id):
    return _http_error(
        500,
        TypedError(
            ErrorCategory.INTERNAL,
            "actual_start_internal_error",
            "實際開工日處理失敗。",
            correlation_id,
        ),
    )


def _http_error(status_code, error, *, headers=None):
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
    return _materialize_collection(value)


def _materialize_collection(value):
    if isinstance(value, dict):
        return {str(key): _materialize(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_materialize(item) for item in value]
    return value
