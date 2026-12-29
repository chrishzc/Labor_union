"""Typed Query, Preview, and Apply endpoints for Orders Terms."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from pydantic import BaseModel, Field, field_validator, model_validator
from pymysql.err import OperationalError

from api.scheduling_preview_projection import scheduling_preview_payload
from api.dependencies.admin_auth import require_persisted_admin, require_system_admin
from api.error_contracts import typed_http_error
from api.dependencies.order_terms import (
    OrderTermsApplication,
    get_order_terms_application,
)
from api.schemas.base import BaseResponse
from api.schemas.order_terms import (
    OrderTermsPreviewView,
    OrderTermsQueryView,
    OrderTermsReceiptView, ServicePricingChoiceView, ServicePricingRateView, MatchingPlanSyncView,
)
from domains.orders.terms import OrderTerms, ServiceTimeTerms
from domains.client_finance.ordered_service_pricing import ServicePricingPlanChoice
from domains.client_finance.pricing_policy import HourlyRates
from subsystems.access.authentication_session import AdminPrincipal, has_required_capability
from api.schemas.shift_templates import SaveSharedShiftTemplates, SharedShiftTemplatesView
from infrastructure.file.storage_layout import StorageLayoutError
from infrastructure.runtime.shared_shift_templates import (
    ShiftTemplateConflict, ShiftTemplateUnavailable, read_shift_templates, save_shift_templates, shift_template_path,
)
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from shared_kernel.money import MoneyNTD
from shared_kernel.validation import require_canonical_text
from subsystems.orders.terms_workflow import (
    OrderTermsApplyRequest,
    TermsWorkflowError,
)


router = APIRouter(prefix="/api/v1/orders", tags=["Orders Terms"])
_RETRYABLE_MYSQL_CODES = frozenset({1205, 1213})


def _can_manage_shift_templates(principal: AdminPrincipal) -> bool:
    return (principal.is_root or principal.role == "system_admin") and has_required_capability(
        principal, "system.configuration.manage"
    )


def _shift_template_unavailable():
    return typed_http_error(503, "unavailable", "shift_templates_unavailable",
                            "共用模板目前無法讀寫，請稍後重新載入。", "shift-templates")


@router.get("/shift-templates", response_model=BaseResponse[SharedShiftTemplatesView])
def read_shared_shift_templates(principal: AdminPrincipal = Depends(require_persisted_admin)):
    try:
        saved = read_shift_templates(shift_template_path())
        view = SharedShiftTemplatesView.model_validate({
            **saved, "can_manage": _can_manage_shift_templates(principal),
        })
    except (OSError, ValueError, StorageLayoutError, ShiftTemplateUnavailable):
        raise _shift_template_unavailable() from None
    return BaseResponse[SharedShiftTemplatesView](data=view)


@router.put("/shift-templates", response_model=BaseResponse[SharedShiftTemplatesView])
def update_shared_shift_templates(
    payload: SaveSharedShiftTemplates, principal: AdminPrincipal = Depends(require_persisted_admin)
):
    if not _can_manage_shift_templates(principal):
        raise typed_http_error(403, "forbidden", "shift_templates_forbidden",
                               "只有具系統設定權限的管理員可以維護共用模板。", "shift-templates")
    try:
        path = shift_template_path()
        current = read_shift_templates(path)
        SharedShiftTemplatesView.model_validate({**current, "can_manage": True})
        saved = save_shift_templates(path, payload.expected_version, [t.model_dump() for t in payload.templates])
        view = SharedShiftTemplatesView.model_validate({**saved, "can_manage": True})
    except ShiftTemplateConflict:
        raise typed_http_error(409, "conflict", "shift_templates_conflict",
                               "共用模板已變更或正在儲存，請重新載入。", "shift-templates") from None
    except (OSError, ValueError, StorageLayoutError, ShiftTemplateUnavailable):
        raise _shift_template_unavailable() from None
    return BaseResponse[SharedShiftTemplatesView](data=view)


class ServiceTimeTermsInput(BaseModel):
    start_time: time | None
    end_time: time | None
    end_day_offset: int | None = Field(ge=0, le=1)


class ServicePricingChoiceInput(ServicePricingChoiceView):
    client: ServicePricingRateView | None = None
    payroll: ServicePricingRateView | None = None


class OrderTermsInput(BaseModel):
    planned_start_date: date
    service_days: int = Field(gt=0)
    service_hours_per_day: float = Field(gt=0, le=24, multiple_of=0.5)
    requires_cooking: bool | None
    floor_fee_ntd: int = Field(ge=0)
    service_time: ServiceTimeTermsInput
    ordered_pricing_choices: list[ServicePricingChoiceInput] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_pricing_plan_volume(self):
        if self.ordered_pricing_choices and sum(choice.service_days for choice in self.ordered_pricing_choices) != self.service_days:
            raise ValueError("pricing_service_plan_days_mismatch")
        return self

    def to_domain(self) -> OrderTerms:
        service_time = ServiceTimeTerms(self.service_time.start_time, self.service_time.end_time,
                                        self.service_time.end_day_offset)
        def rates(value):
            return None if value is None else HourlyRates(value.covered, value.excess)
        choices = tuple(ServicePricingPlanChoice(row.service_days, row.daily_hours, row.identity_name,
                                                  rates(row.client), rates(row.payroll))
                        for row in self.ordered_pricing_choices)
        # Scalar hours remain compatibility data for the first plan; actual days
        # use the existing chronological quota resolver in Scheduling.
        if choices:
            first_hours = float(choices[0].daily_hours)
            service_time = service_time.for_daily_hours(choices[0].daily_hours)
        else:
            first_hours = self.service_hours_per_day
        return OrderTerms(
            self.planned_start_date,
            self.service_days,
            first_hours,
            MoneyNTD(self.floor_fee_ntd),
            service_time,
            self.requires_cooking,
            ordered_pricing_choices=choices,
        )


class TermsAllocationInput(BaseModel):
    assignment_id: int = Field(gt=0)
    service_days: int = Field(gt=0)
    service_dates: list[date] | None = None


class OrderTermsPreviewRequest(BaseModel):
    proposed_terms: OrderTermsInput
    floor_fee_correction: bool = False
    allow_started_service_change: bool = Field(default=False, strict=True)
    replacement_service_dates: list[date] | None = None
    replacement_allocations: list[TermsAllocationInput] = Field(default_factory=list)

    def replacement_arguments(self):
        return {
            "replacement_service_dates": (tuple(self.replacement_service_dates)
                                          if self.replacement_service_dates is not None else None),
            "replacement_allocations": tuple((a.assignment_id, a.service_days)
                                             for a in self.replacement_allocations),
            **({"replacement_assignment_dates": tuple((a.assignment_id, tuple(a.service_dates))
                                                       for a in self.replacement_allocations
                                                       if a.service_dates is not None)}
               if any(a.service_dates is not None for a in self.replacement_allocations) else {}),
            **({"floor_fee_correction": True} if self.floor_fee_correction else {}),
            **({"allow_started_service_change": True} if self.allow_started_service_change else {}),
        }


class OrderTermsApplyBody(OrderTermsPreviewRequest):
    expected_order_version: int = Field(ge=0)
    expected_scheduling_version: int = Field(ge=0)
    expected_client_finance_version: int | None = Field(ge=0)
    expected_payroll_version: int | None = Field(ge=0)
    preview_fingerprint: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )
    requires_formal_apply: bool
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str | None) -> str | None:
        return None if value is None else require_canonical_text(value, "terms change reason", 500, allow_empty=True)


@router.get(
    "/{case_no}/terms",
    response_model=BaseResponse[OrderTermsQueryView],
)
def query_order_terms(
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_system_admin),
    application: OrderTermsApplication = Depends(get_order_terms_application),
):
    del principal
    return _call_endpoint(
        lambda: _query_payload(application.query(case_no)),
        "成功取得訂單條款",
        CorrelationId(f"query:{case_no}"),
    )


@router.post(
    "/{case_no}/terms/preview",
    response_model=BaseResponse[OrderTermsPreviewView],
)
def preview_order_terms(
    body: OrderTermsPreviewRequest,
    case_no: str = Path(..., min_length=1, max_length=50),
    correlation_id: Annotated[
        str,
        Header(alias="X-Correlation-ID", min_length=1, max_length=191),
    ] = "orders-terms-preview",
    principal: AdminPrincipal = Depends(require_system_admin),
    application: OrderTermsApplication = Depends(get_order_terms_application),
):
    del principal
    identity = CorrelationId(correlation_id)
    return _call_endpoint(
        lambda: _preview_payload(
            application.preview(case_no, body.proposed_terms.to_domain(), **body.replacement_arguments())
        ),
        "成功產生訂單條款變更預覽",
        identity,
    )


@router.post(
    "/{case_no}/terms/apply",
    response_model=BaseResponse[OrderTermsReceiptView],
)
# FastAPI requires the complete HTTP contract on this callable for OpenAPI generation.
def apply_order_terms(
    body: OrderTermsApplyBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", min_length=1, max_length=191),
    ] = None,
    correlation_id: Annotated[
        str,
        Header(alias="X-Correlation-ID", min_length=1, max_length=191),
    ] = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    application: OrderTermsApplication = Depends(get_order_terms_application),
):
    if body.requires_formal_apply and idempotency_key is None:
        raise HTTPException(status_code=422, detail="Formal Terms Apply requires Idempotency-Key.")
    request = _apply_request(
        case_no,
        body,
        idempotency_key,
        correlation_id,
        principal,
    )
    return _call_endpoint(
        lambda: _materialize(application.apply(request)),
        "成功套用訂單條款變更",
        request.correlation_id,
    )


class MatchingPlanSyncBody(BaseModel):
    expected_order_version: int = Field(ge=0)
    expected_plan_id: int = Field(gt=0)
    expected_plan_version: int = Field(gt=0)


@router.post("/{case_no}/terms/sync-matching-plan", response_model=BaseResponse[MatchingPlanSyncView])
def align_matching_plan(
    body: MatchingPlanSyncBody,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_system_admin),
    application: OrderTermsApplication = Depends(get_order_terms_application),
):
    return _call_endpoint(
        lambda: application.align_matching_plan(case_no, actor=str(principal.username or "").strip(),
                                                key=IdempotencyKey(idempotency_key).value, **body.model_dump()),
        "已核對媒合方案服務日期",
        CorrelationId(correlation_id),
    )


def _apply_request(case_no, body, key, correlation, principal):
    actor_id = str(principal.username or "").strip()
    return OrderTermsApplyRequest(
        case_no,
        body.proposed_terms.to_domain(),
        ExpectedVersion(body.expected_order_version),
        ExpectedVersion(body.expected_scheduling_version),
        (
            ExpectedVersion(body.expected_client_finance_version)
            if body.expected_client_finance_version is not None
            else None
        ),
        (
            ExpectedVersion(body.expected_payroll_version)
            if body.expected_payroll_version is not None
            else None
        ),
        PreviewFingerprint(body.preview_fingerprint),
        IdempotencyKey(key) if key is not None else None,
        ActorContext(actor_id),
        body.reason or "",
        CorrelationId(correlation),
        requires_formal_apply=body.requires_formal_apply,
        **body.replacement_arguments(),
    )


def _query_payload(facts) -> dict[str, Any]:
    registry = facts.registry
    return {
        "case_no": registry.order.case_no,
        "order_version": registry.order.version,
        "scheduling_version": registry.scheduling_version,
        "scheduling_generation": registry.scheduling_generation,
        "client_finance_version": registry.client_finance_version,
        "payroll_version": registry.payroll_version,
        "service_data_locked": registry.order.service_data_locked,
        "service_quantity_lock_reason": facts.service_quantity_lock_reason,
        "actual_start_date": facts.actual_start_date,
        "service_mode": facts.service_mode,
        "adjusted_service_source_days": facts.adjusted_service_source_days,
        "adjusted_service_source_days_required": facts.adjusted_service_source_days_required,
        "matching_plan_sync": _materialize(facts.matching_plan_sync),
        "ordered_pricing_options": [
            {"identity_name": item.identity_name, "client": _materialize(item.client),
             "payroll": _materialize(item.payroll), "subsidy_hours": str(item.subsidy_hours),
             "daily_subsidy_hours": str(item.daily_subsidy_hours)}
            for item in facts.ordered_pricing_options
        ],
        "floor_fee_correction_available": registry.order.service_data_locked or registry.order.historical_service_completed,
        "historical_terms_correction_available": registry.order.historical_terms_correction_available,
        "historical_accounting_pending": registry.historical_accounting_pending,
        "terms": registry.order.terms.canonical_payload(),
        "confirmed_service_dates": list(facts.confirmed_service_dates),
        "confirmed_service_date_version": facts.confirmed_service_date_version,
        "assignments": [{"assignment_id": s.assignment_id, "staff_id": s.staff_id,
                         "service_days": s.service_day_count, "service_dates": list(s.official_service_dates)}
                        for s in sorted(facts.assignments, key=lambda s: s.sequence)],
    }


def _preview_payload(preview) -> dict[str, Any]:
    return {
        "before": preview.before.canonical_payload(),
        "after": preview.after.canonical_payload(),
        "order_version": preview.order_version,
        "scheduling_version": preview.scheduling_version,
        "scheduling_generation": preview.scheduling_generation,
        "client_finance_version": preview.client_finance_version,
        "payroll_version": preview.payroll_version,
        "scheduling": scheduling_preview_payload(preview.scheduling, _materialize),
        "client_finance_impact": _materialize(preview.client_finance_impact),
        "payroll_impact": _materialize(preview.payroll_impact),
        "lifecycle_impact": _materialize(preview.lifecycle_impact),
        "requires_formal_apply": preview.requires_formal_apply,
        "historical_accounting_pending": (
            preview.historical_correction.pending if preview.historical_correction else ()
        ),
        "preview_fingerprint": preview.fingerprint.value,
        "accounting_freeze_reminder": preview.accounting_freeze_reminder,
    }


def _call_endpoint(command, message, correlation_id):
    try:
        return _success_response(command, message)
    except TermsWorkflowError as error:
        _raise_typed_error(error.error)
    except OperationalError as error:
        _raise_mysql_error(error, correlation_id)
    except ValueError as error:
        _raise_value_error(error, correlation_id)
    except HTTPException:
        raise
    except Exception as error:
        raise _internal_error(correlation_id) from error


def _success_response(command, message):
    payload = command()
    if not isinstance(payload, dict):
        raise TypeError("Orders Terms endpoint result must be an object")
    return BaseResponse(data=payload, message=message)


def _internal_error(correlation_id):
    error = TypedError(
        ErrorCategory.INTERNAL,
        "orders_terms_internal_error",
        "Orders Terms processing failed.",
        correlation_id,
    )
    return _http_error(500, error)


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


def _raise_mysql_error(error, correlation_id) -> None:
    mysql_code = int(error.args[0]) if error.args else 0
    if mysql_code in _RETRYABLE_MYSQL_CODES:
        typed = TypedError(
            ErrorCategory.UNAVAILABLE,
            "orders_terms_transaction_temporarily_unavailable",
            "The transaction can be retried with the same idempotency key.",
            correlation_id,
            retryable=True,
        )
        raise _http_error(503, typed, headers={"Retry-After": "1"}) from error
    typed = TypedError(
        ErrorCategory.INTERNAL,
        "orders_terms_database_error",
        "Orders Terms persistence failed.",
        correlation_id,
    )
    raise _http_error(500, typed) from error


def _raise_value_error(error, correlation_id) -> None:
    code = getattr(getattr(error, "issue", None), "value", str(error))
    message = "Orders Terms request was rejected."
    if code == "payroll_installment_amount_below_subsidy":
        category, status_code = ErrorCategory.DOMAIN_BLOCKED, 409
        message = "新月嫂應付低於已確認的補助分期，未變更帳務。請先核對補助金額。"
    elif code in {"matching_plan_sync_version_conflict", "matching_plan_sync_staff_conflict"}:
        category, status_code = ErrorCategory.CONFLICT, 409
        message = "案件或媒合方案已變更，請重新整理後再對齊。"
    elif code in {"matching_plan_sync_idempotency_conflict", "matching_plan_sync_receipt_conflict"}:
        category, status_code = ErrorCategory.CONFLICT, 409
        message = "本次對齊請求與既有紀錄不一致，請重新整理後核對。"
    elif code == "order_not_found":
        category, status_code = ErrorCategory.NOT_FOUND, 404
    elif code in {"service_data_locked", "service_started_replacement_blocked",
                  "started_service_change_unavailable"} or code.endswith("_required"):
        category, status_code = ErrorCategory.DOMAIN_BLOCKED, 409
    elif "conflict" in code or code == "stale_preview":
        category, status_code = ErrorCategory.CONFLICT, 409
    else:
        category, status_code = ErrorCategory.VALIDATION, 422
    raise _http_error(
        status_code,
        TypedError(category, code, message, correlation_id),
    ) from error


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
