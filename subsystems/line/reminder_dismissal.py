"""Shared records for occurrences removed from the notification workbench."""

from collections.abc import Callable, Sequence
from hashlib import sha256
import json
from typing import Protocol

from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, IdempotencyKey, IdempotencyReceipt
from subsystems.line.ports import LineAuditIntent, LineAuditPort

REMINDER_DISMISSED = "notification_reminder_dismissed"
DISMISSAL_REASON = "使用者移除提醒"


class ReminderDismissalConflict(RuntimeError):
    pass


class ReminderReceiptPort(Protocol):
    def get(self, key: IdempotencyKey, *, for_update: bool = False) -> IdempotencyReceipt | None: ...

    def append_new(self, receipt: IdempotencyReceipt, *, result_snapshot: dict[str, str]) -> bool: ...


def reminder_aggregate_type(source: str) -> str:
    return f"workbench-reminder:{source}"


def reminder_occurrence_id(source: str, identity: str, occurrence: Sequence[str | int | None]) -> str:
    payload = json.dumps([source, identity, list(occurrence)], ensure_ascii=False, separators=(",", ":"))
    return f"rd_{sha256(payload.encode('utf-8')).hexdigest()}"


def reminder_member_id(source: str, identity: str, member: str | int) -> str:
    return "rm_" + reminder_occurrence_id(source, identity, (member,))[3:]


def is_reminder_dismissed(identity: str | None, member_ids: tuple[str, ...], recorded: frozenset[str]) -> bool:
    return (identity is not None and identity in recorded) or (bool(member_ids) and recorded.issuperset(member_ids))


def record_reminder_dismissal(
    receipts: ReminderReceiptPort,
    audit: LineAuditPort,
    source: str,
    occurrence_id: str,
    request_key: IdempotencyKey,
    actor: ActorContext,
    current_members: Callable[[], tuple[str, ...] | None],
) -> bool:
    """Stage the shared occurrence and request receipt in the caller's transaction."""
    snapshot = {"actor_id": actor.actor_id, "source": source, "reminder": occurrence_id, "reason": DISMISSAL_REASON}
    fingerprint = fingerprint_payload(snapshot)
    request_hash = sha256(f"{actor.actor_id}:{request_key.value}".encode()).hexdigest()
    reference = f"{source}:{occurrence_id}"
    request = IdempotencyReceipt(IdempotencyKey(f"notification-reminder-request:{request_hash}"), fingerprint, reference)
    occurrence = IdempotencyReceipt(IdempotencyKey(f"notification-reminder-occurrence:{reference}"), fingerprint, reference)

    def replay(previous: IdempotencyReceipt | None) -> bool:
        if previous != request:
            raise ReminderDismissalConflict("notification_reminder_idempotency_conflict")
        return True

    previous = receipts.get(request.key)
    if previous is not None:
        return replay(previous)
    members = current_members()
    if members is None:
        # A concurrent copy may have finished between the read and the owner query.
        previous = receipts.get(request.key, for_update=True)
        if previous is not None:
            return replay(previous)
        raise ReminderDismissalConflict("notification_reminder_changed")
    if not receipts.append_new(request, result_snapshot=snapshot):
        return replay(receipts.get(request.key, for_update=True))
    if not receipts.append_new(occurrence, result_snapshot=snapshot):
        raise ReminderDismissalConflict("notification_reminder_changed")
    aggregate_type = reminder_aggregate_type(source)
    audit.append(LineAuditIntent(REMINDER_DISMISSED, actor.actor_id, aggregate_type, occurrence_id))
    for member_id in members:
        audit.append(LineAuditIntent(REMINDER_DISMISSED, actor.actor_id, aggregate_type, member_id))
    return False
