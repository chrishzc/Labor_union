"""
File: test_informational_reply_only.py
Description: 驗證 LINE Reply-only（第一、二批）不退回 Push 與舊工作維持 Push。
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
from pymysql.err import IntegrityError

import pytest

from domains.line.canonical_payload import canonical_line_payload_json
from domains.line.delivery import (LineDeliveryLease, LineDeliveryRequest, LineDeliveryStatus,
    LineDeliveryTaskSnapshot, LineMessageKind, LineRecipient, LineRecipientType)
from domains.line.platform_user import LineFriendStatus
from domains.line.identities import LineDeliveryTaskId, LineGroupId, LineRoomId, LineProviderMessageId, LineSourceType, LineUserId, LineWebhookEventId
from infrastructure.mysql.line_delivery_task_repository import MySqlLineDeliveryTaskRepository
from infrastructure.mysql.line_notification_repository import MySqlLineNotificationRepository
from shared_kernel.identities import CorrelationId, IdempotencyKey
from subsystems.line.delivery_contracts import REPLY_ONLY_WEBHOOK_SOURCE, LineProviderOutcome, LineProviderOutcomeType, LineReplyOpportunity
from subsystems.line.delivery_contracts import EnqueueLineDeliveryResult, LineDeliveryCommandOutcome
from subsystems.line.delivery_worker import LineDeliveryWorker
from subsystems.line.order_group_application import LineOrderGroupApplication
from subsystems.line.service_help_application import LineServiceHelpApplication
from subsystems.line.webhook_identity_handlers import LineWebhookIdentityHandlers
from subsystems.line.webhook_event_consumer import LineWebhookEventConsumer
from subsystems.line.event_dispatcher import LineEventDispatchStatus

NOW = datetime(2026, 10, 30, tzinfo=timezone.utc)
USER = LineUserId("U_SYNTHETIC")
GROUP = LineGroupId("C_SYNTHETIC")


class Deliveries:
    def __init__(self):
        self.tasks = {}
        self.attempts = []
        self.opportunity = LineReplyOpportunity("synthetic-token", NOW + timedelta(seconds=45))
        self.reply_reads = []
        self.new_reply_ids = []

    def enqueue(self, request):
        identifier = len(self.tasks) + 1
        task = LineDeliveryTaskSnapshot(LineDeliveryTaskId(identifier), request, LineDeliveryStatus.PENDING, 0, None)
        self.tasks[identifier] = task
        if request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE:
            self.new_reply_ids.append(task.task_id)
        return SimpleNamespace(task_id=task.task_id)

    def exists_for_key(self, key):
        return any(task.request.idempotency_key == key for task in self.tasks.values())

    def new_reply_task_ids(self):
        return tuple(self.new_reply_ids)

    def claim_specific(self, task_id, query):
        task = self.tasks[task_id.value]
        if task.status is not LineDeliveryStatus.PENDING:
            return None
        lease = LineDeliveryLease(task.task_id, query.lease_owner, query.now, query.now + timedelta(seconds=60))
        self.tasks[task_id.value] = replace(task, status=LineDeliveryStatus.PROCESSING, lease=lease)
        return self.tasks[task_id.value]

    claim_webhook_reply = claim_specific

    def claim(self, query):
        for identifier, task in self.tasks.items():
            if task.status is LineDeliveryStatus.PENDING:
                lease = LineDeliveryLease(task.task_id, query.lease_owner, query.now, query.now + timedelta(seconds=60))
                self.tasks[identifier] = replace(task, status=LineDeliveryStatus.PROCESSING, lease=lease)
                return (self.tasks[identifier],)
        return ()

    def get(self, task_id):
        return self.tasks[task_id.value]

    def reply_opportunity(self, correlation_id, *, recipient=None):
        self.reply_reads.append((correlation_id, recipient))
        return self.opportunity

    def cancel(self, command):
        raise AssertionError("The approved change must not cancel existing queued messages")

    def record_attempt(self, command):
        self.attempts.append(command)
        status = LineDeliveryStatus.SENT if command.provider_outcome.outcome_type is LineProviderOutcomeType.SUCCESS else LineDeliveryStatus.FAILED
        self.tasks[command.task.task_id.value] = replace(command.task, status=status, lease=None)


class Unit:
    def __init__(self):
        self.delivery_tasks = Deliveries()
        self.order_groups = SimpleNamespace(record_membership_event=Mock(return_value=False))
        self.audit = []
        self._receipts = {}
        self.receipts = SimpleNamespace(
            get=lambda key, **kw: self._receipts.get(key.value if hasattr(key, 'value') else str(key)),
            append=lambda r: self._receipts.setdefault(r.key.value if hasattr(r.key, 'value') else str(r.key), r),
        )
        self.customer_service = SimpleNamespace(
            create_or_append=Mock(return_value=SimpleNamespace(ticket_id=42)),
            latest_client_case=Mock(return_value=None),
        )
        self.identity_flows = SimpleNamespace(open=Mock(return_value=SimpleNamespace(flow_id=SimpleNamespace(value="synthetic-flow"))))
        self.platform_users = SimpleNamespace(apply_friend_event=lambda event: SimpleNamespace(last_event_at=NOW, friend_status=LineFriendStatus.ACTIVE))
        self.outbox = SimpleNamespace(lock_menu_user=Mock())
        self.identities = SimpleNamespace(list_by_user=lambda *args, **kwargs: ())

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def commit(self):
        pass


def inbox(text="常見問題", *, group=False, kind="message"):
    source = SimpleNamespace(source_type=LineSourceType.GROUP if group else LineSourceType.USER,
        user_id=USER, group_id=GROUP if group else None, source_id=GROUP.value if group else USER.value)
    payload = {"type": kind, "message": {"type": "text", "text": text}}
    event = SimpleNamespace(event_id=LineWebhookEventId("synthetic-event"), source=source,
        event_type=kind, occurred_at=NOW, payload_json=json.dumps(payload))
    return SimpleNamespace(event=event)


def request(source=REPLY_ONLY_WEBHOOK_SOURCE, *, key="new-information"):
    return LineDeliveryRequest(LineRecipient(LineRecipientType.USER, USER), LineMessageKind.TEXT,
        canonical_line_payload_json({"type": "text", "text": "synthetic copy"}), NOW, IdempotencyKey(key),
        CorrelationId("line-event:synthetic-event"), source, "synthetic-event")


def deliver_reply(unit, sender, event=None):
    from subsystems.line.delivery_contracts import ClaimLineDeliveryTasksQuery
    task = unit.delivery_tasks.claim_webhook_reply(LineDeliveryTaskId(1), ClaimLineDeliveryTasksQuery("webhook-reply", NOW, 1))
    LineDeliveryWorker(lambda: unit, sender, "webhook-reply", lambda: NOW).deliver_webhook_reply(task, event=event)


def provider():
    result = Mock()
    result.reply.return_value = result.send.return_value = LineProviderOutcome(LineProviderOutcomeType.SUCCESS,
        provider_message_id=LineProviderMessageId("synthetic-message"))
    return result


@pytest.mark.parametrize(("source", "identity"), [
    ("candidate_contact_answer", "old-coordination"),
    ("candidate_matching_willingness_card", "mobile-matching-followup:old-recontact"),
])
def test_retired_candidate_work_is_cancelled_before_provider_delivery(source, identity):
    unit, sender = Unit(), provider()
    unit.delivery_tasks.cancel = Mock()
    unit.delivery_tasks.enqueue(replace(request(source), source_aggregate_identity=identity))

    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 1

    unit.delivery_tasks.cancel.assert_called_once()
    sender.send.assert_not_called()
    sender.reply.assert_not_called()


def test_line_unit_of_work_opens_and_cancels_retired_log_reminder_before_delivery():
    from infrastructure.mysql.line_unit_of_work import LineMySqlUnitOfWork
    from subsystems.line.service_day_log_reminders import SOURCE_TYPE

    unit = Unit()
    assert isinstance(LineMySqlUnitOfWork(object()), LineMySqlUnitOfWork)
    sender = provider()
    unit.delivery_tasks.cancel = Mock()
    unit.delivery_tasks.enqueue(request(SOURCE_TYPE))

    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 1
    unit.delivery_tasks.cancel.assert_called_once()
    sender.send.assert_not_called()
    sender.reply.assert_not_called()


@pytest.mark.parametrize("text", ["常見問題", "服務流程", "收費與補助", "查詢服務進度", "AI客服", "恢復AI", "修改登記資料", "修改服務地址"])
def test_information_and_disabled_prompts_are_new_reply_only_work(text):
    unit = Unit()
    assert LineServiceHelpApplication(lambda: NOW).handle(inbox(text), unit, USER, text)
    assert len(unit.delivery_tasks.tasks) == 1
    task = unit.delivery_tasks.tasks[1]
    assert task.request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
    unit.customer_service.create_or_append.assert_not_called()
    sender = provider()
    deliver_reply(unit, sender)
    sender.reply.assert_called_once_with("synthetic-token", json.loads(task.request.payload_json))
    sender.send.assert_not_called()
    assert unit.delivery_tasks.reply_reads[0][1] == task.request.recipient


@pytest.mark.parametrize("text", ["呼叫專員", "我要客訴：需要專員處理"])
def test_retired_contact_and_complaint_leave_no_webhook_delivery_or_ticket(text):
    unit = Unit()
    assert not LineServiceHelpApplication(lambda: NOW).handle(inbox(text), unit, USER, text)
    unit.customer_service.create_or_append.assert_not_called()
    assert unit.delivery_tasks.tasks == {}


def test_admin_binding_entry_uses_reply_without_changing_flow():
    unit = Unit()
    handlers = LineWebhookIdentityHandlers(lambda: NOW, lambda purpose, flow: "https://example.invalid/identity")
    handlers.handle_message(inbox("綁定後台帳號"), unit)
    assert unit.identity_flows.open.call_count == 1
    assert unit.delivery_tasks.tasks[1].request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE


def test_follow_updates_friend_state_without_opening_flow_or_sending_welcome():
    unit = Unit()
    handlers = LineWebhookIdentityHandlers(lambda: NOW, lambda purpose, flow: "https://example.invalid/identity")
    handlers.handle_follow(inbox(kind="follow"), unit)
    unit.identity_flows.open.assert_not_called()
    assert not unit.delivery_tasks.tasks


def test_faq_menu_does_not_reply_or_push_to_a_group_participant():
    unit, sender = Unit(), provider()
    text = "常見問題"
    application = LineServiceHelpApplication(lambda: NOW)
    assert not application.handle(inbox(text, group=True), unit, USER, text)
    assert not unit.delivery_tasks.tasks
    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 0
    sender.send.assert_not_called()
    sender.reply.assert_not_called()


@pytest.mark.parametrize(("text", "group"), [
    ("有幫助", False), ("有解決", False), ("👍 有幫助", False),
    ("有解決", True), ("修改資料", True), ("查詢服務進度", True), ("繼續使用AI", True),
])
def test_retired_feedback_and_group_service_help_keywords_do_not_enqueue(text, group):
    from subsystems.line.group_helper_application import LineGroupHelperApplication

    unit, sender = Unit(), provider()
    event = inbox(text, group=group)
    handlers = LineWebhookIdentityHandlers(
        lambda: NOW,
        lambda *_: "https://example.invalid/identity",
        group_application=LineOrderGroupApplication(lambda: NOW),
        group_helper_application=LineGroupHelperApplication(lambda: NOW),
        service_help_application=LineServiceHelpApplication(lambda: NOW),
    )
    assert not handlers.handle_reply_message(event, unit)
    handlers.handle_message(event, unit)
    assert unit.delivery_tasks.tasks == {}
    if group:
        unit.customer_service.latest_client_case.assert_not_called()
    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 0
    sender.send.assert_not_called()
    sender.reply.assert_not_called()


@pytest.mark.parametrize("suffix", ["error", "bound", "invite-queued"])
def test_all_group_operator_feedback_uses_reply_only(suffix):
    unit = Unit()
    LineOrderGroupApplication(lambda: NOW)._reply_to_group(inbox(group=True), unit, "same group copy", suffix)
    task = unit.delivery_tasks.tasks[1]
    assert task.request.recipient == LineRecipient(LineRecipientType.GROUP, GROUP)
    assert task.request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE


@pytest.mark.parametrize("outcome", [LineProviderOutcomeType.REJECTED, LineProviderOutcomeType.RATE_LIMITED,
    LineProviderOutcomeType.TIMEOUT, LineProviderOutcomeType.UNAVAILABLE, "exception", "missing", "expired", "retried", "wrong_event"])
def test_reply_only_failures_never_push_or_automatically_retry(outcome):
    unit, sender = Unit(), provider()
    new = request()
    if outcome == "wrong_event":
        new = replace(new, correlation_id=CorrelationId("line-event:another-event"))
    unit.delivery_tasks.enqueue(new)
    if outcome == "retried":
        unit.delivery_tasks.tasks[1] = replace(unit.delivery_tasks.tasks[1], completed_attempts=1)
    if outcome == "missing":
        unit.delivery_tasks.opportunity = None
    elif outcome == "expired":
        unit.delivery_tasks.opportunity = LineReplyOpportunity("synthetic-token", NOW - timedelta(seconds=1))
    elif outcome == "exception":
        sender.reply.side_effect = RuntimeError("synthetic failure")
    elif isinstance(outcome, LineProviderOutcomeType):
        sender.reply.return_value = LineProviderOutcome(outcome, error_code="synthetic-error", error_message="synthetic failure")
    deliver_reply(unit, sender)
    sender.send.assert_not_called()
    assert sender.reply.call_count <= 1
    assert unit.delivery_tasks.tasks[1].status is LineDeliveryStatus.FAILED
    assert unit.delivery_tasks.attempts[0].retry_allowed is False


def test_historical_customer_binding_approval_push_is_cancelled_without_sending():
    from subsystems.line.customer_binding_approval_notifications import SOURCE

    unit, sender = Unit(), provider()
    unit.delivery_tasks.cancel = Mock()
    notice = replace(request(SOURCE, key="customer-binding-approved:41"), source_aggregate_identity="41:2")
    unit.delivery_tasks.enqueue(notice)

    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 1
    sender.reply.assert_not_called()
    sender.send.assert_not_called()
    unit.delivery_tasks.cancel.assert_called_once()


@pytest.mark.parametrize("source,key", [
    ("line_identity", "identity-result"),
    ("line_review_request", "identity-review-result"),
    ("provisional_registration", "registration-approved"),
    ("line_webhook_event", "feedback-resolved:synthetic-event"),
    ("line_webhook_event", "service-help:profile-update-form:synthetic-event"),
    ("line_webhook_event", "service-help:service_progress:synthetic-event"),
    ("line_webhook_event", "service-help:retired-ai-action:synthetic-event"),
])
def test_retired_liff_and_legacy_push_tasks_are_cancelled_before_sending(source, key):
    unit, sender = Unit(), provider()
    unit.delivery_tasks.cancel = Mock()
    unit.delivery_tasks.enqueue(request(source, key=key))

    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 1

    unit.delivery_tasks.cancel.assert_called_once()
    sender.send.assert_not_called()
    sender.reply.assert_not_called()


@pytest.mark.parametrize("source,key", [("line_webhook_event", "service-help:menu:synthetic-event"),
    ("matching_response_event", "matching-confirmation"),
    ("customer_service_assistance_ack", "deposit-assistance")])
def test_old_queue_and_business_result_sources_keep_their_push_policy(source, key):
    unit, sender = Unit(), provider()
    unit.delivery_tasks.enqueue(request(source, key=key))
    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 1
    sender.send.assert_called_once()
    sender.reply.assert_not_called()
    assert unit.delivery_tasks.attempts[0].retry_allowed is True


@pytest.mark.parametrize("source,recipient,already_sent,allowed", [
    ({"type": "user", "userId": USER.value}, LineRecipient(LineRecipientType.USER, USER), False, True),
    ({"type": "group", "groupId": GROUP.value}, LineRecipient(LineRecipientType.GROUP, GROUP), False, True),
    ({"type": "user", "userId": "U_OTHER"}, LineRecipient(LineRecipientType.USER, USER), False, False),
    ({"type": "group", "groupId": GROUP.value}, LineRecipient(LineRecipientType.USER, USER), False, False),
    ({"type": "group", "groupId": "C_OTHER"}, LineRecipient(LineRecipientType.GROUP, GROUP), False, False),
    ({}, LineRecipient(LineRecipientType.USER, USER), False, False),
    ({"type": "user", "userId": USER.value}, LineRecipient(LineRecipientType.USER, USER), True, False),
])
def test_reply_opportunity_is_bound_to_original_chat_and_unused_token(source, recipient, already_sent, allowed):
    payload = {"replyToken": "synthetic-token", "source": source, "immediate_reply_sent": already_sent}
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def execute(self, *args): pass
        def fetchone(self): return {"payload_snapshot": json.dumps(payload), "received_at_utc": NOW.replace(tzinfo=None)}
    repository = MySqlLineDeliveryTaskRepository(SimpleNamespace(cursor=Cursor))
    assert (repository.reply_opportunity(CorrelationId("line-event:synthetic-event"), recipient=recipient) is not None) is allowed


def test_router_readback_keeps_old_and_new_sources_and_original_recipient_scope():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.create_function("JSON_UNQUOTE", 1, lambda value: value)
    db.execute("CREATE TABLE line_notification_source_events (id INTEGER,source_event_identity TEXT,facts_snapshot TEXT,source_domain TEXT,event_code TEXT,occurred_at_utc TEXT)")
    db.execute("CREATE TABLE line_delivery_tasks (source_aggregate_type TEXT,source_aggregate_identity TEXT,recipient_type TEXT,recipient_identity TEXT)")
    for index, source, user in [(1, "line_webhook_event", USER.value), (2, REPLY_ONLY_WEBHOOK_SOURCE, USER.value), (3, REPLY_ONLY_WEBHOOK_SOURCE, "U_OTHER")]:
        event = f"event-{index}"
        facts = {"source_event_id": event, "reply_kind": "menu", "reason_code": "service_help_menu",
                 "source_contract_id": "LU96-M2-ROUTER-REPLY-SOURCE-V1", "source_revision": 1}
        db.execute("INSERT INTO line_notification_source_events VALUES (?,?,?,?,?,?)", (index, f"router-reply:{event}:menu", json.dumps(facts), "line_router", "router.deterministic.reply_committed", NOW.isoformat()))
        db.execute("INSERT INTO line_delivery_tasks VALUES (?,?,?,?)", (source, event, "user", user))
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def execute(self, sql, params): self.inner = db.execute(sql.replace("%s", "?"), params)
        def fetchall(self): return [dict(row) for row in self.inner.fetchall()]
    try:
        replies = MySqlLineNotificationRepository(SimpleNamespace(cursor=Cursor)).list_router_replies(USER.value)
        assert [reply.source_event_id for reply in replies] == ["event-2", "event-1"]
    finally:
        db.close()


@pytest.fixture
def sql_inbox():
    """Execute production SELECT predicates; the wrapper only adapts DB syntax/types."""
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE line_inbox_events (event_identity TEXT PRIMARY KEY, event_type TEXT, source_type TEXT, payload_snapshot TEXT, received_at_utc TEXT)")
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def execute(self, sql, params): self.inner = db.execute(sql.replace("%s", "?"), params)
        def fetchone(self):
            row = self.inner.fetchone()
            if row is None: return None
            result = dict(row)
            result["received_at_utc"] = datetime.fromisoformat(result["received_at_utc"])
            return result
    repository = MySqlLineDeliveryTaskRepository(SimpleNamespace(cursor=Cursor))
    try:
        yield db, repository
    finally:
        db.close()


@pytest.mark.parametrize("event_type,source_type,allowed", [
    ("follow", "user", True), ("message", "user", True),
    ("message", "group", True), ("message", "room", True),
    ("postback", "user", True), ("postback", "group", True), ("postback", "room", True),
    ("unfollow", "user", False), ("memberJoined", "group", False),
    ("follow", "group", False), ("message", "unknown", False),
])
def test_production_reply_query_filters_event_type_source_and_event_identity(sql_inbox, event_type, source_type, allowed):
    db, repository = sql_inbox
    kind = source_type if source_type != "unknown" else "user"
    identity = {"user": USER, "group": GROUP, "room": LineRoomId("R_SYNTHETIC")}[kind]
    recipient = LineRecipient(LineRecipientType(kind), identity)
    source = {"type": kind, {"user": "userId", "group": "groupId", "room": "roomId"}[kind]: identity.value}
    payload = {"replyToken": "synthetic-token", "source": source}
    db.execute("INSERT INTO line_inbox_events VALUES (?,?,?,?,?)", ("synthetic-event", event_type, source_type, json.dumps(payload), NOW.replace(tzinfo=None).isoformat()))
    unit, sender = Unit(), provider()
    unit.delivery_tasks.reply_opportunity = repository.reply_opportunity
    unit.delivery_tasks.enqueue(replace(request(), recipient=recipient))
    deliver_reply(unit, sender)
    assert sender.reply.call_count == int(allowed)
    sender.send.assert_not_called()
    assert repository.reply_opportunity(CorrelationId("line-event:absent-event"), recipient=recipient) is None


@pytest.mark.parametrize("payload", [
    {"replyToken": "synthetic-token", "source": {"type": "user", "userId": "U_OTHER"}},
    {"replyToken": "synthetic-token", "source": {"type": "group", "groupId": GROUP.value}},
    {"replyToken": "synthetic-token", "source": {"type": "user", "userId": USER.value}, "immediate_reply_sent": True},
    {"replyToken": "synthetic-token", "source": {"type": "user", "userId": USER.value}, "mode": "standby"},
    {"source": {"type": "user", "userId": USER.value}},
])
def test_production_query_never_borrows_other_chat_or_spent_reply(sql_inbox, payload):
    db, repository = sql_inbox
    db.execute("INSERT INTO line_inbox_events VALUES (?,?,?,?,?)", ("synthetic-event", "follow", "user", json.dumps(payload), NOW.replace(tzinfo=None).isoformat()))
    assert repository.reply_opportunity(CorrelationId("line-event:synthetic-event"), recipient=LineRecipient(LineRecipientType.USER, USER)) is None


def test_only_new_reply_inserts_are_expedited_not_duplicates_or_push(monkeypatch):
    repository = MySqlLineDeliveryTaskRepository(SimpleNamespace())
    monkeypatch.setattr(repository, "_insert", Mock(side_effect=[11, 12, IntegrityError(1062, "synthetic duplicate")]))
    monkeypatch.setattr(repository, "_existing_enqueue", lambda request: EnqueueLineDeliveryResult(LineDeliveryCommandOutcome.EXISTING, LineDeliveryTaskId(7), LineDeliveryStatus.PENDING))
    repository.enqueue(request())
    repository.enqueue(request("line_webhook_event"))
    repository.enqueue(request())
    assert repository.new_reply_task_ids() == (LineDeliveryTaskId(11),)


@pytest.mark.parametrize("choice", ["willing", "unwilling"])
@pytest.mark.parametrize("failure", [None, "rejected", "expired", "commit"])
def test_webhook_records_both_candidate_choices_and_replies_without_background_worker(monkeypatch, choice, failure):
    from api.dependencies import line_runtime
    from domains.line.webhook import LineWebhookInboxSnapshot, LineWebhookLease, LineWebhookProcessingStatus
    from shared_kernel.identities import ExpectedVersion
    from subsystems.line.webhook_contracts import LineWebhookRegistrationOutcome

    unit, sender = Unit(), provider()
    persisted = {}
    trace = []
    event_key = "synthetic-candidate-event"

    def register(event):
        if event.event_id in persisted:
            return SimpleNamespace(outcome=LineWebhookRegistrationOutcome.EXISTING)
        persisted[event.event_id] = event
        return SimpleNamespace(outcome=LineWebhookRegistrationOutcome.CREATED)

    def claim_registered(event_id, query):
        event = persisted[event_id]
        received_at = NOW - timedelta(seconds=45) if failure == "expired" else NOW
        return LineWebhookInboxSnapshot(event, LineWebhookProcessingStatus.PROCESSING, ExpectedVersion(1), 1,
            LineWebhookLease(event_id, query.lease_owner, query.now, query.now + timedelta(seconds=60)),
            received_at=received_at)

    def complete(command):
        trace.append(command.target_status.value)

    def commit():
        if failure == "commit" and trace[-1:] == ["processed"]:
            raise RuntimeError("synthetic business commit failure")
        trace.append("commit")

    def record_willingness(reference, willingness, line_user_id, key):
        assert trace[-1] == "commit"
        assert reference == "a" * 64 and line_user_id == USER
        trace.append(willingness)
        return 41

    def reply(token, message):
        assert trace[-1] == "commit"
        assert token == "synthetic-token"
        assert message == {"type": "text", "text": "感謝回復!!已記錄"}
        trace.append("reply")
        if failure == "rejected":
            return LineProviderOutcome(LineProviderOutcomeType.REJECTED, error_code="line_http_400", error_message="rejected")
        return LineProviderOutcome(LineProviderOutcomeType.SUCCESS, provider_message_id=LineProviderMessageId("synthetic-reply"))

    unit.webhook_inbox = SimpleNamespace(register=register, claim_registered=claim_registered, complete=complete)
    unit.candidate_contact_pool_replies = SimpleNamespace(record_willingness=record_willingness)
    unit.commit = commit
    sender.reply.side_effect = reply
    unit.delivery_tasks.opportunity = None
    import infrastructure.line.messaging_api_adapter as adapter_module
    monkeypatch.setattr(adapter_module, "LineMessagingApiAdapter", lambda token: sender)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "synthetic-channel")
    monkeypatch.setenv("LINE_CHANNEL_SECRET", "synthetic-secret")
    monkeypatch.setattr(line_runtime, "LineWebhookSignatureVerifier", lambda secret: SimpleNamespace(verify=lambda body, signature: True))
    monkeypatch.setattr(line_runtime, "open_line_unit_of_work", lambda: unit)
    monkeypatch.setattr(line_runtime, "_wakeup_publisher", lambda: SimpleNamespace(publish=lambda: None))
    monkeypatch.setattr(line_runtime, "datetime", SimpleNamespace(now=lambda timezone: NOW))
    monkeypatch.setattr("api.dependencies.line_worker_operation.record_delivery_failure", Mock())
    line_runtime.get_line_webhook_intake.cache_clear()
    try:
        intake = line_runtime.get_line_webhook_intake()
        payload = {"destination": "synthetic-bot", "events": [{
            "webhookEventId": event_key, "type": "postback", "timestamp": int(NOW.timestamp() * 1000),
            "source": {"type": "user", "userId": USER.value}, "replyToken": "synthetic-token",
            "postback": {"data": f"candidate-contact:{'a' * 64}:{choice}"},
        }]}
        raw = json.dumps(payload).encode()
        assert intake.accept(raw, "synthetic-signature", CorrelationId("test")).created_count == 1
        assert intake.accept(raw, "synthetic-signature", CorrelationId("test")).duplicate_count == 1
    finally:
        line_runtime.get_line_webhook_intake.cache_clear()
    assert trace.count(choice) == 1
    assert sender.reply.call_count == int(failure in {None, "rejected"})
    assert unit.delivery_tasks.reply_reads == []
    sender.send.assert_not_called()
    if failure == "commit":
        assert "retryable_failed" in trace
        assert not unit.delivery_tasks.attempts
    else:
        assert "processed" in trace
        assert len(unit.delivery_tasks.attempts) == 1
        assert not unit.delivery_tasks.attempts[0].retry_allowed


def test_background_worker_records_stranded_reply_without_provider_call():
    unit, sender = Unit(), provider()
    unit.delivery_tasks.enqueue(request())
    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 1
    assert unit.delivery_tasks.attempts[0].provider_outcome.error_code == "line_reply_webhook_window_closed"
    assert not unit.delivery_tasks.attempts[0].retry_allowed
    sender.send.assert_not_called()
    sender.reply.assert_not_called()


def test_old_deposit_assistance_replies_in_webhook_and_never_creates_a_ticket():
    from subsystems.line.deposit_notifications import handle_deposit_assistance

    unit = Unit()
    unit.deposit_notifications = SimpleNamespace(customer_line_user_id=lambda *args, **kwargs: USER.value)
    unit.deposit_payments = SimpleNamespace(get=lambda *args, **kwargs: object())
    event = inbox(kind="postback").event
    assert handle_deposit_assistance("deposit-assistance:CASE-1", event, unit, reply_only=True)
    unit.customer_service.create_or_append.assert_not_called()
    [reply] = unit.delivery_tasks.tasks.values()
    assert reply.request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
    assert handle_deposit_assistance("deposit-assistance:CASE-1", event, unit)
    unit.customer_service.create_or_append.assert_not_called()
    assert list(unit.delivery_tasks.tasks.values()) == [reply]


@pytest.mark.parametrize("stage", ["deposit", "first", "second"])
@pytest.mark.parametrize("group", [False, True])
def test_payment_reminder_ack_and_assistance_postback_group_and_private_flow(stage, group):
    from subsystems.line.deposit_notifications import handle_payment_reminder_postback, PAYMENT_ACK_REPLY, PAYMENT_ASSISTANCE_ACK

    # 1. 測試 payment-ack (已經匯款)
    unit_ack = Unit()
    unit_ack.deposit_notifications = SimpleNamespace(customer_line_user_id=lambda *args, **kwargs: USER.value)
    unit_ack.deposit_payments = SimpleNamespace(get=lambda *args, **kwargs: object())
    ev_ack = inbox(kind="postback", group=group).event
    data_ack = f"payment-ack:{stage}:CASE-1"

    # Webhook 即時階段：只送出 reply-only 訊息，不寫入收據或稽核
    assert handle_payment_reminder_postback(data_ack, ev_ack, unit_ack, reply_only=True)
    assert len(unit_ack.delivery_tasks.tasks) == 1
    reply_task = unit_ack.delivery_tasks.tasks[1]
    assert reply_task.request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
    expected_recipient_type = LineRecipientType.GROUP if group else LineRecipientType.USER
    expected_identity = GROUP if group else USER
    assert reply_task.request.recipient == LineRecipient(expected_recipient_type, expected_identity)
    assert json.loads(reply_task.request.payload_json)["text"] == PAYMENT_ACK_REPLY
    assert not unit_ack._receipts
    assert not unit_ack.audit

    # Worker 非同步階段：寫入冪等收據與稽核意圖，不重送重複的 delivery request
    assert handle_payment_reminder_postback(data_ack, ev_ack, unit_ack, reply_only=False)
    receipt_key = f"payment-ack:{stage}:CASE-1"
    assert receipt_key in unit_ack._receipts
    assert any(a.action == "payment_reminder_acknowledged" for a in unit_ack.audit)
    assert len(unit_ack.delivery_tasks.tasks) == 1

    # 驗證以 Reply API 送出，零 Push 降級
    sender = provider()
    deliver_reply(unit_ack, sender)
    sender.reply.assert_called_once_with("synthetic-token", json.loads(reply_task.request.payload_json))
    sender.send.assert_not_called()

    # 2. 測試 payment-assistance (有疑問需要解決)
    unit_ast = Unit()
    unit_ast.deposit_notifications = SimpleNamespace(customer_line_user_id=lambda *args, **kwargs: USER.value)
    unit_ast.deposit_payments = SimpleNamespace(get=lambda *args, **kwargs: object())
    ev_ast = inbox(kind="postback", group=group).event
    data_ast = f"payment-assistance:{stage}:CASE-1"

    assert handle_payment_reminder_postback(data_ast, ev_ast, unit_ast, reply_only=True)
    assert len(unit_ast.delivery_tasks.tasks) == 1
    reply_task_ast = unit_ast.delivery_tasks.tasks[1]
    assert reply_task_ast.request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
    assert reply_task_ast.request.recipient == LineRecipient(expected_recipient_type, expected_identity)
    expected_guidance = "如有繳款疑問，請直接在此案件群組留言。" if group else PAYMENT_ASSISTANCE_ACK
    assert json.loads(reply_task_ast.request.payload_json)["text"] == expected_guidance
    unit_ast.customer_service.create_or_append.assert_not_called()

    assert handle_payment_reminder_postback(data_ast, ev_ast, unit_ast, reply_only=False)
    unit_ast.customer_service.create_or_append.assert_not_called()
    assert not unit_ast.audit and not unit_ast._receipts


def test_deferred_inbox_event_remains_leased_until_reply_attempt_finishes():
    from subsystems.line.event_dispatcher import LineEventDispatcher
    from subsystems.line.webhook_event_consumer import LineWebhookEventConsumer
    from subsystems.line.webhook_intake import LineWebhookIntake

    order = []
    reserved = SimpleNamespace(lease=SimpleNamespace(expires_at=NOW + timedelta(seconds=30)))
    task = object()
    unit = Unit()
    unit.webhook_inbox = SimpleNamespace(defer=lambda event: order.append(("defer", event)))
    unit.delivery_tasks = SimpleNamespace(
        new_reply_task_ids=lambda: (1,),
        claim_webhook_reply=lambda *_: task,
    )
    consumer = LineWebhookEventConsumer(lambda: unit, LineEventDispatcher(), "test", lambda: NOW)

    def fail_reply(claimed, event):
        assert claimed is task
        assert event is reserved
        assert order == []
        order.append(("reply", claimed))
        raise RuntimeError("provider unavailable")

    intake = LineWebhookIntake(
        SimpleNamespace(verify=lambda *_: True), lambda: unit, SimpleNamespace(publish=lambda: None),
        reply_consumer=lambda event: consumer.consume_registered(event, lambda *_: False),
        reply_delivery=fail_reply, release_after_reply=consumer.release_after_reply,
    )
    intake._store = lambda _events: (1, (reserved,))
    intake.accept(b'{"events":[]}', None, CorrelationId("ordering"))
    assert order == [("reply", task), ("defer", reserved)]


def test_immediate_reply_uses_verified_in_memory_event_after_inbox_payload_is_discarded():
    unit, sender = Unit(), provider()
    unit.delivery_tasks.opportunity = None
    unit.delivery_tasks.enqueue(request())
    original = inbox()
    original.received_at = NOW
    original.event.payload_json = json.dumps({
        "replyToken": "request-memory-token",
        "source": {"type": "user", "userId": USER.value},
    })

    deliver_reply(unit, sender, original)

    sender.reply.assert_called_once_with("request-memory-token", {"type": "text", "text": "synthetic copy"})
    sender.send.assert_not_called()
    assert unit.delivery_tasks.reply_reads == []


def test_batch2_postback_acks_use_reply_only_without_push_fallback(monkeypatch):
    from domains.scheduling.matching_communication import CaregiverWillingness, CustomerMatchingDecision, MatchingPlanReference
    from subsystems.line.candidate_contact_postback_application import LineCandidateContactPostbackApplication
    from subsystems.line.deposit_notifications import handle_deposit_assistance
    from subsystems.line.matching_postback_application import LineMatchingPostbackApplication
    from subsystems.scheduling.matching_notification_application import MatchingNotificationApplication
    from subsystems.scheduling.matching_notification_contracts import (
        MatchingContactState, MatchingResponseResult, MatchingSegmentContact,
    )

    unit = Unit()
    monkeypatch.setattr(unit, "receipts", SimpleNamespace(get=lambda *args, **kwargs: None, append=lambda *args, **kwargs: None), raising=False)
    monkeypatch.setattr(unit, "candidate_contact_pool_replies", SimpleNamespace(record_willingness=lambda *args, **kwargs: 91), raising=False)
    monkeypatch.setattr(unit, "deposit_notifications", SimpleNamespace(customer_line_user_id=lambda case_no, lock=False: USER.value), raising=False)
    monkeypatch.setattr(unit, "deposit_payments", SimpleNamespace(get=lambda case_no, lock=False: SimpleNamespace(case_no=case_no)), raising=False)

    def postback_inbox(data, *, group=False, event_id="synthetic-event"):
        src = SimpleNamespace(
            source_type=LineSourceType.GROUP if group else LineSourceType.USER,
            user_id=USER,
            group_id=GROUP if group else None,
            source_id=GROUP.value if group else USER.value,
        )
        return SimpleNamespace(event=SimpleNamespace(
            event_id=LineWebhookEventId(event_id),
            source=src,
            event_type="postback",
            occurred_at=NOW,
            payload_json=json.dumps({"postback": {"data": data}}),
        ))

    # 1) Candidate contact willingness ack
    assert LineCandidateContactPostbackApplication().handle(postback_inbox(f"candidate-contact:{'a' * 64}:willing", event_id="ev-cand"), unit)
    # 2) Formal matching caregiver willingness & customer acceptance/help acks
    repo = SimpleNamespace(
        customer_confirmation_snapshot=lambda *_: None,
        interaction=lambda _token, **_: {"case_no": "CASE-1", "plan_id": 10, "segment_id": None, "recipient_line_user_id": USER.value,
                                    "interaction_status": "active", "expires_at_utc": NOW + timedelta(days=1), "action_scope": "customer_decision"},
        get_contact_state=lambda *_a, **_kw: MatchingContactState(
            MatchingPlanReference("CASE-1", 10, 0), "proposed", True, "洽談中",
            USER, CustomerMatchingDecision.PENDING, None,
            (MatchingSegmentContact(20, 1, 30, "測試月嫂", USER, "2026-11-01", "2026-11-10", CaregiverWillingness.WILLING),),
        ),
        append_response=lambda **kw: MatchingResponseResult(
            len(unit.delivery_tasks.tasks) + 1, MatchingPlanReference("CASE-1", 10, 1),
            kw["source"], customer_decision=CustomerMatchingDecision(kw["response_value"]),
            idempotency_key=kw["idempotency_key"],
        ),
    )
    unit.matching_notifications = repo
    matching_app = MatchingNotificationApplication(lambda: unit, lambda: NOW, availability_validator=lambda _s: None)
    assert not LineMatchingPostbackApplication(matching_app).handle(
        postback_inbox("matching:safe-token-12345678901234567890:accepted", event_id="ev-match"), unit, reply_only=True,
    )
    # 2b) Formal matching caregiver willingness postback ack
    repo_cg = SimpleNamespace(
        interaction=lambda _token, **_: {"case_no": "CASE-1", "plan_id": 10, "segment_id": 20, "recipient_line_user_id": USER.value,
                                    "interaction_status": "active", "expires_at_utc": NOW + timedelta(days=1), "action_scope": "caregiver_willingness"},
        get_contact_state=lambda *_a, **_kw: MatchingContactState(
            MatchingPlanReference("CASE-1", 10, 0), "proposed", True, "洽談中",
            USER, CustomerMatchingDecision.PENDING, None,
            (MatchingSegmentContact(20, 1, 30, "測試月嫂", USER, "2026-11-01", "2026-11-10", CaregiverWillingness.PENDING),),
        ),
        append_response=lambda **kw: MatchingResponseResult(
            len(unit.delivery_tasks.tasks) + 1, MatchingPlanReference("CASE-1", 10, 1),
            kw["source"], caregiver_willingness=CaregiverWillingness(kw["response_value"]),
            segment_id=20, idempotency_key=kw["idempotency_key"],
        ),
    )
    unit.matching_notifications = repo_cg
    LineMatchingPostbackApplication(matching_app).handle(postback_inbox("matching:safe-token-12345678901234567890:willing", event_id="ev-match-cg"), unit)
    # 3) Deposit assistance postback ack
    assert handle_deposit_assistance(
        "deposit-assistance:CASE-1", postback_inbox("deposit-assistance:CASE-1", event_id="ev-dep").event, unit, reply_only=True,
    )

    expected_events = ["ev-cand", "ev-match", "ev-match-cg", "ev-dep"]
    assert [t.request.source_aggregate_type for t in unit.delivery_tasks.tasks.values()] == [REPLY_ONLY_WEBHOOK_SOURCE] * 4
    assert [t.request.source_aggregate_identity for t in unit.delivery_tasks.tasks.values()] == expected_events
    assert [t.request.correlation_id.value for t in unit.delivery_tasks.tasks.values()] == [f"line-event:{eid}" for eid in expected_events]
    assert len(unit.delivery_tasks.new_reply_task_ids()) == 4

    # Reply worker uses reply() only and never falls back to send() on expired token
    unit.delivery_tasks.opportunity = None
    sender = provider()
    assert LineDeliveryWorker(lambda: unit, sender, "synthetic-worker", lambda: NOW).run_once() == 4
    sender.send.assert_not_called()
    assert all(t.status is LineDeliveryStatus.FAILED for t in unit.delivery_tasks.tasks.values())


@pytest.mark.parametrize("execution_dates", ['{"kind":"handover-v1","dates":["2026-11-02"]}', '{}'])
def test_substitute_willingness_postback_uses_reply_only_for_active_handover(execution_dates):
    from infrastructure.mysql.service_start_repository import MySqlServiceStartRepository

    class FakeCursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False

        def execute(self, sql, _params):
            if "FROM scheduling_service_start_candidates c " in sql:
                self.row = {"id": 9, "request_id": 4, "staff_id": 12, "willingness": "pending",
                            "case_no": "CASE-1", "status": "substitute_required", "selected_candidate_id": 9,
                            "order_status": "服務中"}
            elif "FROM scheduling_service_start_requests WHERE id=" in sql:
                self.row = {"id": 4, "execution_dates": execution_dates}
            elif "FROM line_identity_role_bindings b " in sql:
                self.row = {"ok": 1}
            else:
                assert sql.startswith("UPDATE scheduling_service_start_")

        def fetchone(self):
            return self.row

    unit = Unit()
    repo = MySqlServiceStartRepository(SimpleNamespace(cursor=FakeCursor))
    repo.deliveries = unit.delivery_tasks
    recorded = repo.record_willingness("tok-12345678901234567890", USER.value, "willing", "service-start-reply:ev-sub-1")
    if execution_dates == '{}':
        assert recorded is False
        assert not unit.delivery_tasks.tasks
        return
    assert recorded is True
    task = unit.delivery_tasks.tasks[1]
    assert task.request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
    assert task.request.source_aggregate_identity == "ev-sub-1"
    assert task.request.correlation_id.value == "line-event:ev-sub-1"


@pytest.mark.parametrize(
    "overrides,bound,decision,event,expected",
    [
        (None, True, "willing", "same", False),  # missing/expired token
        ({"status": "applied"}, True, "willing", "same", False),
        ({"selected_candidate_id": 10}, True, "willing", "same", False),
        ({"order_status": "訂單完成"}, True, "willing", "same", False),
        ({}, False, "willing", "same", False),
        ({"willingness": "willing", "response_event_key": "service-start-reply:same"}, True, "willing", "new", False),
        ({"willingness": "willing", "response_event_key": "service-start-reply:same"}, True, "unwilling", "same", False),
        ({"willingness": "willing", "response_event_key": "service-start-reply:same"}, True, "willing", "same", True),
        ({"willingness": "willing", "response_event_key": "service-start-reply:same", "status": "applied", "order_status": "訂單完成", "selected_candidate_id": 10}, True, "willing", "same", True),
    ],
)
def test_substitute_rejection_and_exact_replay_never_write_or_enqueue(overrides, bound, decision, event, expected):
    from infrastructure.mysql.service_start_repository import MySqlServiceStartRepository
    writes = []
    class FakeCursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, sql, _params):
            if "FROM scheduling_service_start_candidates c " in sql:
                self.row = None if overrides is None else {
                    "id": 9, "request_id": 4, "staff_id": 12,
                    "willingness": "pending", "case_no": "CASE-1",
                    "status": "substitute_required", "selected_candidate_id": 9,
                    "order_status": "服務中", **overrides,
                }
            elif "FROM line_identity_role_bindings b " in sql:
                self.row = {"ok": 1} if bound else None
            else:
                writes.append(sql)
                raise AssertionError("Unexpected write or query: " + sql)
        def fetchone(self): return self.row
    unit = Unit()
    repo = MySqlServiceStartRepository(SimpleNamespace(cursor=FakeCursor), deliveries=unit.delivery_tasks)
    assert repo.record_willingness("tok-12345678901234567890", USER.value, decision, f"service-start-reply:{event}") is expected
    assert not writes
    assert not unit.delivery_tasks.tasks
