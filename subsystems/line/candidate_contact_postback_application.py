"""
File: candidate_contact_postback_application.py
Description: 轉送候選月嫂 LINE 意願 Postback，並建立 Reply-only 確認回覆。
"""

from __future__ import annotations

from subsystems.line.message_copy import CANDIDATE_WILLING_RECEIVED

import hashlib
import json
import re

from domains.line.delivery import LineRecipient, LineRecipientType
from domains.line.identities import LineSourceType
from shared_kernel.identities import IdempotencyKey
from subsystems.line.postback_reply_helpers import (
    ALREADY_DECIDED_OR_EXPIRED, enqueue_reply_only_text, reply_only_event_key,
)

_CANDIDATE_CONTACT_POSTBACK = re.compile(
    r"^candidate-contact:([0-9a-f]{64}):(willing|unwilling)$"
)


class LineCandidateContactPostbackApplication:
    def handle(self, inbox, unit_of_work) -> bool:
        event = inbox.event
        if event.source.source_type is not LineSourceType.USER:
            return False
        line_user_id = event.source.user_id
        if line_user_id is None:
            return False
        match = _CANDIDATE_CONTACT_POSTBACK.fullmatch(_postback_data(inbox))
        if match is None:
            return False
        recipient = LineRecipient(LineRecipientType.USER, line_user_id)
        # A webhook event can only receive one response, even if its business
        # eligibility changes between deliveries of the same event.
        if any(unit_of_work.delivery_tasks.exists_for_key(
            reply_only_event_key(event, key_prefix=prefix)
        ) for prefix in ("candidate-willing-ack", "candidate-willing-rejected")):
            return True
        event_digest = hashlib.sha256(event.event_id.value.encode("utf-8")).hexdigest()
        try:
            unit_of_work.candidate_contact_pool_replies.record_willingness(
                match.group(1),
                match.group(2),
                line_user_id,
                IdempotencyKey("candidate-contact-postback:" + event_digest),
            )
        except (LookupError, ValueError):
            enqueue_reply_only_text(
                unit_of_work, recipient, ALREADY_DECIDED_OR_EXPIRED, event,
                key_prefix="candidate-willing-rejected",
            )
            return True
        enqueue_reply_only_text(
            unit_of_work, recipient, CANDIDATE_WILLING_RECEIVED, event,
            key_prefix="candidate-willing-ack",
        )
        return True


def _postback_data(inbox) -> str:
    payload = json.loads(inbox.event.payload_json)
    postback = payload.get("postback")
    if not isinstance(postback, dict):
        return ""
    data = postback.get("data")
    return data.strip() if isinstance(data, str) else ""


__all__ = ["LineCandidateContactPostbackApplication"]
