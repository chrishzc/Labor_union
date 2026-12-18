"""
File: notification_tasks.py
Description: 提供桌面與 LIFF 共用的唯讀通知待辦分頁與單筆操作投影。
"""
from dataclasses import asdict, replace
from collections.abc import Callable, Iterator, Sequence
import re
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from api.dependencies.admin_auth import require_admin, admin_actor_context, has_required_capability
from api.dependencies.import_field_issues import build_import_field_issues_query
from api.dependencies.line_identity import get_line_identity_review_application
from api.dependencies.registration_applications import get_registration_review_query_application
from api.dependencies.staff_applications import staff_application_review
from infrastructure.redis.staff_application_staging_repository import StaffApplicationStagingError
from api.dependencies.staff_profile_change import staff_profile_change_staging
from api.dependencies.line_runtime import get_line_order_group_query_application, get_line_delivery_task_admin_application
from api.dependencies.service_start import get_service_start_application
from api.dependencies.line_deposit import get_deposit_notifications
from api.dependencies.payment_overdue_reminders import get_payment_overdue_reminders
from api.error_contracts import typed_http_error
from api.schemas.base import BaseResponse
from api.schemas.errors import GlobalTypedErrorResponseView
from api.schemas.notification_tasks import (
    MobileNotificationQuery, NotificationCategory, NotificationCursor, NotificationItem as Item,
    NotificationPage, NotificationSource as Source, NotificationSourceView, NotificationWorkSource,
)
from domains.anomalies.current_issue import CurrentIssueProjection
from subsystems.anomalies.current_issue_query import CurrentIssueCursorCodec, CurrentIssueListRequest
from subsystems.line.notification_failure_current_fact import (
    LineNotificationFailureCurrentFactQuery, LineNotificationFailureCurrentFactReadback,
    LineNotificationFailureReason, LineNotificationUnresolvedReason,
    build_line_notification_failure_recheck_intent,
)
from domains.line.review import LineReviewStatus
from domains.line.identity_binding import LineBindingSubjectType
from subsystems.line.identity_management_contracts import LineIdentityCandidateQuery
from domains.line.delivery import LineDeliveryStatus, LineDeliveryTaskId
from infrastructure.mysql.line_unit_of_work import open_line_unit_of_work
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.runtime.monitor_state import runtime_monitor_state
from shared_kernel.clock import SystemBusinessClock
from subsystems.line.capabilities import LineCapability as Cap
from subsystems.line.review_contracts import LineReviewListQuery
from subsystems.line.candidate_contact_coordination_worker import query_manual_followups
from subsystems.line.delivery_admin_contracts import LineDeliveryAdminQuery, LineDeliveryAdminRecord
from subsystems.line.delivery_contracts import LineProviderOutcomeType
from subsystems.line.cancellation_notifications import current_cancellation_notice_delivery
from subsystems.line.order_group_application import current_group_invitation_delivery
from subsystems.line.ports import LineUnitOfWorkPort
from subsystems.line.reminder_dismissal import (
    REMINDER_DISMISSED, is_reminder_dismissed, reminder_aggregate_type, reminder_member_id, reminder_occurrence_id,
)
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.line.payment_overdue_reminders import reminder_text as payment_text
from subsystems.line.deposit_notifications import deposit_notification_payload, REMINDER
from api.routes.line_deposit_payment import deposit_reminder_blocker
from api.routes.line_payment_receipt_notifications import application as get_payment_receipt_notifications

router = APIRouter(tags=['Notification Workbench'])
_ADMIN_QUERY_ERRORS = {
    401: {"model": GlobalTypedErrorResponseView, "description": "需要有效的管理員驗證。"},
}
SIZE = 25
# Capabilities match the original owner entry points, including mobile auth.
SOURCES = {
    Source.REGISTRATION: ('服務登記', 'review', None),
    Source.IDENTITY: ('身分綁定審核', 'review', Cap.REVIEW_READ),
    Source.CUSTOMER_BINDING: ('客戶綁定人工提醒', 'review', Cap.IDENTITY_BINDING_READ),
    Source.STAFF_BINDING: ('月嫂綁定人工提醒', 'review', Cap.IDENTITY_BINDING_READ),
    Source.STAFF_PROFILE: ('月嫂資料異動', 'review', 'data_browser.write'),
    Source.STAFF_APPLICATION: ('新月嫂申請待審核', 'review', 'data_browser.write'),
    Source.IMPORT_FIELDS: ('進件資料待修正', 'review', 'data_browser.read'),
    Source.FOLLOWUP: ('月嫂回覆待跟進', 'review', Cap.MATCHING_READ),
    Source.RECOMMENDATION: ('推薦確認與簽約', 'review', Cap.MATCHING_READ),
    Source.SERVICE_START: ('服務中換人', 'review', Cap.MATCHING_OVERRIDE),
    Source.DEPOSIT: ('訂金通知待處理', 'reminder', Cap.TASK_READ),
    Source.RECEIPT: ('帳款已入帳，待人員確認通知', 'reminder', Cap.CUSTOMER_SERVICE_HANDLE),
    Source.GROUP: ('訂金已付尚未建群', 'reminder', Cap.ORDER_GROUP_READ),
    Source.OVERDUE: ('各期款項逾期', 'reminder', Cap.CUSTOMER_SERVICE_HANDLE),
    Source.DELIVERY: ('LINE 寄送異常', 'support', Cap.TASK_READ),
    Source.NOTIFICATION_FAILURE: ('LINE 通知建立異常', 'support', Cap.MONITOR_READ),
    Source.RUNTIME: ('系統狀態', 'support', Cap.MONITOR_READ),
}


def _allowed(principal, source):
    capability = SOURCES[source][2]
    return capability is None or has_required_capability(principal, str(capability))


_WORK_CATEGORIES: tuple[tuple[NotificationCategory, str, tuple[Source, ...]], ...] = (
    ('applications', '申請與資料', (Source.REGISTRATION, Source.STAFF_APPLICATION, Source.STAFF_PROFILE, Source.IMPORT_FIELDS)),
    ('identity', 'LINE 身分', (Source.IDENTITY, Source.CUSTOMER_BINDING, Source.STAFF_BINDING)),
    ('coordination', '媒合、簽約與交接', (Source.FOLLOWUP, Source.RECOMMENDATION, Source.SERVICE_START)),
    ('payments', '款項', (Source.RECEIPT,)),
    ('groups', '案件群組', (Source.GROUP,)),
    ('delivery_issues', '通知寄送異常', (Source.DELIVERY, Source.NOTIFICATION_FAILURE)),
)
_DESKTOP_ONLY_SOURCES = frozenset({Source.STAFF_APPLICATION, Source.STAFF_PROFILE, Source.IMPORT_FIELDS})
_DESKTOP_ONLY_CATALOG_SOURCES = _DESKTOP_ONLY_SOURCES | {Source.DELIVERY, Source.NOTIFICATION_FAILURE}
REMINDER_MANAGEMENT_CAPABILITIES: dict[Source, str] = {
    Source.REGISTRATION: Cap.REVIEW_DECIDE,
    Source.IDENTITY: Cap.REVIEW_DECIDE,
    Source.CUSTOMER_BINDING: Cap.IDENTITY_BINDING_MANAGE,
    Source.STAFF_BINDING: Cap.IDENTITY_BINDING_MANAGE,
    Source.STAFF_PROFILE: 'data_browser.write',
    Source.IMPORT_FIELDS: 'data_browser.write',
    Source.FOLLOWUP: Cap.MATCHING_OVERRIDE,
    Source.RECOMMENDATION: Cap.MATCHING_OVERRIDE,
    Source.SERVICE_START: Cap.MATCHING_OVERRIDE,
    Source.DEPOSIT: Cap.TASK_SEND,
    Source.RECEIPT: Cap.CUSTOMER_SERVICE_HANDLE,
    Source.GROUP: Cap.ORDER_GROUP_BIND,
    Source.OVERDUE: Cap.CUSTOMER_SERVICE_HANDLE,
    Source.DELIVERY: Cap.TASK_CONTROL,
    Source.NOTIFICATION_FAILURE: Cap.CONFIG_MANAGE,
}


def _load_staff_identities(staff_ids: set[int]) -> dict[int, tuple[str | None, str | None]]:
    if not staff_ids:
        return {}
    ordered = sorted(staff_ids)
    placeholders = ",".join("%s" for _ in ordered)
    try:
        connection = get_connection()
    except Exception:
        return {}
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT id, union_no, name FROM staff WHERE id IN ({placeholders})",
                tuple(ordered),
            )
            rows = cursor.fetchall() or ()
        result: dict[int, tuple[str | None, str | None]] = {}
        for row in rows:
            sid = int(row["id"])
            union_no = str(row.get("union_no") or "").strip() or None
            name = str(row.get("name") or "").strip() or None
            result[sid] = (union_no, name)
        return result
    except Exception:
        return {}
    finally:
        connection.close()


def _format_staff_person(
    staff_id: int,
    identities: dict[int, tuple[str | None, str | None]],
) -> str:
    union_no, name = identities.get(staff_id, (None, None))
    if union_no and name:
        return f"{union_no} {name}"
    if name:
        return f"{name} (#{staff_id})"
    return f"月嫂 #{staff_id}"


def _catalog(principal, *, mobile=False):
    return [
        NotificationSourceView(source=source, label=SOURCES[source][0], group=SOURCES[source][1],
                               category_id=category_id, category_label=category_label)
        for category_id, category_label, sources in _WORK_CATEGORIES
        for source in sources
        if not (mobile and source in _DESKTOP_ONLY_CATALOG_SOURCES) and _allowed(principal, source)
    ]


def _item(source, identity, title, summary, reason, *, occurrence: Sequence[str | int | None] | None = None,
          members: Sequence[str | int] = (), **kwargs):
    dismissal_id = (reminder_occurrence_id(source.value, str(identity), (*(occurrence or ()), *members))
                    if occurrence is not None or members else None)
    item = Item(id=f'{source.value}:{identity}', source=source, group=SOURCES[source][1],
                title=title, summary=summary, reason=reason, dismissal_id=dismissal_id, **kwargs)
    item._dismissal_member_ids = tuple(reminder_member_id(source.value, str(identity), member) for member in members)
    return item


def can_manage_reminders(principal: AdminPrincipal, source: Source) -> bool:
    capability = REMINDER_MANAGEMENT_CAPABILITIES.get(source)
    return capability is not None and _allowed(principal, source) and has_required_capability(principal, capability)


def require_reminder_manager(principal: AdminPrincipal, source: Source, *, mobile: bool = False) -> None:
    if source not in REMINDER_MANAGEMENT_CAPABILITIES or (mobile and source in _DESKTOP_ONLY_CATALOG_SOURCES):
        raise typed_http_error(404, 'not_found', 'notification_source_not_found',
                               '此來源沒有移除提醒入口。', 'notification-workbench')
    if not can_manage_reminders(principal, source):
        raise typed_http_error(403, 'forbidden', 'notification_source_forbidden',
                               '目前帳號沒有移除這類提醒的權限。', 'notification-workbench')


def _dismissed_reminder_ids(source: Source) -> frozenset[str]:
    with open_line_unit_of_work() as unit:
        return unit.audit.list_aggregate_identities(reminder_aggregate_type(source.value), REMINDER_DISMISSED)


def _raw_pages(source: Source, principal: AdminPrincipal) -> Iterator[NotificationPage]:
    cursor: int | str | None = 0
    visited: set[int | str] = set()
    while cursor is not None:
        if cursor in visited:
            raise RuntimeError('notification_source_cursor_repeated')
        visited.add(cursor)
        page = _read_source(source, cursor, principal)
        yield page
        cursor = page.next_cursor


def current_reminder_occurrence(
    source: Source, occurrence_id: str, principal: AdminPrincipal,
) -> tuple[str, ...] | None:
    for page in _raw_pages(source, principal):
        for item in page.items:
            if item.dismissal_id != occurrence_id:
                continue
            recorded = _dismissed_reminder_ids(source)
            if is_reminder_dismissed(occurrence_id, item._dismissal_member_ids, recorded):
                return None
            members = item._dismissal_member_ids
            if item.failure is not None and item.failure.related_task_ids:
                with open_line_unit_of_work() as unit:
                    aliases = (
                        unit.delivery_tasks.get_admin(LineDeliveryTaskId(task_id))
                        for task_id in item.failure.related_task_ids
                    )
                    members += tuple(
                        _delivery_reminder_id(task)
                        for task in aliases if task is not None and task.status in _ATTENTION_STATUSES
                    )
            return tuple(member for member in members if member not in recorded)
    return None


def _project_reminder_page(source: Source, cursor: int | str, principal: AdminPrincipal) -> NotificationPage:
    page = _read_source(source, cursor, principal)
    if source not in REMINDER_MANAGEMENT_CAPABILITIES or source == Source.CUSTOMER_BINDING:
        if page.total == 0 and page.next_cursor is not None:
            return page.model_copy(update={'next_cursor': None})
        return page
    if not page.items and page.total == 0:
        return page.model_copy(update={'next_cursor': None}) if page.next_cursor is not None else page
    if not page.items and page.total is None:
        return page
    dismissed = _dismissed_reminder_ids(source)
    can_manage = can_manage_reminders(principal, source)

    def is_dismissed(item: Item) -> bool:
        return is_reminder_dismissed(item.dismissal_id, item._dismissal_member_ids, dismissed)

    items = [
        item.model_copy(update={'can_dismiss': can_manage and (item.can_dismiss or item.dismissal_id is not None)})
        for item in page.items if not is_dismissed(item)
    ]
    total = page.total
    if total and dismissed:
        pages = (page,) if cursor == 0 and page.next_cursor is None else _raw_pages(source, principal)
        total = sum(not is_dismissed(item) for raw_page in pages for item in raw_page.items)
    next_cursor = page.next_cursor
    if total == 0 or (cursor == 0 and total is not None and len(items) >= total):
        next_cursor = None
    return page.model_copy(update={'items': items, 'total': total, 'next_cursor': next_cursor})


def query_source(source, cursor, principal):
    if source == Source.CUSTOMER_SERVICE:
        raise typed_http_error(410, 'conflict', 'customer_service_retired',
                               '客服工單提醒已停用。請於 LINE 官方帳號處理留言。', 'notification-workbench')
    if source == Source.LEAVE:
        raise typed_http_error(410, 'conflict', 'legacy_leave_todo_retired',
                               '舊請假申請僅供歷史查閱。請從原案件調整排班。', 'notification-workbench')
    if source == Source.LOG:
        raise typed_http_error(410, 'conflict', 'service_day_log_reminder_retired',
                               '服務日誌缺漏催繳提醒已依高齡友善裁決退役，日誌維持於 LINE 群組相簿新增。', 'notification-workbench')
    if not _allowed(principal, source):
        raise typed_http_error(403, 'forbidden', 'notification_source_forbidden',
                               '目前帳號沒有查看此類事項的權限。', 'notification-workbench')
    if source != Source.NOTIFICATION_FAILURE and not isinstance(cursor, int):
        raise typed_http_error(422, 'validation', 'notification_cursor_invalid', '分頁已失效，請重新整理。', 'notification-workbench')
    if source == Source.NOTIFICATION_FAILURE and isinstance(cursor, int) and cursor != 0:
        raise typed_http_error(422, 'validation', 'notification_cursor_invalid', '分頁已失效，請重新整理。', 'notification-workbench')
    try:
        return _project_reminder_page(source, cursor, principal)
    except HTTPException:
        raise
    except Exception:
        # Never expose raw SQL/provider payload or turn failed reads into zero.
        raise typed_http_error(503, 'unavailable', 'notification_source_unavailable',
                               '此類事項暫時無法讀取，請重新整理。', 'notification-workbench', retryable=True) from None


def _read_source(source, cursor, principal):
    if source == Source.NOTIFICATION_FAILURE:
        return _notification_failures(cursor)
    page = cursor + 1
    actor = admin_actor_context(principal)
    now = SystemBusinessClock().now()
    items = []
    total = None
    if source == Source.REGISTRATION:
        rows = get_registration_review_query_application().pending_registrations(after_id=cursor, limit=SIZE)
        items = [
            _item(source, row.registration_id,
                  '非市民申請待審核' if row.registration_kind == 'non_citizen' else '服務登記待審核',
                  '已提交需求表單，請核對申請內容。', '請從原申請進入審核。',
                  reference_id=row.registration_id, time=row.submitted_at_utc.isoformat(),
                  occurrence=(row.submitted_at_utc.isoformat(),))
            for row in rows if row.status == 'pending'
        ]
        return NotificationPage(items=items, next_cursor=rows[-1].registration_id if len(rows) == SIZE else None)
    if source == Source.IDENTITY:
        result = get_line_identity_review_application().list(LineReviewListQuery(
            statuses=(LineReviewStatus.PENDING,), page=page, page_size=SIZE))
        total = result.total
        items = [_item(source, r.request_id.value, '身分綁定待審核', '請核對申請身分及目前綁定。',
                       '此申請仍在原身分審核佇列。', reference_id=r.request_id.value, occurrence=(),
                       person={'customer':'客戶','staff':'月嫂','admin':'工會人員'}.get(r.subject_type.value if r.subject_type else '', '申請人')) for r in result.items]
    elif source in (Source.CUSTOMER_BINDING, Source.STAFF_BINDING):
        from api.routes.line_identity_management import _application
        is_customer = source == Source.CUSTOMER_BINDING
        role = LineBindingSubjectType.CUSTOMER if is_customer else LineBindingSubjectType.STAFF
        result = _application().binding_reminders(LineIdentityCandidateQuery(role, page=page, page_size=SIZE))
        total = result.total
        if is_customer:
            can_manage = can_manage_reminders(principal, source)
            for row in result.items:
                reference_id = int(row.subject_reference)
                case_no = row.case_no or ''
                items.append(_item(source, f'{reference_id}:{case_no}', '人工提醒客戶綁定 LINE',
                                   '本案客戶尚未綁定 LINE。', '完成綁定，或案件取消、完工後，此事項自動移除。',
                                   reference_id=reference_id, case_no=row.case_no, person=row.subject_name,
                                   tag='待人工提醒',
                                   can_dismiss=can_manage and reference_id > 0 and bool(case_no.strip())))
        else:
            items = [
                _item(source, row.subject_reference, '人工提醒月嫂綁定 LINE',
                      '請透過電話等既有聯絡方式，提醒本人加入官方帳號並完成身分綁定。',
                      '尚未綁定 LINE，需透過其他方式聯絡。完成綁定，或月嫂停用、暫停、退役後，此事項自動移除。',
                      reference_id=int(row.subject_reference), case_no=row.case_no, person=row.subject_name,
                      tag='待人工提醒', recipient=row.phone,
                      occurrence=(row.last_revocation_event_id, row.last_reactivation_event_id),
                      message='請加入工會 LINE 官方帳號並完成月嫂身分綁定。月嫂請核對姓名、身分證字號與生日。')
                for row in result.items
            ]
    elif source == Source.STAFF_APPLICATION:
        try:
            rows = staff_application_review().staging.list("pending")
        except StaffApplicationStagingError as exc:
            raise typed_http_error(503, "unavailable", exc.code,
                                   "新月嫂申請暫時無法查詢。", "staff-application-notifications",
                                   retryable=True) from None
        current = rows[cursor * SIZE:(cursor + 1) * SIZE]
        items = [_item(source, row.id, "新月嫂申請待審核", "已送出新月嫂申請。",
                       "請到月嫂名冊核對申請內容。", time=row.submitted_at.isoformat(),
                       expected_version=row.version) for row in current]
        return NotificationPage(items=items, total=len(rows),
                                next_cursor=cursor + 1 if (cursor + 1) * SIZE < len(rows) else None)
    elif source == Source.STAFF_PROFILE:
        rows, next_cursor = staff_profile_change_staging().pending(cursor, SIZE)
        staff_ids = {int(row["staff_id"]) for row in rows}
        identities = _load_staff_identities(staff_ids)
        items = [_item(source, row['id'], '月嫂資料異動待審核', '月嫂已提出資料異動。',
                       '請核對異動前後內容。', reference_id=row['id'],
                       person=_format_staff_person(int(row['staff_id']), identities),
                       expected_version=row['version'], occurrence=(row['version'],)) for r in rows for row in (r,)]
        return NotificationPage(items=items, next_cursor=next_cursor if rows else None)
    elif source == Source.IMPORT_FIELDS:
        connection = get_connection()
        try:
            result = build_import_field_issues_query(connection).query_page(page=page, page_size=SIZE)
            can_skip = has_required_capability(principal, "data_browser.write")
            items = [
                _item(source, entry.case_no, '進件資料待修正', f'{len(entry.issues)} 項欄位問題待修正。',
                      '請至客戶名冊核對同案欄位。', case_no=entry.case_no,
                      members=tuple(sorted({
                          f'{issue.source}:{issue.source_generation or ""}' for issue in entry.issues
                      })),
                      import_field_issues=[issue.as_dict() if can_skip else
                                            issue.as_dict() | {"optional_skip_review_identity": None}
                                            for issue in entry.issues])
                for entry in result.items
            ]
            return NotificationPage(items=items, total=result.total,
                                    next_cursor=result.next_page - 1 if result.next_page is not None else None)
        finally:
            connection.close()
    elif source == Source.FOLLOWUP:
        result = query_manual_followups(get_connection, now, page=page, limit=SIZE)
        total = result.total
        items = [_item(source, r.pool_id, '月嫂回覆待跟進', f'{r.reminder_count} 位月嫂待跟進。',
                       '24 小時只作內部提醒，不阻擋月嫂回覆。', case_no=r.case_no, reference_id=r.pool_id,
                       time=str(r.reminder_due_at), occurrence=(), members=r.information_event_ids) for r in result.items]
    elif source == Source.RECOMMENDATION:
        with open_line_unit_of_work() as unit:
            total = unit.matching_notifications.customer_recommendation_followup_count(now)
            rows = unit.matching_notifications.customer_recommendation_followups(now, limit=SIZE, offset=cursor*SIZE)
        titles = {'awaiting_signing':'客戶已接受配對，待辦簽約', 'reply_reminder':'推薦確認待跟進', 'response_failed':'客戶回覆待工會處理'}
        can_manage = has_required_capability(principal, str(Cap.MATCHING_OVERRIDE))
        items = [_item(source, (f'{r.plan_id}:{r.status}:{r.signing_reminder_occurrence}' if r.signing_reminder_occurrence
                               else f'{r.plan_id}:{r.status}'), titles[r.status], r.failure_reason or '請接續本案原有工作流程。',
                       '7 天只作內部提醒，仍可接受配對；簽約與訂金付款可先後發生。', case_no=r.case_no,
                       tag='待簽約' if r.status=='awaiting_signing' else '待跟進',
                       can_dismiss=can_manage and r.signing_reminder_occurrence is not None,
                       occurrence=(r.notification_occurrence,) if r.status != 'awaiting_signing' else None,
                       time=str(r.reminder_due_at or '')) for r in rows]
    elif source == Source.SERVICE_START:
        dependency = get_service_start_application()
        application = next(dependency)
        try:
            rows, total = application.todos(page, SIZE)
            items = [_item(source, r.request_id, '換人交接待處理',
                           r.conflict_message or '請接續詢問意願、邀請入群及記錄交接日。',
                           '本案有尚未完成的服務中換人。', case_no=r.case_no, reference_id=r.request_id,
                           person=r.staff_name, expected_version=r.version, occurrence=()) for r in rows]
        finally:
            # The existing dependency is a generator and owns its connection.
            dependency.close()
    elif source == Source.DEPOSIT:
        application = get_deposit_notifications()
        with open_line_unit_of_work() as unit:
            result = unit.deposit_notifications.followups(page=page, page_size=SIZE,settled=False)
        total = result.page_total
        for r in result.items:
            p = r.payment
            unavailable = deposit_reminder_blocker(application,p,r.line_bound)
            items.append(_item(source, p.case_no, '訂金核銷通知待處理' if p.settled else '訂金繳費提醒待處理',
                               f'訂金 NT$ {p.amount_ntd:,}'+('，已核銷。' if p.settled else '，尚未核銷。'),
                               '核銷通知由原有工作自動處理；不重複核銷。' if p.settled else '寄送前由原流程重新核對繳費資訊及收件人。',
                               case_no=p.case_no, expected_version=p.obligation_version, tag='已核銷待通知' if p.settled else '待提醒',
                               occurrence=(p.obligation_identity, p.obligation_version),
                               recipient='客戶私人聊天室', unavailable_reason=unavailable, delivery_status=r.delivery_status,
                               message='請由人員於 LINE 官方帳號聊天室使用預設訊息手動通知訂金已入帳。' if p.settled else (deposit_notification_payload(p.case_no,p.amount_ntd,p.due_date,REMINDER,'')['altText'] if p.due_date else None)))
    elif source == Source.RECEIPT:
        rows,total=get_payment_receipt_notifications().list(page,SIZE)
        labels={'deposit':'訂金','first':'第一期款','second':'第二期款'}
        items=[_item(source,r.payment.payment_stage+':'+r.payment.settlement_identity,
            labels[r.payment.payment_stage]+'已入帳，待確認通知',
            f'本期 NT$ {r.payment.amount_ntd:,} 已正式核銷。',
            '請由人員於 LINE 官方帳號聊天室使用預設訊息手動通知客戶後，點選「已於官方帳號發送／標記已通知」消除待辦。',
            case_no=r.payment.case_no,tag='待帳務確認',recipient='客戶私人聊天室',
            occurrence=(r.payment.case_no,),
            unavailable_reason=r.unavailable_reason,delivery_status=r.delivery_status,
            receipt={
                'payment_stage':r.payment.payment_stage,
                'settlement_identity':r.payment.settlement_identity,
                'amount_ntd':r.payment.amount_ntd,
                'source_version':r.payment.source_version,
                'source_reference':r.payment.source_reference,
            }) for r in rows]
    elif source == Source.GROUP:
        result = get_line_order_group_query_application().paid_uncreated_todos(actor, page=page, page_size=SIZE)
        total = result.total
        items = [_item(source, r.case_no, '訂金已付，尚未建群', '請建立並綁定本案案件群組。',
                       '訂金正式核銷且尚無案件群組；不以簽約完成為門檻。', case_no=r.case_no,
                       occurrence=(r.settlement_identity, r.last_release_event_id),
                       message=f'在案件群組輸入：\n綁定訂單 {r.case_no} 邀請網址\n\n貼上完整邀請網址，各項可用空白或換行。\n綁定成功後輸入：發送邀請') for r in result.items]
    elif source == Source.OVERDUE:
        rows, total = get_payment_overdue_reminders().list(page, SIZE)
        labels = {'deposit':'訂金', 'first':'第一期款', 'second':'第二期款'}
        items = [_item(source, r.payment.obligation_identity, labels[r.payment.payment_stage]+'逾期未清',
                       f'本期未繳 NT$ {r.payment.remaining_amount_ntd:,}，逾期 {r.overdue_days} 天。',
                       '各期獨立判斷；寄送前重新核對本期金額、到期日及對象。', case_no=r.payment.case_no,
                       recipient=r.recipient_label, message=payment_text(r.payment), payment=asdict(r.payment),
                       unavailable_reason=r.unavailable_reason, delivery_status=r.last_reminder.status if r.last_reminder else None,
                       time=str(r.payment.due_date), occurrence=(r.payment.obligation_event_id,)) for r in rows]
    elif source == Source.DELIVERY:
        return _delivery_notifications(LineDeliveryAdminQuery(statuses=_ATTENTION_STATUSES, page=page, page_size=SIZE), principal)
    elif source == Source.RUNTIME:
        for r in runtime_monitor_state.list_status():
            if r.status in ('warning', 'critical'):
                items.append(_item(source, r.check_name, '系統狀態需要處理', r.message,
                                   '依目前監控結果顯示；恢復正常後重新整理即移除。', person=r.component, time=str(r.checked_at)))
        total = len(items)
        items = items[cursor*SIZE:(cursor+1)*SIZE]
    return NotificationPage(items=items, total=total, next_cursor=page if total is not None and total > 0 and page*SIZE < total else None)


@router.get(
    '/api/v1/line/notification-tasks',
    response_model=BaseResponse[list[NotificationSourceView]],
    responses=_ADMIN_QUERY_ERRORS,
)
def source_catalog(principal=Depends(require_admin)):
    return BaseResponse(data=_catalog(principal))


_ATTENTION_STATUSES = (LineDeliveryStatus.FAILED, LineDeliveryStatus.RETRYABLE_FAILED)
_WORK_SOURCE_PREFIXES = {
    NotificationWorkSource.GROUP_INVITATION: r'^[^:\s]+$',
    NotificationWorkSource.CANCELLATION: r'^[^:\s]+$',
    NotificationWorkSource.STAFF_INVITATION: r'^[1-9][0-9]*$',
    NotificationWorkSource.STAFF_EXPIRY: r'^[1-9][0-9]*:[1-9][0-9]*$',
}
_WORK_TITLES = {
    NotificationWorkSource.CANDIDATE: '候選月嫂案件通知',
    NotificationWorkSource.CONFIRMATION: '客戶推薦確認包',
    NotificationWorkSource.GROUP_INVITATION: '案件群組邀請',
    NotificationWorkSource.STAFF_INVITATION: '月嫂群組邀請',
    NotificationWorkSource.GREETING: '開工當天群組問候',
    NotificationWorkSource.SCHEDULE: '服務日期表通知',
    NotificationWorkSource.PAYMENT_INITIAL: '各期繳款提醒',
    NotificationWorkSource.PAYMENT_FOLLOWUP: '繳款自動追蹤',
    NotificationWorkSource.PAYMENT_MANUAL: '人工繳款提醒',
    NotificationWorkSource.DEPOSIT: '訂金逾期提醒',
    NotificationWorkSource.CANCELLATION: '取消結算通知',
    NotificationWorkSource.STAFF_EXPIRY: '月嫂項目到期提醒',
}


def _delivery_notifications(query: LineDeliveryAdminQuery, principal: AdminPrincipal) -> NotificationPage:
    result = get_line_delivery_task_admin_application().list(
        replace(query, latest_group_invitation_per_recipient=True), admin_actor_context(principal),
    )
    current_statuses: dict[int, str] = {}
    workbench = query.statuses == _ATTENTION_STATUSES
    dismissed_failures = _dismissed_reminder_ids(Source.NOTIFICATION_FAILURE) if workbench and result.items else frozenset()
    dismissed_aliases = {
        row.task_id.value for row in result.items
        if dismissed_failures and _delivery_reminder_id(row) in dismissed_failures
    }
    with open_line_unit_of_work() as unit:
        task_ids = tuple(row.task_id.value for row in result.items)
        if dismissed_aliases:
            unresolved = set(unit.notification_rules.unresolved_delivery_task_ids(task_ids,
                dismisses_failure=_dismissed_failure_in_current_scope(unit, dismissed_failures, dismissed_aliases)))
        else:
            unresolved = set(unit.notification_rules.unresolved_delivery_task_ids(task_ids))
        for row in result.items:
            task_id = row.task_id.value
            if task_id not in unresolved:
                continue
            source_type = getattr(row, 'source_aggregate_type', None)
            status = row.status.value
            if source_type in (NotificationWorkSource.GROUP_INVITATION, NotificationWorkSource.CANCELLATION):
                task = unit.delivery_tasks.get(row.task_id)
                if (task is None or task.request.source_aggregate_type != source_type
                        or task.request.source_aggregate_identity != row.source_aggregate_identity):
                    raise RuntimeError('line_delivery_work_readback_incomplete')
                if task.status not in query.statuses:
                    continue
                status = task.status.value
                if source_type == NotificationWorkSource.GROUP_INVITATION:
                    if not current_group_invitation_delivery(unit, task):
                        continue
                else:
                    current = current_cancellation_notice_delivery(unit, task)
                    if current is None:
                        continue
                    status = current.status
                    if status != 'uncertain' and status not in {value.value for value in query.statuses}:
                        continue
            if getattr(row, 'error_code', None) == 'line_reply_outcome_uncertain' or (
                status == 'failed' and getattr(row, 'completed_attempts', 0) > 0 and any(
                    attempt.provider_outcome_type in (LineProviderOutcomeType.TIMEOUT, LineProviderOutcomeType.UNAVAILABLE)
                    for attempt in unit.delivery_tasks.attempts(row.task_id)
                )
            ):
                status = 'uncertain'
            current_statuses[task_id] = status
    items = []
    for row in result.items:
        status = current_statuses.get(row.task_id.value)
        if status is None:
            continue
        summary = {
            'pending': '通知已排入，等待寄送。',
            'processing': '通知寄送中，請等待結果。',
            'retryable_failed': '寄送尚未完成，正在等待系統重試。',
            'failed': '寄送失敗，請核對原通知及可用操作。',
            'uncertain': '寄送結果尚未確認，請重新核對。',
        }[status]
        source_type = getattr(row, 'source_aggregate_type', None)
        case_no = None
        work_area: Literal['groups', 'scheduling', 'payments'] | None = None
        if source_type == NotificationWorkSource.GREETING:
            case_no = row.source_aggregate_identity
            work_area = 'scheduling'
        elif source_type in (NotificationWorkSource.GROUP_INVITATION, NotificationWorkSource.CANCELLATION):
            subject, separator, _ = row.source_aggregate_identity.partition(':')
            if separator and subject:
                case_no = subject
                work_area = 'groups' if source_type == NotificationWorkSource.GROUP_INVITATION else 'payments'
        items.append(_item(
            Source.DELIVERY, row.task_id.value, _WORK_TITLES.get(source_type, 'LINE 寄送異常'), summary,
            '請核對通知是否仍適用及目前可執行的操作。',
            case_no=case_no, work_area=work_area, reference_id=row.task_id.value,
            delivery_status=status, time=str(row.updated_at),
            occurrence=_delivery_occurrence(row) if workbench else None,
        ))
    return NotificationPage(
        items=items,
        total=0 if result.total == 0 else None,
        next_cursor=query.page if result.total > 0 and query.page * query.page_size < result.total else None,
    )


def _delivery_occurrence(row: LineDeliveryAdminRecord) -> tuple[int, str | None]:
    # A manual retry resets the attempt count and assigns a new scheduled time.
    scheduled_at = getattr(row, 'scheduled_at', None)
    return getattr(row, 'completed_attempts', 0), scheduled_at.isoformat() if scheduled_at is not None else None


def _delivery_reminder_id(row: LineDeliveryAdminRecord) -> str:
    return reminder_occurrence_id(Source.DELIVERY.value, str(row.task_id.value), _delivery_occurrence(row))


@router.get(
    '/api/v1/line/notification-tasks/work-status',
    response_model=BaseResponse[NotificationPage],
    responses=_ADMIN_QUERY_ERRORS,
)
def work_status(
    case_no: Annotated[str | None, Query(min_length=1, max_length=190, pattern=r'^[^:\s]+$')] = None,
    source_type: NotificationWorkSource | None = None,
    source_identity: Annotated[str | None, Query(min_length=1, max_length=190, pattern=r'^\S+$')] = None,
    cursor: Annotated[int, Query(ge=0)] = 0,
    principal: AdminPrincipal = Depends(require_admin),
) -> BaseResponse[NotificationPage]:
    if (source_type is None) != (source_identity is None) or (case_no is None) == (source_type is None):
        raise typed_http_error(422, 'validation', 'notification_scope_invalid',
                               '請指定一個案件或有效的作業來源。', 'notification-workbench')
    if ((case_no is not None and not _allowed(principal, Source.NOTIFICATION_FAILURE))
            or (source_type is not None and not _allowed(principal, Source.DELIVERY))):
        raise typed_http_error(403, 'forbidden', 'notification_source_forbidden',
                               '目前帳號沒有查看此類事項的權限。', 'notification-workbench')
    if cursor and source_type is None:
        raise typed_http_error(422, 'validation', 'notification_cursor_invalid', '分頁已失效，請重新整理。', 'notification-workbench')
    try:
        if case_no is not None:
            failures = _case_notification_failures(case_no)
            return BaseResponse(data=NotificationPage(items=failures, total=len(failures)))
        assert source_type is not None and source_identity is not None
        return BaseResponse(data=_work_delivery_page(source_type, source_identity, cursor, principal))
    except HTTPException:
        raise
    except Exception:
        raise typed_http_error(503, 'unavailable', 'notification_source_unavailable',
                               '目前無法讀取寄送狀態，請重新核對。', 'notification-workbench', retryable=True) from None


def _work_delivery_page(
    source_type: NotificationWorkSource, source_identity: str, cursor: int, principal: AdminPrincipal,
) -> NotificationPage:
    prefix_format = _WORK_SOURCE_PREFIXES.get(source_type)
    if prefix_format is not None and re.fullmatch(prefix_format, source_identity) is None:
        raise typed_http_error(422, 'validation', 'notification_scope_invalid',
                               '請指定有效的作業來源。', 'notification-workbench')
    return _delivery_notifications(LineDeliveryAdminQuery(
        statuses=(*_ATTENTION_STATUSES, LineDeliveryStatus.PENDING, LineDeliveryStatus.PROCESSING),
        source_aggregate_type=source_type.value,
        source_aggregate_identity=source_identity if prefix_format is None else None,
        source_aggregate_identity_prefix=f'{source_identity}:' if prefix_format is not None else None,
        page=cursor + 1, page_size=SIZE,
    ), principal)


@router.get(
    '/api/v1/line/notification-tasks/{source}',
    response_model=BaseResponse[NotificationPage],
    responses=_ADMIN_QUERY_ERRORS,
)
def source_page(source: Source, cursor: NotificationCursor=0, principal=Depends(require_admin)):
    return BaseResponse(data=query_source(source, cursor, principal))


@router.post('/api/v1/line/mobile-admin/notification-tasks/{source}', response_model=BaseResponse[NotificationPage])
def mobile_source_page(source: Source, body: MobileNotificationQuery):
    from api.routes.line_mobile_admin import _mobile_admin_context
    if source in _DESKTOP_ONLY_SOURCES:
        raise typed_http_error(404, 'not_found', 'notification_source_not_found',
                               '請由後台通知事項處理。', 'notification-workbench')
    retired_capabilities = {
        Source.LEAVE: Cap.REVIEW_READ,
        Source.LOG: Cap.ORDER_GROUP_READ,
        Source.CUSTOMER_SERVICE: Cap.CUSTOMER_SERVICE_READ,
    }
    cap = retired_capabilities[source] if source in retired_capabilities else SOURCES[source][2]
    principal, _ = _mobile_admin_context(body.line_id_token, cap)
    return BaseResponse(data=query_source(source, body.cursor, principal))


@router.post('/api/v1/line/mobile-admin/notification-tasks', response_model=BaseResponse[list[NotificationSourceView]])
def mobile_source_catalog(body: MobileNotificationQuery):
    from api.routes.line_mobile_admin import _mobile_admin_context
    principal, _ = _mobile_admin_context(body.line_id_token)
    return BaseResponse(data=_catalog(principal, mobile=True))


def failure_readback(unit, projection):
    """Re-read the original LINE predicate; the workbench owns no completion flag."""
    if projection is None or projection.candidate.definition_code != 'LINE-006':
        return None
    subject = projection.candidate.subject_identity
    result = _read_current_failure(unit, LineNotificationFailureCurrentFactQuery(
        subject['case_no'], LineNotificationFailureReason(subject['notification_reason'])))
    return result if result.predicate_active else None


def _read_current_failure(
    unit: LineUnitOfWorkPort, query: LineNotificationFailureCurrentFactQuery,
) -> LineNotificationFailureCurrentFactReadback:
    result = unit.notification_rules.current_failure_fact(query)
    if not result.authoritative_complete:
        raise typed_http_error(503, 'unavailable', 'notification_failure_readback_unavailable',
            '通知異常暫時無法完整核對，請重新整理。', 'notification-workbench', retryable=True)
    return result


def _failure_item(
    projection: CurrentIssueProjection, current: LineNotificationFailureCurrentFactReadback,
) -> Item:
    summary = ('通知收件對象尚不可用。'
               if current.notification_reason is LineNotificationFailureReason.RECIPIENT_UNAVAILABLE
               else '通知內容或排程設定需要修正。')
    if current.unresolved_reason_codes == (LineNotificationUnresolvedReason.REPLAY_IN_PROGRESS,):
        summary = '原通知已排入補送，等待寄送結果。'
    elif current.unresolved_reason_codes == (LineNotificationUnresolvedReason.DELIVERY_OUTCOME_UNKNOWN,):
        summary = '寄送結果尚未確認，請重新核對。'
    return _item(
        Source.NOTIFICATION_FAILURE, projection.issue_key, 'LINE 通知建立異常', summary,
        '補好設定後仍需核對原通知；補送完成或原通知不再適用後才移除。',
        case_no=current.case_no, time=str(projection.last_verified_at),
        occurrence=(projection.episode_started_at.isoformat(),),
        members=tuple(f'{projection.episode_started_at.isoformat()}:{source_id}'
                      for source_id in sorted(current.unresolved_source_ids)),
        failure={'issue_key': projection.issue_key, 'notification_reason': current.notification_reason.value,
                 'related_task_ids': list(current.related_task_ids)},
    )


def _dismissed_failure_in_current_scope(
    unit: LineUnitOfWorkPort, dismissed: frozenset[str], dismissed_aliases: set[int],
) -> Callable[[LineNotificationFailureCurrentFactReadback, int, int], bool]:
    checked: dict[tuple[str, LineNotificationFailureReason], set[int]] = {}

    def matches(current: LineNotificationFailureCurrentFactReadback, original_source_id: int, task_id: int) -> bool:
        if task_id not in dismissed_aliases:
            return False
        scope_key = (current.case_no, current.notification_reason)
        if scope_key not in checked:
            scope = build_line_notification_failure_recheck_intent(current, cause_identity='workbench-query').scope
            matching = (
                projection for projection in unit.anomaly_rechecks.list_current(scope)
                if projection.candidate.definition_code == 'LINE-006'
                and projection.candidate.subject_identity == {
                    'case_no': current.case_no, 'notification_reason': current.notification_reason.value,
                }
            )
            checked[scope_key] = {
                source_id for projection in matching for source_id in current.unresolved_source_ids
                if reminder_member_id(Source.NOTIFICATION_FAILURE.value, projection.issue_key,
                    f'{projection.episode_started_at.isoformat()}:{source_id}') in dismissed
            }
        return original_source_id in checked[scope_key]

    return matches


def _case_notification_failures(case_no: str) -> list[Item]:
    items: list[Item] = []
    with open_line_unit_of_work() as unit:
        for reason in LineNotificationFailureReason:
            current = _read_current_failure(unit, LineNotificationFailureCurrentFactQuery(case_no, reason))
            if not current.predicate_active:
                continue
            scope = build_line_notification_failure_recheck_intent(current, cause_identity='work-status-query').scope
            matches = [
                projection for projection in unit.anomaly_rechecks.list_current(scope)
                if projection.candidate.definition_code == 'LINE-006'
                and projection.candidate.subject_identity == {'case_no': case_no, 'notification_reason': reason.value}
            ]
            if len(matches) != 1:
                raise typed_http_error(503, 'unavailable', 'notification_failure_readback_unavailable',
                    '通知異常尚未完成更新，請重新整理。', 'notification-workbench', retryable=True)
            items.append(_failure_item(matches[0], current))
    return items


def _notification_failures(cursor):
    request = CurrentIssueListRequest(definition_code='LINE-006', limit=SIZE, cursor=None if cursor == 0 else cursor)
    codec = CurrentIssueCursorCodec()
    try:
        after = codec.decode(request)
    except ValueError as error:
        raise typed_http_error(422, 'validation', 'notification_cursor_invalid', '分頁已失效，請重新整理。', 'notification-workbench') from error
    with open_line_unit_of_work() as unit:
        rows = unit.anomaly_rechecks.query_current_page(request, after, SIZE + 1)
        visible = rows[:SIZE]
        items = []
        for projection in visible:
            current = failure_readback(unit, projection)
            if current is None:
                continue
            items.append(_failure_item(projection, current))
        next_cursor = codec.encode(request, visible[-1]) if len(rows) > SIZE and visible else None
        return NotificationPage(items=items, next_cursor=next_cursor)
