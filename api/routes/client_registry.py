"""Case-centered client registry query and owner-routed mutations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Header, Path, Query, Request, Response
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError
from pymysql.err import OperationalError, ProgrammingError

from api.dependencies.admin_auth import (
    admin_actor_context,
    require_registry_reader,
    require_registry_writer,
)
from api.dependencies.client_profile import get_client_profile_application
from api.dependencies.client_registry import (
    get_beclass_correction_workflow,
    get_client_registry_query_application,
    get_client_registry_roster_export_application,
)
from api.dependencies.order_terms import get_order_terms_application
from api.error_contracts import internal_query_error, query_correlation_id, typed_http_error
from api.schemas.accounting_pricing import HistoricalRepricingPlanView
from api.schemas.base import BaseResponse
from api.routes.registry_deletion import case_router as _case_deletion_router
from api.schemas.client_registry import (
    ApprovedPendingCaseCitizensPageView,
    BeClassCorrectionApplyRequest,
    BeClassCorrectionPreviewRequest,
    ClientRegistryChangeHistoryItemView,
    ClientProfileAdminApplyRequest,
    ClientProfileAdminPreviewRequest,
    ClientRegistryDetailView,
    ClientRegistryPageView,
    ClientRegistryFilterOptionsView,
    RegistryMutationPreviewView,
    RegistryMutationReceiptView,
)
from api.schemas.order_terms import OrderTermsQueryView
from domains.case_import.registration_details import mask_beclass_values
from domains.case_import.beclass_correction import BECLASS_CORRECTION_FIELDS, BeClassCorrectionError
from domains.case_import.beclass_correction import VALID_MULTI_BIRTH_COUNTS
from domains.clients.profile import (
    ClientProfileValidationError,
    VALID_CITIZEN_DISTRICTS,
    VALID_DELIVERY_TYPES,
    VALID_GENDERS,
    VALID_RESIDENCE_TYPES,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal, has_required_capability
from subsystems.case_import.beclass_correction_workflow import (
    BeClassBirthCountCorrectionMode,
    BeClassCorrectionBlocked,
    BeClassCorrectionConflict,
    BeClassCorrectionNotFound,
    BeClassCorrectionWorkflow,
)
from subsystems.client_finance.pricing_configuration import PricingConflict
from subsystems.client_profile.application import ClientProfileApplication
from subsystems.client_profile.contracts import (
    ClientProfileNotFoundError,
    ClientProfileRequestConflictError,
    ClientProfileStaleError,
)
from subsystems.client_profile.registry_query import (
    ClientRegistryContractError,
    ClientRegistryDetail,
    ClientRegistryNotFound,
    ClientRegistryQueryApplication,
)
from subsystems.client_profile.registry_filters import RegistryFilterField, parse_column_filters
from subsystems.client_profile.client_roster_export import (
    ClientRegistryRosterExportApplication,
    XLSX_MEDIA_TYPE,
)


class _RegistryRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        async def safe_validation(request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise typed_http_error(422, "validation", "client_registry_input_invalid",
                    "客戶名冊欄位未通過驗證。", uuid4().hex) from None
        return safe_validation


router = APIRouter(prefix="/api/v1/admin/registries/clients", tags=["Client Registry"], route_class=_RegistryRoute)

router.include_router(_case_deletion_router)

_FIELD_OPTIONS = {
    "client_profile": {
        "gender": ("女", "男"),
        "district": ("東區", "北區", "香山"),
        "residence_type": ("電梯大樓", "公寓", "透天", "其他"),
        "delivery_type": ("自然產", "剖腹產", "未定"),
    },
    "client_beclass": {
        "multi_birth_count": ("單胞胎", "雙胞胎"),
    },
}
assert set(_FIELD_OPTIONS["client_profile"]["gender"]) == VALID_GENDERS
assert set(_FIELD_OPTIONS["client_profile"]["district"]) == VALID_CITIZEN_DISTRICTS
assert set(_FIELD_OPTIONS["client_profile"]["residence_type"]) == VALID_RESIDENCE_TYPES
assert set(_FIELD_OPTIONS["client_profile"]["delivery_type"]) == VALID_DELIVERY_TYPES
assert set(_FIELD_OPTIONS["client_beclass"]["multi_birth_count"]) == VALID_MULTI_BIRTH_COUNTS


@router.get("", response_model=BaseResponse[ClientRegistryPageView])
def list_client_registry(
    request: Request,
    response: Response,
    query: str | None = Query(default=None, max_length=100),
    multi_birth_count: Literal["單胞胎", "雙胞胎"] | None = Query(default=None),
    order_status: str | None = Query(default=None, min_length=1, max_length=50),
    requires_cooking: bool | None = Query(default=None),
    sort_by: Literal["case_no", "customer_name", "service_days", "expected_start_date"] | None = Query(default=None),
    sort_order: Literal["asc", "desc"] | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    after: str | None = Query(default=None, min_length=1, max_length=50),
    offset: int = Query(default=0, ge=0),
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: ClientRegistryQueryApplication = Depends(get_client_registry_query_application),
    column_filters: Annotated[str | None, Query(max_length=16000)] = None,
):
    del principal
    try:
        result = application.list(
            query=query,
            multi_birth_count=multi_birth_count,
            order_status=order_status,
            requires_cooking=requires_cooking,
            sort_by=sort_by,
            sort_order=sort_order,
            limit=limit,
            after=after,
            offset=offset,
            column_filters=parse_column_filters(column_filters),
        )
        response.headers["Cache-Control"] = "no-store"
        return BaseResponse(
            data=ClientRegistryPageView.model_validate(result, from_attributes=True),
            message="成功取得客戶名冊",
        )
    except (ValueError, ClientRegistryContractError) as error:
        raise _registry_error(error, uuid4().hex) from error
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error(
            "client_registry_query_internal_error",
            "客戶名冊查詢失敗。",
            query_correlation_id(request),
        ) from error


@router.get("/filter-options", response_model=BaseResponse[ClientRegistryFilterOptionsView])
def client_registry_filter_options(
    request: Request,
    field: RegistryFilterField,
    search: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: ClientRegistryQueryApplication = Depends(get_client_registry_query_application),
):
    del principal
    correlation = query_correlation_id(request)
    try:
        result = application.filter_options(field=field, search=search, limit=limit, offset=offset)
        return BaseResponse(data=ClientRegistryFilterOptionsView.model_validate(result, from_attributes=True), message="成功取得篩選選項")
    except (ValueError, ClientRegistryContractError) as error:
        raise _registry_error(error, correlation) from error
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error("client_registry_query_internal_error", "篩選選項載入失敗。", correlation) from error


@router.get(
    "/export/roster",
    response_class=Response,
    responses={200: {"content": {XLSX_MEDIA_TYPE: {}}}},
)
def export_client_registry_roster(
    request: Request,
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: ClientRegistryRosterExportApplication = Depends(get_client_registry_roster_export_application),
):
    del principal
    correlation = query_correlation_id(request)
    try:
        content = application.export()
        return Response(
            content=content,
            media_type=XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": 'attachment; filename="client-roster.xlsx"',
                "Cache-Control": "no-store",
            },
        )
    except Exception as error:
        raise internal_query_error(
            "client_registry_roster_export_internal_error",
            "客戶名冊匯出失敗。",
            correlation,
        ) from error


@router.get(
    "/{case_no}/change-history",
    response_model=BaseResponse[tuple[ClientRegistryChangeHistoryItemView, ...]],
)
def get_client_registry_change_history(
    request: Request,
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: ClientRegistryQueryApplication = Depends(get_client_registry_query_application),
):
    del principal
    correlation = query_correlation_id(request)
    try:
        history = application.history(case_no)
        return BaseResponse(
            data=tuple(
                ClientRegistryChangeHistoryItemView.model_validate(item, from_attributes=True)
                for item in history
            ),
            message="成功取得案件變更歷程",
        )
    except (ValueError, ClientRegistryContractError) as error:
        raise _registry_error(error, correlation) from error
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error(
            "client_registry_history_internal_error",
            "案件變更歷程查詢失敗。",
            correlation,
        ) from error


@router.get("/approved-pending-case", response_model=BaseResponse[ApprovedPendingCaseCitizensPageView])
def list_approved_pending_case_citizens(
    request: Request,
    query: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: ClientRegistryQueryApplication = Depends(get_client_registry_query_application),
):
    del principal
    correlation = query_correlation_id(request)
    try:
        result = application.approved_pending_case_citizens(query=query, limit=limit, offset=offset)
        return BaseResponse(
            data=ApprovedPendingCaseCitizensPageView.model_validate(result),
            message="成功取得已核准待建案市民清單",
        )
    except (ValueError, ClientRegistryContractError) as error:
        raise _registry_error(error, correlation) from error
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error(
            "client_registry_query_internal_error",
            "已核准待建案市民查詢失敗。",
            correlation,
        ) from error


@router.get("/{case_no}", response_model=BaseResponse[ClientRegistryDetailView])
def get_client_registry(
    request: Request,
    response: Response,
    case_no: str = Path(..., min_length=1, max_length=50),
    include_refund_account: bool = True,
    principal: AdminPrincipal = Depends(require_registry_reader),
    application: ClientRegistryQueryApplication = Depends(get_client_registry_query_application),
    order_terms=Depends(get_order_terms_application),
):
    full_account = bool(include_refund_account)
    correlation = query_correlation_id(request)
    try:
        detail = application.query(case_no, include_refund_account=full_account)
        response.headers["Cache-Control"] = "no-store"
        client_capabilities = _field_capabilities(detail.client.values, "client_profile", True)
        if str(detail.client.values.get("identity_status") or "").strip() == "非市民":
            client_capabilities["district"] = {
                "owner": "client_profile",
                "editable": False,
                "reason": "non_citizen_not_applicable",
                "options": _FIELD_OPTIONS["client_profile"]["district"],
            }
        if detail.identity_change_available and has_required_capability(principal, "data_browser.write"):
            client_capabilities["identity_status"] = {
                "owner": "client_profile", "editable": True, "reason": None,
                "options": ["補助市民" if detail.client.values.get("identity_status") == "一般市民" else "一般市民"],
            }
        payload = {
            "case_no": detail.case_no,
            "import_field_issues": [issue.as_dict() for issue in detail.import_field_issues],
            "order_dates": detail.order_dates,
            "service_type": detail.service_type,
            "client": {
                "client_id": detail.client.client_id,
                "version": detail.client.version,
                "values": detail.client.values,
                "field_capabilities": client_capabilities,
            },
            "beclass": {
                "status": detail.beclass.status,
                "record_id": detail.beclass.record_id,
                "source_kind": detail.beclass.source_kind,
                "birth_count_correction_mode": detail.beclass.birth_count_correction_mode,
                "version": detail.beclass.version,
                "full_refund_account_visible": full_account,
                "values": detail.beclass.values,
                "field_capabilities": _beclass_field_capabilities(detail),
            },
            "order_information": {
                "status": detail.order_information.status,
                "values": detail.order_information.values,
                "field_issues": detail.order_information.field_issues,
            },
            "finance": {
                "status": detail.finance.status,
                "code": detail.finance.code,
                "values": detail.finance.values,
            },
            "order_terms": _order_terms_section(order_terms, case_no),
        }
        return BaseResponse(
            data=ClientRegistryDetailView.model_validate(payload, from_attributes=True),
            message="成功取得案件客戶名冊",
        )
    except ClientRegistryNotFound as error:
        raise typed_http_error(404, "not_found", "client_registry_not_found", "查無案件客戶資料。", correlation) from error
    except (ValueError, ClientRegistryContractError) as error:
        raise _registry_error(error, correlation) from error
    except (OperationalError, ProgrammingError) as error:
        raise internal_query_error("client_registry_query_internal_error", "客戶名冊查詢失敗。", correlation) from error


@router.post("/{case_no}/profile/preview", response_model=BaseResponse[RegistryMutationPreviewView])
def preview_client_profile(
    request: Request,
    body: ClientProfileAdminPreviewRequest,
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_registry_writer),
    application: ClientProfileApplication = Depends(get_client_profile_application),
):
    del principal
    correlation = query_correlation_id(request)
    try:
        preview = application.preview_admin(
            case_no,
            body.changes.model_dump(exclude_unset=True),
            ExpectedVersion(body.expected_version),
        )
        return BaseResponse(data=RegistryMutationPreviewView(
            owner="client_profile",
            aggregate_identity=case_no,
            current_version=preview.current_version,
            before=mask_beclass_values(preview.before),
            after=dict(preview.requested),
            preview_fingerprint=preview.preview_fingerprint.value,
            identity_pricing_impact=preview.identity_pricing_impact,
            candidate_recontact_required=preview.candidate_recontact_required,
        ), message="成功產生客戶主檔變更預覽")
    except Exception as error:
        _raise_owner_error(error, correlation, "客戶主檔變更無法預覽。")


@router.post("/{case_no}/profile/apply", response_model=BaseResponse[RegistryMutationReceiptView])
def apply_client_profile(
    body: ClientProfileAdminApplyRequest,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_registry_writer),
    application: ClientProfileApplication = Depends(get_client_profile_application),
):
    try:
        receipt = application.apply_admin(
            case_no,
            body.changes.model_dump(exclude_unset=True),
            ExpectedVersion(body.expected_version),
            admin_actor_context(principal),
            body.reason,
            PreviewFingerprint(body.preview_fingerprint),
            IdempotencyKey(idempotency_key),
            CorrelationId(correlation_id),
        )
        return BaseResponse(data=RegistryMutationReceiptView(
            owner="client_profile",
            aggregate_identity=receipt.case_no,
            resulting_version=receipt.resulting_version,
            changed_fields=receipt.changed_fields,
            preview_fingerprint=receipt.preview_fingerprint.value,
            idempotency_key=receipt.idempotency_key,
            replayed=receipt.replayed,
            readback=dict(receipt.readback.values),
            matching_plan_synces=receipt.matching_plan_synces,
        ), message="客戶主檔已更新")
    except Exception as error:
        _raise_owner_error(error, correlation_id, "客戶主檔更新失敗。")


@router.post("/{case_no}/beclass/preview", response_model=BaseResponse[RegistryMutationPreviewView])
def preview_beclass_correction(
    request: Request,
    body: BeClassCorrectionPreviewRequest,
    case_no: str = Path(..., min_length=1, max_length=50),
    principal: AdminPrincipal = Depends(require_registry_writer),
    workflow: BeClassCorrectionWorkflow = Depends(get_beclass_correction_workflow),
):
    del principal
    correlation = query_correlation_id(request)
    try:
        preview = workflow.preview(
            case_no,
            body.changes.model_dump(exclude_unset=True),
            ExpectedVersion(body.expected_version),
        )
        return BaseResponse(data=RegistryMutationPreviewView(
            owner="client_beclass",
            aggregate_identity=case_no,
            current_version=preview.current_version,
            before=mask_beclass_values(preview.before),
            after=mask_beclass_values(preview.after),
            preview_fingerprint=preview.preview_fingerprint.value,
            historical_impact=HistoricalRepricingPlanView.model_validate(preview.historical_pricing.impact)
            if preview.historical_pricing is not None else None,
        ), message="成功產生 BeClass 修正預覽")
    except Exception as error:
        _raise_owner_error(error, correlation, "BeClass 修正無法預覽。")


@router.post("/{case_no}/beclass/apply", response_model=BaseResponse[RegistryMutationReceiptView])
def apply_beclass_correction(
    body: BeClassCorrectionApplyRequest,
    case_no: str = Path(..., min_length=1, max_length=50),
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=191)] = ...,
    correlation_id: Annotated[str, Header(alias="X-Correlation-ID", min_length=1, max_length=191)] = ...,
    principal: AdminPrincipal = Depends(require_registry_writer),
    workflow: BeClassCorrectionWorkflow = Depends(get_beclass_correction_workflow),
):
    try:
        receipt = workflow.apply(
            case_no,
            body.changes.model_dump(exclude_unset=True),
            ExpectedVersion(body.expected_version),
            PreviewFingerprint(body.preview_fingerprint),
            IdempotencyKey(idempotency_key),
            admin_actor_context(principal),
            body.reason,
            CorrelationId(correlation_id),
        )
        return BaseResponse(data=RegistryMutationReceiptView(
            owner="client_beclass",
            aggregate_identity=receipt.case_no,
            resulting_version=receipt.resulting_version,
            changed_fields=receipt.changed_fields,
            preview_fingerprint=receipt.preview_fingerprint.value,
            idempotency_key=receipt.idempotency_key.value,
            replayed=receipt.replayed,
            readback=mask_beclass_values({
                field: value for field, value in receipt.readback.effective.items()
                if field in BECLASS_CORRECTION_FIELDS
            }),
            accounting_pending=receipt.accounting_pending,
        ), message="BeClass 有效資料已修正，部分帳務待核對" if receipt.accounting_pending else "BeClass 有效資料已修正")
    except Exception as error:
        _raise_owner_error(error, correlation_id, "BeClass 修正失敗。")


def _order_terms_section(application, case_no: str) -> dict[str, Any]:
    try:
        facts = application.query_registry(case_no)
    except ValueError as error:
        code = str(error)
        return {
            "status": "not_found" if code == "order_not_found" else "not_ready",
            "code": code,
            "data": None,
            "field_capabilities": {},
        }
    return {
        "status": "ready",
        "code": None,
        "data": OrderTermsQueryView.model_validate({
            "case_no": facts.order.case_no,
            "order_version": facts.order.version,
            "scheduling_version": facts.scheduling_version,
            "scheduling_generation": facts.scheduling_generation,
            "client_finance_version": facts.client_finance_version,
            "payroll_version": facts.payroll_version,
            "service_data_locked": facts.order.service_data_locked,
            "floor_fee_correction_available": facts.order.service_data_locked or facts.order.historical_service_completed,
            "historical_terms_correction_available": facts.order.historical_terms_correction_available,
            "historical_accounting_pending": facts.historical_accounting_pending,
            "terms": facts.order.terms.canonical_payload(),
        }),
        "field_capabilities": _field_capabilities(
            facts.order.terms.canonical_payload(), "order_terms",
            not facts.order.service_data_locked or facts.order.historical_terms_correction_available,
            "order_terms_locked" if facts.order.service_data_locked and not facts.order.historical_terms_correction_available else None,
        ),
    }


def _field_capabilities(
    values: Mapping[str, Any],
    owner: str,
    editable: bool,
    reason: str | None = None,
) -> dict[str, dict[str, Any]]:
    return {
        str(field): {
            "owner": owner,
            "editable": editable and field not in _readonly_fields(owner),
            "reason": "read_only_source" if field in _readonly_fields(owner) else reason,
            "options": _FIELD_OPTIONS.get(owner, {}).get(str(field)),
        }
        for field in values
    }


def _readonly_fields(owner):
    return {"identity_status", "baby_info"} if owner == "client_profile" else {"refund_account_status"}


def _beclass_field_capabilities(detail: ClientRegistryDetail) -> dict[str, dict[str, Any]]:
    ready = detail.beclass.status == "ready"
    capabilities = _field_capabilities(
        detail.beclass.values or {},
        "client_beclass",
        ready,
        None if ready else f"beclass_{detail.beclass.status}",
    )
    if (
        detail.beclass.birth_count_correction_mode is BeClassBirthCountCorrectionMode.LOCKED
        and "multi_birth_count" in capabilities
    ):
        capabilities["multi_birth_count"] = {
            **capabilities["multi_birth_count"],
            "editable": False,
            "reason": "multi_birth_count_locked_after_service_start",
        }
    return capabilities


def _registry_error(error: Exception, correlation: str) -> HTTPException:
    return typed_http_error(422, "validation", str(error) or "client_registry_invalid", "客戶名冊資料未通過驗證。", correlation)


def _raise_owner_error(error: Exception, correlation: str, message: str) -> None:
    code = str(error) or "registry_mutation_failed"
    if code == "profile_identity_change_unavailable":
        message = "只有尚未開始服務且符合身分轉換規則的案件可修改補助身分。"
    elif code == "profile_identity_segmented_plans_require_update":
        message = "本案已設定分段計價服務方案，目前不可直接轉換身分。請先至 Step 1「確認客戶與服務需求」核對服務方案，確認適用的計價調整方式。"
    elif code == "profile_identity_bound_subsidy_policy_required":
        message = "本案缺少適用的補助市民計價政策，無法變更身分。"
    elif code in {"case_pricing_settled_subsidy_correction_required", "profile_identity_settled_financial_history"}:
        message = "本案已有核銷或薪資支付紀錄，無法直接修改補助身分。"
    elif code.startswith("beclass_birth_date_invalid"):
        message = "出生日期格式不正確，請輸入 YYYY-MM-DD。"
    elif code.startswith("beclass_birth_date_in_future"):
        message = "出生日期不可晚於今日。"
    if isinstance(error, (ClientProfileNotFoundError, BeClassCorrectionNotFound)):
        status, category = 404, "not_found"
    elif isinstance(error, (ClientProfileStaleError, ClientProfileRequestConflictError, BeClassCorrectionConflict, BeClassCorrectionBlocked, PricingConflict)) or "stale" in code or "idempotency" in code or "collision" in code:
        status = 409
        category = "idempotency_mismatch" if "idempotency" in code else "conflict"
    elif isinstance(error, (ClientProfileValidationError, BeClassCorrectionError, ValueError)):
        status, category = 422, "validation"
    elif isinstance(error, HTTPException):
        raise error
    else:
        raise internal_query_error("registry_mutation_internal_error", message, correlation) from error
    raise typed_http_error(status, category, code, message, correlation) from error


__all__ = ["router"]
