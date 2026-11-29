"""MySQL reads for LINE queues and append-only security receipts."""

from __future__ import annotations

from typing import Any

from infrastructure.mysql.line_repository_support import database_utc, optional_row
from infrastructure.runtime.monitor_state import runtime_monitor_state
from subsystems.line.runtime_contracts import (
    LineWebhookSecurityReceipt,
    LineWorkerHeartbeat,
)


class MySqlLineRuntimeRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def latest_heartbeat(self) -> LineWorkerHeartbeat | None:
        return runtime_monitor_state.latest_line_heartbeat()

    def database_ready(self) -> bool:
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT 1 AS ok")
            row = optional_row(cursor.fetchone()) or {"ok": 0}
        return bool(row["ok"])

    def legacy_task_counts(self) -> dict[str, int]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT status,COUNT(*) AS total FROM line_tasks GROUP BY status"
            )
            rows = cursor.fetchall()
        return {str(row["status"]): int(row["total"]) for row in rows}

    def append_security_receipt(self, receipt: LineWebhookSecurityReceipt) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _INSERT_SECURITY_RECEIPT_SQL,
                (
                    receipt.request_fingerprint,
                    receipt.signature_present,
                    receipt.outcome.value,
                    receipt.event_count,
                    receipt.correlation_id,
                    database_utc(receipt.occurred_at),
                ),
            )

    def queue_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self._connection.cursor() as cursor:
            for name, table in (
                ("inbox_pending", "line_inbox_events"),
                ("delivery_pending", "line_delivery_tasks"),
                ("legacy_pending", "line_tasks"),
            ):
                cursor.execute(
                    f"SELECT COUNT(*) AS total FROM {table} "
                    "WHERE processing_status='pending'"
                    if table != "line_tasks"
                    else "SELECT COUNT(*) AS total FROM line_tasks WHERE status='pending'"
                )
                row = optional_row(cursor.fetchone()) or {"total": 0}
                counts[name] = int(row["total"])
            cursor.execute(
                "SELECT "
                "SUM(processing_status IN ('pending','processing','retryable_failed')) AS active_total,"
                "SUM(processing_status='failed') AS failed_total "
                "FROM line_delivery_tasks "
                "WHERE source_aggregate_type='matching_notification_intent'"
            )
            matching = optional_row(cursor.fetchone()) or {}
            counts["matching_delivery_active"] = int(matching.get("active_total") or 0)
            counts["matching_delivery_failed"] = int(matching.get("failed_total") or 0)
        return counts


_INSERT_SECURITY_RECEIPT_SQL = """
INSERT INTO line_webhook_security_receipts (
    request_fingerprint,signature_present,verification_outcome,event_count,
    correlation_id,occurred_at_utc
) VALUES (%s,%s,%s,%s,%s,%s)
"""


__all__ = ["MySqlLineRuntimeRepository"]
