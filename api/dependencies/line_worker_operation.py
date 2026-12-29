"""
File: line_worker_operation.py
Description: 組合 canonical LINE worker、Scheduling 通知來源與客服 typed escalation。
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from api.schemas.private_operations import WorkerRuntimeIdentity
from api.dependencies.line_faq_layout import get_service_help_faq_readers
from api.dependencies.runtime_heartbeat import record_runtime_heartbeat
from domains.line.media import LineMediaPolicy
from infrastructure.line.media_adapters import (
    FileSystemLineMediaObjectStore,
    LineMediaApiAdapter,
)
from infrastructure.line.messaging_api_adapter import LineMessagingApiAdapter
from infrastructure.line.redis_wakeup import SleepingLineWakeupSubscriber
from infrastructure.line.rich_menu_api_adapter import LineRichMenuApiAdapter
from infrastructure.line.rich_menu_image_store import FileSystemRichMenuImageStore
from infrastructure.mysql.line_notification_anomaly_worker import MySqlLineNotificationAnomalyWorker
from infrastructure.mysql.service_day_checkpoint_worker import MySqlServiceDayCheckpointWorker
from infrastructure.mysql.scheduling_checkpoint_notification_source_worker import (
    MySqlSchedulingCheckpointNotificationSourceWorker,
)
from infrastructure.mysql.scheduling_rebuild_notification_invalidation_worker import (
    MySqlSchedulingRebuildNotificationInvalidationWorker,
)
from infrastructure.mysql.service_day_log_notification_stop_worker import (
    MySqlServiceDayLogNotificationStopWorker,
)
from infrastructure.mysql.line_unit_of_work import open_line_unit_of_work
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.runtime.failure_log import RuntimeFailureSource, record_runtime_failure
from infrastructure.runtime.monitor_state import runtime_monitor_state
from infrastructure.mysql.segmented_availability_repository import (
    MySqlSegmentedAvailabilityFactsRepository,
)
from subsystems.line.delivery_worker import LineDeliveryWorker
from subsystems.line.service_start_day import (
    ServiceStartDayGreetingWorker, ServiceStartDayPaymentReply, is_retired_start_day_postback,
)
from subsystems.line.matching_coordination_delivery_worker import (
    MatchingCoordinationDeliveryWorker,
)
from subsystems.line.human_escalation_delivery import (
    HUMAN_ESCALATION_INTENT,
    HumanEscalationDeliveryWorker,
)
from subsystems.line.event_dispatcher import LineEventDispatcher
from subsystems.line.feedback_application import LineFeedbackApplication
from subsystems.line.identity_management_application import IDENTITY_MENU_RESET_INTENT
from subsystems.line.identity_revocation_worker import LineIdentityRevocationWorker
from subsystems.line.candidate_contact_postback_application import (
    LineCandidateContactPostbackApplication,
)
from subsystems.line.candidate_contact_coordination_worker import (
    CandidateContactCoordinationWorker,
)
from subsystems.line.matching_postback_application import LineMatchingPostbackApplication
from subsystems.line.media_application import LineMediaArchiveWorker, schedule_line_media_archive
from subsystems.line.order_group_application import LineOrderGroupApplication
from subsystems.line.group_helper_application import LineGroupHelperApplication
from subsystems.line.rich_menu_binding import (
    RICH_MENU_BINDING_INTENT,
    LineRichMenuBindingWorker,
)
from subsystems.line.rich_menu_worker import LineRichMenuWorker
from subsystems.line.runtime_alert_application import register_group_alert_target
from subsystems.line.runtime_contracts import LineRuntimeMode, LineWorkerHeartbeat
from subsystems.line.runtime_cutover import validate_line_worker_runtime
from subsystems.line.service_help_application import LineServiceHelpApplication
from subsystems.line.staff_leave_customer_coordination import (
    StaffLeaveCustomerCoordinationApplication,
)
from subsystems.line.webhook_event_consumer import LineWebhookEventConsumer
from subsystems.line.webhook_identity_handlers import LineWebhookIdentityHandlers
from subsystems.line.worker_runtime import CanonicalLineWorkerRuntime
from subsystems.line.terminal_closure_worker import LineTerminalClosureWorker
from subsystems.line.notification_reconciliation import (
    LineNotificationReconciliationApplication,
)
from subsystems.scheduling.matching_notification_application import MatchingNotificationApplication
from api.dependencies.service_start import build_service_start_application


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def run_line_cycle(
    worker_identity: str,
    runtime_identity: WorkerRuntimeIdentity,
) -> int:
    mode = validate_line_worker_runtime(os.environ).worker_mode
    processed = 0
    if mode is not LineRuntimeMode.LEGACY:
        processed += sum(_canonical_runtime(worker_identity, runtime_identity).run_once().values())
    if mode is not LineRuntimeMode.CANONICAL:
        from line.worker import process_due_tasks

        asyncio.run(process_due_tasks())
    if os.getenv("KNOWLEDGE_RETRIEVAL_RUNTIME_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            from api.dependencies.private_operations import run_knowledge_cycle
            knowledge_processed = run_knowledge_cycle(worker_identity, runtime_identity)
            processed += knowledge_processed
            if knowledge_processed and mode is not LineRuntimeMode.LEGACY:
                processed += sum(_canonical_runtime(worker_identity, runtime_identity).run_once().values())
        except Exception:
            pass
    record_runtime_heartbeat(runtime_identity, processed)
    return processed


# Keep provider and worker wiring together so one cycle's external-side-effect boundary is reviewable.
def _canonical_runtime(
    worker_identity: str,
    runtime_identity: WorkerRuntimeIdentity,
) -> CanonicalLineWorkerRuntime:
    now = lambda: datetime.now(timezone.utc)
    delivery_worker = LineDeliveryWorker(
        open_line_unit_of_work,
        LineMessagingApiAdapter(_required_access_token()),
        worker_identity,
        now,
        failure_log=record_delivery_failure,
    )
    event_consumer = _event_consumer(worker_identity, now)
    rich_menu_images = FileSystemRichMenuImageStore(_rich_menu_storage_root())
    rich_menu_provider = LineRichMenuApiAdapter(_required_access_token(), rich_menu_images.load)
    return CanonicalLineWorkerRuntime(
        event_consumer,
        delivery_worker,
        SleepingLineWakeupSubscriber(),
        _next_due_at,
        lambda heartbeat: _write_heartbeat(
            _heartbeat_from_caller(heartbeat, runtime_identity)
        ),
        worker_identity,
        60.0,
        _additional_workers(worker_identity, now, rich_menu_images, rich_menu_provider),
    )


def _event_handlers(now):
    leave_coordination = StaffLeaveCustomerCoordinationApplication(
        get_connection,
        open_line_unit_of_work,
        now,
    )
    faq_reader = get_service_help_faq_readers()
    group_helper = LineGroupHelperApplication(
        now,
        service_start_factory=build_service_start_application,
        faq_reader=faq_reader,
    )
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    group_provider = LineMessagingApiAdapter(token) if token else None
    group_application = LineOrderGroupApplication(
        now, alert_group_registrar=register_group_alert_target,
        member_presence_checker=group_provider.group_member_presences if group_provider else None,
    )
    identity_handlers = LineWebhookIdentityHandlers(
        now,
        _identity_flow_url,
        # 加入好友歡迎訊息已退役並改由 LINE 官方帳號設定，系統不另行排程或發送。
        follow_scheduler=None,
        media_scheduler=schedule_line_media_archive,
        group_application=group_application,
        group_helper_application=group_helper,
        candidate_contact_postback_application=LineCandidateContactPostbackApplication(),
        matching_postback_application=LineMatchingPostbackApplication(
            MatchingNotificationApplication(
                open_line_unit_of_work,
                now,
                availability_facts_port=MySqlSegmentedAvailabilityFactsRepository(
                    get_connection
                ),
            )
        ),
        # 依指示取消 LINE 聊天室 AI 助理問答，轉由專屬客服與專員於 LINE 官方 App/後台 1 對 1 免費回覆
        knowledge_question_scheduler=None,
        service_help_application=LineServiceHelpApplication(
            now,
            faq_reader=faq_reader,
        ),
        feedback_application=LineFeedbackApplication(open_line_unit_of_work, now),
    )
    handlers = identity_handlers.registry()
    default_postback = handlers["postback"]
    default_message = handlers["message"]
    start_day_payment = ServiceStartDayPaymentReply()

    def handle_postback(inbox, unit_of_work):
        if is_retired_start_day_postback(inbox):
            return
        if leave_coordination.handle_postback(inbox, unit_of_work):
            return
        if group_helper.handle_postback(inbox, unit_of_work):
            return
        return default_postback(inbox, unit_of_work)

    handlers["postback"] = handle_postback

    def handle_message(inbox, unit_of_work):
        if start_day_payment.handle_message(inbox, unit_of_work):
            group_application.recognize_group_message(inbox, unit_of_work)
            return
        return default_message(inbox, unit_of_work)

    handlers["message"] = handle_message
    return handlers, identity_handlers


def _event_consumer(worker_identity: str, now) -> LineWebhookEventConsumer:
    from infrastructure.runtime.failure_log import RuntimeFailureSource, record_runtime_failure

    handlers, _ = _event_handlers(now)
    return LineWebhookEventConsumer(
        open_line_unit_of_work,
        LineEventDispatcher(handlers),
        worker_identity,
        now,
        failure_log=lambda code, row_id: record_runtime_failure(RuntimeFailureSource.LINE_WEBHOOK, code, row_id),
    )


def webhook_reply_dispatcher(now, handoff):
    _, handlers = _event_handlers(now)
    start_day_payment = ServiceStartDayPaymentReply()

    def dispatch(event, unit):
        if handoff(event, unit):
            if event.event.event_type == "message":
                LineOrderGroupApplication.recognize_group_message(event, unit)
            return True
        if event.event.event_type == "message":
            if start_day_payment.handle_message(event, unit):
                LineOrderGroupApplication.recognize_group_message(event, unit)
                return True
            return handlers.handle_reply_message(event, unit)
        return is_retired_start_day_postback(event) or handlers.handle_reply_postback(event, unit)

    return dispatch


def _additional_workers(worker_identity: str, now, images, provider) -> dict[str, object]:
    from subsystems.line.delivery_retention import LineDeliveryRetentionApplication
    from api.dependencies.line_deposit import get_deposit_notifications
    from subsystems.line.payment_reminder_notifications import PaymentReminderNotificationWorker
    from subsystems.line.staff_web_expiry_reminders import StaffWebExpiryReminderWorker
    return {
        "service_start_day_greeting": ServiceStartDayGreetingWorker(open_line_unit_of_work, now),
        "payment_reminder_notifications": PaymentReminderNotificationWorker(open_line_unit_of_work,now,get_deposit_notifications()),
        "staff_web_expiry_reminders": StaffWebExpiryReminderWorker(open_line_unit_of_work, now),
        "deposit_settlement_notifications": get_deposit_notifications(),
        "service_day_checkpoints": MySqlServiceDayCheckpointWorker(get_connection, now),
        "service_day_checkpoint_notification_sources": MySqlSchedulingCheckpointNotificationSourceWorker(get_connection, now),
        "service_day_log_notification_stops": MySqlServiceDayLogNotificationStopWorker(get_connection, now),
        "scheduling_rebuild_notification_invalidations": MySqlSchedulingRebuildNotificationInvalidationWorker(get_connection, now),
        "notification_anomalies": MySqlLineNotificationAnomalyWorker(get_connection),
        "notification_reconciliation": LineNotificationReconciliationApplication(
            open_line_unit_of_work
        ),
        "matching_coordination_deliveries": MatchingCoordinationDeliveryWorker(
            open_line_unit_of_work,
            worker_identity,
            now,
        ),
        "candidate_contact_coordination": CandidateContactCoordinationWorker(
            get_connection,
            now,
        ),
        "human_escalation_deliveries": HumanEscalationDeliveryWorker(
            open_line_unit_of_work,
            worker_identity,
            now,
        ),
        "terminal_closures": LineTerminalClosureWorker(
            open_line_unit_of_work,
            worker_identity,
            now,
        ),
        "media_archives": LineMediaArchiveWorker(
            open_line_unit_of_work,
            LineMediaApiAdapter(_required_access_token()),
            FileSystemLineMediaObjectStore(_media_storage_root()),
            worker_identity,
            now,
            policy=_media_policy(),
        ),
        "rich_menu_publications": LineRichMenuWorker(
            open_line_unit_of_work,
            provider,
            images.materialize,
            worker_identity,
            now,
        ),
        "rich_menu_bindings": LineRichMenuBindingWorker(
            open_line_unit_of_work,
            provider,
            worker_identity,
            now,
        ),
        "identity_revocations": LineIdentityRevocationWorker(
            open_line_unit_of_work,
            provider,
            worker_identity,
            now,
        ),
        "delivery_retention": LineDeliveryRetentionApplication(open_line_unit_of_work, now, worker_identity),
    }


def _media_policy() -> LineMediaPolicy:
    return LineMediaPolicy(
        (
            "application/pdf",
            "audio/m4a",
            "audio/mp4",
            "image/gif",
            "image/jpeg",
            "image/png",
            "image/webp",
            "video/mp4",
        ),
        int(os.getenv("LINE_MEDIA_MAX_BYTES", str(10 * 1024 * 1024))),
    )


def _next_due_at():
    with open_line_unit_of_work() as unit_of_work:
        due_times = (
            unit_of_work.webhook_inbox.next_due_at(),
            unit_of_work.delivery_tasks.next_due_at(),
            unit_of_work.orders_terminal_closure_source.next_due_at(),
            unit_of_work.rich_menu_publications.next_due_at(),
            unit_of_work.outbox.next_due_at(),
            unit_of_work.outbox.next_due_at(HUMAN_ESCALATION_INTENT),
            unit_of_work.outbox.next_due_at(RICH_MENU_BINDING_INTENT),
            unit_of_work.outbox.next_due_at(IDENTITY_MENU_RESET_INTENT),
        )
    available = tuple(due_at for due_at in due_times if due_at is not None)
    return min(available) if available else None


def _write_heartbeat(heartbeat: LineWorkerHeartbeat) -> None:
    runtime_monitor_state.record_line_heartbeat(heartbeat)


def record_delivery_failure(error_code: str, task_id: int) -> None:
    record_runtime_failure(RuntimeFailureSource.LINE_DELIVERY, error_code, task_id)


def _heartbeat_from_caller(
    heartbeat: LineWorkerHeartbeat,
    identity: WorkerRuntimeIdentity,
) -> LineWorkerHeartbeat:
    return LineWorkerHeartbeat(
        heartbeat.worker_identity,
        identity.process_id,
        identity.hostname,
        heartbeat.runtime_mode,
        heartbeat.component_status_json,
        heartbeat.heartbeat_at,
        heartbeat.last_cycle_at,
        heartbeat.stopped_at,
        heartbeat.last_error_code,
        heartbeat.last_error_message,
    )


def _required_access_token() -> str:
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    if not token or token in {"mock_token", "your_line_channel_access_token_here"}:
        raise RuntimeError("canonical LINE worker requires a real access token")
    return token


def _identity_flow_url(purpose: str, flow_id: str) -> str:
    query = urlencode({"purpose": purpose, "flow_id": flow_id})
    liff_id = os.getenv("LINE_LIFF_ID", "").strip()
    if liff_id and liff_id != "your_liff_id_here":
        return f"https://liff.line.me/{liff_id}/?{query}"
    base_url = _configured_public_base_url()
    if base_url:
        return f"{base_url}/line-identity?{query}"
    if os.getenv("APP_ENV", "development").strip().lower() == "production":
        raise RuntimeError("LINE identity flow requires LINE_LIFF_ID or LINE_PUBLIC_BASE_URL")
    return f"http://127.0.0.1:8000/line-identity?{query}"


def _configured_public_base_url() -> str:
    base_url = (
        os.getenv("LINE_PUBLIC_BASE_URL", "").strip()
        or os.getenv("BASE_URL", "").strip()
    ).rstrip("/")
    placeholders = {"https://your-public-domain.example", "https://your-domain.example.com"}
    return "" if base_url in placeholders else base_url


def _media_storage_root() -> Path:
    from infrastructure.file.storage_layout import STAGING_DIRECTORY, component_storage_root
    path = component_storage_root(f"{STAGING_DIRECTORY}/line_media", legacy_variable="MEDIA_STORAGE_ROOT",
                                  development_default=PROJECT_ROOT / ".local_media")
    return path if path.is_absolute() else PROJECT_ROOT / path


def _rich_menu_storage_root() -> Path:
    from infrastructure.file.storage_layout import MEDIA_DIRECTORY, component_storage_root
    path = component_storage_root(MEDIA_DIRECTORY, legacy_variable="MEDIA_STORAGE_ROOT",
                                  development_default=PROJECT_ROOT / ".local_media")
    return path if path.is_absolute() else PROJECT_ROOT / path
