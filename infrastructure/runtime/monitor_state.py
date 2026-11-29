"""Process-local observations for the API that handles worker and monitor cycles."""

from __future__ import annotations

import os
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock

from subsystems.line.runtime_contracts import LineWorkerHeartbeat
from subsystems.line.runtime_monitoring import (
    RuntimeHealthEvent,
    RuntimeHealthObservation,
    RuntimeHealthRecord,
    RuntimeHealthStatus,
)

_WORKER_NAMES = frozenset({"durable-job-worker", "incident-worker", "knowledge-retrieval-worker", "line-worker", "runtime-monitor"})
_CHECK_NAMES = frozenset({
    "api", "react", "public_endpoint", "liff", "database", "line_worker", "line_queues",
    "matching_delivery", "knowledge-retrieval-worker", "redis", "media_storage",
})
_FAILURE_STATUSES = {RuntimeHealthStatus.WARNING.value, RuntimeHealthStatus.CRITICAL.value}


class InMemoryRuntimeMonitor:
    def __init__(self) -> None:
        self._lock = RLock()
        self._service_heartbeats: dict[str, datetime] = {}
        self._line_heartbeat: LineWorkerHeartbeat | None = None
        self._records: dict[str, RuntimeHealthRecord] = {}
        self._events: deque[RuntimeHealthEvent] = deque(maxlen=500)
        self._next_event_id = 1

    def record_service_heartbeat(self, service_name: str, now: datetime) -> None:
        if service_name in _WORKER_NAMES:
            with self._lock:
                self._service_heartbeats[service_name] = now

    def latest_service_heartbeat(self, service_name: str) -> datetime | None:
        with self._lock:
            return self._service_heartbeats.get(service_name)

    def record_line_heartbeat(self, heartbeat: LineWorkerHeartbeat) -> None:
        with self._lock:
            if self._line_heartbeat is None or heartbeat.heartbeat_at >= self._line_heartbeat.heartbeat_at:
                self._line_heartbeat = replace(heartbeat, last_error_message=None)

    def latest_line_heartbeat(self) -> LineWorkerHeartbeat | None:
        with self._lock:
            return self._line_heartbeat

    def record_observations(self, observations: tuple[RuntimeHealthObservation, ...]) -> tuple[int, int]:
        recorded = changed = 0
        with self._lock:
            for observation in observations:
                if observation.check_name not in _CHECK_NAMES:
                    continue
                previous = self._records.get(observation.check_name)
                if previous is not None and observation.checked_at < previous.checked_at:
                    continue
                recorded += 1
                if self._record_observation(observation, previous):
                    changed += 1
        return recorded, changed

    def _record_observation(self, observation: RuntimeHealthObservation, previous: RuntimeHealthRecord | None) -> bool:
        prior = previous.status if previous else None
        raw = observation.status.value
        failures = ((previous.consecutive_failures if previous else 0) + 1) if raw in _FAILURE_STATUSES else 0
        successes = ((previous.consecutive_successes if previous else 0) + 1) if raw == "healthy" else 0
        effective = prior if prior and (failures == 1 or successes == 1) else raw
        changed = prior != effective
        self._records[observation.check_name] = RuntimeHealthRecord(
            observation.check_name, observation.component, effective, raw, observation.message,
            observation.response_ms, failures, successes, observation.checked_at,
            observation.checked_at if changed or previous is None else previous.status_changed_at,
            observation.details,
        )
        if changed:
            self._events.append(RuntimeHealthEvent(
                self._next_event_id, observation.check_name, observation.component,
                _transition(prior, effective), prior, effective, observation.message, observation.checked_at,
            ))
            self._next_event_id += 1
        return changed

    def list_status(self) -> tuple[RuntimeHealthRecord, ...]:
        fresh_for = float(os.getenv("LINE_WORKER_STALE_SECONDS", "90"))
        with self._lock:
            now = datetime.now(timezone.utc)
            return tuple(
                row if 0 <= (now - row.checked_at).total_seconds() <= fresh_for
                else replace(row, status="unknown", message="目前沒有近期健康探測結果")
                for row in sorted(self._records.values(), key=lambda row: (row.component, row.check_name))
            )

    def list_events(self, limit: int) -> tuple[RuntimeHealthEvent, ...]:
        with self._lock:
            return tuple(reversed(self._events))[:limit]


def _transition(before: str | None, after: str) -> str:
    if before is None or before in {"healthy", "unknown", "maintenance"} and after in _FAILURE_STATUSES:
        return "opened"
    if after == "healthy":
        return "recovered"
    if before == "warning" and after == "critical":
        return "escalated"
    return "test"


runtime_monitor_state = InMemoryRuntimeMonitor()
