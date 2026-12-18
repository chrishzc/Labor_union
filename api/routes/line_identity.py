"""
File: line_identity.py
Description: 提供 canonical LIFF flow、身分綁定、登記、review 與同源工作區互動預覽端點。
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AnyHttpUrl
from pymysql import MySQLError

from api.dependencies.admin_auth import (
    admin_actor_context,
    require_line_identity_reader,
    require_line_identity_reviewer,
)
from api.dependencies.line_identity import (
    get_liff_token_verifier,
    get_line_identity_application,
    get_line_admin_identity_application,
    get_line_identity_review_application,
    get_line_identity_management_application,
)
from api.dependencies.line_runtime import publish_line_wakeup_best_effort
from api.error_contracts import typed_http_error
from api.schemas.base import BaseResponse
from api.schemas.line_identity import (
    AdminIdentityBindingApplyRequest,
    AdminIdentityBindingRequest,
    CanonicalLineReviewDecisionPreviewRequest,
    CanonicalLineReviewDecisionPreviewResponse,
    CanonicalLineReviewDecisionRequest,
    CanonicalLineReviewNumberedPageResponse,
    CanonicalLineReviewPageResponse,
    CanonicalLineReviewResponse,
    CanonicalLineReviewSummaryResponse,
    CustomerIdentityApplyRequest,
    CustomerIdentityRequest,
    LineIdentityApplyResponse,
    LineIdentityBindingResultRequest,
    LineIdentityBindingResultResponse,
    LineIdentityCandidateResponse,
    LineIdentityFlowOpenRequest,
    LineIdentityFlowOpenResponse,
    LineIdentityFlowValidationRequest,
    LineIdentityFlowValidationResponse,
    LineIdentityPreviewResponse,
    LineIdentityReviewStatusRequest,
    LineIdentityReviewStatusResponse,
    LineIdentityRuntimeConfigResponse,
    ProvisionalRegistrationRequest,
    ProvisionalRegistrationPreviewRequest,
    ProvisionalRegistrationPreviewResponse,
    ProvisionalRegistrationResponse,
    StaffIdentityApplyRequest,
    StaffIdentityRequest,
)
from domains.case_import.provisional_registration import (
    ProvisionalRegistrationDomainError,
    ProvisionalRegistrationIntent,
)
from api.schemas.line_identity_management import LineIdentityBindingActionRequest
from domains.line.identities import LineIdentityFlowId, LineReviewRequestId, LineUserId
from domains.line.identity_binding import LineBindingSubjectType
from domains.line.identity_flow import LineIdentityFlowPurpose
from domains.line.review import LineReviewDecision, LineReviewStatus, LineReviewType
from infrastructure.line.liff_token_verifier import (
    InvalidLiffTokenError,
    LiffVerificationUnavailableError,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.line.identity_application import (
    LineIdentityApplication,
    LineIdentityAuthenticationError,
    LineCustomerRebindBlockedError,
    LineIdentityConflictError,
    LineIdentityNotFoundError,
)
from subsystems.line.identity_contracts import (
    AdminCredentialProof,
    CustomerIdentityProof,
    StaffIdentityProof,
)
from subsystems.line.identity_review_application import (
    LineReviewDataConflictError,
    LineReviewNotFoundError,
)
from subsystems.line.review_contracts import (
    DecideLineReviewCommand,
    LineReviewListQuery,
    PreviewLineReviewDecisionCommand,
)
from subsystems.case_import.provisional_registration_types import (
    ProvisionalRegistrationConflictError,
)
from infrastructure.mysql.provisional_registration_repository import (
    ProvisionalRegistrationStorageError,
)

public_router = APIRouter(prefix="/api/v1/line/identity", tags=["LINE Identity"])
review_router = APIRouter(
    prefix="/api/v1/line/identity/reviews",
    tags=["LINE Identity Reviews"],
)
page_router = APIRouter(tags=["LINE Identity"])
_IDENTITY_PAGE = Path(__file__).resolve().parents[2] / "line" / "static" / "identity.html"
_GATEWAY_PAGE = Path(__file__).resolve().parents[2] / "line" / "static" / "gateway.html"
_BIND_PAGE = Path(__file__).resolve().parents[2] / "line" / "static" / "bind.html"
_IDENTITY_REVIEW_SCRIPT = _IDENTITY_PAGE.with_name("identity_review_status.js")
_IDENTITY_REVIEW_SCRIPT_TAG = '<script src="/static/identity_review_status.js"></script>'
_REGISTRATION_PAGE = Path(__file__).resolve().parents[2] / "line" / "static" / "register.html"
_STAFF_ORDERS_PAGE = Path(__file__).resolve().parents[2] / "line" / "static" / "staff_order_search.html"
_STAFF_SCHEDULE_PAGE = Path(__file__).resolve().parents[2] / "line" / "static" / "staff_schedule.html"
_STAFF_PAYOUT_PAGE = Path(__file__).resolve().parents[2] / "line" / "static" / "staff_payout.html"
_STAFF_PROFILE_UPDATE_PAGE = Path(__file__).resolve().parents[2] / "line" / "static" / "staff_profile_update.html"
_STAFF_WEB_PROFILE_PAGE = _STAFF_PROFILE_UPDATE_PAGE.with_name("staff_web_profile.html")


_NO_CACHE_HEADERS = {"Cache-Control": "no-cache, no-store, must-revalidate"}
_LIFF_BEARER = HTTPBearer(auto_error=False)


def _identity_binding_page(path: Path) -> HTMLResponse:
    html = path.read_text(encoding="utf-8")
    script = _IDENTITY_REVIEW_SCRIPT.read_text(encoding="utf-8")
    return HTMLResponse(
        html.replace(_IDENTITY_REVIEW_SCRIPT_TAG, f"<script>\n{script}\n</script>", 1),
        headers=_NO_CACHE_HEADERS,
    )


@page_router.get("/line-identity/", include_in_schema=False)
@page_router.get("/line-identity")
def identity_page():
    return _identity_binding_page(_IDENTITY_PAGE)


@page_router.get("/line-gateway")
def gateway_page():
    return FileResponse(_GATEWAY_PAGE, headers=_NO_CACHE_HEADERS)


@page_router.get("/line-bind")
def bind_page():
    return _identity_binding_page(_BIND_PAGE)


@page_router.get("/line-registration")
def registration_page():
    return FileResponse(_REGISTRATION_PAGE, headers=_NO_CACHE_HEADERS)


@page_router.get("/line-non-citizen-registration")
def non_citizen_registration_page():
    html = _REGISTRATION_PAGE.read_text(encoding="utf-8").replace(
        "<body>", '<body data-registration-kind="non_citizen">', 1
    )
    return HTMLResponse(html, headers=_NO_CACHE_HEADERS)


@public_router.get("/studio-preview/gateway", include_in_schema=False)
def studio_preview_gateway_page():
    """Serve read-only gateway HTML under /api/ for same-origin studio iframe preview."""
    return gateway_page()


@public_router.get("/studio-preview/non-citizen-registration", include_in_schema=False)
def studio_preview_non_citizen_registration_page():
    """Serve read-only non-citizen HTML under /api/ for same-origin studio iframe preview."""
    return non_citizen_registration_page()


@public_router.get("/studio-preview/staff-schedule", include_in_schema=False)
def studio_preview_staff_schedule_page():
    """Serve staff schedule HTML under /api/ for same-origin admin read-only preview."""
    return staff_schedule_page()


@public_router.get("/studio-preview/staff-orders", include_in_schema=False)
def studio_preview_staff_orders_page():
    """Serve staff orders HTML under /api/ for same-origin admin read-only preview."""
    return staff_orders_page()


@public_router.get("/studio-preview/staff-payout", include_in_schema=False)
def studio_preview_staff_payout_page():
    """Serve staff payout HTML under /api/ for same-origin admin read-only preview."""
    return staff_payout_page()


@page_router.get("/line-staff-orders")
def staff_orders_page():
    return FileResponse(_STAFF_ORDERS_PAGE, headers=_NO_CACHE_HEADERS)


@page_router.get("/line-staff-schedule")
def staff_schedule_page():
    return FileResponse(_STAFF_SCHEDULE_PAGE, headers=_NO_CACHE_HEADERS)


@page_router.get("/line-staff-payout")
def staff_payout_page():
    return FileResponse(_STAFF_PAYOUT_PAGE, headers=_NO_CACHE_HEADERS)


@page_router.get("/line-staff-gateway", include_in_schema=False)
def staff_gateway_page():
    return FileResponse(_STAFF_PROFILE_UPDATE_PAGE.with_name("staff_gateway.html"), headers=_NO_CACHE_HEADERS)


@page_router.get("/line-staff-application", include_in_schema=False)
def staff_application_page():
    return FileResponse(_STAFF_PROFILE_UPDATE_PAGE.with_name("staff_application.html"), headers=_NO_CACHE_HEADERS)


@page_router.get("/line-staff-profile-update")
def staff_profile_update_page():
    return FileResponse(_STAFF_PROFILE_UPDATE_PAGE, headers=_NO_CACHE_HEADERS)


@page_router.get("/line-staff-web-profile", include_in_schema=False)
def staff_web_profile_page():
    return FileResponse(_STAFF_WEB_PROFILE_PAGE, headers=_NO_CACHE_HEADERS)


@public_router.get(
    "/runtime-config",
    response_model=BaseResponse[LineIdentityRuntimeConfigResponse],
)
def identity_runtime_config():
    liff_id = os.getenv("LINE_LIFF_ID", "").strip()
    if not liff_id or liff_id == "your_liff_id_here":
        raise HTTPException(status_code=503, detail="LIFF 尚未完成設定")
    def optional_liff_id(key: str) -> str | None:
        value = os.getenv(key, "").strip()
        return value if value and value != "your_liff_id_here" else None

    return BaseResponse(
        data=LineIdentityRuntimeConfigResponse(
            liff_id=liff_id,
            public_base_url=_safe_line_public_base_url(),
            staff_schedule_liff_id=optional_liff_id("LINE_STAFF_SCHEDULE_LIFF_ID"),
            staff_entry_liff_id=optional_liff_id("LINE_STAFF_ENTRY_LIFF_ID"),
            staff_application_liff_id=optional_liff_id("LINE_STAFF_APPLICATION_LIFF_ID"),
            liff_chat_messages=_load_liff_chat_messages(),
        )
    )


def _load_liff_chat_messages() -> dict[str, str]:
    import json
    from pymysql import Error as PyMySQLError
    from domains.line.configuration import LineConfigurationKind
    from shared_kernel.identities import ActorContext
    from subsystems.line.capabilities import LineCapability
    from subsystems.line.configuration_store import read_raw_config
    from subsystems.line.liff_chat_messages import (
        LIFF_CHAT_MESSAGE_DEFAULTS,
        resolve_liff_chat_messages,
    )

    actor = ActorContext("liff-runtime", (LineCapability.CONFIG_READ.value,))
    try:
        from api.dependencies.line_runtime import get_line_configuration_application

        snapshot = get_line_configuration_application().get(
            LineConfigurationKind.MESSAGE_TEMPLATES, actor
        )
        if snapshot.revision.value == 0 and snapshot.definition_json == "{}":
            definition = read_raw_config("message_templates")
        else:
            definition = json.loads(snapshot.definition_json)
        return resolve_liff_chat_messages(definition)
    except (PyMySQLError, OSError, RuntimeError, ValueError, KeyError):
        try:
            return resolve_liff_chat_messages(read_raw_config("message_templates"))
        except (OSError, RuntimeError, ValueError, KeyError):
            return dict(LIFF_CHAT_MESSAGE_DEFAULTS)


def _safe_line_public_base_url() -> str | None:
    value = (
        os.getenv("LINE_PUBLIC_BASE_URL", "").strip()
        or os.getenv("BASE_URL", "").strip()
    ).rstrip("/")
    if not value:
        return None
    try:
        AnyHttpUrl(value)
        parsed = urlsplit(value)
    except ValueError:
        return None
    is_loopback_http = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    if (
        (parsed.scheme != "https" and not is_loopback_http)
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        return None
    return value


@public_router.post(
    "/flow/open",
    response_model=BaseResponse[LineIdentityFlowOpenResponse],
)
def open_identity_flow(payload: LineIdentityFlowOpenRequest):
    line_user_id = _verified_line_user_id(payload)
    purpose = LineIdentityFlowPurpose(payload.purpose)
    result = _translate_identity_errors(
        get_line_identity_application().open_flow,
        purpose,
        line_user_id,
        IdempotencyKey(payload.idempotency_key),
        _correlation_id("flow-open"),
    )
    return BaseResponse(
        data=LineIdentityFlowOpenResponse(
            flow_id=result.flow_id.value,
            purpose=result.purpose.value,
            expires_at=result.expires_at,
        )
    )


@public_router.post(
    "/flow/validate",
    response_model=BaseResponse[LineIdentityFlowValidationResponse],
)
def validate_identity_flow(payload: LineIdentityFlowValidationRequest):
    line_user_id = _verified_line_user_id(payload)
    snapshot = _translate_identity_errors(
        get_line_identity_application().validate_flow,
        LineIdentityFlowId(payload.flow_id),
        LineIdentityFlowPurpose(payload.purpose),
        line_user_id,
    )
    return BaseResponse(
        data=LineIdentityFlowValidationResponse(
            status="active",
            expires_at=snapshot.expires_at,
        )
    )


@public_router.post(
    "/flow/binding-result",
    response_model=BaseResponse[LineIdentityBindingResultResponse],
)
def read_identity_binding_result(payload: LineIdentityBindingResultRequest):
    line_user_id = _verified_line_user_id(payload)
    result = get_line_identity_application().binding_result(
        LineIdentityFlowId(payload.flow_id),
        LineIdentityFlowPurpose(payload.purpose),
        line_user_id,
        payload.attempt_id,
    )
    status, receipt_identity = result or ("unconfirmed", None)
    return BaseResponse(data=LineIdentityBindingResultResponse(
        status=status, receipt_identity=receipt_identity,
    ))


@public_router.post(
    "/review/status",
    response_model=BaseResponse[LineIdentityReviewStatusResponse],
)
def read_own_identity_review_status(
    payload: LineIdentityReviewStatusRequest,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(_LIFF_BEARER),
):
    token = credentials.credentials.strip() if credentials is not None else ""
    line_user_id = _verify_liff_token(token)
    try:
        status = get_line_identity_review_application().latest_status_for_user(
            line_user_id, LineBindingSubjectType(payload.subject_type),
        )
    except MySQLError as error:
        raise typed_http_error(
            503,
            "unavailable",
            "line_identity_review_status_unavailable",
            "暫時無法查詢工會審核結果，請稍後再試。",
            _correlation_id("line-identity-review-status").value,
            retryable=True,
        ) from error
    response.headers.update(_NO_CACHE_HEADERS)
    return BaseResponse(data=LineIdentityReviewStatusResponse(
        status=status.value if status is not None else "none",
    ))


@public_router.post(
    "/customer/preview",
    response_model=BaseResponse[LineIdentityPreviewResponse],
)
def preview_customer(payload: CustomerIdentityRequest):
    line_user_id = _verified_line_user_id(payload)
    preview = _translate_identity_errors(
        get_line_identity_application().preview_customer,
        LineIdentityFlowId(payload.flow_id),
        line_user_id,
        CustomerIdentityProof(payload.name.strip(), payload.phone.strip()),
    )
    return BaseResponse(data=_preview_response(preview))


@public_router.post(
    "/customer/apply",
    response_model=BaseResponse[LineIdentityApplyResponse],
)
def apply_customer(payload: CustomerIdentityApplyRequest):
    line_user_id = _verified_line_user_id(payload)
    result = _translate_identity_errors(
        get_line_identity_application().apply_customer,
        LineIdentityFlowId(payload.flow_id),
        line_user_id,
        CustomerIdentityProof(payload.name.strip(), payload.phone.strip()),
        ExpectedVersion(payload.expected_version),
        PreviewFingerprint(payload.preview_fingerprint),
        _correlation_id("customer"),
        payload.attempt_id,
        binding_attempt=payload.attempt_id is not None,
    )
    publish_line_wakeup_best_effort()
    return BaseResponse(data=_apply_response(result, payload.preview_fingerprint))


@public_router.post(
    "/staff/preview",
    response_model=BaseResponse[LineIdentityPreviewResponse],
)
def preview_staff(payload: StaffIdentityRequest):
    line_user_id = _verified_line_user_id(payload)
    preview = _translate_identity_errors(
        get_line_identity_application().preview_staff,
        LineIdentityFlowId(payload.flow_id),
        line_user_id,
        StaffIdentityProof(payload.name.strip(), payload.identity_card.strip(), payload.birthday),
    )
    return BaseResponse(data=_preview_response(preview))


@public_router.post(
    "/staff/apply",
    response_model=BaseResponse[LineIdentityApplyResponse],
)
def apply_staff(payload: StaffIdentityApplyRequest):
    line_user_id = _verified_line_user_id(payload)
    result = _translate_identity_errors(
        get_line_identity_application().apply_staff,
        LineIdentityFlowId(payload.flow_id),
        line_user_id,
        StaffIdentityProof(payload.name.strip(), payload.identity_card.strip(), payload.birthday),
        ExpectedVersion(payload.expected_version),
        PreviewFingerprint(payload.preview_fingerprint),
        _correlation_id("staff"),
        payload.attempt_id,
        binding_attempt=payload.attempt_id is not None,
    )
    publish_line_wakeup_best_effort()
    return BaseResponse(data=_apply_response(result, payload.preview_fingerprint))


@public_router.post(
    "/admin/preview",
    response_model=BaseResponse[LineIdentityPreviewResponse],
)
def preview_admin(payload: AdminIdentityBindingRequest):
    line_user_id = _verified_line_user_id(payload)
    preview = _translate_identity_errors(
        get_line_admin_identity_application().preview_admin,
        LineIdentityFlowId(payload.flow_id),
        line_user_id,
        AdminCredentialProof(payload.username.strip(), payload.password.get_secret_value()),
    )
    return BaseResponse(data=_preview_response(preview))


@public_router.post(
    "/admin/apply",
    response_model=BaseResponse[LineIdentityApplyResponse],
)
def apply_admin(payload: AdminIdentityBindingApplyRequest):
    line_user_id = _verified_line_user_id(payload)
    result = _translate_identity_errors(
        get_line_admin_identity_application().apply_admin,
        LineIdentityFlowId(payload.flow_id),
        line_user_id,
        AdminCredentialProof(payload.username.strip(), payload.password.get_secret_value()),
        ExpectedVersion(payload.expected_version),
        PreviewFingerprint(payload.preview_fingerprint),
        _correlation_id("admin"),
        payload.attempt_id,
        binding_attempt=payload.attempt_id is not None,
    )
    publish_line_wakeup_best_effort()
    return BaseResponse(data=_apply_response(result, payload.preview_fingerprint))


def preview_provisional_registration(
    payload: ProvisionalRegistrationPreviewRequest,
    application: LineIdentityApplication = Depends(get_line_identity_application),
):
    line_user_id = _verified_line_user_id(payload)
    preview = _translate_identity_errors(
        application.preview_registration,
        _registration_intent(payload, line_user_id),
        line_user_id,
        LineIdentityFlowId(payload.flow_id) if payload.flow_id else None,
    )
    return BaseResponse(
        data=ProvisionalRegistrationPreviewResponse(
            status=preview.status,
            expected_binding_version=preview.expected_binding_version.value,
            payload_fingerprint=preview.payload_fingerprint.value,
            preview_fingerprint=preview.preview_fingerprint.value,
        )
    )


def apply_provisional_registration(
    payload: ProvisionalRegistrationRequest,
    application: LineIdentityApplication = Depends(get_line_identity_application),
):
    line_user_id = _verified_line_user_id(payload)
    receipt, binding = _apply_combined_registration(application, payload, line_user_id)
    identity_status = binding.status.value
    if receipt.worker_wakeup_required:
        publish_line_wakeup_best_effort()
    return BaseResponse(data=_registration_response(receipt, identity_status))


def _apply_combined_registration(application, payload, line_user_id):
    try:
        return application.apply_registration(
            _registration_intent(payload, line_user_id),
            line_user_id,
            LineIdentityFlowId(payload.flow_id) if payload.flow_id else None,
            ExpectedVersion(payload.expected_binding_version),
            PreviewFingerprint(payload.preview_fingerprint),
            _correlation_id("registration"),
        )
    except ProvisionalRegistrationConflictError as error:
        raise _registration_http_error(
            409,
            "registration_conflict",
            "您目前已有一筆送出中的需求登記待處理；若需修改資料請聯絡工會專員。",
        ) from error
    except ProvisionalRegistrationDomainError as error:
        raise _registration_http_error(422, error.issue.value, str(error)) from error
    except ProvisionalRegistrationStorageError as error:
        raise _registration_http_error(503, str(error), "登記服務暫時無法使用") from error
    except (LineIdentityNotFoundError, LineIdentityConflictError) as error:
        raise _registration_http_error(409, "line_identity_conflict", str(error)) from error
    except RuntimeError as error:
        code = str(error)
        if code in {
            "customer_identity_binding_conflict",
            "line_identity_already_used_by_customer",
        }:
            raise _registration_http_error(
                409,
                code,
                "此客戶的 LINE 身分綁定已變更，請由管理端確認後再處理。",
            ) from error
        raise


def _registration_response(receipt, identity_status):
    return ProvisionalRegistrationResponse(
        registration_id=receipt.registration_id,
        case_no=receipt.case_no,
        client_id=receipt.client_id,
        beclass_record_id=receipt.beclass_record_id,
        client_name=receipt.client_name,
        replayed=receipt.replayed,
        identity_status=identity_status,
    )


@review_router.get(
    "",
    response_model=BaseResponse[CanonicalLineReviewPageResponse],
    dependencies=[Depends(require_line_identity_reader)],
)
def list_reviews(
    review_status: LineReviewStatus | None = LineReviewStatus.PENDING,
    review_type: LineReviewType | None = None,
    page_size: int = Query(default=25, ge=1, le=100),
    cursor: str | None = Query(default=None, min_length=1, max_length=191),
):
    query = LineReviewListQuery(
        statuses=(review_status,) if review_status else (),
        review_types=(review_type,) if review_type else (),
        page_size=page_size,
        cursor=cursor,
    )
    page = get_line_identity_review_application().list(query)
    return BaseResponse(
        data=CanonicalLineReviewPageResponse(
            items=[_review_response(item) for item in page.items],
            next_cursor=page.next_cursor,
        )
    )


@review_router.get(
    "/numbered",
    response_model=BaseResponse[CanonicalLineReviewNumberedPageResponse],
    dependencies=[Depends(require_line_identity_reader)],
)
def list_reviews_numbered(
    review_status: LineReviewStatus | None = LineReviewStatus.PENDING,
    review_type: LineReviewType | None = None,
    search: str = Query(default="", max_length=191),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
):
    query = LineReviewListQuery(
        statuses=(review_status,) if review_status else (),
        review_types=(review_type,) if review_type else (),
        search=search,
        page=page,
        page_size=page_size,
    )
    result = get_line_identity_review_application().list(query)
    contexts = _review_contexts(result.items)
    return BaseResponse(
        data=CanonicalLineReviewNumberedPageResponse(
            items=[_review_response(item, context=contexts.get((item.subject_type, item.subject_reference))) for item in result.items],
            page=result.page or page,
            page_size=result.page_size or page_size,
            total=result.total or 0,
        )
    )


@review_router.get(
    "/summary",
    response_model=BaseResponse[CanonicalLineReviewSummaryResponse],
    dependencies=[Depends(require_line_identity_reader)],
)
def review_summary():
    stale_hours = int(os.getenv("LINE_REVIEW_STALE_HOURS", "24"))
    summary = get_line_identity_review_application().summary(stale_hours)
    return BaseResponse(
        data=CanonicalLineReviewSummaryResponse(
            pending_total=summary.pending_total,
            staff_pending=summary.staff_pending,
            rebind_pending=summary.rebind_pending,
            processed_today=summary.processed_today,
            stale_pending=summary.stale_pending,
            stale_hours=summary.stale_hours,
        )
    )


@review_router.get(
    "/{request_id}",
    response_model=BaseResponse[CanonicalLineReviewResponse],
    dependencies=[Depends(require_line_identity_reader)],
)
def review_detail(request_id: int):
    try:
        snapshot = get_line_identity_review_application().get(LineReviewRequestId(request_id))
    except LineReviewNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    contexts = _review_contexts((snapshot,))
    return BaseResponse(data=_review_response(snapshot, context=contexts.get((snapshot.subject_type, snapshot.subject_reference))))


@review_router.post(
    "/{request_id}/{decision}/preview",
    response_model=BaseResponse[CanonicalLineReviewDecisionPreviewResponse],
)
def preview_review_decision(
    request_id: int,
    decision: LineReviewDecision,
    payload: CanonicalLineReviewDecisionPreviewRequest,
    principal: AdminPrincipal = Depends(require_line_identity_reviewer),
):
    command = PreviewLineReviewDecisionCommand(
        LineReviewRequestId(request_id),
        decision,
        ExpectedVersion(payload.expected_version),
        admin_actor_context(principal),
        payload.reason.strip(),
    )
    try:
        result = get_line_identity_review_application().preview(command)
    except LineReviewNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise _review_http_conflict("line_review_version_conflict", str(error)) from error
    candidate = result.candidate
    snapshot = result.snapshot
    return BaseResponse(
        data=CanonicalLineReviewDecisionPreviewResponse(
            request_id=snapshot.request_id.value,
            decision=decision.value,
            before_status=candidate.before_status.value,
            after_status=candidate.after_status.value,
            expected_version=candidate.expected_version.value,
            resulting_version=candidate.resulting_version.value,
            subject_type=snapshot.subject_type.value if snapshot.subject_type else None,
            subject_reference=snapshot.subject_reference,
            line_user_id=_canonical_line_user_id(
                snapshot.line_user_id.value if snapshot.line_user_id else ""
            ),
            preview_fingerprint=candidate.fingerprint.value,
        )
    )


# Kept cohesive so HTTP conflict mapping and the mutation audit describe one command.
@review_router.post(
    "/{request_id}/{decision}/apply",
    response_model=BaseResponse[CanonicalLineReviewResponse],
)
def decide_review(
    request_id: int,
    decision: LineReviewDecision,
    payload: CanonicalLineReviewDecisionRequest,
    request: Request,
    principal: AdminPrincipal = Depends(require_line_identity_reviewer),
):
    command = DecideLineReviewCommand(
        LineReviewRequestId(request_id),
        decision,
        ExpectedVersion(payload.expected_version),
        admin_actor_context(principal),
        payload.reason.strip(),
        PreviewFingerprint(payload.preview_fingerprint),
        IdempotencyKey(payload.idempotency_key),
        _correlation_id("review"),
    )
    try:
        result = get_line_identity_review_application().decide(command)
    except LineReviewNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except LineReviewDataConflictError as error:
        raise _review_http_conflict(error.code, str(error)) from error
    except ValueError as error:
        raise _review_http_conflict("line_review_version_conflict", str(error)) from error
    except RuntimeError as error:
        raise _review_http_conflict("line_review_data_conflict", str(error)) from error
    request.state.audit_action = f"line.identity.review.{decision.value}"
    request.state.audit_resource_type = "line_review_request"
    request.state.audit_resource_id = str(request_id)
    publish_line_wakeup_best_effort()
    return BaseResponse(
        data=_review_response(
            result.snapshot,
            outcome=result.outcome.value,
            receipt_identity=(
                f"line-review:{result.snapshot.request_id.value}:"
                f"{result.snapshot.status.value}"
            ),
        )
    )


@review_router.post("/{request_id}/delete", response_model=BaseResponse[None])
def delete_pending_review(
    request_id: int,
    payload: LineIdentityBindingActionRequest,
    principal: AdminPrincipal = Depends(require_line_identity_reviewer),
):
    try:
        get_line_identity_review_application().delete_pending(
            LineReviewRequestId(request_id), ExpectedVersion(payload.expected_version),
            admin_actor_context(principal), IdempotencyKey(payload.idempotency_key),
        )
    except LineReviewDataConflictError as error:
        raise _review_http_conflict(error.code, str(error)) from error
    except (ValueError, RuntimeError) as error:
        raise _review_http_conflict("line_review_version_conflict", "待審核申請已變更，請重新整理。") from error
    return BaseResponse(data=None)


@review_router.post("/{request_id}/{decision}", include_in_schema=False)
def retired_direct_review_decision(
    request_id: int,
    decision: LineReviewDecision,
    principal: AdminPrincipal = Depends(require_line_identity_reviewer),
):
    del request_id, decision, principal
    raise HTTPException(
        status_code=410,
        detail={
            "code": "line_review_preview_required",
            "message": "此審核入口已退役，請先預覽再套用。",
            "retryable": False,
        },
    )


from api.registration_contracts import registration_intent as _registration_intent


def _registration_http_error(status_code, code, message):
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "retryable": status_code >= 500},
    )


def _review_http_conflict(code, message):
    return HTTPException(
        status_code=409,
        detail={"code": code, "message": message, "retryable": False},
    )


def _verified_line_user_id(payload) -> LineUserId:
    token = payload.line_id_token.strip()
    if token:
        return _verify_liff_token(token)
    if _development_identity_fallback_enabled():
        fallback = payload.development_line_user_id.strip()
        if fallback:
            return LineUserId(fallback)
    return _verify_liff_token("")


def _verify_liff_token(token: str) -> LineUserId:
    if not token:
        raise typed_http_error(
            401,
            "forbidden",
            "liff_token_required",
            "缺少有效的 LINE 登入狀態，請重新從 LINE 開啟此頁。",
            _correlation_id("liff-token-required").value,
        )
    try:
        verifier = get_liff_token_verifier()
    except ValueError as error:
        raise typed_http_error(
            503,
            "unavailable",
            "liff_verification_not_configured",
            "LINE 身分驗證服務尚未完成設定。",
            _correlation_id("liff-verification-config").value,
        ) from error
    try:
        if len(token) > 4096:
            raise InvalidLiffTokenError("token exceeds maximum length")
        return verifier.verify(token).line_user_id
    except InvalidLiffTokenError as error:
        raise typed_http_error(
            401,
            "forbidden",
            "liff_token_invalid",
            "LINE 登入狀態已失效或與此 LIFF 不一致，請重新登入 LINE。",
            _correlation_id("liff-token-invalid").value,
        ) from error
    except LiffVerificationUnavailableError as error:
        raise typed_http_error(
            503,
            "unavailable",
            "liff_verification_unavailable",
            "LINE 身分驗證服務暫時無法連線，請稍後再試。",
            _correlation_id("liff-verification-unavailable").value,
            retryable=True,
        ) from error


def _development_identity_fallback_enabled() -> bool:
    app_env = os.getenv("APP_ENV", "development").strip().lower()
    required = os.getenv("LIFF_REQUIRE_ID_TOKEN", "true").strip().lower()
    return app_env in {"development", "dev", "local", "test"} and required in {
        "0",
        "false",
        "no",
        "off",
    }


def _translate_identity_errors(call, *arguments, binding_attempt=False):
    try:
        return call(*arguments)
    except ProvisionalRegistrationDomainError as error:
        raise _registration_http_error(422, error.issue.value, str(error)) from error
    except LineIdentityNotFoundError as error:
        raise typed_http_error(
            404,
            "not_found",
            "line_identity_match_not_found",
            str(error),
            _correlation_id("identity-match-not-found").value,
        ) from error
    except LineIdentityAuthenticationError as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except LineCustomerRebindBlockedError as error:
        raise typed_http_error(
            409, "conflict", "line_customer_rebind_blocked", str(error),
            _correlation_id("customer-rebind-blocked").value,
        ) from error
    except LineIdentityConflictError as error:
        if binding_attempt:
            raise typed_http_error(
                409, "conflict", "line_identity_binding_conflict", str(error),
                _correlation_id("identity-binding-conflict").value,
            ) from error
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=410, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


def _preview_response(preview):
    candidate = preview.candidate
    candidate_response = None
    if candidate is not None:
        candidate_response = LineIdentityCandidateResponse(
            currently_bound=candidate.currently_bound_line_user_id is not None,
            case_no=candidate.case_no,
            has_completed_survey=candidate.has_completed_survey,
        )
    return LineIdentityPreviewResponse(
        status=preview.status.value,
        expected_version=preview.expected_version.value,
        preview_fingerprint=preview.preview_fingerprint.value,
        candidate=candidate_response,
    )


def _apply_response(result, preview_fingerprint):
    return LineIdentityApplyResponse(
        status=result.status.value,
        review_request_id=(result.review_request_id.value if result.review_request_id else None),
        receipt_identity=result.receipt_identity,
        preview_fingerprint=preview_fingerprint,
    )


def _review_contexts(snapshots):
    subjects = tuple({(item.subject_type, item.subject_reference) for item in snapshots if item.subject_type and item.subject_reference})
    return get_line_identity_management_application().subject_contexts(subjects) if subjects else {}


def _review_response(snapshot, *, outcome=None, receipt_identity=None, context=None):
    return CanonicalLineReviewResponse(
        request_id=snapshot.request_id.value,
        review_type=snapshot.review_type.value,
        status=snapshot.status.value,
        version=snapshot.version.value,
        subject_type=snapshot.subject_type.value if snapshot.subject_type else None,
        subject_reference=snapshot.subject_reference,
        assigned_admin_id=snapshot.assigned_admin_id,
        due_at=snapshot.due_at,
        line_user_id=_canonical_line_user_id(snapshot.line_user_id.value),
        display_name=context.subject_name if context else (f"{snapshot.subject_type.value} #{snapshot.subject_reference}" if snapshot.subject_type else "姓名待確認"),
        current_line_user_id=context.current_line_user_id if context else None,
        subject_display_reference=context.subject_display_reference if context else None,
        decision_reason=snapshot.decision_reason,
        reviewed_by_actor_id=snapshot.reviewed_by_actor_id,
        reviewed_at=snapshot.reviewed_at,
        created_at=snapshot.created_at,
        outcome=outcome,
        receipt_identity=receipt_identity,
    )


def _canonical_line_user_id(value: str) -> str:
    return value

def _correlation_id(prefix: str) -> CorrelationId:
    return CorrelationId(f"line-identity:{prefix}:{uuid4()}")


__all__ = ["page_router", "public_router", "review_router"]
