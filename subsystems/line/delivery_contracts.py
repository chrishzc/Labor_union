"""
File: delivery_contracts.py
Description: 定義 LINE 永續投遞任務的應用層契約與停用來源常數。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
import json

from domains.line.delivery import (
    LineAttemptPlan,
    LineDeliveryAttemptOutcome,
    LineDeliveryLease,
    LineDeliveryRequest,
    LineDeliveryStatus,
    LineDeliveryTaskSnapshot,
    LineRecipient,
)
from domains.line.identities import LineDeliveryTaskId, LineProviderMessageId
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.validation import (
    require_canonical_text,
    require_nonnegative_integer,
    require_positive_integer,
)

_LEASE_OWNER_MAXIMUM_LENGTH = 191
_PROVIDER_ERROR_MAXIMUM_LENGTH = 500
_REPLY_TOKEN_MAXIMUM_LENGTH = 512
_MAXIMUM_CLAIM_BATCH_SIZE = 100

# Webhook-bound replies use this source for one-shot delivery and audit.
REPLY_ONLY_WEBHOOK_SOURCE = "line_webhook_reply"
RETIRED_CONTRACT_DELIVERY_SOURCES = frozenset({
    "contract_external_signing_session", "contract_signing_case", "contract_document_version",
})
RETIRED_PAYMENT_RECEIPT_DELIVERY_SOURCES = frozenset({
    "manual_client_payment_receipt", "client_deposit_settled", "client_second_payment_settled",
})
RETIRED_CANDIDATE_COORDINATION_SOURCES = (
    "candidate_contact_adjustment",
    "candidate_contact_answer",
    "candidate_contact_manual_followup",
    "candidate_contact_question",
    "candidate_contact_staff_review",
)
CANDIDATE_RECONTACT_SOURCE_PREFIX = "mobile-matching-followup:"
CANDIDATE_INFORMATION_DELIVERY_SOURCES = frozenset({
    "candidate_matching_willingness_card", "candidate_weekly_service_information",
})


def retired_delivery_reason(request: LineDeliveryRequest) -> str | None:
    source = request.source_aggregate_type
    if source in {
        "line_identity",
        "line_review_request",
        "provisional_registration",
        "customer_binding_review_approved",
    }:
        return "liff_completion_push_retired"
    if source in RETIRED_CONTRACT_DELIVERY_SOURCES:
        return 'contract_document_delivery_retired' if source == 'contract_document_version' else 'contract_signing_reminder_retired'
    if source in RETIRED_PAYMENT_RECEIPT_DELIVERY_SOURCES:
        return 'payment_receipt_requires_human_send'
    if candidate_coordination_delivery_retired(request):
        return 'candidate_coordination_retired'
    if customer_service_delivery_retired(request):
        return 'customer_service_delivery_retired'
    if source in {'runtime_health_event', 'customer_service_escalation'}:
        return 'line_admin_push_retired'
    if source in {'staff_leave_customer_coordination', 'staff_leave_customer_decision'}:
        return 'leave_customer_confirmation_retired'
    if source == 'matching_schedule_recipient':
        return 'schedule_confirmation_retired'
    if source == 'matching_coordination_outbox' and request.source_aggregate_identity.endswith(':zero-candidate:client-decision'):
        return 'matching_zero_pool_notification_retired'
    if source == 'matching_plan_decision' and request.recipient.recipient_type.value == 'group':
        return 'line_alert_group_retired'
    return None


def candidate_coordination_delivery_retired(request: LineDeliveryRequest) -> bool:
    return (
        request.source_aggregate_type in RETIRED_CANDIDATE_COORDINATION_SOURCES
        or (
            request.source_aggregate_type == "candidate_matching_willingness_card"
            and request.source_aggregate_identity.startswith(CANDIDATE_RECONTACT_SOURCE_PREFIX)
        )
    )


def customer_service_delivery_retired(request: LineDeliveryRequest) -> bool:
    """Identify obsolete acknowledgements without cancelling other business actions."""
    if request.source_aggregate_type == "customer_service_ticket":
        return True
    key = request.idempotency_key.value
    if key.startswith((
        "service-handoff-reply:", "service-help:complaint-empathy:", "service-help:ticket:",
        "service-help:profile_update:", "service-help:order-update:",
        "feedback-resolved:", "feedback-unresolved:", "knowledge-feedback-ack:",
        "deposit-assistance:", "payment-assistance:",
    )):
        return True
    if request.source_aggregate_type == "line_webhook_event" and key.startswith((
        "service-help:profile-update-form:",
        "service-help:service_progress:",
        "service-help:retired-ai-action:",
    )):
        return True
    if key.startswith("group-helper:") and key.endswith((":staff-assistance-ack", ":staff-assistance-closed")):
        return True
    if key.startswith("matching-customer-receipt:"):
        return json.loads(request.payload_json).get("text") == "已收到您的聯絡需求，請留下您的疑問"
    return False


class LineDeliveryCommandOutcome(StrEnum):
    CREATED = "created"
    EXISTING = "existing"


class LineProviderOutcomeType(StrEnum):
    SUCCESS = "success"
    RATE_LIMITED = "rate_limited"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class LineReplyOpportunity:
    reply_token: str = field(repr=False)
    expires_at: datetime

    def __post_init__(self) -> None:
        require_canonical_text(
            self.reply_token,
            "LINE reply token",
            _REPLY_TOKEN_MAXIMUM_LENGTH,
        )
        _require_aware_datetime(self.expires_at)


def line_reply_opportunity(
    payload_json: str,
    received_at: datetime,
    recipient: LineRecipient,
) -> LineReplyOpportunity | None:
    payload = json.loads(payload_json)
    if not isinstance(payload, dict) or payload.get("mode") == "standby":
        return None
    reply_token = payload.get("replyToken")
    if not isinstance(reply_token, str) or not reply_token.strip():
        return None
    source = payload.get("source")
    source_type = recipient.recipient_type.value
    identity_key = {"user": "userId", "group": "groupId", "room": "roomId"}[source_type]
    if (payload.get("immediate_reply_sent") is True
            or not isinstance(source, dict)
            or source.get("type") != source_type
            or source.get(identity_key) != recipient.identity.value):
        return None
    return LineReplyOpportunity(reply_token.strip(), received_at + timedelta(seconds=45))


@dataclass(frozen=True, slots=True)
class EnqueueLineDeliveryCommand:
    request: LineDeliveryRequest


@dataclass(frozen=True, slots=True)
class EnqueueLineDeliveryResult:
    outcome: LineDeliveryCommandOutcome
    task_id: LineDeliveryTaskId
    status: LineDeliveryStatus


@dataclass(frozen=True, slots=True)
class ClaimLineDeliveryTasksQuery:
    lease_owner: str
    now: datetime
    batch_size: int = 25

    def __post_init__(self) -> None:
        require_canonical_text(
            self.lease_owner,
            "LINE delivery lease owner",
            _LEASE_OWNER_MAXIMUM_LENGTH,
        )
        _require_aware_datetime(self.now)
        require_positive_integer(self.batch_size, "LINE delivery batch size")
        if self.batch_size > _MAXIMUM_CLAIM_BATCH_SIZE:
            raise ValueError("LINE delivery batch size exceeds maximum")


@dataclass(frozen=True, slots=True)
class LineProviderOutcome:
    outcome_type: LineProviderOutcomeType
    provider_message_id: LineProviderMessageId | None = None
    error_code: str | None = None
    error_message: str | None = None
    retry_after_seconds: int | None = None

    def __post_init__(self) -> None:
        _validate_provider_outcome(self)


@dataclass(frozen=True, slots=True)
class RecordLineDeliveryAttemptCommand:
    task: LineDeliveryTaskSnapshot
    lease: LineDeliveryLease
    provider_outcome: LineProviderOutcome
    completed_at: datetime
    idempotency_key: IdempotencyKey
    correlation_id: CorrelationId
    retry_allowed: bool = True

    def __post_init__(self) -> None:
        if self.task.task_id != self.lease.task_id:
            raise ValueError("LINE attempt lease does not belong to the task")
        _require_aware_datetime(self.completed_at)
        if not isinstance(self.retry_allowed, bool):
            raise TypeError("LINE attempt retry_allowed must be bool")


@dataclass(frozen=True, slots=True)
class RecordLineDeliveryAttemptResult:
    task_id: LineDeliveryTaskId
    plan: LineAttemptPlan


@dataclass(frozen=True, slots=True)
class CancelLineDeliveryTaskCommand:
    task_id: LineDeliveryTaskId
    actor: ActorContext
    idempotency_key: IdempotencyKey
    correlation_id: CorrelationId


def provider_attempt_outcome(
    provider_outcome: LineProviderOutcome,
    *,
    retry_allowed: bool = True,
) -> LineDeliveryAttemptOutcome:
    if provider_outcome.outcome_type is LineProviderOutcomeType.SUCCESS:
        return LineDeliveryAttemptOutcome.SUCCESS
    if provider_outcome.outcome_type is LineProviderOutcomeType.REJECTED:
        return LineDeliveryAttemptOutcome.TERMINAL_FAILURE
    if not retry_allowed:
        return LineDeliveryAttemptOutcome.TERMINAL_FAILURE
    return LineDeliveryAttemptOutcome.RETRYABLE_FAILURE


def _validate_provider_outcome(outcome: LineProviderOutcome) -> None:
    if not isinstance(outcome.outcome_type, LineProviderOutcomeType):
        raise TypeError("LINE provider outcome type is invalid")
    if outcome.outcome_type is LineProviderOutcomeType.SUCCESS:
        _validate_successful_provider_outcome(outcome)
        return
    _validate_failed_provider_outcome(outcome)


def _validate_successful_provider_outcome(outcome: LineProviderOutcome) -> None:
    if outcome.provider_message_id is None:
        raise ValueError("successful LINE delivery requires provider message ID")
    error_details = (
        outcome.error_code,
        outcome.error_message,
        outcome.retry_after_seconds,
    )
    if any(value is not None for value in error_details):
        raise ValueError("successful LINE delivery cannot contain error details")


def _validate_failed_provider_outcome(outcome: LineProviderOutcome) -> None:
    if outcome.provider_message_id is not None:
        raise ValueError("failed LINE delivery cannot contain provider message ID")
    if outcome.error_code is None or outcome.error_message is None:
        raise ValueError("failed LINE delivery requires provider error details")
    require_canonical_text(outcome.error_code, "LINE provider error code", 191)
    require_canonical_text(
        outcome.error_message,
        "LINE provider error message",
        _PROVIDER_ERROR_MAXIMUM_LENGTH,
    )
    if outcome.retry_after_seconds is not None:
        require_nonnegative_integer(
            outcome.retry_after_seconds,
            "LINE provider retry-after seconds",
        )


def _require_aware_datetime(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("LINE delivery time must be timezone-aware")
    if value.utcoffset() is None:
        raise ValueError("LINE delivery time must have a UTC offset")
    return value


__all__ = [
    "REPLY_ONLY_WEBHOOK_SOURCE",
    "CancelLineDeliveryTaskCommand",
    "ClaimLineDeliveryTasksQuery",
    "EnqueueLineDeliveryCommand",
    "EnqueueLineDeliveryResult",
    "LineDeliveryCommandOutcome",
    "LineProviderOutcome",
    "LineProviderOutcomeType",
    "LineReplyOpportunity",
    "RecordLineDeliveryAttemptCommand",
    "RecordLineDeliveryAttemptResult",
    "provider_attempt_outcome",
]
