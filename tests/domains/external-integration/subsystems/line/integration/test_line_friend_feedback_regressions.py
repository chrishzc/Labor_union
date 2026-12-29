"""
File: test_line_friend_feedback_regressions.py
Description: 驗證 LINE 好友狀態事件保序、follow 零歡迎發送與舊未解決文字的留言指引。
"""

from __future__ import annotations

import json
import unittest

import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from domains.line.identities import LineIdentityFlowId, LineSourceType, LineUserId, LineWebhookEventId
from domains.line.identity_binding import LineIdentityBindingSnapshot, LineBindingSubjectType, LineIdentityBindingStatus
from domains.line.platform_user import LineFriendStatus, LinePlatformUserSnapshot
from domains.line.webhook import LineWebhookProcessingStatus
from infrastructure.mysql.line_platform_identity_repository import _friend_event_result
from shared_kernel.identities import ExpectedVersion
from subsystems.line.outbox_contracts import LineMenuIntentSnapshot
from subsystems.line.event_dispatcher import LineEventDispatcher
from subsystems.line.webhook_event_consumer import LineWebhookEventConsumer
from subsystems.line.webhook_identity_handlers import LineWebhookIdentityHandlers
from subsystems.line.delivery_contracts import REPLY_ONLY_WEBHOOK_SOURCE

NOW = datetime(2026, 9, 12, tzinfo=timezone.utc)
USER = LineUserId("U-friend-feedback-regression")


def _inbox(kind="message", *, occurred_at=NOW, text="未解決"):
    event_id = LineWebhookEventId("friend-feedback-event")
    return SimpleNamespace(
        event=SimpleNamespace(
            event_type=kind,
            event_id=event_id,
            occurred_at=occurred_at,
            source=SimpleNamespace(user_id=USER, source_type=LineSourceType.USER),
            payload_json=json.dumps({"message": {"type": "text", "text": text}}),
        ),
        lease=SimpleNamespace(event_id=event_id),
        attempt_count=1,
        max_attempts=3,
    )


def _friend_unit(status):
    state = [LinePlatformUserSnapshot(
        USER, status, ExpectedVersion(3), last_event_at=NOW,
        blocked_at=NOW if status is LineFriendStatus.BLOCKED else None,
    )]

    transitions = {}

    def apply(event):
        key = (event.event_id, event.event_type, event.occurred_at)
        if key not in transitions:
            before = state[0]
            state[0] = _friend_event_result(before, event)
            transitions[key] = (before.friend_status, state[0].friend_status)
        return state[0]

    def was_unblocked_by(event):
        return transitions.get((event.event_id, event.event_type, event.occurred_at)) == (LineFriendStatus.BLOCKED, LineFriendStatus.ACTIVE)

    unit = SimpleNamespace(
        platform_users=SimpleNamespace(apply_friend_event=apply, was_unblocked_by=was_unblocked_by),
        outbox=SimpleNamespace(lock_menu_user=Mock()),
        identities=SimpleNamespace(list_by_user=lambda *args, **kwargs: ()),
        identity_flows=SimpleNamespace(open=Mock(return_value=SimpleNamespace(
            flow_id=LineIdentityFlowId("regression-flow"),
        ))),
        delivery_tasks=SimpleNamespace(enqueue=Mock(), cancel_pending_for_recipient=Mock()),
    )
    return unit, state


def _feedback_unit(service):
    return SimpleNamespace(
        platform_users=SimpleNamespace(apply_friend_event=lambda _: None),
        customer_service=service,
        delivery_tasks=SimpleNamespace(enqueue=Mock()),
    )


def _handler(**kwargs):
    return LineWebhookIdentityHandlers(
        lambda: NOW, lambda *_: "https://example.test/identity", **kwargs,
    )


class FriendHandlerRegressionTests(unittest.TestCase):
    def test_old_unfollow_does_not_cancel_new_notifications(self):
        unit, state = _friend_unit(LineFriendStatus.ACTIVE)
        _handler().handle_unfollow(_inbox("unfollow", occurred_at=NOW - timedelta(seconds=5)), unit)
        self.assertIs(state[0].friend_status, LineFriendStatus.ACTIVE)
        self.assertEqual(state[0].last_event_at, NOW)
        unit.delivery_tasks.cancel_pending_for_recipient.assert_not_called()

    def test_current_unfollow_still_cancels_notifications(self):
        for offset in (0, 5):
            with self.subTest(offset=offset):
                unit, state = _friend_unit(LineFriendStatus.ACTIVE)
                _handler().handle_unfollow(_inbox("unfollow", occurred_at=NOW + timedelta(seconds=offset)), unit)
                self.assertIs(state[0].friend_status, LineFriendStatus.BLOCKED)
                unit.delivery_tasks.cancel_pending_for_recipient.assert_called_once_with(USER)

    def test_old_follow_does_not_open_flow_or_enqueue_welcome(self):
        for status in (LineFriendStatus.ACTIVE, LineFriendStatus.BLOCKED):
            with self.subTest(status=status):
                unit, state = _friend_unit(status)
                scheduler = Mock()
                _handler(follow_scheduler=scheduler).handle_follow(
                    _inbox("follow", occurred_at=NOW - timedelta(seconds=5)), unit,
                )
                self.assertIs(state[0].friend_status, status)
                scheduler.assert_not_called()
                unit.identity_flows.open.assert_not_called()
                unit.delivery_tasks.enqueue.assert_not_called()

    def test_current_follow_updates_friend_state_without_opening_flow_or_welcome(self):
        for offset in (0, 5):
            with self.subTest(offset=offset):
                unit, state = _friend_unit(LineFriendStatus.BLOCKED)
                scheduler = Mock()
                inbox = _inbox("follow", occurred_at=NOW + timedelta(seconds=offset))
                _handler(follow_scheduler=scheduler).handle_follow(inbox, unit)
                self.assertIs(state[0].friend_status, LineFriendStatus.ACTIVE)
                scheduler.assert_not_called()
                unit.identity_flows.open.assert_not_called()
                unit.delivery_tasks.enqueue.assert_not_called()

    def test_replayed_old_unfollow_uses_latest_returned_state(self):
        unit, state = _friend_unit(LineFriendStatus.ACTIVE)
        unit.platform_users.apply_friend_event = Mock(return_value=state[0])
        _handler().handle_unfollow(_inbox("unfollow", occurred_at=NOW - timedelta(seconds=5)), unit)
        unit.delivery_tasks.cancel_pending_for_recipient.assert_not_called()

    def test_old_message_keeps_business_handling_without_rewinding_friend_state(self):
        unit, state = _friend_unit(LineFriendStatus.BLOCKED)
        unit.customer_service = SimpleNamespace(create_or_append=Mock(return_value=SimpleNamespace(ticket_id=42)))
        _handler().handle_message(_inbox(occurred_at=NOW - timedelta(seconds=5)), unit)
        self.assertIs(state[0].friend_status, LineFriendStatus.BLOCKED)
        unit.customer_service.create_or_append.assert_not_called()
        unit.delivery_tasks.enqueue.assert_called_once()


def _bound_menu_follow_unit(status, *, latest=None, roles=None, selected=None):
    unit, state = _friend_unit(status)
    roles = roles or (LineBindingSubjectType.CUSTOMER,)
    bindings = tuple(LineIdentityBindingSnapshot(
        USER, LineIdentityBindingStatus.BOUND, ExpectedVersion(4), role, "12",
    ) for role in roles)
    appended = {}
    unit.identities = SimpleNamespace(
        list_by_user=lambda line_user_id, **kwargs: bindings,
        selected_role=lambda line_user_id, **kwargs: (selected, ExpectedVersion(2)),
    )
    unit.outbox = SimpleNamespace(
        lock_menu_user=Mock(),
        has_menu_intent=lambda key: key in appended,
        latest_menu_binding=lambda user: latest,
        append=lambda intent: appended.setdefault(intent.idempotency_identity, intent),
    )
    unit.rich_menu_publications = SimpleNamespace(
        published_provider_menu_id=lambda _: "old-snapshot-menu",
        current_provider_menu_id_for_follow=lambda _: "current-menu",
    )
    return unit, state, appended


def _latest_menu(status, verified=False, *, target="customer_menu", provider_menu_id=None, completed_at=None):
    payload = {"line_user_id": USER.value, "menu_definition_id": target}
    if provider_menu_id:
        payload["provider_menu_id"] = provider_menu_id
    return LineMenuIntentSnapshot(json.dumps(payload), f"rich-menu-bind:{USER.value}:4", status, verified, completed_at)


def test_refollow_recovers_failed_menu_binding_once_using_existing_outbox():
    unit, state, appended = _bound_menu_follow_unit(LineFriendStatus.BLOCKED, latest=_latest_menu("dead"))
    inbox = _inbox("follow")
    _handler().handle_follow(inbox, unit)
    _handler().handle_follow(inbox, unit)
    assert state[0].friend_status is LineFriendStatus.ACTIVE
    assert len(appended) == 1
    intent = next(iter(appended.values()))
    assert intent.intent_type == "line.rich_menu.bind"
    assert intent.aggregate_identity == USER.value
    assert intent.idempotency_identity.startswith("follow-resync:")
    assert json.loads(intent.payload_json)["binding_version"] == 4
    assert json.loads(intent.payload_json)["menu_definition_id"] == "customer_menu"
    unit.delivery_tasks.enqueue.assert_not_called()


def test_refollow_does_not_duplicate_verified_or_inflight_current_menu():
    for latest in (
        _latest_menu("completed", True),
        _latest_menu("pending"),
        _latest_menu("processing"),
    ):
        unit, _, appended = _bound_menu_follow_unit(LineFriendStatus.BLOCKED, latest=latest)
        _handler().handle_follow(_inbox("follow"), unit)
        assert not appended


@pytest.mark.parametrize("prior_status,completed_at,expected_count", [
    (LineFriendStatus.BLOCKED, NOW - timedelta(seconds=1), 1),
    (LineFriendStatus.BLOCKED, NOW, 0),
    (LineFriendStatus.BLOCKED, NOW + timedelta(seconds=1), 0),
    (LineFriendStatus.ACTIVE, NOW - timedelta(seconds=1), 0),
    (LineFriendStatus.UNKNOWN, NOW - timedelta(seconds=1), 0),
])
def test_only_persisted_unblock_invalidates_older_menu_proof(prior_status, completed_at, expected_count):
    unit, _, appended = _bound_menu_follow_unit(
        prior_status, latest=_latest_menu("completed", True, completed_at=completed_at),
    )
    inbox = _inbox("follow")
    _handler().handle_follow(inbox, unit)
    _handler().handle_follow(inbox, unit)
    assert len(appended) == expected_count


def test_refollow_requeues_unverified_or_non_target_menu_for_resolved_role():
    for latest in (
        _latest_menu("completed", False, target="staff_menu"),
        _latest_menu("completed", True, target="customer_menu"),
        _latest_menu("completed", True, target="staff_menu", provider_menu_id="old-menu"),
    ):
        unit, _, appended = _bound_menu_follow_unit(
            LineFriendStatus.BLOCKED,
            latest=latest,
            roles=(LineBindingSubjectType.CUSTOMER, LineBindingSubjectType.STAFF),
            selected=LineBindingSubjectType.STAFF,
        )
        _handler().handle_follow(_inbox("follow"), unit)
        assert len(appended) == 1
        assert json.loads(next(iter(appended.values())).payload_json)["menu_definition_id"] == "staff_menu"


def test_late_follow_does_not_enqueue_for_stale_friend_event_and_ambiguous_role():
    unit, _, appended = _bound_menu_follow_unit(LineFriendStatus.BLOCKED, latest=_latest_menu("dead"))
    _handler().handle_follow(_inbox("follow", occurred_at=NOW - timedelta(seconds=1)), unit)
    assert not appended
    unit, _, appended = _bound_menu_follow_unit(
        LineFriendStatus.BLOCKED,
        roles=(LineBindingSubjectType.CUSTOMER, LineBindingSubjectType.STAFF),
    )
    _handler().handle_follow(_inbox("follow"), unit)
    assert not appended


class FeedbackHandlerRegressionTests(unittest.TestCase):
    def test_old_unresolved_command_replies_with_guidance_without_ticket(self):
        service = SimpleNamespace(create_or_append=Mock(side_effect=RuntimeError("unexpected ticket write")))
        unit = _feedback_unit(service)
        _handler().handle_message(_inbox(), unit)
        service.create_or_append.assert_not_called()
        unit.delivery_tasks.enqueue.assert_called_once()
        delivery = unit.delivery_tasks.enqueue.call_args.args[0]
        self.assertIn("直接在此聊天室留言", json.loads(delivery.payload_json)["text"])
        self.assertEqual(delivery.source_aggregate_type, "line_webhook_reply")
        self.assertEqual(delivery.idempotency_key.value, "feedback-unresolved-guidance:friend-feedback-event")

    def test_resolved_feedback_does_not_require_a_ticket(self):
        unit = _feedback_unit(None)
        _handler().handle_message(_inbox(text="有幫助"), unit)
        unit.delivery_tasks.enqueue.assert_called_once()
        self.assertNotIn("已為您通報", unit.delivery_tasks.enqueue.call_args.args[0].payload_json)

    def test_replaying_old_unresolved_event_never_writes_ticket(self):
        inbox = _inbox()
        state = {"fail_ticket": True, "persisted": [], "transactions": []}
        self.assertEqual(_consumer(inbox, state).run_once(), 1)
        self.assertEqual(state["transactions"], ["commit", "commit"])
        self.assertEqual([kind for kind, _ in state["persisted"]], ["delivery", "completion"])
        self.assertEqual(state["persisted"][0][1].source_aggregate_type, "line_webhook_reply")
        self.assertIs(state["persisted"][1][1].target_status, LineWebhookProcessingStatus.PROCESSED)


def _consumer(inbox, state):
    class UnitOfWork:
        def __init__(self):
            self.pending = []
            self.committed = False
            self.platform_users = SimpleNamespace(apply_friend_event=lambda _: None)
            self.customer_service = self
            self.delivery_tasks = self
            self.webhook_inbox = self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            if not self.committed:
                self.pending.clear()
                state["transactions"].append("rollback")
            return False

        def claim(self, _query):
            return (inbox,)

        def create_or_append(self, command):
            self.pending.append(("ticket", command.event_key))
            if state["fail_ticket"]:
                raise RuntimeError("ticket unavailable")
            return SimpleNamespace(ticket_id=42)

        def enqueue(self, delivery):
            self.pending.append(("delivery", delivery))

        def complete(self, command):
            self.pending.append(("completion", command))

        def commit(self):
            state["persisted"].extend(self.pending)
            self.committed = True
            state["transactions"].append("commit")

    return LineWebhookEventConsumer(
        UnitOfWork, LineEventDispatcher(_handler().registry()), "worker:test", lambda: NOW,
    )


def _canonical_follow_handler(now=NOW, *, registered=False):
    """Exercise the production composition; isolate unrelated worker components."""
    from contextlib import ExitStack
    from unittest.mock import patch
    from api.dependencies import line_worker_operation as runtime

    captured = []

    def capture_handler(*args, **kwargs):
        captured.append(LineWebhookIdentityHandlers(*args, **kwargs))
        return captured[-1]

    with ExitStack() as stack:
        stack.enter_context(patch.object(runtime, "LineWebhookIdentityHandlers", side_effect=capture_handler))
        stack.enter_context(patch.object(runtime, "_identity_flow_url", lambda *_: "https://example.test/identity"))
        for name in (
            "LineOrderGroupApplication", "LineCandidateContactPostbackApplication",
            "LineMatchingPostbackApplication", "MatchingNotificationApplication",
            "MySqlSegmentedAvailabilityFactsRepository", "LineServiceHelpApplication",
            "LineFeedbackApplication", "LineWebhookEventConsumer",
        ):
            stack.enter_context(patch.object(runtime, name))
        dispatcher = stack.enter_context(patch.object(runtime, "LineEventDispatcher"))
        runtime._event_consumer("worker:refollow-regression", lambda: now)
        if registered:
            return dispatcher.call_args.args[0]["follow"]
    return captured[0]


def _welcome_configuration(legacy="missing"):
    from domains.line.configuration import LineConfigurationKind

    templates = [{
        "id": "customer_onboarding_welcome", "message_type": "text",
        "enabled": True, "content": "目前的歡迎訊息：{url}",
        "variables": [{"name": "url", "required": True}],
    }]
    # The current template publication excludes retired D+1..D+3 copy. Legacy
    # schedule rows below may still reference those IDs but must never be read.

    def get(kind):
        if kind is LineConfigurationKind.MESSAGE_TEMPLATES:
            return SimpleNamespace(definition_json=json.dumps({"templates": templates}))
        if kind is LineConfigurationKind.MESSAGE_SCHEDULES:
            if legacy == "missing":
                return None
            if legacy == "broken":
                raise RuntimeError("retired schedule unavailable")
            return SimpleNamespace(definition_json=json.dumps({
                "timezone": "Asia/Taipei", "schedules": [{
                    "id": "new_user_onboarding", "enabled": True, "trigger": "follow",
                    "restart_on_refollow": False,
                    "steps": [{"day": day, "send_time": "10:00", "template_id": f"new_user_d{day}"}
                              for day in (1, 2, 3)],
                }],
            }))
        raise AssertionError("unexpected configuration read")

    return SimpleNamespace(get=Mock(side_effect=get))


class CanonicalWelcomeRegressionTests(unittest.TestCase):
    def assert_no_follow_delivery(self, unit):
        unit.identity_flows.open.assert_not_called()
        unit.delivery_tasks.enqueue.assert_not_called()
        unit.configurations.get.assert_not_called()

    def test_canonical_welcome_does_not_install_retired_scheduler(self):
        self.assertIsNone(_canonical_follow_handler()._follow_scheduler)

    def test_first_follow_creates_only_friend_state_despite_old_enabled_schedule(self):
        unit, state = _friend_unit(LineFriendStatus.UNKNOWN)
        unit.configurations = _welcome_configuration("enabled")
        _canonical_follow_handler(registered=True)(_inbox("follow"), unit)
        self.assertIs(state[0].friend_status, LineFriendStatus.ACTIVE)
        self.assert_no_follow_delivery(unit)

    def test_cross_day_refollow_ignores_missing_broken_or_old_enabled_schedule(self):
        for legacy in ("missing", "broken", "enabled"):
            with self.subTest(legacy=legacy):
                unit, state = _friend_unit(LineFriendStatus.BLOCKED)
                unit.configurations = _welcome_configuration(legacy)
                later = NOW + timedelta(days=2)
                inbox = _inbox("follow", occurred_at=later)
                inbox.event.event_id = LineWebhookEventId("refollow-event")
                _canonical_follow_handler(later).handle_follow(inbox, unit)
                self.assertIs(state[0].friend_status, LineFriendStatus.ACTIVE)
                self.assertIsNone(state[0].blocked_at)
                self.assert_no_follow_delivery(unit)

    def test_unfollow_then_refollow_updates_friend_state_without_welcome(self):
        unit, state = _friend_unit(LineFriendStatus.UNKNOWN)
        unit.configurations = _welcome_configuration()
        _canonical_follow_handler().handle_follow(_inbox("follow"), unit)
        self.assertIs(state[0].friend_status, LineFriendStatus.ACTIVE)
        self.assert_no_follow_delivery(unit)
        later = NOW + timedelta(days=1)
        _canonical_follow_handler(later).handle_unfollow(_inbox("unfollow", occurred_at=later), unit)
        unit.delivery_tasks.cancel_pending_for_recipient.assert_called_once_with(USER)
        self.assertIs(state[0].friend_status, LineFriendStatus.BLOCKED)
        later += timedelta(days=1)
        inbox = _inbox("follow", occurred_at=later)
        inbox.event.event_id = LineWebhookEventId("refollow-event")
        _canonical_follow_handler(later).handle_follow(inbox, unit)
        self.assertIs(state[0].friend_status, LineFriendStatus.ACTIVE)
        self.assertIsNone(state[0].blocked_at)
        self.assert_no_follow_delivery(unit)

    def test_old_follow_does_not_reactivate_after_newer_unfollow(self):
        unit, state = _friend_unit(LineFriendStatus.BLOCKED)
        unit.configurations = _welcome_configuration("broken")
        _canonical_follow_handler().handle_follow(
            _inbox("follow", occurred_at=NOW - timedelta(days=1)), unit,
        )
        self.assertIs(state[0].friend_status, LineFriendStatus.BLOCKED)
        self.assert_no_follow_delivery(unit)

    def test_admin_binding_text_command_still_replies_with_identity_link(self):
        unit, _ = _friend_unit(LineFriendStatus.ACTIVE)
        unit.configurations = _welcome_configuration()
        unit.configurations.get = Mock(return_value=SimpleNamespace(revision=SimpleNamespace(value=1), definition_json="{}"))
        _handler().handle_message(_inbox("message", text="綁定後台帳號"), unit)
        unit.identity_flows.open.assert_called_once()
        unit.delivery_tasks.enqueue.assert_called_once()
        delivery = unit.delivery_tasks.enqueue.call_args.args[0]
        text = json.loads(delivery.payload_json)["text"]
        self.assertIn("https://example.test/identity", text)
        self.assertNotIn("歡迎加入", text)
        self.assertEqual(delivery.source_aggregate_type, REPLY_ONLY_WEBHOOK_SOURCE)


@pytest.mark.parametrize("status,pinned_menu,expected", [
    ("pending", "current-menu", 0),
    ("processing", "current-menu", 0),
    ("completed", "current-menu", 0),
    ("completed", "old-snapshot-menu", 1),
])
def test_follow_uses_current_publication_not_transaction_snapshot(status, pinned_menu, expected):
    unit, _, appended = _bound_menu_follow_unit(
        LineFriendStatus.ACTIVE,
        latest=_latest_menu(status, verified=True, provider_menu_id=pinned_menu),
    )
    _handler().handle_follow(_inbox("follow"), unit)
    assert len(appended) == expected
