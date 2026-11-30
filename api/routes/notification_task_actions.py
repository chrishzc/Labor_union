"""Session-authenticated adapters for existing LINE staff commands.

The owner applications retain validation, concurrency, idempotency and commits.
These endpoints never execute a provider or publish menus.
"""
from typing import Annotated, Literal
from dataclasses import asdict
import re
from subsystems.line.notification_handling import failure_handling
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field
from api.dependencies.admin_auth import AdminPrincipal, require_admin, require_capability, admin_actor_context, has_required_capability
from subsystems.line.capabilities import LineCapability
from api.dependencies.line_deposit import get_deposit_notifications
from api.schemas.base import BaseResponse
from api.schemas.line_identity import CanonicalLineReviewResponse
from api.schemas.notification_tasks import NotificationFailureDetailView, NotificationSource
from api.routes.line_deposit_payment import DepositReminderReceipt
from api.error_contracts import typed_http_error
from shared_kernel.identities import IdempotencyKey
from subsystems.line.deposit_notifications import DepositNotificationConflict
from subsystems.line.signing_reminder_dismissal import SigningReminderConflict, dismiss_signing_reminder
from subsystems.line.reminder_dismissal import DISMISSAL_REASON, ReminderDismissalConflict, record_reminder_dismissal
from infrastructure.mysql.line_unit_of_work import open_line_unit_of_work
from domains.line.identities import LineDeliveryTaskId

router = APIRouter(prefix='/api/v1/line/notification-task-actions', tags=['Notification Workbench'])
mobile_router = APIRouter(prefix='/api/v1/line/mobile-admin/notification-task-actions', tags=['Notification Workbench'])


class DismissCustomerBindingReminder(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    subject_reference: int = Field(gt=0)
    case_no: str = Field(min_length=1, max_length=50)
    reason: str = Field(min_length=1, max_length=500)
    idempotency_key: str = Field(min_length=1, max_length=128)


class DismissReminder(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    source: NotificationSource
    item_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128)


@router.post('/reminders/dismiss')
def dismiss_reminder(body: DismissReminder, principal: AdminPrincipal = Depends(require_admin)):
    return _dismiss_reminder(body, principal, mobile=False)


def _dismiss_reminder(body: DismissReminder, principal: AdminPrincipal, *, mobile: bool) -> BaseResponse[dict[str, bool]]:
    from api.routes.notification_tasks import current_reminder_occurrence, require_reminder_manager

    source = body.source
    require_reminder_manager(principal, source, mobile=mobile)
    actor = admin_actor_context(principal)
    request_key = IdempotencyKey(body.idempotency_key)
    signing = re.fullmatch(r'recommendation:([1-9][0-9]{0,19}):awaiting_signing:([0-9a-f]{64})', body.item_id)
    customer = re.fullmatch(r'customer_binding:([1-9][0-9]{0,19}):([^\s]{1,50})', body.item_id)
    try:
        if source == NotificationSource.RECOMMENDATION and signing:
            replayed = dismiss_signing_reminder(open_line_unit_of_work, int(signing[1]), signing[2], request_key, actor)
        elif source == NotificationSource.CUSTOMER_BINDING and customer:
            return dismiss_customer_binding_reminder(
                DismissCustomerBindingReminder(subject_reference=int(customer[1]), case_no=customer[2],
                                               reason=DISMISSAL_REASON, idempotency_key=body.idempotency_key),
                principal,
            )
        elif source != NotificationSource.CUSTOMER_BINDING and re.fullmatch(r'rd_[0-9a-f]{64}', body.item_id):
            with open_line_unit_of_work() as unit:
                replayed = record_reminder_dismissal(unit.receipts, unit.audit, source.value, body.item_id,
                    request_key, actor, lambda: current_reminder_occurrence(source, body.item_id, principal))
                if not replayed:
                    unit.commit()
        else:
            raise typed_http_error(422, 'validation', 'notification_reminder_identity_invalid',
                                   '提醒識別已失效，請重新整理待辦。', 'notification-workbench')
    except (SigningReminderConflict, ReminderDismissalConflict) as error:
        raise typed_http_error(409, 'conflict', str(error),
                               '此提醒已更新，請重新整理待辦。', 'notification-workbench') from error
    except HTTPException:
        raise
    except Exception:
        raise typed_http_error(503, 'unavailable', 'notification_reminder_dismissal_unavailable',
                               '目前無法確認移除結果，請以原操作重試。', 'notification-workbench', retryable=True) from None
    return BaseResponse(data={'dismissed': True, 'replayed': replayed})


@router.post('/customer-binding-reminder/dismiss')
def dismiss_customer_binding_reminder(body: DismissCustomerBindingReminder,
        principal=Depends(require_capability(LineCapability.IDENTITY_BINDING_MANAGE))):
    from api.dependencies.line_identity import get_line_identity_management_application
    from api.routes.notification_tasks import require_reminder_manager
    require_reminder_manager(principal, NotificationSource.CUSTOMER_BINDING)
    try:
        replayed = get_line_identity_management_application().dismiss_customer_binding_reminder(
            body.subject_reference, body.case_no, body.reason,
            IdempotencyKey(body.idempotency_key), admin_actor_context(principal))
    except (LookupError, RuntimeError) as error:
        raise typed_http_error(409, 'conflict', str(error),
            '提醒對象或操作已改變，請重新整理後核對。', 'notification-binding') from error
    return BaseResponse(data={'dismissed':True, 'replayed':replayed})


def _failure_detail(issue_key, principal):
    from api.routes.notification_tasks import failure_readback
    with open_line_unit_of_work() as unit:
        current = failure_readback(unit, unit.anomaly_rechecks.query_current(issue_key))
        if current is None:
            raise typed_http_error(409, 'conflict', 'notification_failure_changed', '此通知異常已更新，請重新整理待辦。', 'notification-failure')
        timeline = unit.notification_rules.list_case_timeline(current.case_no)
        labels = {'recipient_unavailable':'收件人尚未完成 LINE 綁定，或本案尚無可用案件群組。請先核對收件人與群組設定，再重新核對通知。',
                  'notification_configuration_unavailable':'通知設定尚未完整。請至通知內容與規則設定補齊後，再重新核對通知。',
                  'template_or_schedule_invalid':'通知內容或排程設定需要修正。請至通知內容與規則設定核對後再試。',
                  'notification_source_not_currently_applicable':'案件狀況已改變，原通知目前已不適用。請返回並重新整理待辦。'}
        sources = []
        active_task_ids = set()
        task_records = []
        for task_id in current.related_task_ids:
            task = unit.delivery_tasks.get(LineDeliveryTaskId(task_id))
            if task is None:
                raise typed_http_error(503, 'unavailable', 'notification_failure_task_unavailable', '原寄送工作暫時無法核對，請重試。', 'notification-failure')
            if task.status.value in ('pending','processing','failed','retryable_failed'):
                active_task_ids.add(task_id)
            record = unit.delivery_tasks.get_admin(LineDeliveryTaskId(task_id))
            if record is None:
                raise typed_http_error(503, 'unavailable', 'notification_failure_task_unavailable', '原寄送工作暫時無法核對，請重試。', 'notification-failure')
            task_records.append(record)
        source_tasks = dict(current.source_task_ids)
        for identity in current.unresolved_source_ids:
            if identity not in source_tasks:
                raise typed_http_error(503, 'unavailable', 'notification_failure_source_unavailable', '原通知工作暫時無法完整核對，請重試。', 'notification-failure')
            has_original_work = bool(active_task_ids.intersection(source_tasks[identity]))
            row = next((r for r in timeline if r['source_event_id'] == identity), None)
            if row is None:
                raise typed_http_error(503, 'unavailable', 'notification_failure_source_unavailable', '原通知資料暫時無法核對，請重試。', 'notification-failure')
            preview = unit.notification_rules.preview_manual_replay(identity)
            pending = identity in current.replay_in_progress_source_ids
            sources.append({'source_event_id':identity, 'event_code':row['event_code'],
                'can_replay':bool(preview['can_replay'] and not pending and not has_original_work and has_required_capability(principal, LineCapability.CONFIG_MANAGE.value)),
                'unavailable_reason':'原補送工作尚未完成，仍在排隊、寄送或等待重試，尚未確認送達。請查看下方原寄送工作，完成前不另建補送。' if pending else
                    '本筆通知已有原寄送工作，請接續下方原工作的重試或取消入口處理，不另建補送。' if has_original_work else
                    labels.get(preview['unavailable_reason'], '目前無法確認補送資格，請核對通知設定與原案件資料後重新核對。') if not preview['can_replay'] else
                    None if has_required_capability(principal, LineCapability.CONFIG_MANAGE.value) else '目前帳號沒有補送通知的權限，請由有權限的工會人員處理。'})
        handling = failure_handling(current, task_records, admin_actor_context(principal), issue_key,
            can_replay=any(s['can_replay'] for s in sources))
        return {'handling': asdict(handling), 'case_no':current.case_no,'notification_reason':current.notification_reason.value,'sources':sources,
                'related_task_ids':list(current.related_task_ids)}


@router.get('/notification-failures/{issue_key}/query', response_model=BaseResponse[NotificationFailureDetailView])
def notification_failure_detail(issue_key: Annotated[str, Path(pattern=r'^ci_[0-9a-f]{64}$')],
                                principal=Depends(require_capability(LineCapability.MONITOR_READ))):
    return BaseResponse(data=_failure_detail(issue_key, principal))




class MobileAuth(BaseModel):
    model_config = ConfigDict(extra='forbid')
    line_id_token: str = Field(min_length=1, max_length=4096)


def _mobile(token, capability):
    from api.routes.line_mobile_admin import _mobile_admin_context
    return _mobile_admin_context(token, capability)[0]


class MobileDismissCustomerBindingReminder(DismissCustomerBindingReminder, MobileAuth):
    pass


class MobileDismissReminder(DismissReminder, MobileAuth):
    pass


@mobile_router.post('/reminders/dismiss')
def mobile_dismiss_reminder(body: MobileDismissReminder):
    principal = _mobile(body.line_id_token, None)
    return _dismiss_reminder(body, principal, mobile=True)


@mobile_router.post('/customer-binding-reminder/dismiss')
def mobile_dismiss_customer_binding_reminder(body: MobileDismissCustomerBindingReminder):
    principal = _mobile(body.line_id_token, LineCapability.IDENTITY_BINDING_MANAGE)
    return dismiss_customer_binding_reminder(body, principal)


@mobile_router.post('/notification-failures/{issue_key}/query', response_model=BaseResponse[NotificationFailureDetailView])
def mobile_notification_failure_detail(issue_key: Annotated[str, Path(pattern=r'^ci_[0-9a-f]{64}$')], body: MobileAuth):
    return BaseResponse(data=_failure_detail(issue_key, _mobile(body.line_id_token, LineCapability.MONITOR_READ)))


from api.schemas.line_notification_rules import ApplyLineNotificationManualReplayRequest


class MobileNotificationReplay(ApplyLineNotificationManualReplayRequest, MobileAuth):
    pass


@mobile_router.post('/notification-sources/{source_event_id}/replay')
def mobile_notification_replay(source_event_id: Annotated[int, Path(gt=0)], body: MobileNotificationReplay, request: Request):
    from api.routes.line_notification_rules import apply_notification_manual_replay
    principal = _mobile(body.line_id_token, LineCapability.CONFIG_MANAGE)
    return apply_notification_manual_replay(source_event_id,
        ApplyLineNotificationManualReplayRequest(**body.model_dump(exclude={'line_id_token'})), request, principal)


class DepositReminder(BaseModel):
    model_config = ConfigDict(extra='forbid')
    case_no: str = Field(min_length=1, max_length=50)
    expected_version: int = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=128)


@router.post('/deposit-reminder', response_model=BaseResponse[DepositReminderReceipt])
def deposit_reminder(body: DepositReminder, principal=Depends(require_capability(LineCapability.TASK_SEND))):
    try:
        identity, status = get_deposit_notifications().send_reminder(body.case_no, body.expected_version,
            IdempotencyKey(body.idempotency_key), admin_actor_context(principal))
        return BaseResponse(data={'task_id':identity, 'delivery_status':status}, message='已建立寄送工作，尚未證明送達。')
    except DepositNotificationConflict as error:
        messages = {
            'deposit_contract_not_completed':'客戶與所有月嫂尚未完成簽約，請完成雙方簽約後再提醒繳款。',
            'deposit_customer_not_bound':'客戶尚未綁定 LINE，請先完成身分綁定。',
            'deposit_payment_details_incomplete':'繳費資訊尚未完整，請核對到期日、銀行代碼與虛擬帳號。',
            'deposit_liff_not_configured':'尚未設定繳費頁面，請先完成 LIFF 設定。',
        }
        raise typed_http_error(409, 'conflict', str(error), messages.get(str(error),
            '繳費資料或狀態已更新，請重新整理後再操作。'), 'notification-deposit') from error


@mobile_router.post('/registrations/{identity}/query')
def mobile_registration_query(identity:int,body:MobileAuth):
    from api.routes.registration_applications import application_detail
    principal = _mobile(body.line_id_token, None)
    return application_detail(identity,principal,get_registration_review_application())


from api.routes.registration_applications import ApprovalRequest
from api.dependencies.registration_applications import get_registration_review_application
from api.schemas.line_tasks import LineTaskActionRequest
from api.schemas.runtime_health import AlertAdminTargetRequest, AlertAdminTargetApplyRequest, AlertTargetEnabledRequest, AlertTargetEnabledApplyRequest


class MobileRegistrationApproval(ApprovalRequest, MobileAuth):
    pass


@mobile_router.post('/registrations/{identity}/approve')
def mobile_registration_approve(identity:int,body:MobileRegistrationApproval):
    from api.routes.registration_applications import approve_application
    principal = _mobile(body.line_id_token, LineCapability.REVIEW_DECIDE)
    return approve_application(identity,ApprovalRequest(expected_version=body.expected_version),principal,get_registration_review_application())


@mobile_router.post('/delivery/{identity}/query')
def mobile_delivery_query(identity:int,body:MobileAuth):
    from api.routes.line_tasks import task_detail
    return task_detail(identity,_mobile(body.line_id_token,LineCapability.TASK_READ))


class MobileTaskControl(LineTaskActionRequest, MobileAuth):
    pass


@mobile_router.post('/delivery/{identity}/{action}')
def mobile_delivery_control(identity:int,action:Literal['cancel','retry'],body:MobileTaskControl,request:Request):
    from api.routes.line_tasks import cancel_task,retry_task
    principal=_mobile(body.line_id_token,LineCapability.TASK_CONTROL)
    return {'cancel':cancel_task,'retry':retry_task}[action](identity,LineTaskActionRequest(**body.model_dump(exclude={'line_id_token'})),request,principal)


from api.schemas.runtime_health import SystemStatusResponse
from infrastructure.runtime.monitor_state import runtime_monitor_state
from subsystems.line.runtime_status_query import RuntimeStatusQuery


def get_runtime_status_query():
    return RuntimeStatusQuery(open_line_unit_of_work, runtime_monitor_state.list_status)


@mobile_router.post('/runtime/query', response_model=BaseResponse[SystemStatusResponse])
def mobile_runtime_query(body:MobileAuth):
    _mobile(body.line_id_token,LineCapability.MONITOR_READ)
    try:
        return BaseResponse(data=SystemStatusResponse.model_validate(get_runtime_status_query().query()))
    except Exception as error:
        raise typed_http_error(503, 'unavailable', 'runtime_status_unavailable',
                               '系統狀態暫時無法讀取，請稍後再試。', 'runtime-status', retryable=True) from error


def has_alert_manager(principal):
    from api.dependencies.admin_auth import has_required_capability
    return has_required_capability(principal,LineCapability.ALERT_MANAGE.value)


class MobileTargetPreview(AlertAdminTargetRequest,MobileAuth):
    pass


class MobileTargetApply(AlertAdminTargetApplyRequest,MobileAuth):
    pass


@mobile_router.post('/runtime/add/preview')
def mobile_target_preview(body:MobileTargetPreview):
    from api.routes.runtime_health import preview_add_admin_target
    principal=_mobile(body.line_id_token,LineCapability.ALERT_MANAGE)
    return preview_add_admin_target(AlertAdminTargetRequest(**body.model_dump(exclude={'line_id_token'})),principal)


@mobile_router.post('/runtime/add')
def mobile_target_apply(body:MobileTargetApply,request:Request):
    from api.routes.runtime_health import add_admin_target
    principal=_mobile(body.line_id_token,LineCapability.ALERT_MANAGE)
    return add_admin_target(AlertAdminTargetApplyRequest(**body.model_dump(exclude={'line_id_token'})),request,principal)


class MobileTargetTogglePreview(AlertTargetEnabledRequest,MobileAuth):
    pass


class MobileTargetToggleApply(AlertTargetEnabledApplyRequest,MobileAuth):
    pass


@mobile_router.post('/runtime/{identity}/toggle/preview')
def mobile_target_toggle_preview(identity:int,body:MobileTargetTogglePreview):
    from api.routes.runtime_health import preview_set_target_enabled
    principal=_mobile(body.line_id_token,LineCapability.ALERT_MANAGE)
    return preview_set_target_enabled(identity,AlertTargetEnabledRequest(**body.model_dump(exclude={'line_id_token'})),principal)


@mobile_router.post('/runtime/{identity}/toggle')
def mobile_target_toggle_apply(identity:int,body:MobileTargetToggleApply,request:Request):
    from api.routes.runtime_health import set_target_enabled
    principal=_mobile(body.line_id_token,LineCapability.ALERT_MANAGE)
    return set_target_enabled(identity,AlertTargetEnabledApplyRequest(**body.model_dump(exclude={'line_id_token'})),request,principal)


@mobile_router.post('/identity/{identity}/query',response_model=BaseResponse[CanonicalLineReviewResponse])
def mobile_identity_query(identity:Annotated[int,Path(gt=0)],body:MobileAuth):
    _mobile(body.line_id_token,LineCapability.REVIEW_READ)
    from api.dependencies.line_identity import get_line_identity_review_application
    from api.routes.line_mobile_admin import _review_view
    from domains.line.identities import LineReviewRequestId
    from subsystems.line.identity_review_application import LineReviewNotFoundError
    try:
        item=get_line_identity_review_application().get(LineReviewRequestId(identity))
    except LineReviewNotFoundError:
        raise typed_http_error(404,'not_found','line_review_not_found','此身分審核事項已更新，請重新整理。','notification-identity') from None
    return BaseResponse(data=_review_view(item))
