"""Tests for LIFF 1:1 chat message runtime-config, webhook silent pass-through, and rule API retirement."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from domains.line.configuration import LineConfigurationKind
from domains.line.identities import LineDestinationId, LineSourceIdentity, LineSourceType, LineUserId
from domains.line.platform_user import LineFriendEventType
from domains.line.webhook import (
    LineWebhookInboxSnapshot,
    LineWebhookProcessingStatus,
    build_line_webhook_event,
)
from shared_kernel.identities import ExpectedVersion
from subsystems.line.liff_chat_messages import (
    LIFF_CHAT_MESSAGE_DEFAULTS,
    is_liff_chat_message_text,
)
from subsystems.line.message_copy_catalog import copy_template_id, default_copy_templates
from subsystems.line.webhook_identity_handlers import LineWebhookIdentityHandlers

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def _text_inbox(text: str, *, event_id: str = "evt-1") -> LineWebhookInboxSnapshot:
    event = build_line_webhook_event(
        provider_event_id=event_id,
        destination_id=LineDestinationId("dest-1"),
        event_type="message",
        source=LineSourceIdentity(LineSourceType.USER, "U-liff-sender", LineUserId("U-liff-sender")),
        occurred_at=NOW,
        canonical_payload={"type": "message", "replyToken": "reply-1", "message": {"type": "text", "text": text}},
    )
    return LineWebhookInboxSnapshot(
        event=event,
        status=LineWebhookProcessingStatus.PENDING,
        version=ExpectedVersion(1),
    )


def _make_unit(custom_templates: list[dict] | None = None):
    friend_events = []
    snapshot = SimpleNamespace(
        revision=SimpleNamespace(value=1 if custom_templates else 0),
        definition_json=json.dumps({"templates": custom_templates}) if custom_templates is not None else "{}",
    )

    class PlatformUsers:
        def apply_friend_event(self, event):
            friend_events.append(event)
            return SimpleNamespace(last_event_at=event.occurred_at)

    class Configurations:
        def get(self, kind):
            if kind is LineConfigurationKind.MESSAGE_TEMPLATES and custom_templates is not None:
                return snapshot
            return SimpleNamespace(revision=SimpleNamespace(value=0), definition_json="{}")

    unit = SimpleNamespace(
        platform_users=PlatformUsers(),
        configurations=Configurations(),
        delivery_tasks=SimpleNamespace(enqueue=lambda *_a, **_kw: pytest.fail("must not enqueue delivery")),
    )
    return unit, friend_events


@pytest.mark.parametrize("text", [
    *LIFF_CHAT_MESSAGE_DEFAULTS.values(),
])
def test_webhook_silently_passes_through_default_liff_chat_messages_without_faq_or_ai(text):
    service_help_calls = []
    knowledge_calls = []
    handlers = LineWebhookIdentityHandlers(
        now=lambda: NOW,
        identity_url=lambda *_: "https://liff.example.test",
        service_help_application=SimpleNamespace(
            handle=lambda *_a, **_kw: service_help_calls.append(True) or True
        ),
        knowledge_question_scheduler=lambda *_a, **_kw: knowledge_calls.append(True),
    )

    unit_msg, events_msg = _make_unit()
    handlers.handle_message(_text_inbox(text, event_id="evt-msg"), unit_msg)
    assert len(events_msg) == 1
    assert events_msg[0].event_type is LineFriendEventType.ACTIVITY
    assert service_help_calls == []
    assert knowledge_calls == []

    unit_reply, events_reply = _make_unit()
    assert handlers.handle_reply_message(_text_inbox(text, event_id="evt-reply"), unit_reply) is True
    assert len(events_reply) == 1
    assert events_reply[0].event_type is LineFriendEventType.ACTIVITY
    assert service_help_calls == []
    assert knowledge_calls == []


@pytest.mark.parametrize(
    ("key", "custom_content", "inbound_text"),
    [
        ("liff-registration-submitted-citizen", "自訂市民送出 #{registration_id}", "自訂市民送出 #2026"),
        ("liff-binding-completed-customer", "已綁定案號：{case_no}", "已綁定案號：A115008"),
        ("liff-binding-completed-customer", "已綁定客戶 {case_no}", "已綁定客戶"),
        ("liff-binding-completed-admin", "自訂工會綁定完成", "自訂工會綁定完成"),
    ],
)
def test_webhook_silently_passes_through_customized_and_variable_expanded_liff_messages(
    key, custom_content, inbound_text
):
    service_help_calls = []
    knowledge_calls = []
    handlers = LineWebhookIdentityHandlers(
        now=lambda: NOW,
        identity_url=lambda *_: "https://liff.example.test",
        service_help_application=SimpleNamespace(
            handle=lambda *_a, **_kw: service_help_calls.append(True) or True
        ),
        knowledge_question_scheduler=lambda *_a, **_kw: knowledge_calls.append(True),
    )
    template = dict(default_copy_templates()[key], content=custom_content)
    unit, events = _make_unit([template])
    handlers.handle_message(_text_inbox(inbound_text), unit)
    assert len(events) == 1
    assert events[0].event_type is LineFriendEventType.ACTIVITY
    assert service_help_calls == []
    assert knowledge_calls == []

    unit_reply, events_reply = _make_unit([template])
    assert handlers.handle_reply_message(_text_inbox(inbound_text), unit_reply) is True
    assert len(events_reply) == 1
    assert service_help_calls == []
    assert knowledge_calls == []


def test_webhook_still_routes_normal_questions_and_rejects_empty_liff_match():
    knowledge_calls = []
    service_help_calls = []
    handlers = LineWebhookIdentityHandlers(
        now=lambda: NOW,
        identity_url=lambda *_: "https://liff.example.test",
        service_help_application=SimpleNamespace(
            handle=lambda *_a, **_kw: service_help_calls.append(True) or False
        ),
        knowledge_question_scheduler=lambda *_a, **_kw: knowledge_calls.append(True),
    )
    unit, _ = _make_unit()
    assert not is_liff_chat_message_text(unit, "請問補助申請需要準備什麼文件？")
    handlers.handle_message(_text_inbox("請問補助申請需要準備什麼文件？"), unit)
    assert service_help_calls == [True]
    assert knowledge_calls == [True]


def test_runtime_config_exposes_liff_chat_messages_and_reads_configured_copy(monkeypatch):
    from api.routes import line_identity

    monkeypatch.setenv("LINE_LIFF_ID", "1234567890-AbCdEfGh")
    custom = {
        "templates": [
            {
                "id": copy_template_id("liff-binding-completed-staff"),
                "name": "月嫂身分綁定完成",
                "message_type": "text",
                "enabled": True,
                "content": "月嫂綁定已完成（新文案）",
                "variables": [],
            }
        ]
    }
    snapshot = SimpleNamespace(revision=SimpleNamespace(value=3), definition_json=json.dumps(custom))
    monkeypatch.setattr(
        "api.dependencies.line_runtime.get_line_configuration_application",
        lambda: SimpleNamespace(get=lambda *_a: snapshot),
    )
    data = line_identity.identity_runtime_config().data
    assert set(data.liff_chat_messages) == set(LIFF_CHAT_MESSAGE_DEFAULTS)
    assert data.liff_chat_messages["liff-binding-completed-staff"] == "月嫂綁定已完成（新文案）"
    assert data.liff_chat_messages["liff-binding-completed-admin"] == LIFF_CHAT_MESSAGE_DEFAULTS["liff-binding-completed-admin"]
