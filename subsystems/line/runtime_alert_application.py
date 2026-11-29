"""
File: runtime_alert_application.py
Description: 投影 runtime health 並委派 LINE alert target 唯一 registration writer。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Iterable, Protocol

from subsystems.line.runtime_contracts import LineWebhookSecurityReceipt
from subsystems.line.runtime_monitoring import RuntimeHealthObservation
from subsystems.line.runtime_monitoring_application import RuntimeMonitorObservation


class _RuntimeIdentity(Protocol):
    service_name: str


class _LineRuntimeRepository(Protocol):
    def append_security_receipt(self, receipt: LineWebhookSecurityReceipt) -> None: ...


class _LineRuntimeUnitOfWork(Protocol):
    def __enter__(self): ...

    def __exit__(self, exception_type, exception, traceback) -> bool: ...

    def commit(self) -> None: ...


class LineRuntimeApplication:
    """Own LINE runtime persistence UoWs while adapters borrow the connection."""

    def __init__(self, unit_of_work_factory, repository_factory) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._repository_factory = repository_factory

    def record_webhook_security_receipt(
        self,
        request_fingerprint: str,
        signature_present: bool,
        outcome,
        event_count: int,
        correlation_id: str,
    ) -> None:
        receipt = LineWebhookSecurityReceipt(
            request_fingerprint,
            signature_present,
            outcome,
            event_count,
            correlation_id,
            datetime.now(timezone.utc),
        )
        with self._unit_of_work_factory() as unit_of_work:
            self._repository_factory(unit_of_work).append_security_receipt(receipt)
            unit_of_work.commit()

class RuntimeMonitorState(Protocol):
    def record_service_heartbeat(self, service_name: str, now: datetime) -> None: ...

    def latest_service_heartbeat(self, service_name: str) -> datetime | None: ...

    def record_observations(self, observations: tuple[RuntimeHealthObservation, ...]) -> tuple[int, int]: ...


class RuntimeHeartbeatApplication:
    """Record the latest service heartbeat in the API process."""

    def __init__(self, monitor_state: RuntimeMonitorState) -> None:
        self._monitor_state = monitor_state

    def record(self, identity: _RuntimeIdentity, _processed: int) -> None:
        self._monitor_state.record_service_heartbeat(identity.service_name, datetime.now(timezone.utc))


class RuntimeMonitoringApplication:
    """Read current dependencies and publish one process-local health snapshot."""

    def __init__(
        self,
        unit_of_work_factory,
        line_runtime_repository_factory,
        connection_factory,
        monitor_state: RuntimeMonitorState,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._line_runtime_repository_factory = line_runtime_repository_factory
        self._connection_factory = connection_factory
        self._monitor_state = monitor_state

    def record_cycle(self, runtime_identity: _RuntimeIdentity, observations: Iterable[RuntimeMonitorObservation]) -> tuple[int, int]:
        from subsystems.line.runtime_monitoring_application import (
            _database_observations,
            _external_observations,
            _media_storage_observation,
            _optional_worker_observations,
            _redis_observation,
        )

        with self._unit_of_work_factory() as unit_of_work:
            connection = self._connection_factory(unit_of_work)
            now = datetime.now(timezone.utc)
            projected_observations = (
                *_external_observations(observations),
                *_database_observations(
                    connection, self._line_runtime_repository_factory(unit_of_work), now
                ),
                *_optional_worker_observations(self._monitor_state.latest_service_heartbeat, now),
                _redis_observation(now),
                _media_storage_observation(now),
            )
        self._monitor_state.record_service_heartbeat(runtime_identity.service_name, now)
        return self._monitor_state.record_observations(projected_observations)

    def inspect_readiness(self) -> tuple[RuntimeHealthObservation, ...]:
        from subsystems.line.runtime_monitoring_application import (
            _database_readiness_observation,
            _media_storage_observation,
            _redis_observation,
        )

        with self._unit_of_work_factory() as unit_of_work:
            connection = self._connection_factory(unit_of_work)
            now = datetime.now(timezone.utc)
            return (
                _database_readiness_observation(connection, now),
                _redis_observation(now),
                _media_storage_observation(now),
            )


class RuntimeLineAlertProjector:
    def __init__(self, now) -> None:
        self._now = now

    def project(self, event_id: int, repository, delivery_tasks) -> int:
        # Monitoring remains active; administrators inspect status in LIFF.
        return 0



def register_group_alert_target(inbox, unit_of_work, actor) -> bool:
    from subsystems.line.runtime_alert_target_application import RuntimeAlertTargetApplication

    return RuntimeAlertTargetApplication(
        lambda: unit_of_work,
        lambda: inbox.event.occurred_at,
    ).register_group(
        unit_of_work,
        inbox.event.source.source_id,
        actor.actor_id,
        inbox.event.event_id.value,
    )


def _resolve_target(target):
    if str(target["target_type"]) == "group":
        return "group", str(target["group_id"] or "")
    return "user", str(target["linked_line_user_id"] or "")


def _meets_threshold(status, threshold):
    weights = {"healthy": 0, "unknown": 0, "maintenance": 0, "warning": 1, "critical": 2}
    return weights.get(status, 0) >= weights.get(threshold, 1) or status == "healthy"


def _message(target):
    status = str(target["resulting_status"])
    heading = "系統已恢復" if status == "healthy" else "系統異常通知"
    occurred = target["occurred_at_utc"]
    stamp = occurred.isoformat(sep=" ", timespec="seconds") if isinstance(occurred, datetime) else str(occurred)
    return f"【{heading}】\n元件：{target['check_name']}\n狀態：{status}\n說明：{target['message']}\n時間：{stamp} UTC"


def _category_enabled(target, category: str) -> bool:
    target_type = str(target.get("target_type") if hasattr(target, "get") else target[1])
    raw_pref = target.get("preferences_json") if hasattr(target, "get") else None
    if raw_pref:
        if isinstance(raw_pref, str):
            try:
                parsed = json.loads(raw_pref)
                if isinstance(parsed, dict) and category in parsed:
                    return bool(parsed[category])
            except Exception:
                pass
        elif isinstance(raw_pref, dict) and category in raw_pref:
            return bool(raw_pref[category])
    if category == "system_health":
        return target_type == "admin_user"
    return True


__all__ = ["RuntimeLineAlertProjector", "register_group_alert_target"]
