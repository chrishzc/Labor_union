"""Durable, reply-only text responses for LINE postback events."""

from __future__ import annotations

import hashlib

from domains.line.canonical_payload import canonical_line_payload_json
from domains.line.delivery import LineDeliveryRequest, LineMessageKind, LineRecipient, LineRecipientType
from domains.line.identities import LineUserId
from shared_kernel.identities import CorrelationId, IdempotencyKey
from subsystems.line.delivery_contracts import REPLY_ONLY_WEBHOOK_SOURCE

CONTENT_STALE = "此配對確認內容已更新，請等待工會重新寄送最新確認資訊，再重新點選確認。"
NOT_READY_OR_CONFLICT = "目前此案配對狀態或月嫂檔期已變更，無法直接完成確認；請直接在此官方帳號留言，由工會人員為您協助。"
ALREADY_DECIDED_OR_EXPIRED = "此確認連結已回覆或已失效，無須重複點選；如有疑問請以工會最新通知為準。"


def reply_only_event_key(event, *, key_prefix: str) -> IdempotencyKey:
    digest = hashlib.sha256(event.event_id.value.encode("utf-8")).hexdigest()
    return IdempotencyKey(f"{key_prefix}:{digest}")


def enqueue_reply_only_text(unit_of_work, recipient: LineRecipient | str, text: str, event, *, key_prefix: str) -> None:
    """Enqueue at most one task for this reply family and webhook event."""
    key = reply_only_event_key(event, key_prefix=key_prefix)
    if unit_of_work.delivery_tasks.exists_for_key(key):
        return
    if isinstance(recipient, str):
        recipient = LineRecipient(LineRecipientType.USER, LineUserId(recipient))
    unit_of_work.delivery_tasks.enqueue(LineDeliveryRequest(
        recipient,
        LineMessageKind.TEXT,
        canonical_line_payload_json({"type": "text", "text": text}),
        event.occurred_at,
        key,
        CorrelationId("line-event:" + event.event_id.value),
        REPLY_ONLY_WEBHOOK_SOURCE,
        event.event_id.value,
    ))
