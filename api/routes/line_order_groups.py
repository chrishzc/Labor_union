"""
File: line_order_groups.py
Description: 提供具管理員授權的 LINE 訂單群組 compatibility 與 numbered 唯讀 API。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from api.dependencies.admin_auth import (
    admin_actor_context,
    require_line_order_group_binder,
    require_line_order_group_reader,
)
from api.dependencies.line_runtime import (
    get_line_order_group_admin_application,
    get_line_order_group_query_application,
)
from api.schemas.line_order_groups import (
    LineOrderGroupCaseStatusResponse,
    LineOrderGroupEventPageResponse,
    LineOrderGroupEventResponse,
    LineOrderGroupNumberedPageResponse,
    LineOrderGroupPageResponse,
    LineOrderGroupRecord,
    LineOrderGroupWorkspacePageResponse,
    LineOrderGroupWorkspaceRecordResponse,
    LineOrderGroupMembershipSyncResponse,
    LineOrderGroupWorkspaceEventPageResponse,
    LineOrderGroupVersionRequest,
    LineOrderGroupHistoryDeleteResponse,
)
from domains.line.order_group import (
    LineOrderGroupBindingConflict,
    LineOrderGroupBindingNotFound,
    LineOrderGroupBindingStatus,
)
from domains.line.delivery import LineDeliveryStatus
from domains.line.identities import LineDeliveryTaskId
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.line.capabilities import LineCapability
from subsystems.line.order_group_contracts import (
    DeleteLineOrderGroupHistoryCommand, LineOrderGroupWorkspaceRecord, UnbindLineOrderGroupCommand,
    SyncLineOrderGroupMembersCommand,
)
from datetime import date
from uuid import uuid4
from pydantic import BaseModel, ConfigDict, Field
from api.dependencies.admin_auth import require_customer_service_handler
from api.error_contracts import typed_http_error
from api.schemas.base import BaseResponse

router = APIRouter(prefix="/api/v1/line/order-groups", tags=["LINE Order Groups"])


class LogReminderSendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str = Field(min_length=1, max_length=50)
    staff_id: int = Field(gt=0)
    missing_from: date
    missing_through: date
    idempotency_key: str = Field(min_length=1, max_length=100)


class LogReminderItem(BaseModel):
    case_no: str
    staff_id: int
    missing_from: date
    missing_through: date
    consecutive_days: int
    group_label: str
    can_send: bool


class LogReminderPage(BaseModel):
    items: list[LogReminderItem]
    total: int
    page: int
    page_size: int


class LogReminderReceipt(BaseModel):
    task_id: int
    status: str


@router.get("/log-reminders")
def list_log_reminders(page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
                       principal: AdminPrincipal = Depends(require_line_order_group_reader)):
    raise typed_http_error(
        410,
        "gone",
        "service_day_log_reminder_retired",
        "服務日誌缺漏催繳提醒已依高齡友善裁決退役，日誌維持於 LINE 群組相簿新增。",
        "line-order-groups",
    )


@router.post("/log-reminders/send")
def send_log_reminder(body: LogReminderSendRequest,
                      principal: AdminPrincipal = Depends(require_customer_service_handler)):
    raise typed_http_error(
        410,
        "gone",
        "service_day_log_reminder_retired",
        "服務日誌缺漏催繳提醒已依高齡友善裁決退役，日誌維持於 LINE 群組相簿新增。",
        "line-order-groups",
    )

@router.get("", response_model=LineOrderGroupPageResponse)
def list_order_groups(
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
):
    page = get_line_order_group_query_application().list(
        admin_actor_context(principal),
        status=status,
        limit=limit,
    )
    return LineOrderGroupPageResponse(
        items=[_record(item) for item in page.items], total=page.total
    )


@router.get("/numbered", response_model=LineOrderGroupNumberedPageResponse)
def list_order_groups_numbered(
    status: LineOrderGroupBindingStatus | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
):
    result = get_line_order_group_query_application().list_numbered(
        admin_actor_context(principal),
        status=status.value if status else None,
        page=page,
        page_size=page_size,
    )
    return LineOrderGroupNumberedPageResponse(
        items=[_record(item) for item in result.items],
        page=result.page,
        page_size=result.page_size,
        total=result.total,
        total_pages=result.total_pages,
    )


@router.get("/workspace/numbered", response_model=LineOrderGroupWorkspacePageResponse)
def list_order_group_workspace(
    search: str | None = Query(default=None, max_length=50),
    status: LineOrderGroupBindingStatus | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
):
    actor = admin_actor_context(principal)
    result = get_line_order_group_query_application().workspace_list(
        actor, search=search.strip() or None if search else None,
        status=status.value if status else None, page=page, page_size=page_size,
    )
    return LineOrderGroupWorkspacePageResponse(
        items=[_workspace_record(item, actor) for item in result.items],
        page=result.page, page_size=result.page_size, total=result.total, total_pages=result.total_pages,
    )


@router.get("/workspace/{case_no}", response_model=LineOrderGroupWorkspaceRecordResponse)
def get_order_group_workspace(
    case_no: str = Path(min_length=1, max_length=50, pattern=r"^\S(?:.*\S)?$"),
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
):
    actor = admin_actor_context(principal)
    result = get_line_order_group_query_application().workspace_get(actor, case_no)
    if result is None:
        raise HTTPException(status_code=404, detail="找不到案件的服務群組")
    return _workspace_record(result, actor)


@router.post("/workspace/{case_no}/sync-members", response_model=LineOrderGroupMembershipSyncResponse)
def sync_order_group_members(
    body: LineOrderGroupVersionRequest,
    case_no: str = Path(min_length=1, max_length=50, pattern=r"^\S(?:.*\S)?$"),
    principal: AdminPrincipal = Depends(require_line_order_group_binder),
):
    actor = admin_actor_context(principal)
    correlation_id = CorrelationId(f"line-group-member-sync:{uuid4()}")
    try:
        result, unknown = get_line_order_group_admin_application().sync_members(SyncLineOrderGroupMembersCommand(
            case_no, ExpectedVersion(body.expected_version), actor, correlation_id,
        ))
    except LineOrderGroupBindingNotFound as error:
        raise HTTPException(status_code=404, detail="找不到案件的服務群組") from error
    except LineOrderGroupBindingConflict as error:
        raise typed_http_error(
            409, "conflict", "line_order_group_binding_conflict",
            "群組綁定或參與者已變動，請重新整理後再操作。", correlation_id.value,
        ) from error
    return LineOrderGroupMembershipSyncResponse(
        **_workspace_record(result, actor).model_dump(), unverified_count=unknown,
    )


@router.post("/workspace/{case_no}/unbind", response_model=LineOrderGroupWorkspaceRecordResponse)
def unbind_order_group_workspace(
    body: LineOrderGroupVersionRequest,
    case_no: str = Path(min_length=1, max_length=50, pattern=r"^\S(?:.*\S)?$"),
    principal: AdminPrincipal = Depends(require_line_order_group_binder),
):
    actor = admin_actor_context(principal)
    correlation_id = CorrelationId(f"line-group-unbind:{uuid4()}")
    try:
        result = get_line_order_group_admin_application().unbind(UnbindLineOrderGroupCommand(
            case_no, ExpectedVersion(body.expected_version), actor, correlation_id,
        ))
    except LineOrderGroupBindingNotFound as error:
        raise HTTPException(status_code=404, detail="找不到案件的服務群組") from error
    except LineOrderGroupBindingConflict as error:
        raise typed_http_error(
            409, "conflict", "line_order_group_binding_conflict",
            "群組綁定已變動，請重新整理後再操作。", correlation_id.value,
        ) from error
    return _workspace_record(result, actor)


@router.post("/workspace/{case_no}/delete-history", response_model=LineOrderGroupHistoryDeleteResponse)
def delete_order_group_workspace_history(
    body: LineOrderGroupVersionRequest,
    case_no: str = Path(min_length=1, max_length=50, pattern=r"^\S(?:.*\S)?$"),
    principal: AdminPrincipal = Depends(require_line_order_group_binder),
):
    correlation_id = CorrelationId(f"line-group-delete-history:{uuid4()}")
    try:
        deleted_events = get_line_order_group_admin_application().delete_history(DeleteLineOrderGroupHistoryCommand(
            case_no, ExpectedVersion(body.expected_version), admin_actor_context(principal), correlation_id,
        ))
    except LineOrderGroupBindingNotFound as error:
        raise HTTPException(status_code=404, detail="找不到案件的群組歷程") from error
    except LineOrderGroupBindingConflict as error:
        raise typed_http_error(
            409, "conflict", "line_order_group_history_conflict",
            "群組或歷程已變動。請確認案件已解除綁定，再重新操作。", correlation_id.value,
        ) from error
    return LineOrderGroupHistoryDeleteResponse(deleted_events=deleted_events)


def _workspace_record(result: LineOrderGroupWorkspaceRecord, actor: ActorContext) -> LineOrderGroupWorkspaceRecordResponse:
    can_manage = LineCapability.ORDER_GROUP_BIND.value in actor.permission_scope
    return LineOrderGroupWorkspaceRecordResponse.model_validate({
        "case_no": result.case_no,
        "status": result.status,
        "customer_name": result.customer_name,
        "bound_at": result.bound_at,
        "last_invitation_at": result.last_invitation_at,
        "members": result.members,
        "latest_event": result.latest_event,
        "binding_version": result.binding_version,
        "can_unbind": can_manage and result.group_bound,
        "can_delete_history": can_manage and not result.group_bound and result.latest_event is not None,
    })


class GroupInvitationResendView(BaseModel):
    task_id: int
    status: LineDeliveryStatus


@router.post("/workspace/{case_no}/invitations/{task_id}/resend", response_model=BaseResponse[GroupInvitationResendView])
def resend_order_group_invitation(
    case_no: str = Path(min_length=1, max_length=50, pattern=r"^[A-Za-z0-9_-]+$"),
    task_id: int = Path(gt=0),
    principal: AdminPrincipal = Depends(require_line_order_group_binder),
):
    try:
        successor, status = get_line_order_group_admin_application().resend_invitation(
            case_no, LineDeliveryTaskId(task_id), admin_actor_context(principal),
        )
    except LineOrderGroupBindingNotFound as error:
        raise typed_http_error(
            404, "not_found", "line_group_invitation_not_found", "找不到本案的原群組邀請。",
            f"group-invite-resend:{task_id}",
        ) from error
    except LineOrderGroupBindingConflict as error:
        raise typed_http_error(
            409, "conflict", "line_group_invitation_resend_conflict",
            "群組邀請狀態、收件人或群組設定已變更，請重新查詢。",
            f"group-invite-resend:{task_id}",
        ) from error
    return BaseResponse[GroupInvitationResendView](data=GroupInvitationResendView(task_id=successor.value, status=status))


@router.get("/workspace/{case_no}/events/numbered", response_model=LineOrderGroupWorkspaceEventPageResponse)
def get_order_group_workspace_events(
    case_no: str = Path(min_length=1, max_length=50, pattern=r"^\S(?:.*\S)?$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
):
    result = get_line_order_group_query_application().workspace_events(
        admin_actor_context(principal), case_no, page=page, page_size=page_size,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="找不到案件的服務群組")
    return LineOrderGroupWorkspaceEventPageResponse.model_validate(result)


@router.get("/{case_no}/status", response_model=LineOrderGroupCaseStatusResponse)
def get_order_group_case_status(
    case_no: str = Path(min_length=1, max_length=50, pattern=r"^\S(?:.*\S)?$"),
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
) -> LineOrderGroupCaseStatusResponse:
    result = get_line_order_group_query_application().case_status(admin_actor_context(principal), case_no)
    if result is None:
        raise typed_http_error(404, "not_found", "order_not_found", "找不到此案件。", uuid4().hex)
    return LineOrderGroupCaseStatusResponse.model_validate(result)


@router.get("/{case_no}", response_model=LineOrderGroupRecord)
def get_order_group(
    case_no: str,
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
):
    result = get_line_order_group_query_application().get(
        admin_actor_context(principal),
        case_no,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="找不到訂單群組綁定")
    return _record(result)


@router.get("/{case_no}/events", response_model=list[LineOrderGroupEventResponse])
def get_order_group_events(
    case_no: str,
    limit: int = Query(default=100, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
):
    events = get_line_order_group_query_application().events(
        admin_actor_context(principal),
        case_no,
        limit=limit,
    )
    return [
        LineOrderGroupEventResponse(
            event_id=event.event_id,
            case_no=event.case_no,
            event_type=event.event_type,
            actor_id=event.actor_id,
            occurred_at=event.occurred_at,
            invitation_fingerprint=event.invitation_fingerprint,
        )
        for event in events
    ]


@router.get(
    "/{case_no}/events/numbered",
    response_model=LineOrderGroupEventPageResponse,
)
def get_order_group_events_numbered(
    case_no: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    principal: AdminPrincipal = Depends(require_line_order_group_reader),
):
    result = get_line_order_group_query_application().events_numbered(
        admin_actor_context(principal),
        case_no,
        page=page,
        page_size=page_size,
    )
    return LineOrderGroupEventPageResponse(
        items=[
            LineOrderGroupEventResponse(
                event_id=event.event_id,
                case_no=event.case_no,
                event_type=event.event_type,
                actor_id=event.actor_id,
                occurred_at=event.occurred_at,
                invitation_fingerprint=event.invitation_fingerprint,
            )
            for event in result.items
        ],
        page=result.page,
        page_size=result.page_size,
        total=result.total,
        total_pages=result.total_pages,
    )


def _record(snapshot) -> LineOrderGroupRecord:
    return LineOrderGroupRecord(
        case_no=snapshot.case_no,
        group_id=snapshot.group_id.value if snapshot.group_id else None,
        status=snapshot.status.value,
        version=snapshot.version.value,
    )


__all__ = ["router"]
