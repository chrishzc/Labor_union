"""API-side composition of anomaly delivery and security retention cycles."""

from __future__ import annotations

import threading
import time

from api.dependencies.operational_retention import run_automatic_retention_cycle
from api.dependencies.runtime_heartbeat import record_runtime_heartbeat
from api.dependencies.service_before_replacement import build_legacy_signback_archive, build_signback_purge_storage
from api.schemas.private_operations import WorkerRuntimeIdentity
from infrastructure.mysql.anomaly_runtime import build_anomaly_runtime
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.mysql.service_before_rematch_repository import MySqlServiceBeforeRematchRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from subsystems.access.security_audit_retention_worker import (
    archive_due_security_audits_once,
)
from subsystems.anomalies.outbox_worker import (
    ArchitectureSourceScanState,
    consume_architecture_outbox_once,
)


AUDIT_RETENTION_INTERVAL_SECONDS = 24 * 60 * 60
_operation_lock = threading.Lock()
_source_scan_state = ArchitectureSourceScanState.start()
_next_audit_retention_at = 0.0
_next_operational_retention_at = 0.0
_next_signback_cleanup_at = 0.0
def _maintenance_connection():
    return get_connection("maintenance")


_anomaly_runtime = build_anomaly_runtime(connection_factory=_maintenance_connection)


def run_incident_maintenance_cycle(identity: WorkerRuntimeIdentity) -> int:
    """Serialize one local cycle so a single API process cannot overlap DB writers."""
    with _operation_lock:
        delivery = consume_architecture_outbox_once(_source_scan_state, runtime=_anomaly_runtime)
        archived_count = _archive_audits_if_due()
        retention_count = _run_operational_retention_if_due()
        signbacks_removed = _run_signback_cleanup_if_due()
    processed = delivery.delivered_count + archived_count + retention_count + signbacks_removed
    record_runtime_heartbeat(identity, processed)
    return processed


def _archive_audits_if_due() -> int:
    global _next_audit_retention_at
    now = time.monotonic()
    if now < _next_audit_retention_at:
        return 0
    archived_count = archive_due_security_audits_once(
        connection_factory=_maintenance_connection,
        unit_of_work_factory=MySqlUnitOfWork,
    )
    _next_audit_retention_at = now + AUDIT_RETENTION_INTERVAL_SECONDS
    return archived_count


def _run_operational_retention_if_due() -> int:
    global _next_operational_retention_at
    now = time.monotonic()
    if now < _next_operational_retention_at:
        return 0
    processed = run_automatic_retention_cycle(connection_factory=_maintenance_connection)
    _next_operational_retention_at = now + AUDIT_RETENTION_INTERVAL_SECONDS
    return processed


def _run_signback_cleanup_if_due() -> int:
    global _next_signback_cleanup_at
    now = time.monotonic()
    if now < _next_signback_cleanup_at:
        return 0
    _next_signback_cleanup_at = now + 60
    connection = _maintenance_connection()
    try:
        repository = MySqlServiceBeforeRematchRepository(connection)
        pending = repository.pending_signback_cleanups()
        if not pending:
            return 0
        storage = build_signback_purge_storage()
        legacy_archive = build_legacy_signback_archive()
        return sum(repository.cleanup_signbacks(event_id, storage, legacy_archive=legacy_archive) for event_id in pending)
    finally:
        connection.close()
