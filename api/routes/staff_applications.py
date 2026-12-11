"""Transport boundary for new caregiver applications."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from api.dependencies.admin_auth import (
    AdminPrincipal,
    admin_actor_context,
    require_registry_writer,
)
from api.dependencies.line_runtime import publish_line_wakeup_best_effort
from api.dependencies.staff_applications import (
    staff_application_intake,
    staff_application_review,
)
from api.error_contracts import internal_query_error, typed_http_error
from api.routes.line_identity import _verify_liff_token
from api.schemas.base import BaseResponse
from api.schemas.staff_applications import (
    StaffApplicationApprove,
    StaffApplicationDecisionResult,
    StaffApplicationDetail,
    StaffApplicationIntakeResult,
    StaffApplicationList,
    StaffApplicationPreflight,
    StaffApplicationReject,
    StaffApplicationSubmit,
    StaffApplicationSummary,
    UnionNumberAvailability,
)
from domains.staff.onboarding_application import StaffOnboardingValidationError
from infrastructure.redis.staff_application_staging_repository import (
    StaffApplicationStagingError,
)
from subsystems.staff.onboarding_application_workflow import (
    ApplicationRecord,
    StaffApplicationConflict,
    StaffApprovalConflict,
    StaffOnboardingApplicationWorkflow,
    normalize_union_no,
)


class StaffApplicationRoute(APIRoute):
    """Bound intake size and never echo sensitive input on validation failures."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                if request.method == "POST":
                    body = bytearray()
                    async for part in request.stream():
                        body.extend(part)
                        if len(body) > 300 * 1024:
                            raise typed_http_error(
                                413, "validation", "staff_application_payload_too_large",
                                "申請資料超出可接受大小。", _correlation(request),
                            )

                    async def receive():
                        return {"type": "http.request", "body": bytes(body), "more_body": False}

                    request = Request(request.scope, receive=receive)
                response = await original(request)
                response.headers["Cache-Control"] = "no-store"
                return response
            except RequestValidationError:
                problem = typed_http_error(
                    422, "validation", "staff_application_input_invalid",
                    "申請資料未通過驗證，請確認欄位。", _correlation(request),
                )
                problem.headers = {"Cache-Control": "no-store"}
                raise problem from None
            except HTTPException as problem:
                problem.headers = {**(problem.headers or {}), "Cache-Control": "no-store"}
                raise

        return handle


public_router = APIRouter(
    prefix="/api/v1/line/staff-applications", tags=["Staff applications"], route_class=StaffApplicationRoute,
)
admin_router = APIRouter(
    prefix="/api/v1/admin/staff-applications",
    tags=["Staff applications"],
    dependencies=[Depends(require_registry_writer)],
    route_class=StaffApplicationRoute,
)

_Identity = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
_Intake = Annotated[StaffOnboardingApplicationWorkflow, Depends(staff_application_intake)]
_Review = Annotated[StaffOnboardingApplicationWorkflow, Depends(staff_application_review)]
T = TypeVar("T")

_MESSAGES = {
    "staff_application_not_found": "找不到這筆月嫂申請。",
    "staff_application_expired": "這筆申請已到期，請重新提出申請。",
    "staff_application_stale": "申請狀態已更新，請重新讀取後確認。",
    "staff_application_union_no_invalid": "請輸入有效的公會編號。",
    "staff_application_union_no_conflict": "已有月嫂使用這個公會編號，包含已退役名冊。",
    "staff_application_line_role_conflict": "這個 LINE 已有其他身分類型綁定，請先由工會核對。",
    "staff_application_identity_conflict": "這個身分證／居留證字號已登錄，請先核對月嫂名冊。",
    "staff_application_account_conflict": "這個收款帳號已登錄，請先核對月嫂名冊。",
    "staff_application_already_bound": "這個 LINE 已完成月嫂綁定，不能再核准新申請。",
    "staff_application_submission_conflict": "這次送出的內容與原申請不同，請先核對原申請。",
    "staff_application_active_conflict": "此 LINE 已有一筆未處理的申請，請先核對原申請。",
    "staff_application_payload_too_large": "申請資料超出可接受大小。",
    "staff_application_reason_required": "請填寫拒絕原因。",
}


def _correlation(request: Request) -> str:
    from uuid import uuid4

    return getattr(request.state, "correlation_id", None) or uuid4().hex


def _translate(request: Request, operation: Callable[[], T]) -> T:
    try:
        return operation()
    except StaffOnboardingValidationError as exc:
        raise typed_http_error(
            422, "validation", exc.code, f"請檢查申請欄位：{exc.field}。", _correlation(request),
        ) from None
    except (StaffApplicationConflict, StaffApprovalConflict, StaffApplicationStagingError) as exc:
        code = exc.code
        status, category = (
            (404, "not_found") if code == "staff_application_not_found" else
            (503, "unavailable") if code in {
                "staff_application_redis_unavailable", "staff_application_receipt_unavailable",
            } else
            (422, "validation") if code.endswith(("_invalid", "_required", "_too_large")) else
            (409, "conflict")
        )
        raise typed_http_error(
            status, category, code,
            _MESSAGES.get(code, "新月嫂申請暫時無法處理，請重新讀取目前狀態。"),
            _correlation(request), retryable=status == 503,
        ) from None


def _intake_result(result: tuple[str, str | None]) -> StaffApplicationIntakeResult:
    status, application_id = result
    return StaffApplicationIntakeResult.model_validate({"status": status, "application_id": application_id})


def _decision(item: ApplicationRecord) -> StaffApplicationDecisionResult:
    return StaffApplicationDecisionResult.model_validate({"id": item.id, "status": item.status, "version": item.version})


def _summary(item: ApplicationRecord) -> StaffApplicationSummary:
    return StaffApplicationSummary(
        **_decision(item).model_dump(), name=item.name,
        bank_account_masked=item.bank_account_masked, submitted_at=item.submitted_at,
    )


@public_router.post("/preflight", response_model=BaseResponse[StaffApplicationIntakeResult])
def preflight(body: StaffApplicationPreflight, request: Request, response: Response, workflow: _Intake):
    response.headers["Cache-Control"] = "no-store"
    line_user = _verify_liff_token(body.id_token)
    return BaseResponse(data=_intake_result(_translate(request, lambda: workflow.preflight(
        line_user.value, str(body.submission_id) if body.submission_id else None,
    ))))


@public_router.post("/submit", response_model=BaseResponse[StaffApplicationIntakeResult])
def submit(body: StaffApplicationSubmit, request: Request, response: Response, workflow: _Intake):
    response.headers["Cache-Control"] = "no-store"
    line_user = _verify_liff_token(body.id_token)
    result = _translate(request, lambda: workflow.submit(
        line_user.value, str(body.submission_id), body.model_dump(exclude={"id_token", "submission_id"}),
    ))
    return BaseResponse(data=_intake_result(result))


@admin_router.get("", response_model=BaseResponse[StaffApplicationList])
def list_applications(request: Request, response: Response, workflow: _Review, status: Literal["pending", "processed"] = "pending"):
    response.headers["Cache-Control"] = "no-store"
    return BaseResponse(data=_translate(request, lambda: StaffApplicationList(
        items=[_summary(item) for item in workflow.staging.list(status)],
        pending_count=workflow.staging.count_pending(),
    )))


@admin_router.get("/union-number-availability", response_model=BaseResponse[UnionNumberAvailability])
def union_number_availability(union_no: str, request: Request, response: Response, workflow: _Review):
    response.headers["Cache-Control"] = "no-store"

    def load() -> UnionNumberAvailability:
        normalized = normalize_union_no(union_no)
        return UnionNumberAvailability(union_no=normalized, available=workflow.formal.union_no_available(normalized))

    return BaseResponse(data=_translate(request, load))


@admin_router.get("/{application_id}", response_model=BaseResponse[StaffApplicationDetail])
def get_application(application_id: _Identity, request: Request, response: Response, workflow: _Review):
    response.headers["Cache-Control"] = "no-store"

    def load() -> StaffApplicationDetail:
        item = workflow.staging.get(application_id)
        if item is None:
            raise StaffApplicationConflict("staff_application_not_found")
        return StaffApplicationDetail.model_validate({
            **_summary(item).model_dump(),
            "application": item.payload,
            "suggested_union_no": workflow.formal.suggest_union_no() if item.status == "pending" else None,
            "reason": item.reason,
            "approved_union_no": item.approved_union_no,
        })

    return BaseResponse(data=_translate(request, load))


@admin_router.post("/{application_id}/approve", response_model=BaseResponse[StaffApplicationDecisionResult])
def approve(
    application_id: _Identity, body: StaffApplicationApprove, request: Request, response: Response,
    workflow: _Review, principal: Annotated[AdminPrincipal, Depends(require_registry_writer)],
):
    response.headers["Cache-Control"] = "no-store"
    try:
        item = _translate(request, lambda: workflow.approve(
            application_id, body.expected_version, body.union_no,
            admin_actor_context(principal).actor_id, _correlation(request),
        ))
    except HTTPException:
        raise
    except Exception as exc:
        raise internal_query_error(
            "staff_application_approval_unconfirmed",
            "目前無法確認核准結果。請使用原公會編號再次核對，不要重複建立月嫂資料。",
            _correlation(request),
        ) from exc
    publish_line_wakeup_best_effort()
    return BaseResponse(data=_decision(item))


@admin_router.post("/{application_id}/reject", response_model=BaseResponse[StaffApplicationDecisionResult])
def reject(
    application_id: _Identity, body: StaffApplicationReject, request: Request, response: Response, workflow: _Review,
):
    response.headers["Cache-Control"] = "no-store"

    def apply() -> ApplicationRecord:
        reason = body.reason.strip()
        if not reason:
            raise StaffApplicationConflict("staff_application_reason_required")
        return workflow.staging.reject(application_id, body.expected_version, reason)

    return BaseResponse(data=_decision(_translate(request, apply)))
