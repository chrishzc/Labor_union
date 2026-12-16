"""
================================================================================
檔案名稱: api/routes/matches.py
功能說明: 訂單媒合 API，管理月嫂推薦、意願回覆、訂單資訊通知、履歷傳送與定案指派
================================================================================
"""

from dataclasses import asdict
from datetime import datetime, timezone
from urllib.parse import urlencode
import os

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Dict, List, Literal
from subsystems.scheduling.matching_plan_workflow import (
    create_matching_plan_version,
    get_matching_plan_create_receipt,
)
from subsystems.scheduling.matching_communication_workflow import (
    cancel_matching_plan,
    get_active_matching_plan_state,
)
from api.dependencies.admin_auth import (
    admin_actor_context,
    require_line_matching_override,
    require_line_matching_reader,
    require_line_matching_sender,
    require_system_admin,
)
from api.schemas.base import BaseResponse
from api.candidate_matching_errors import candidate_matching_http_error
from api.error_contracts import internal_query_error, typed_http_error
from api.schemas.matches import (
    MatchAssignRequest,
    MatchReplyRequest,
    ActiveMatchingPlanStateView,
    CustomerConfirmationPreviewView,
    FormalPlanContactStateView,
    ManualMatchingProfilesPreviewView,
    ManualMatchingProfilesReceiptView,
    MatchingCaregiverWillingnessReceiptView,
    MatchingCustomerDecisionReceiptView,
    MatchingNotificationReceiptView,
    MatchingPlanCancellationReceiptView,
    MatchingPlanReceiptView,
    StaffRecommendationView,
)
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.scheduling.matching_recommendation_application import (
    query_matching_recommendations,
)
from domains.scheduling.matching_communication import (
    CandidateMatchingError,
    CaregiverWillingness,
    CustomerMatchingDecision,
    MatchingNotificationKind,
    MatchingPlanReference,
)
from infrastructure.mysql.line_unit_of_work import open_line_unit_of_work
from infrastructure.mysql.line_delivery_task_repository import MySqlLineDeliveryTaskRepository
from shared_kernel.fingerprints import PreviewFingerprint
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.mysql.matching_recommendation_repository import MySqlMatchingRecommendationRepository
from infrastructure.mysql.segmented_availability_repository import MySqlSegmentedAvailabilityFactsRepository
from subsystems.scheduling import matching_plan_workflow as _matching_plan_workflow
from subsystems.scheduling import matching_communication_workflow as _matching_communication_workflow


_matching_plan_workflow.get_connection = get_connection
_matching_communication_workflow.get_connection = get_connection
_matching_communication_workflow.get_line_delivery_task_repository = (
    MySqlLineDeliveryTaskRepository
)
_matching_facts_port = MySqlSegmentedAvailabilityFactsRepository(get_connection)
from shared_kernel.identities import CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.scheduling.matching_notification_application import (
    MatchingNotificationApplication,
)
from subsystems.scheduling.matching_notification_contracts import (
    ApplyManualCustomerProfilesCommand,
    ManualMatchingResponseRejectedError,
    ManualMatchingConfirmationMethod,
    PreviewManualCustomerProfilesCommand,
    RecordManualMatchingResponseCommand,
    RequestCaregiverInformationCommand,
    RequestCustomerProfilesCommand,
)
from api.routes.line_identity import _safe_line_public_base_url
from subsystems.line.table_image_contracts import TableImageUnavailable

router = APIRouter(prefix="/api/v1", tags=["Matches 案件配對與 LINE 訊息推播"])
resume_router = APIRouter(tags=["LINE Matching Resume"])
resume_page_router = APIRouter(tags=["LINE Matching Resume Page"])


def _staff_web_profile_url(staff_id: int, token: str) -> str:
    query = urlencode({"purpose": "staff_web_profile", "staff_id": staff_id, "interaction": token})
    liff_id = os.getenv("LINE_LIFF_ID", "").strip()
    if liff_id and liff_id != "your_liff_id_here":
        return f"https://liff.line.me/{liff_id}/?{query}"
    base_url = _safe_line_public_base_url()
    if base_url is None:
        raise ValueError("月嫂個人網頁連結尚未設定。")
    return f"{base_url}/line-staff-web-profile?{query}"


matching_notifications = MatchingNotificationApplication(
    open_line_unit_of_work,
    lambda: datetime.now(timezone.utc),
    availability_facts_port=_matching_facts_port,
    staff_web_profile_url=_staff_web_profile_url,
)


class MatchingPlanEventIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_key: str = Field(..., min_length=1, max_length=100)
    actor: str = Field(..., min_length=1, max_length=100)


class MatchingPlanInformationRequest(MatchingPlanEventIdentity):
    info_type: Literal[1, 2]
    expected_version: int = Field(..., ge=0)


class MatchingPlanWillingnessRequest(MatchingPlanEventIdentity):
    willingness: Literal["willing", "unwilling"]
    expected_version: int = Field(..., ge=0)
    reason: str = Field(default="", max_length=500)


class MatchingPlanResumeRequest(MatchingPlanEventIdentity):
    note: str = Field(..., min_length=1, max_length=1000)
    expected_version: int = Field(..., ge=0)


class MatchingPlanCustomerConfirmationRequest(MatchingPlanResumeRequest):
    """Semantic Stage 5 request; preserves the established event identity."""


class ManualMatchingProfilesPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor: str = Field(..., min_length=1, max_length=100)
    confirmation_method: Literal["phone", "in_person", "paper", "other"]
    reason: str = Field(default="", max_length=500)
    expected_version: int = Field(..., ge=0)


class ManualMatchingProfilesApplyRequest(ManualMatchingProfilesPreviewRequest):
    event_key: str = Field(..., min_length=1, max_length=191)
    preview_fingerprint: str = Field(..., pattern=r"^[0-9a-f]{64}$")


class MatchingPlanCustomerDecisionRequest(MatchingPlanEventIdentity):
    decision: Literal["accepted", "declined", "contact_requested"]
    expected_version: int = Field(..., ge=0)
    reason: str = Field(default="", max_length=500)


class MatchingPlanCancellationRequest(MatchingPlanEventIdentity):
    reason: str = Field(default="", max_length=255)
    expected_version: int | None = Field(default=None, ge=0)


def _require_matching_actor(principal: AdminPrincipal, actor: str) -> None:
    if str(principal.username or "").strip() != actor.strip():
        raise HTTPException(status_code=403, detail="actor does not match authenticated principal")


@router.get(
    "/orders/{case_no}/matching-plans/{plan_id}/contact-state",
    response_model=BaseResponse[FormalPlanContactStateView],
)
def get_matching_plan_contact_state_route(
    case_no: str,
    plan_id: int,
    principal: AdminPrincipal = Depends(require_line_matching_reader),
):
    try:
        state = matching_notifications.get_contact_state(
            admin_actor_context(principal),
            case_no,
            plan_id,
        )
        return BaseResponse(
            data=FormalPlanContactStateView.model_validate(
                _contact_state_data(state)
            ),
            message="成功讀取配對聯繫與意願狀態",
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get(
    "/orders/{case_no}/matching-plans/{plan_id}/customer-confirmation/preview",
    response_model=BaseResponse[CustomerConfirmationPreviewView],
)
def preview_matching_plan_customer_confirmation_route(
    case_no: str,
    plan_id: int,
    request: Request,
    expected_version: int = Query(..., ge=0),
    principal: AdminPrincipal = Depends(require_line_matching_reader),
):
    try:
        preview = matching_notifications.preview_customer_confirmation(
            admin_actor_context(principal),
            MatchingPlanReference(case_no, plan_id, expected_version),
        )
        return BaseResponse(
            data=CustomerConfirmationPreviewView.model_validate(
                _customer_confirmation_preview_data(preview, request)
            ),
            message="成功檢查客戶確認資訊",
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get(
    "/orders/{case_no}/matching-plans/active",
    response_model=BaseResponse[ActiveMatchingPlanStateView],
)
def get_active_matching_plan_state_route(
    case_no: str,
    principal: AdminPrincipal = Depends(require_line_matching_reader),
):
    del principal
    try:
        return BaseResponse(
            data=ActiveMatchingPlanStateView.model_validate(
                get_active_matching_plan_state(case_no)
            ),
            message="成功讀取目前有效配對方案",
        )
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post(
    "/orders/{case_no}/matching-plans/{plan_id}/segments/{segment_id}/information",
    response_model=BaseResponse[MatchingNotificationReceiptView],
)
def send_matching_plan_information_route(
    req: MatchingPlanInformationRequest,
    case_no: str,
    plan_id: int,
    segment_id: int,
    principal: AdminPrincipal = Depends(require_line_matching_sender),
):
    _require_matching_actor(principal, req.actor)
    try:
        return BaseResponse(
            data=MatchingNotificationReceiptView.model_validate(
                _notification_data(
                    matching_notifications.request_caregiver_information(
                        RequestCaregiverInformationCommand(
                            MatchingPlanReference(case_no, plan_id, req.expected_version),
                            segment_id,
                            MatchingNotificationKind(f"caregiver_info_{req.info_type}"),
                            admin_actor_context(principal),
                            ExpectedVersion(req.expected_version),
                            IdempotencyKey(req.event_key),
                            CorrelationId(f"matching-api:{req.event_key}"),
                        )
                    )
                )
            ),
            message=f"訂單資訊-{req.info_type} 已建立可靠發送任務",
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CandidateMatchingError as error:
        raise candidate_matching_http_error(error, "matching-information") from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


def _manual_matching_rejection(error: ManualMatchingResponseRejectedError) -> HTTPException:
    response = typed_http_error(
        409, "conflict",
        "matching_manual_response_not_committed",
        "正式方案版本已變更，本次人工回覆未保存；請重新讀取後確認。",
        "matching-manual-response",
    )
    response.detail["error"]["domain_blockers"] = [str(error)]
    return response


@router.put(
    "/orders/{case_no}/matching-plans/{plan_id}/customer-decision",
    response_model=BaseResponse[MatchingCustomerDecisionReceiptView],
)
def record_matching_customer_decision_route(
    req: MatchingPlanCustomerDecisionRequest,
    case_no: str,
    plan_id: int,
    principal: AdminPrincipal = Depends(require_line_matching_override),
):
    _require_matching_actor(principal, req.actor)
    try:
        result = matching_notifications.record_manual_response(
            RecordManualMatchingResponseCommand(
                MatchingPlanReference(case_no, plan_id, req.expected_version),
                None,
                None,
                CustomerMatchingDecision(req.decision),
                req.reason,
                admin_actor_context(principal),
                ExpectedVersion(req.expected_version),
                IdempotencyKey(req.event_key),
                CorrelationId(f"matching-api:{req.event_key}"),
            )
        )
        return BaseResponse(
            data=MatchingCustomerDecisionReceiptView.model_validate(
                _response_data(result)
            ),
            message="成功補登客戶配對決策",
        )
    except ManualMatchingResponseRejectedError as error:
        raise _manual_matching_rejection(error) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CandidateMatchingError as error:
        raise candidate_matching_http_error(error, "matching-customer-decision") from error
    except ValueError as error:
        if str(error) == "automatic_waiting_deposit_occupancy_conflict":
            raise typed_http_error(409, "domain_blocked", str(error), "月嫂檔期衝突，無法自動保留，請更換月嫂或調整服務日期。", "matching-decision") from error
        if str(error) == "current confirmed service dates are required":
            response = typed_http_error(
                409, "domain_blocked", "confirmed_service_dates_required",
                "尚未保存完整服務日期，本次客戶決定未保存。請先確認並保存服務日期，再重新記錄客戶決定。",
                "matching-decision",
            )
            response.detail["error"]["domain_blockers"] = ["confirmed_service_dates_required"]
            raise response from error
        if str(error) in {
            "current confirmed service dates mismatch",
            "invalid current confirmed service dates",
            "current confirmed service dates do not match plan segments",
        }:
            response = typed_http_error(
                409, "domain_blocked", "confirmed_service_dates_mismatch",
                "已保存服務日期與訂單天數或推薦分段不一致，本次客戶決定未保存。請重新確認並保存完整服務日期及分段後再操作。",
                "matching-decision",
            )
            response.detail["error"]["domain_blockers"] = ["confirmed_service_dates_mismatch"]
            raise response from error
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.put(
    "/orders/{case_no}/matching-plans/{plan_id}/segments/{segment_id}/willingness",
    response_model=BaseResponse[MatchingCaregiverWillingnessReceiptView],
)
def record_matching_plan_willingness_route(
    req: MatchingPlanWillingnessRequest,
    case_no: str,
    plan_id: int,
    segment_id: int,
    principal: AdminPrincipal = Depends(require_line_matching_override),
):
    _require_matching_actor(principal, req.actor)
    try:
        return BaseResponse(
            data=MatchingCaregiverWillingnessReceiptView.model_validate(
                _response_data(
                    matching_notifications.record_manual_response(
                        RecordManualMatchingResponseCommand(
                            MatchingPlanReference(case_no, plan_id, req.expected_version),
                            segment_id,
                            CaregiverWillingness(req.willingness),
                            None,
                            req.reason,
                            admin_actor_context(principal),
                            ExpectedVersion(req.expected_version),
                            IdempotencyKey(req.event_key),
                            CorrelationId(f"matching-api:{req.event_key}"),
                        )
                    )
                )
            ),
            message="成功更新月嫂意願",
        )
    except ManualMatchingResponseRejectedError as error:
        raise _manual_matching_rejection(error) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CandidateMatchingError as error:
        raise candidate_matching_http_error(error, "matching-willingness") from error
    except ValueError as error:
        if str(error) == "recommendation_has_assignment":
            raise typed_http_error(409, "domain_blocked", "recommendation_has_assignment", "本案已有正式指派，請由正式換人或請假代班處理月嫂意願變更。", "") from error
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/orders/{case_no}/matching-plans/{plan_id}/resumes",
    response_model=BaseResponse[MatchingNotificationReceiptView],
)
def send_matching_plan_resumes_route(
    req: MatchingPlanResumeRequest,
    case_no: str,
    plan_id: int,
    principal: AdminPrincipal = Depends(require_line_matching_sender),
):
    _require_matching_actor(principal, req.actor)
    try:
        return BaseResponse(
            data=MatchingNotificationReceiptView.model_validate(
                _notification_data(
                    matching_notifications.request_customer_profiles(
                        RequestCustomerProfilesCommand(
                            MatchingPlanReference(case_no, plan_id, req.expected_version),
                            req.note,
                            admin_actor_context(principal),
                            ExpectedVersion(req.expected_version),
                            IdempotencyKey(req.event_key),
                            CorrelationId(f"matching-api:{req.event_key}"),
                        )
                    )
                )
            ),
            message="已建立客戶月嫂小卡與確認按鈕的可靠發送任務",
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CandidateMatchingError as error:
        raise candidate_matching_http_error(error, "matching-customer-confirmation") from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/orders/{case_no}/matching-plans/{plan_id}/customer-confirmation",
    response_model=BaseResponse[MatchingNotificationReceiptView],
)
def send_matching_plan_customer_confirmation_route(
    req: MatchingPlanCustomerConfirmationRequest,
    case_no: str,
    plan_id: int,
    principal: AdminPrincipal = Depends(require_line_matching_sender),
):
    _require_matching_actor(principal, req.actor)
    try:
        return BaseResponse(
            data=MatchingNotificationReceiptView.model_validate(
                _notification_data(
                    matching_notifications.request_customer_confirmation(
                        RequestCustomerProfilesCommand(
                            MatchingPlanReference(case_no, plan_id, req.expected_version),
                            req.note, admin_actor_context(principal),
                            ExpectedVersion(req.expected_version), IdempotencyKey(req.event_key),
                            CorrelationId(f"matching-api:{req.event_key}"),
                        )
                    )
                )
            ),
            message="已建立客戶確認資訊的可靠發送任務",
        )
    except TableImageUnavailable:
        raise typed_http_error(503, 'unavailable', 'line_table_image_unavailable', '圖片服務目前無法使用，請確認服務設定後再寄送。', 'customer-confirmation') from None
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CandidateMatchingError as error:
        raise candidate_matching_http_error(error, "matching-customer-confirmation") from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/matching-confirmation-files/{token}")
def download_matching_confirmation_resume(token: str):
    raise HTTPException(status_code=410, detail="履歷下載已退役。請向工會索取新版確認資訊。")


@resume_page_router.get("/line-matching-resume", include_in_schema=False)
@resume_router.post("/api/v1/line/matching-resume/download", include_in_schema=False)
def retired_customer_resume():
    raise HTTPException(status_code=410, detail="履歷下載已退役。請向工會索取新版確認資訊。")


@router.post(
    "/orders/{case_no}/matching-plans/{plan_id}/resumes/manual-confirmation/preview",
    response_model=BaseResponse[ManualMatchingProfilesPreviewView],
)
def preview_manual_matching_plan_resumes_route(
    req: ManualMatchingProfilesPreviewRequest,
    case_no: str,
    plan_id: int,
    principal: AdminPrincipal = Depends(require_line_matching_override),
):
    _require_matching_actor(principal, req.actor)
    try:
        result = matching_notifications.preview_manual_customer_profiles(
            PreviewManualCustomerProfilesCommand(
                MatchingPlanReference(case_no, plan_id, req.expected_version),
                ManualMatchingConfirmationMethod(req.confirmation_method),
                req.reason,
                admin_actor_context(principal),
                ExpectedVersion(req.expected_version),
            )
        )
        return BaseResponse(
            data=ManualMatchingProfilesPreviewView.model_validate(
                _manual_profiles_preview_data(result)
            ),
            message="已預覽客戶履歷人工送達證據",
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/orders/{case_no}/matching-plans/{plan_id}/resumes/manual-confirmation",
    response_model=BaseResponse[ManualMatchingProfilesReceiptView],
)
def apply_manual_matching_plan_resumes_route(
    req: ManualMatchingProfilesApplyRequest,
    case_no: str,
    plan_id: int,
    principal: AdminPrincipal = Depends(require_line_matching_override),
):
    _require_matching_actor(principal, req.actor)
    try:
        result = matching_notifications.apply_manual_customer_profiles(
            ApplyManualCustomerProfilesCommand(
                MatchingPlanReference(case_no, plan_id, req.expected_version),
                ManualMatchingConfirmationMethod(req.confirmation_method),
                req.reason,
                admin_actor_context(principal),
                ExpectedVersion(req.expected_version),
                PreviewFingerprint(req.preview_fingerprint),
                IdempotencyKey(req.event_key),
                CorrelationId(f"matching-api:{req.event_key}"),
            )
        )
        return BaseResponse(
            data=ManualMatchingProfilesReceiptView.model_validate(
                _manual_profiles_receipt_data(result)
            ),
            message="客戶履歷人工送達證據已留存",
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/orders/{case_no}/matching-plans/{plan_id}/cancel",
    response_model=BaseResponse[MatchingPlanCancellationReceiptView],
)
def cancel_matching_plan_route(
    req: MatchingPlanCancellationRequest,
    case_no: str,
    plan_id: int,
    principal: AdminPrincipal = Depends(require_system_admin),
):
    _require_matching_actor(principal, req.actor)
    try:
        return BaseResponse(
            data=MatchingPlanCancellationReceiptView.model_validate(
                cancel_matching_plan(
                    case_no, plan_id, req.event_key, req.actor, req.reason, req.expected_version
                )
            ),
            message="已取消目前配對組合並保留歷史",
        )
    except ValueError as error:
        cancellation_errors = {
            "recommendation_stale": ("conflict", "推薦資料已變更，請重新讀取後再確認換人。"),
            "recommendation_has_assignment": ("domain_blocked", "本案已有正式指派，請走正式換人或請假代班流程。"),
            "recommendation_lock_release_required": ("domain_blocked", "請先完成檔期釋放的預覽與確認，再重新推薦月嫂。"),
        }
        if str(error) in cancellation_errors:
            category, message = cancellation_errors[str(error)]
            raise typed_http_error(409, category, str(error), message, "") from error
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/orders/{case_no}/matching-plans",
    response_model=BaseResponse[MatchingPlanReceiptView],
)
def create_matching_plan_version_route(
    case_no: str = Path(..., description="案件編號"),
    segments: List[Dict[str, Any]] = Body(...),
    created_by: str = Body(...),
    as_of: str = Body(...),
    event_key: str = Body(..., min_length=1, max_length=191),
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """建立或冪等取得正式多月嫂配對計畫版本。"""
    _require_matching_actor(principal, created_by)
    try:
        result = create_matching_plan_version(
            case_no=case_no,
            segments=segments,
            created_by=str(principal.username or "").strip(),
            as_of=as_of,
            event_key=event_key,
            facts_port=_matching_facts_port,
            require_willing_candidate=len(segments) == 1,
        )
        return BaseResponse(
            data=MatchingPlanReceiptView.model_validate(result),
            message="成功建立多月嫂配對計畫版本",
        )
    except _matching_plan_workflow.MatchingPlanAvailabilityConflict as error:
        labels = {
            'active_lock': '已由其他案件保留',
            'established_order_lock': '已成立案件檔期鎖定（尚未轉正式排班）',
            'assignment': '已有其他正式排班',
            'schedule': '已有服務排程',
            'staff_unavailability': '月嫂已登記不能服務',
            'requires_review': '既有排程歸屬尚待核對',
            'coverage_gap': '此段服務尚缺可用人選',
            'outside_case_period': '超出本案服務期間',
            'draft_overlap': '方案服務段落重疊',
        }
        details = []
        for reason in sorted({item.reason_code for item in error.conflicts}):
            dates = sorted({item.work_date for item in error.conflicts if item.reason_code == reason})
            date_text = '、'.join(dates[:6])
            if len(dates) > 6:
                date_text += f'等共 {len(dates)} 日'
            details.append(f"{labels.get(reason, '檔期不可用')}：{date_text}")
        response_error = typed_http_error(
            409, 'domain_blocked', 'matching_plan_staff_occupancy_conflict',
            '推薦月嫂檔期衝突，不能建立方案。' + '；'.join(details)
            + '。請返回尋找人選改選月嫂，或到服務安排調整日期後重新查詢。',
            f'matching-plan-create:{case_no}',
        )
        response_error.detail['occupancy_conflicts'] = [asdict(item) for item in error.conflicts]
        raise response_error from error
    except CandidateMatchingError as error:
        raise candidate_matching_http_error(error, f"matching-plan-create:{case_no}") from error
    except ValueError as error:
        message = str(error)
        if message == "case not found":
            status_code = 404
        elif message == "matching plan create idempotency key does not match original command":
            raise typed_http_error(
                409,
                "conflict",
                "matching_plan_create_idempotency_mismatch",
                "原建立媒合方案操作與目前內容不一致，請重新讀取後再處理。",
                f"matching-plan-create:{case_no}",
            ) from error
        elif message in {
            "case is not in negotiation stage",
            "case is not editable while an accepted plan exists",
            "case has an active availability lock",
        }:
            status_code = 409
        elif message in {
            "submitted segments must match a complete combination",
            "current willing candidate is required",
        }:
            raise typed_http_error(
                409,
                "conflict",
                "matching_candidate_no_longer_available",
                "候選月嫂或檔期已變更，請重新讀取後再選擇。",
                f"matching-plan-create:{case_no}",
            ) from error
        else:
            status_code = 422
        raise HTTPException(status_code=status_code, detail=message) from error
    except Exception:
        raise HTTPException(status_code=500, detail="建立多月嫂配對計畫版本失敗")


@router.get(
    "/orders/{case_no}/matching-plans/receipts/{event_key}",
    response_model=BaseResponse[MatchingPlanReceiptView],
)
def get_matching_plan_create_receipt_route(
    case_no: str = Path(..., description="案件編號"),
    event_key: str = Path(..., min_length=1, max_length=191, description="原建立媒合方案操作識別"),
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """Read the immutable create receipt; callers must still read current plan state separately."""
    try:
        result = get_matching_plan_create_receipt(case_no, event_key)
        return BaseResponse(data=MatchingPlanReceiptView.model_validate(result), message="已讀取建立媒合方案原操作收據")
    except ValueError as error:
        if str(error) == "matching plan create receipt not found":
            raise HTTPException(status_code=404, detail=str(error)) from error
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get(
    "/matches/recommend-staff",
    response_model=BaseResponse[list[StaffRecommendationView]],
)


def recommend_staff(
    case_no: str = Query(..., min_length=1, max_length=50, description="案件編號"),
    filter_region: bool = True,
    filter_schedule: bool = True,
    filter_babies: bool = True,
    filter_time: bool = True,
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """智慧粗篩比對月嫂推薦引擎 API (比對 clients.city/address 與檔期 7 天預留備用期)"""
    del principal
    try:
        data = query_matching_recommendations(
            case_no=case_no,
            filter_region=filter_region,
            filter_schedule=filter_schedule,
            filter_babies=filter_babies,
            filter_time=filter_time,
            connection_factory=get_connection,
            repository_factory=MySqlMatchingRecommendationRepository,
        )
        return BaseResponse(
            data=[StaffRecommendationView.model_validate(item) for item in data],
            message="成功計算月嫂智慧粗篩推薦名單",
        )
    except Exception as error:
        raise internal_query_error(
            "matching_recommendation_query_internal_error",
            "月嫂推薦名單查詢失敗。",
            "matching-recommendation-query",
        ) from error

@router.post("/matches/{match_id}/send-info-1", response_model=BaseResponse[None])
def send_info_1(
    match_id: int = Path(..., description="配對紀錄 ID"),
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """Retired writer; reliable information delivery is matching-plan owned."""
    del principal
    _raise_legacy_matching_gone(match_id)

@router.post("/matches/{match_id}/send-info-2", response_model=BaseResponse[None])
def send_info_2(
    match_id: int = Path(..., description="配對紀錄 ID"),
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """Retired writer; reliable information delivery is matching-plan owned."""
    del principal
    _raise_legacy_matching_gone(match_id)

@router.put("/matches/{match_id}/reply", response_model=BaseResponse[bool])
def reply_matching_inquiry(
    req: MatchReplyRequest,
    match_id: int = Path(..., description="配對紀錄 ID"),
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """Retired writer; willingness is matching-plan-segment owned."""
    del req, principal
    _raise_legacy_matching_gone(match_id)

@router.post("/matches/{match_id}/send-resume", response_model=BaseResponse[bool])
def send_resume_to_client(
    match_id: int = Path(..., description="配對紀錄 ID"),
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """Retired writer; reliable resume delivery is matching-plan owned."""
    del principal
    _raise_legacy_matching_gone(match_id)


@router.post("/orders/{case_no}/send-resume", response_model=BaseResponse[None])
def send_resume_for_case(
    case_no: str = Path(..., description="案件編號"),
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """Retired writer; anomaly recovery must navigate to the matching plan."""
    del principal
    raise HTTPException(
        status_code=410,
        detail={
            "code": "legacy_case_resume_writer_retired",
            "case_no": case_no,
            "replacement": "Matching Plan resumes endpoint",
        },
    )


def _contact_state_data(state) -> dict[str, Any]:
    return {
        "plan": {
            "id": state.plan.plan_id,
            "case_no": state.plan.case_no,
            "communication_version": state.plan.version,
            "status": state.plan_status,
            "is_active": 1 if state.plan_is_active else None,
        },
        "segments": [_segment_state_data(segment) for segment in state.segments],
        "all_willing": state.all_willing,
        "customer_decision": state.customer_decision.value,
        "customer_profiles_status": (
            state.customer_profiles_status.value
            if state.customer_profiles_status else None
        ),
        "customer_confirmation_status": (
            state.customer_profiles_status.value
            if state.customer_profiles_status else None
        ),
        "customer_confirmation_task_id": (
            state.customer_confirmation_task_id.value
            if state.customer_confirmation_task_id is not None else None
        ),
        "customer_profiles_manual_confirmation": (
            _manual_profiles_evidence_data(
                state.customer_profiles_manual_confirmation
            )
            if state.customer_profiles_manual_confirmation else None
        ),
    }


def _customer_confirmation_preview_data(preview, request: Request) -> dict[str, Any]:
    return {
        "case_no": preview.plan.case_no,
        "plan_id": preview.plan.plan_id,
        "expected_version": preview.plan.version,
        "order_information_1_ready": preview.order_information_1_ready,
        "order_information_2_ready": preview.order_information_2_ready,
        "weekly_service_ready": preview.weekly_service_ready,
        "weekly_service_row_count": preview.weekly_service_row_count,
        "service_period_start": preview.service_period_start,
        "service_period_end": preview.service_period_end,
        "estimated_installments": (
            {
                "deposit_amount_ntd": preview.estimated_installments.deposit_amount_ntd,
                "first_payment_amount_ntd": preview.estimated_installments.first_payment_amount_ntd,
                "second_payment_amount_ntd": preview.estimated_installments.second_payment_amount_ntd,
                "floor_fee_ntd": preview.estimated_installments.floor_fee_ntd,
                "total_amount_ntd": preview.estimated_installments.total_amount_ntd,
            }
            if getattr(preview, "estimated_installments", None) is not None
            else None
        ),
        "special_leave_reminders": list(
            getattr(preview, "special_leave_reminders", ())
        ),
        "order_information_1": [asdict(item) for item in preview.order_information_1],
        "order_information_2": [asdict(item) for item in preview.order_information_2],
        "weekly_service_rows": [
            {
                "serial_number": item.serial_number,
                "staff_id": item.staff_id,
                "staff_name": item.staff_name,
                "week_start_date": item.week_start_date,
                "week_end_date": item.week_end_date,
                "service_hours_per_day": item.service_hours_per_day,
                "weekly_work_days": item.weekly_work_days,
                "weekly_hours": item.weekly_hours,
                "special_leave_text": getattr(item, "special_leave_text", ""),
            }
            for item in preview.weekly_service_rows
        ],
        "caregiver_web_profiles": [
            {
                **asdict(item),
                "admin_preview_url": request.url_for(
                    "preview_published_staff_web_profile", staff_id=item.staff_id,
                ).path,
            }
            for item in preview.caregiver_web_profiles
        ],
        "blockers": list(preview.blockers),
        "send_allowed": preview.send_allowed,
    }


def _segment_state_data(segment) -> dict[str, Any]:
    return {
        "segment_id": segment.segment_id,
        "segment_order": segment.segment_order,
        "staff_id": segment.staff_id,
        "staff_name": segment.staff_name,
        "staff_union_no": segment.staff_union_no,
        "assigned_start_date": segment.assigned_start_date,
        "assigned_end_date": segment.assigned_end_date,
        "willingness": segment.willingness.value,
        "info_1_status": (
            segment.information_1_status.value if segment.information_1_status else None
        ),
        "info_2_status": (
            segment.information_2_status.value if segment.information_2_status else None
        ),
    }


def _notification_data(result) -> dict[str, Any]:
    return {
        "intent_id": result.intent_id,
        "line_delivery_task_id": (
            result.line_delivery_task_id.value
            if result.line_delivery_task_id else None
        ),
        "delivery_status": result.projection_status.value,
        "notification_kind": result.notification_kind.value,
    }


def _manual_profiles_evidence_data(evidence) -> dict[str, Any]:
    return {
        "event_ids": list(evidence.event_ids),
        "confirmation_method": evidence.confirmation_method.value,
        "reason": evidence.reason,
        "actor_id": evidence.actor_id,
        "preview_fingerprint": evidence.preview_fingerprint.value,
    }


def _manual_profiles_preview_data(result) -> dict[str, Any]:
    return {
        "case_no": result.plan.case_no,
        "plan_id": result.plan.plan_id,
        "expected_version": result.plan.version,
        "segment_ids": list(result.segment_ids),
        "confirmation_method": result.confirmation_method.value,
        "reason": result.reason,
        "preview_fingerprint": result.preview_fingerprint.value,
        "apply_allowed": result.apply_allowed,
    }


def _manual_profiles_receipt_data(result) -> dict[str, Any]:
    return {
        "case_no": result.plan.case_no,
        "plan_id": result.plan.plan_id,
        "communication_version": result.plan.version,
        "event_ids": list(result.evidence.event_ids),
        "confirmation_method": result.evidence.confirmation_method.value,
        "preview_fingerprint": result.evidence.preview_fingerprint.value,
        "replayed": result.replayed,
    }


def _response_data(result) -> dict[str, Any]:
    if result.idempotency_key is None:
        raise ValueError("matching response receipt is missing persisted event identity")
    return {
        "event_id": result.event_id,
        "case_no": result.plan.case_no,
        "plan_id": result.plan.plan_id,
        "segment_id": result.segment_id,
        "event_key": result.idempotency_key.value,
        "communication_version": result.plan.version,
        "source": result.source.value,
        "willingness": (
            result.caregiver_willingness.value
            if result.caregiver_willingness else None
        ),
        "customer_decision": (
            result.customer_decision.value if result.customer_decision else None
        ),
    }


def _raise_legacy_matching_gone(match_id):
    raise HTTPException(
        status_code=410,
        detail={
            "code": "legacy_matching_writer_retired",
            "match_id": match_id,
            "replacement": "Matching Plan communication endpoints",
        },
    )

@router.post("/orders/{case_no}/assign-staff", response_model=BaseResponse[bool])
def assign_staff_to_order(
    req: MatchAssignRequest,
    case_no: str = Path(..., description="案件編號"),
    principal: AdminPrincipal = Depends(require_system_admin),
):
    """Retired writer; formal staffing requires Assignment Plan Preview and Apply."""
    del req, principal
    raise HTTPException(
        status_code=410,
        detail={
            "code": "legacy_single_staff_assignment_endpoint_retired",
            "case_no": case_no,
            "replacement": "Assignment Plan Query/Preview/Apply",
        },
    )
