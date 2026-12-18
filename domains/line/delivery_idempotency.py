"""Deterministic delivery idempotency keys and active-task resolution."""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

from domains.line.delivery import LineDeliveryStatus, LineDeliveryTaskSnapshot
from shared_kernel.clock import TAIPEI_TIME_ZONE
from shared_kernel.identities import IdempotencyKey
from shared_kernel.validation import require_canonical_text

_TERMINAL_UNSENT_STATUSES = frozenset(
    {LineDeliveryStatus.FAILED.value, LineDeliveryStatus.CANCELLED.value}
)


def versioned_delivery_key(
    scope: str,
    *,
    target: str,
    version: str | int,
    content_fingerprint: str | None = None,
) -> IdempotencyKey:
    """Return a deterministic idempotency key (<= 191 chars) for a versioned send."""
    clean_scope = require_canonical_text(scope, "delivery idempotency scope", 100)
    clean_target = require_canonical_text(target, "delivery idempotency target", 255)
    raw = "\x1f".join(
        (clean_scope, clean_target, str(version), str(content_fingerprint or ""))
    )
    digest = sha256(raw.encode("utf-8")).hexdigest()[:40]
    return IdempotencyKey(f"{clean_scope}:v:{digest}")


def daily_versioned_delivery_key(
    scope: str,
    *,
    target: str,
    version: str | int,
    now: datetime,
    content_fingerprint: str | None = None,
) -> IdempotencyKey:
    """Return a deterministic key scoped to the Asia/Taipei calendar day of `now`."""
    aware = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    taipei_date = aware.astimezone(TAIPEI_TIME_ZONE).date().isoformat()
    return versioned_delivery_key(
        scope,
        target=target,
        version=f"{version}:{taipei_date}",
        content_fingerprint=content_fingerprint,
    )


def active_delivery_exists(task: LineDeliveryTaskSnapshot | Any | None) -> bool:
    """Return True when a task already exists and is not failed or cancelled."""
    if task is None:
        return False
    raw_status = getattr(task, "status", None)
    status_value = str(getattr(raw_status, "value", raw_status or ""))
    return status_value not in _TERMINAL_UNSENT_STATUSES


def _lookup_delivery(repo: Any, key: IdempotencyKey) -> Any | None:
    if repo is None:
        return None
    for method_name in ("get_by_idempotency_key", "existing_delivery", "existing"):
        getter = getattr(repo, method_name, None)
        if callable(getter):
            return getter(key)
    return None


def resolve_delivery_key(
    repo: Any,
    base_key: IdempotencyKey,
) -> tuple[IdempotencyKey, Any | None]:
    """Resolve `base_key`, returning an active task to replay or a safe retry key."""
    candidate = base_key
    seen_task_ids: set[str] = set()
    while True:
        existing = _lookup_delivery(repo, candidate)
        if existing is None:
            return candidate, None
        if active_delivery_exists(existing):
            return candidate, existing
        task_id_obj = getattr(existing, "task_id", None)
        task_id_val = str(getattr(task_id_obj, "value", task_id_obj or ""))
        if not task_id_val or task_id_val in seen_task_ids:
            # Guard against misconfigured test stubs returning the same failed record.
            suffix = sha256(f"{candidate.value}:{task_id_val}".encode("utf-8")).hexdigest()[:16]
            return IdempotencyKey(f"{base_key.value[:150]}:r:{suffix}"), None
        seen_task_ids.add(task_id_val)
        next_raw = f"{base_key.value}:r:{task_id_val}"
        if len(next_raw) > 191:
            suffix = sha256(next_raw.encode("utf-8")).hexdigest()[:24]
            next_raw = f"{base_key.value[:160]}:r:{suffix}"
        candidate = IdempotencyKey(next_raw)
