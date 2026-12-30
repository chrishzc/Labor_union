"""
File: matching_postback_application.py
Description: 處理媒合意願確認與繳費提醒（支援私訊與第三方群組）Postback 互動。
"""

from __future__ import annotations

import json
import re

from domains.line.identities import LineSourceType
from domains.line.delivery import LineRecipient, LineRecipientType
from subsystems.line.postback_reply_helpers import (
    enqueue_reply_only_text, reply_only_event_key, CONTENT_STALE, NOT_READY_OR_CONFLICT, ALREADY_DECIDED_OR_EXPIRED,
)
from domains.scheduling.matching_communication import (
    MatchingCommunicationConflictError,
    MatchingCommunicationStaleError,
    MatchingDecisionNotReadyError,
    MatchingRecipientMismatchError,
)
from shared_kernel.identities import CorrelationId, IdempotencyKey
from subsystems.line.deposit_notifications import handle_deposit_assistance
from subsystems.line.webhook_event_consumer import TerminalLineEventError

_MATCHING_POSTBACK = re.compile(
    r"^matching:([A-Za-z0-9_-]{20,191}):(willing|unwilling|accepted|declined|rejected|contact_requested)$"
)
_SCHEDULE_POSTBACK = re.compile(
    r"^schedule:([A-Za-z0-9_-]{20,191}):(confirmed|rejected)$"
)


class LineMatchingPostbackApplication:
    def __init__(self, matching_application) -> None:
        self._matching_application = matching_application

    def handle(self, inbox, unit_of_work, *, reply_only: bool = False) -> bool:
        event = inbox.event
        if event.source.source_type not in (LineSourceType.USER, LineSourceType.GROUP):
            return False
        line_user_id = event.source.user_id
        if line_user_id is None:
            return False
        postback_data = _postback_data(inbox)
        if handle_deposit_assistance(postback_data, event, unit_of_work, reply_only=reply_only):
            return not reply_only or not postback_data.startswith('payment-ack:')
        if event.source.source_type is not LineSourceType.USER:
            return False
        service_start_match = re.fullmatch(r"service-start:([A-Za-z0-9_-]{20,191}):(willing|unwilling)",postback_data)
        if service_start_match is not None:
            event_key = f"service-start-reply:{event.event_id.value}"
            if (unit_of_work.delivery_tasks.exists_for_key(IdempotencyKey(f"reply:{event_key}"))
                or unit_of_work.delivery_tasks.exists_for_key(reply_only_event_key(event, key_prefix="service-start-rejected"))):
                return True
            recorded = unit_of_work.service_starts.record_willingness(
                service_start_match.group(1), line_user_id.value, service_start_match.group(2), event_key,
            )
            if recorded is False:
                enqueue_reply_only_text(
                    unit_of_work, LineRecipient(LineRecipientType.USER, line_user_id),
                    ALREADY_DECIDED_OR_EXPIRED, event, key_prefix="service-start-rejected",
                )
            return True

        match = _MATCHING_POSTBACK.fullmatch(postback_data)
        if match is not None:
            if match.group(2) == "contact_requested":
                if reply_only:
                    self._matching_application.acknowledge_customer_postback(
                        unit_of_work, match.group(1), "contact_requested", line_user_id, event,
                    )
                return True
            deferred = match.group(2) == "accepted"
            if deferred and reply_only:
                if _has_rejected_reply(unit_of_work, event):
                    return True
                if unit_of_work.delivery_tasks.exists_for_key(
                    IdempotencyKey(f"matching-customer-receipt:{event.event_id.value}")
                ):
                    # This event was acknowledged earlier. Preserve the
                    # background validation/terminal failure path, without
                    # sending a second, contradictory acknowledgement.
                    return False
                try:
                    self._matching_application.acknowledge_customer_postback(
                        unit_of_work, match.group(1), match.group(2), line_user_id, event,
                    )
                except (LookupError, MatchingCommunicationConflictError, MatchingCommunicationStaleError,
                        MatchingRecipientMismatchError, MatchingDecisionNotReadyError) as error:
                    _enqueue_rejected_reply(unit_of_work, line_user_id, event, error)
                    return True
                return False
            if reply_only and _has_rejected_reply(unit_of_work, event):
                return True
            self._handle_matching_postback(match, line_user_id, event, unit_of_work, deferred=deferred)
            return True
        # Retired date-confirmation cards cannot authorize any new arrangement.
        return False

    def _handle_matching_postback(self, match, line_user_id, event, unit_of_work, *, deferred=False):
        event_identity = event.event_id.value
        try:
            self._matching_application.record_line_response_in_unit_of_work(
                unit_of_work,
                token=match.group(1),
                # M3's public decision vocabulary is rejected; the legacy
                # communication root stores the equivalent declined value.
                decision="declined" if match.group(2) == "rejected" else match.group(2),
                line_user_id=line_user_id,
                idempotency_key=IdempotencyKey(f"matching-postback:{event_identity}"),
                correlation_id=CorrelationId(f"line-event:{event_identity}"),
                occurred_at=event.occurred_at,
                send_reply=not deferred,
            )
        except (
            LookupError,
            MatchingCommunicationConflictError,
            MatchingCommunicationStaleError,
            MatchingDecisionNotReadyError,
            MatchingRecipientMismatchError,
        ) as error:
            if deferred:
                raise TerminalLineEventError(str(error)) from error
            _enqueue_rejected_reply(unit_of_work, line_user_id, event, error)
        except ValueError as error:
            if deferred and str(error) == "automatic_waiting_deposit_occupancy_conflict":
                raise TerminalLineEventError("automatic_waiting_deposit_occupancy_conflict") from error
            raise


_REJECTION_TEXT = {
    "content": CONTENT_STALE,
    "not_ready": NOT_READY_OR_CONFLICT,
    "inactive": ALREADY_DECIDED_OR_EXPIRED,
    "conflict": ALREADY_DECIDED_OR_EXPIRED,
}


def _has_rejected_reply(unit_of_work, event):
    return any(
        unit_of_work.delivery_tasks.exists_for_key(reply_only_event_key(event, key_prefix=f"matching-postback-rejected:{kind}"))
        for kind in _REJECTION_TEXT
    )


def _enqueue_rejected_reply(unit_of_work, line_user_id, event, error):
    if _has_rejected_reply(unit_of_work, event) or unit_of_work.delivery_tasks.exists_for_key(
        IdempotencyKey(f"matching-customer-receipt:{event.event_id.value}")
    ):
        return
    if isinstance(error, MatchingDecisionNotReadyError):
        category = "not_ready"
    elif isinstance(error, MatchingCommunicationStaleError) and str(error) == "客戶確認內容已變更，請重新寄送後再請客戶確認。":
        category = "content"
    elif isinstance(error, MatchingCommunicationConflictError):
        category = "conflict"
    else:
        category = "inactive"
    enqueue_reply_only_text(
        unit_of_work, LineRecipient(LineRecipientType.USER, line_user_id),
        _REJECTION_TEXT[category], event, key_prefix=f"matching-postback-rejected:{category}",
    )


def _postback_data(inbox) -> str:
    payload = json.loads(inbox.event.payload_json)
    postback = payload.get("postback")
    if not isinstance(postback, dict):
        return ""
    data = postback.get("data")
    return data.strip() if isinstance(data, str) else ""


__all__ = ["LineMatchingPostbackApplication"]
