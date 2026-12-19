"""Capability-protected administrative LINE identity management API."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request

from api.dependencies.admin_auth import (
    admin_actor_context,
    require_line_identity_binding_manager,
    require_line_identity_binding_override,
    require_line_identity_binding_reader,
)
from api.dependencies.line_runtime import publish_line_wakeup_best_effort
from api.schemas.base import BaseResponse
from api.schemas.line_identity_management import (
    LineIdentityBindingPageView,
    LineIdentityCandidatePageView,
    LineIdentityBindingView,
    LineIdentityCurrentFactReadbackView,
    LineIdentityBindingActionRequest,
    LineIdentityDeleteRevokedRequest,
    LineIdentityRevocationActionRequest,
    LineIdentityRevocationApplyRequest,
    LineIdentityRevocationPreviewView,
    LineIdentityRevocationRequestView,
    LineIdentityReplacementPreviewView,
    LineIdentityReplacementRequest,
    PairProvisionalRegistrationRequest,
    PairProvisionalRegistrationResultView,
    UnboundPairingCandidatesResponseView,
)
from domains.line.identities import LineUserId
from domains.line.identity_binding import LineBindingSubjectType, LineIdentityBindingStatus
from infrastructure.line.binding_display_names import binding_display_names
from infrastructure.mysql.line_unit_of_work import open_line_unit_of_work
from shared_kernel.identities import CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.line.identity_management_application import LineIdentityManagementApplication
from subsystems.line.identity_management_contracts import (
    LineIdentityBindingListQuery,
    LineIdentityBindingSort,
    LineIdentityCandidateQuery,
    PairProvisionalRegistrationCommand,
    RequestLineIdentityRevocationCommand,
    ReplaceLineIdentitySubjectCommand,
    LineIdentityBindingActionCommand,
)


router = APIRouter(
    prefix="/api/v1/line/identity-bindings",
    tags=["LINE Identity Management"],
)


def _application() -> LineIdentityManagementApplication:
    return LineIdentityManagementApplication(
        open_line_unit_of_work,
        lambda: datetime.now(timezone.utc),
    )


@router.get("", response_model=BaseResponse[LineIdentityBindingPageView])
def list_bindings(
    status: LineIdentityBindingStatus | None = None,
    subject_type: LineBindingSubjectType | None = None,
    search: str = "",
    sort: LineIdentityBindingSort = LineIdentityBindingSort.UPDATED_DESC,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _: AdminPrincipal = Depends(require_line_identity_binding_reader),
):
    query = LineIdentityBindingListQuery(
        status, subject_type, search, page, page_size, sort=sort
    )
    result = LineIdentityBindingPageView.model_validate(_application().list(query))
    names = binding_display_names(tuple(item.line_user_id for item in result.items))
    return BaseResponse(data=result.model_copy(update={
        "items": [
            item.model_copy(update={"line_display_name": names.get(item.line_user_id)})
            for item in result.items
        ],
    }))


@router.get("/replacement-candidates", response_model=BaseResponse[LineIdentityCandidatePageView])
def replacement_candidates(
    subject_type: LineBindingSubjectType,
    search: str = Query("", max_length=191),
    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    _: AdminPrincipal = Depends(require_line_identity_binding_reader),
):
    return BaseResponse(data=_call(_application().replacement_candidates, LineIdentityCandidateQuery(subject_type, search, page, page_size)))


@router.get(
    "/unbound-candidates",
    response_model=BaseResponse[UnboundPairingCandidatesResponseView],
)
def list_unbound_candidates(
    _: AdminPrincipal = Depends(require_line_identity_binding_reader),
):
    result = _call(_application().unbound_pairing_candidates)
    return BaseResponse(data=UnboundPairingCandidatesResponseView.model_validate(result))


@router.post("/provisional-registrations/{registration_id}/delete", response_model=BaseResponse[None])
def delete_pending_provisional_registration(
    registration_id: int,
    payload: LineIdentityBindingActionRequest,
    principal: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    if registration_id <= 0:
        raise HTTPException(status_code=422, detail={"code": "line_provisional_registration_invalid"})
    _call(
        _application().delete_pending_provisional_registration, registration_id,
        ExpectedVersion(payload.expected_version), admin_actor_context(principal),
        IdempotencyKey(payload.idempotency_key),
    )
    return BaseResponse(data=None)


@router.post(
    "/pair-provisional",
    response_model=BaseResponse[PairProvisionalRegistrationResultView],
)
def pair_provisional_registration(
    payload: PairProvisionalRegistrationRequest,
    request: Request,
    principal: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    command = PairProvisionalRegistrationCommand(
        provisional_registration_id=payload.provisional_registration_id,
        target_case_no=payload.target_case_no.strip(),
        actor=admin_actor_context(principal),
        reason=payload.reason.strip(),
        idempotency_key=IdempotencyKey(payload.idempotency_key.strip()),
        correlation_id=CorrelationId(payload.correlation_id.strip()),
    )
    result = _call(_application().pair_provisional_registration, command)
    _audit_request(request, "pair_provisional", f"registration:{payload.provisional_registration_id}")
    publish_line_wakeup_best_effort()
    return BaseResponse(
        data=PairProvisionalRegistrationResultView.model_validate(result),
        message="狀態 C 產婦與訂單已成功配對並綁定",
    )


@router.get("/{line_user_id}", response_model=BaseResponse[LineIdentityBindingView])
def binding_detail(
    line_user_id: str,
    subject_type: LineBindingSubjectType | None = None,
    _: AdminPrincipal = Depends(require_line_identity_binding_reader),
):
    result = _call(
        _application().detail, LineUserId(line_user_id),
        **({"subject_type": subject_type} if subject_type is not None else {}),
    )
    binding = LineIdentityBindingView.model_validate(result)
    names = binding_display_names((binding.line_user_id,))
    return BaseResponse(data=binding.model_copy(update={"line_display_name": names.get(binding.line_user_id)}))


@router.get(
    "/{line_user_id}/current-fact",
    response_model=BaseResponse[LineIdentityCurrentFactReadbackView],
)
def current_fact(
    line_user_id: str,
    _: AdminPrincipal = Depends(require_line_identity_binding_reader),
):
    return BaseResponse(data=_call(_application().current_fact, LineUserId(line_user_id)))


@router.post(
    "/{line_user_id}/replacement/preview",
    response_model=BaseResponse[LineIdentityReplacementPreviewView],
)
def preview_replacement(
    line_user_id: str,
    target_subject_reference: str,
    subject_type: LineBindingSubjectType | None = None,
    _: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    result = _call(
        _application().preview_replacement,
        LineUserId(line_user_id),
        target_subject_reference,
        **({"subject_type": subject_type} if subject_type is not None else {}),
    )
    return BaseResponse(data=result)


@router.post(
    "/{line_user_id}/replacement/apply",
    response_model=BaseResponse[LineIdentityBindingView],
)
def apply_replacement(
    line_user_id: str,
    payload: LineIdentityReplacementRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    subject_type: LineBindingSubjectType | None = None,
    principal: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    command = ReplaceLineIdentitySubjectCommand(
        LineUserId(line_user_id),
        ExpectedVersion(payload.expected_version),
        payload.target_subject_reference,
        admin_actor_context(principal),
        payload.reason.strip(),
        IdempotencyKey(payload.idempotency_key),
        CorrelationId(payload.correlation_id),
        subject_type=subject_type,
    )
    result = _call(_application().replace_subject, command)
    _audit_request(request, "replace", line_user_id)
    background_tasks.add_task(publish_line_wakeup_best_effort)
    message = (
        f"LINE 身分綁定對象已更正（{result.questionnaire_backfill_warning}）"
        if getattr(result, "questionnaire_backfill_warning", None)
        else "LINE 身分綁定對象已更正"
    )
    return BaseResponse(data=result, message=message)


@router.post(
    "/{line_user_id}/menu/resync",
    response_model=BaseResponse[LineIdentityBindingView],
)
def resync_binding_menu(
    line_user_id: str,
    payload: LineIdentityBindingActionRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    subject_type: LineBindingSubjectType,
    principal: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    result = _call(_application().resync_menu, LineIdentityBindingActionCommand(
        LineUserId(line_user_id), subject_type, ExpectedVersion(payload.expected_version),
        admin_actor_context(principal), IdempotencyKey(payload.idempotency_key),
    ))
    request.state.audit_action = "line.identity.menu.resync"
    request.state.audit_resource_type = "line_identity_binding"
    request.state.audit_resource_id = line_user_id
    background_tasks.add_task(publish_line_wakeup_best_effort)
    return BaseResponse(data=result, message="已受理選單同步")


@router.post(
    "/{line_user_id}/delete-revoked",
    response_model=BaseResponse[None],
)
def delete_revoked_binding(
    line_user_id: str,
    payload: LineIdentityDeleteRevokedRequest,
    request: Request,
    subject_type: LineBindingSubjectType,
    principal: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    _call(_application().delete_revoked_binding, LineIdentityBindingActionCommand(
        LineUserId(line_user_id), subject_type, ExpectedVersion(payload.expected_version),
        admin_actor_context(principal), IdempotencyKey(payload.idempotency_key),
        expected_updated_at=payload.expected_updated_at,
    ))
    request.state.audit_action = "line.identity.binding.deleted"
    request.state.audit_resource_type = "line_identity_binding"
    request.state.audit_resource_id = subject_type.value
    return BaseResponse(data=None, message="已永久刪除停用綁定資料")


@router.post(
    "/{line_user_id}/revocation/preview",
    response_model=BaseResponse[LineIdentityRevocationPreviewView],
)
def preview_revocation(
    line_user_id: str,
    subject_type: LineBindingSubjectType | None = None,
    _: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    result = _call(_application().preview_revocation, LineUserId(line_user_id), **({"subject_type": subject_type} if subject_type is not None else {}))
    return BaseResponse(data=result)


@router.post(
    "/{line_user_id}/revocation/apply",
    response_model=BaseResponse[LineIdentityRevocationRequestView],
)
def apply_revocation(
    line_user_id: str,
    payload: LineIdentityRevocationApplyRequest,
    request: Request,
    subject_type: LineBindingSubjectType | None = None,
    principal: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    command = RequestLineIdentityRevocationCommand(
        LineUserId(line_user_id),
        ExpectedVersion(payload.expected_version),
        admin_actor_context(principal),
        payload.reason.strip(),
        IdempotencyKey(payload.idempotency_key),
        CorrelationId(payload.correlation_id),
        subject_type=subject_type,
    )
    result = _call(_application().request_revocation, command)
    _audit_request(request, "request", line_user_id)
    publish_line_wakeup_best_effort()
    return BaseResponse(data=result, message="身分解除已排入 Rich Menu 回復流程")


@router.post(
    "/revocations/{request_id}/retry",
    response_model=BaseResponse[LineIdentityRevocationRequestView],
)
def retry_revocation(
    request_id: int,
    payload: LineIdentityRevocationActionRequest,
    request: Request,
    principal: AdminPrincipal = Depends(require_line_identity_binding_manager),
):
    result = _call(
        _application().retry,
        request_id,
        admin_actor_context(principal),
        payload.reason.strip(),
    )
    _audit_request(request, "retry", str(request_id))
    publish_line_wakeup_best_effort()
    return BaseResponse(data=result, message="已重新排入 Rich Menu 回復流程")


@router.post(
    "/revocations/{request_id}/manual-complete",
    response_model=BaseResponse[LineIdentityRevocationRequestView],
)
def manual_complete_revocation(
    request_id: int,
    payload: LineIdentityRevocationActionRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    principal: AdminPrincipal = Depends(require_line_identity_binding_override),
):
    result = _call(
        _application().finalize,
        request_id,
        manual_actor=admin_actor_context(principal),
        reason=payload.reason.strip(),
    )
    _audit_request(request, "manual_complete", str(request_id))
    background_tasks.add_task(publish_line_wakeup_best_effort)
    return BaseResponse(data=result, message="身分已由 system admin 人工完成解除")


def _call(operation, *arguments, **keywords):
    try:
        return operation(*arguments, **keywords)
    except LookupError as error:
        raise HTTPException(status_code=404, detail={"code": str(error)}) from error
    except (ValueError, RuntimeError) as error:
        raise HTTPException(status_code=409, detail={"code": str(error)}) from error


def _audit_request(request: Request, action: str, resource_id: str) -> None:
    request.state.audit_action = f"line.identity.revocation.{action}"
    request.state.audit_resource_type = "line_identity_binding"
    request.state.audit_resource_id = resource_id


__all__ = ["router"]
