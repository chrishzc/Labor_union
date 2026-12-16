"""One private LINE confirmation for a human-approved customer binding review."""

from domains.line.canonical_payload import canonical_line_payload_json
from domains.line.delivery import LineDeliveryRequest, LineMessageKind, LineRecipient, LineRecipientType
from domains.line.identities import LineReviewRequestId
from domains.line.identity_binding import LineBindingSubjectType, LineIdentityBindingStatus
from domains.line.review import LineReviewStatus, LineReviewType
from shared_kernel.identities import IdempotencyKey

SOURCE = "customer_binding_review_approved"
MESSAGE = "您的 LINE 帳號已完成工會身分綁定。"


def _eligible(review):
    return (
        review is not None
        and review.review_type is LineReviewType.CLIENT_REBIND
        and review.status is LineReviewStatus.APPROVED
        and review.subject_type is LineBindingSubjectType.CUSTOMER
        and review.subject_reference is not None
        and review.line_user_id is not None
    )


def _binding_matches(review, binding):
    return (
        binding is not None
        and binding.status is LineIdentityBindingStatus.BOUND
        and binding.subject_type is LineBindingSubjectType.CUSTOMER
        and binding.subject_reference == review.subject_reference
        and binding.line_user_id == review.line_user_id
    )


def enqueue_customer_binding_approval(unit, review, binding, correlation_id, approved_at):
    if not _eligible(review) or not _binding_matches(review, binding):
        return
    # Stable review ID, not request idempotency key, defines this single notification.
    unit.delivery_tasks.enqueue(LineDeliveryRequest(
        recipient=LineRecipient(LineRecipientType.USER, binding.line_user_id),
        message_kind=LineMessageKind.TEXT,
        payload_json=canonical_line_payload_json({"type": "text", "text": MESSAGE}),
        scheduled_at=approved_at,
        idempotency_key=IdempotencyKey(f"customer-binding-approved:{review.request_id.value}"),
        correlation_id=correlation_id,
        source_aggregate_type=SOURCE,
        source_aggregate_identity=f"{review.request_id.value}:{binding.version.value}",
    ))


def customer_binding_approval_is_current(unit, request):
    parts = request.source_aggregate_identity.split(":")
    if len(parts) != 2 or not all(p.isascii() and p.isdecimal() and 0 < len(p) <= 20 for p in parts):
        return False
    request_id, binding_version = map(int, parts)
    if request_id < 1:
        return False
    review = unit.reviews.get(LineReviewRequestId(request_id))
    if not _eligible(review) or request.recipient.recipient_type is not LineRecipientType.USER:
        return False
    if request.recipient.identity != review.line_user_id:
        return False
    binding = unit.identities.get_by_subject(review.subject_type, review.subject_reference)
    # A later rebind/revoke invalidates even a queued notice to the same LINE account.
    return _binding_matches(review, binding) and binding.version.value == binding_version
