"""Compose the typed runtime heartbeat application for API callers."""

from __future__ import annotations

from api.schemas.private_operations import WorkerRuntimeIdentity
from functools import lru_cache
from infrastructure.runtime.monitor_state import runtime_monitor_state

from subsystems.line.runtime_alert_application import RuntimeHeartbeatApplication


@lru_cache(maxsize=1)
def get_runtime_heartbeat_application() -> RuntimeHeartbeatApplication:
    return RuntimeHeartbeatApplication(runtime_monitor_state)


def record_runtime_heartbeat(identity: WorkerRuntimeIdentity, processed: int) -> None:
    get_runtime_heartbeat_application().record(identity, processed)


__all__ = ["get_runtime_heartbeat_application", "record_runtime_heartbeat"]
