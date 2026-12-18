"""
File: line_delivery_task_repository.py
Description: 實作 LINE Delivery 任務的 MySQL 讀寫、租約、重試與查詢資料形狀驗證。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any

from pymysql.err import IntegrityError

from domains.line.delivery import (
    LineDeliveryAttemptOutcome,
    LineDeliveryLease,
    LineDeliveryRequest,
    LineDeliveryStatus,
    LineDeliveryTaskSnapshot,
    LineMessageKind,
    LineRecipient,
    LineRetryPolicy,
    plan_delivery_attempt,
    transition_delivery_status,
)
from domains.line.identities import LineDeliveryTaskId
from infrastructure.mysql.line_repository_support import (
    aware_utc,
    canonical_json_value,
    database_utc,
    mysql_error_code,
    optional_row,
    recipient,
)
from shared_kernel.identities import CorrelationId, IdempotencyKey
from shared_kernel.validation import require_canonical_text
from subsystems.line.delivery_contracts import (
    CancelLineDeliveryTaskCommand,
    ClaimLineDeliveryTasksQuery,
    EnqueueLineDeliveryResult,
    LineDeliveryCommandOutcome,
    LineReplyOpportunity,
    REPLY_ONLY_WEBHOOK_SOURCE,
    RecordLineDeliveryAttemptCommand,
    RecordLineDeliveryAttemptResult,
    line_reply_opportunity,
    provider_attempt_outcome,
)
from subsystems.line.delivery_admin_contracts import (
    LineDeliveryAdminPage,
    LineDeliveryAdminQuery,
    LineDeliveryAdminRecord,
    LineDeliveryAttemptRecord,
)
from subsystems.line.delivery_retention import LineDeliveryRetentionFacts, RETENTION_PAYLOAD


class MySqlLineDeliveryTaskRepository:
    def __init__(
        self,
        connection: Any,
        *,
        lease_duration_seconds: int = 60,
        retry_base_delay_seconds: int = 5,
        retry_maximum_delay_seconds: int = 300,
    ) -> None:
        self._connection = connection
        self._lease_duration = timedelta(seconds=lease_duration_seconds)
        self._retry_base_delay = retry_base_delay_seconds
        self._retry_maximum_delay = retry_maximum_delay_seconds
        self._new_reply_task_ids: list[LineDeliveryTaskId] = []

    def enqueue(self, request: LineDeliveryRequest) -> EnqueueLineDeliveryResult:
        try:
            task_id = self._insert(request)
        except IntegrityError as error:
            if mysql_error_code(error) != 1062:
                raise
            return self._existing_enqueue(request)
        if request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE:
            self._new_reply_task_ids.append(LineDeliveryTaskId(task_id))
        return EnqueueLineDeliveryResult(
            LineDeliveryCommandOutcome.CREATED,
            LineDeliveryTaskId(task_id),
            LineDeliveryStatus.PENDING,
        )

    def new_reply_task_ids(self) -> tuple[LineDeliveryTaskId, ...]:
        """Only inserts made by this UoW; duplicate/previously queued tasks are excluded."""
        return tuple(self._new_reply_task_ids)

    def exists_for_key(self, key: IdempotencyKey) -> bool:
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT id FROM line_delivery_tasks WHERE idempotency_key=%s", (key.value,))
            return cursor.fetchone() is not None

    def get(self, task_id: LineDeliveryTaskId, *, lock: bool = False) -> LineDeliveryTaskSnapshot | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_SELECT_SQL + (" FOR UPDATE" if lock else ""), (task_id.value,))
            row = optional_row(cursor.fetchone())
        return None if row is None else _snapshot(row)

    def get_by_idempotency_key(
        self, key: IdempotencyKey, *, lock: bool = False
    ) -> LineDeliveryTaskSnapshot | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _SELECT_BY_KEY_SQL + (" FOR UPDATE" if lock else ""),
                (key.value,),
            )
            row = optional_row(cursor.fetchone())
        return None if row is None else _snapshot(row)

    def retention_candidates(self, cutoff: datetime, limit: int) -> tuple[LineDeliveryTaskId, ...]:
        if not 1 <= limit <= 25:
            raise ValueError('delivery retention batch size must be between 1 and 25')
        instant = database_utc(cutoff)
        with self._connection.cursor() as cursor:
            cursor.execute(_RETENTION_CANDIDATES_SQL, (instant, instant, limit))
            return tuple(LineDeliveryTaskId(int(row['id'])) for row in cursor.fetchall())

    def retention_facts(self, task_id: LineDeliveryTaskId) -> LineDeliveryRetentionFacts | None:
        with self._connection.cursor() as cursor:
            cursor.execute('SELECT id,processing_status,updated_at_utc,lease_owner,lease_acquired_at_utc,'
                'lease_expires_at_utc,error_code,completed_attempts,payload_snapshot FROM line_delivery_tasks '
                'WHERE id=%s FOR UPDATE', (task_id.value,))
            row = cursor.fetchone()
            if row is None:
                return None
            cursor.execute('SELECT error_code,provider_outcome_type,completed_at_utc FROM line_delivery_attempt_events '
                'WHERE task_id=%s ORDER BY attempt_number FOR UPDATE', (task_id.value,))
            attempts = tuple(cursor.fetchall())
            cursor.execute('SELECT intent_status FROM line_notification_intents '
                'WHERE delivery_task_id=%s FOR UPDATE', (task_id.value,))
            intents = tuple(cursor.fetchall())
        payload = json.loads(canonical_json_value(row['payload_snapshot']))
        return LineDeliveryRetentionFacts(task_id, LineDeliveryStatus(row['processing_status']),
            aware_utc(row['updated_at_utc']),
            any(row[key] is not None for key in ('lease_owner','lease_acquired_at_utc','lease_expires_at_utc')),
            row['error_code'], int(row['completed_attempts']),
            tuple(aware_utc(attempt['completed_at_utc']) for attempt in attempts),
            attempts[-1]['error_code'] if attempts else None,
            tuple(intent['intent_status'] for intent in intents), payload.get('_retention_expired') is True,
            any(attempt['provider_outcome_type'] in ('timeout', 'unavailable') for attempt in attempts))

    def expire_retention_details(self, facts: LineDeliveryRetentionFacts, key: IdempotencyKey) -> None:
        with self._connection.cursor() as cursor:
            try:
                cursor.execute('SET @line_delivery_retention_key=%s', (key.value,))
                cursor.execute('DELETE FROM line_delivery_attempt_events WHERE task_id=%s', (facts.task_id.value,))
            finally:
                cursor.execute('SET @line_delivery_retention_key=NULL')
            cursor.execute('UPDATE line_notification_intents SET payload_snapshot=%s '
                           'WHERE delivery_task_id=%s', (RETENTION_PAYLOAD, facts.task_id.value))
            cursor.execute('UPDATE line_delivery_tasks SET payload_snapshot=%s,error_message=NULL,'
                'updated_at_utc=updated_at_utc WHERE id=%s AND processing_status=%s AND updated_at_utc=%s '
                'AND lease_owner IS NULL AND lease_acquired_at_utc IS NULL AND lease_expires_at_utc IS NULL',
                (RETENTION_PAYLOAD, facts.task_id.value, facts.status.value, database_utc(facts.updated_at)))
            if cursor.rowcount != 1:
                raise RuntimeError('line_delivery_retention_task_changed')

    def table_image_document(self, key: str, index: int):
        from subsystems.line.table_image_contracts import TableDocument
        from subsystems.line.table_image_messages import DOCUMENTS_KEY
        with self._connection.cursor() as cursor:
            cursor.execute('SELECT payload_snapshot FROM line_delivery_tasks WHERE idempotency_key=%s', (key,))
            row = cursor.fetchone()
        if row is None:
            raise LookupError('table image not found')
        payload = json.loads(canonical_json_value(row['payload_snapshot']))
        if payload.get('_retention_expired') is True:
            raise LookupError('table image not found')
        try:
            picture = payload[DOCUMENTS_KEY][index]
            if index >= 3 and 'png' in picture:
                from base64 import b64decode
                return b64decode(picture['png'], validate=True)
            return TableDocument.from_mapping(picture['document'])
        except (KeyError, IndexError, TypeError) as error:
            raise LookupError('table image not found') from error

    def reply_opportunity(
        self,
        correlation_id: CorrelationId,
        *,
        recipient: LineRecipient,
    ) -> LineReplyOpportunity | None:
        event_identity = _line_event_identity(correlation_id)
        if event_identity is None:
            return None
        with self._connection.cursor() as cursor:
            cursor.execute(_INFORMATION_REPLY_OPPORTUNITY_SQL, (event_identity,))
            row = optional_row(cursor.fetchone())
        if row is None:
            return None
        try:
            payload_json = canonical_json_value(row["payload_snapshot"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        try:
            return line_reply_opportunity(payload_json, aware_utc(row["received_at_utc"]), recipient)
        except json.JSONDecodeError:
            return None

    def claim(
        self,
        query: ClaimLineDeliveryTasksQuery,
    ) -> tuple[LineDeliveryTaskSnapshot, ...]:
        lease_expires_at = query.now + self._lease_duration
        with self._connection.cursor() as cursor:
            cursor.execute(_CANCEL_RETIRED_FOLLOW_SCHEDULES_SQL)
            cursor.execute(
                _CLAIM_CANDIDATES_SQL,
                (
                    database_utc(query.now),
                    database_utc(query.now),
                    database_utc(query.now),
                    query.batch_size,
                ),
            )
            rows = tuple(cursor.fetchall() or ())
            cursor.execute(_EXPIRE_INVITATIONS_SQL, (database_utc(query.now),))
            rows = tuple(
                row for row in rows
                if not _is_expired_invitation(row, query.now)
            )
            task_ids = tuple(int(row["id"]) for row in rows)
            for task_id in task_ids:
                cursor.execute(
                    _CLAIM_UPDATE_SQL,
                    (
                        query.lease_owner,
                        database_utc(query.now),
                        database_utc(lease_expires_at),
                        task_id,
                    ),
                )
            claimed = tuple(self._load_rows(cursor, task_ids))
        return tuple(_snapshot(row) for row in claimed)

    def claim_specific(
        self,
        task_id: LineDeliveryTaskId,
        query: ClaimLineDeliveryTasksQuery,
    ) -> LineDeliveryTaskSnapshot | None:
        """Lease one task without allowing a local/mock worker to touch other tasks."""
        lease_expires_at = query.now + self._lease_duration
        with self._connection.cursor() as cursor:
            cursor.execute(_SELECT_SQL + " FOR UPDATE", (task_id.value,))
            row = optional_row(cursor.fetchone())
            if row is None:
                return None
            status = str(row["processing_status"])
            due = row.get("scheduled_at_utc") if status == "pending" else row.get("next_attempt_at_utc")
            if status not in {"pending", "retryable_failed"} or due is None or aware_utc(due) > query.now:
                return None
            cursor.execute(
                _CLAIM_UPDATE_SQL,
                (
                    query.lease_owner,
                    database_utc(query.now),
                    database_utc(lease_expires_at),
                    task_id.value,
                ),
            )
            cursor.execute(_SELECT_SQL, (task_id.value,))
            updated = optional_row(cursor.fetchone())
        return None if updated is None else _snapshot(updated)

    def claim_webhook_reply(self, task_id: LineDeliveryTaskId, query: ClaimLineDeliveryTasksQuery) -> LineDeliveryTaskSnapshot:
        """Reserve a new Reply in its business transaction before it becomes visible to workers."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE line_delivery_tasks SET processing_status='processing',lease_owner=%s,"
                "lease_acquired_at_utc=%s,lease_expires_at_utc=%s,max_attempts=1 "
                "WHERE id=%s AND source_aggregate_type=%s AND processing_status='pending'",
                (query.lease_owner, database_utc(query.now), database_utc(query.now + self._lease_duration),
                 task_id.value, REPLY_ONLY_WEBHOOK_SOURCE),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("line_webhook_reply_reservation_failed")
            cursor.execute(_SELECT_SQL, (task_id.value,))
            return _snapshot(cursor.fetchone())

    def record_attempt(
        self,
        command: RecordLineDeliveryAttemptCommand,
    ) -> RecordLineDeliveryAttemptResult:
        with self._connection.cursor() as cursor:
            existing = self._existing_attempt(cursor, command)
            if existing is not None:
                return self._existing_attempt_result(cursor, command, existing)
            row = self._locked_task(cursor, command.task.task_id)
            self._require_matching_lease(row, command)
            completed_attempts = int(row["completed_attempts"]) + 1
            policy = LineRetryPolicy(
                int(row["max_attempts"]),
                self._retry_base_delay,
                self._retry_maximum_delay,
            )
            plan = plan_delivery_attempt(
                policy,
                completed_attempts=completed_attempts,
                outcome=provider_attempt_outcome(
                    command.provider_outcome,
                    retry_allowed=command.retry_allowed,
                ),
                completed_at=command.completed_at,
                retry_after_seconds=command.provider_outcome.retry_after_seconds,
            )
            self._insert_attempt(cursor, command, completed_attempts)
            self._finish_attempt(cursor, command, completed_attempts, plan)
            if plan.resulting_status is LineDeliveryStatus.SENT:
                cursor.execute(
                    "UPDATE line_delivery_tasks SET payload_snapshot=%s WHERE id=%s",
                    (_completed_payload(canonical_json_value(row["payload_snapshot"])),
                     command.task.task_id.value),
                )
            elif plan.resulting_status is LineDeliveryStatus.FAILED:
                self._redact_invitation(cursor, command.task.task_id)
        return RecordLineDeliveryAttemptResult(command.task.task_id, plan)

    def _existing_attempt(self, cursor, command):
        cursor.execute(_ATTEMPT_SELECT_BY_KEY_SQL, (command.idempotency_key.value,))
        return optional_row(cursor.fetchone())

    def _existing_attempt_result(self, cursor, command, attempt):
        self._validate_existing_attempt(command, attempt)
        cursor.execute(_SELECT_SQL, (command.task.task_id.value,))
        task_row = optional_row(cursor.fetchone())
        if task_row is None:
            raise RuntimeError("line_delivery_attempt_task_missing")
        policy = LineRetryPolicy(
            int(task_row["max_attempts"]),
            self._retry_base_delay,
            self._retry_maximum_delay,
        )
        plan = plan_delivery_attempt(
            policy,
            completed_attempts=int(attempt["attempt_number"]),
            outcome=LineDeliveryAttemptOutcome(str(attempt["outcome"])),
            completed_at=aware_utc(attempt["completed_at_utc"]),
            retry_after_seconds=attempt.get("retry_after_seconds"),
        )
        return RecordLineDeliveryAttemptResult(command.task.task_id, plan)

    def _validate_existing_attempt(self, command, attempt):
        outcome = command.provider_outcome
        actual = (
            int(attempt["task_id"]),
            str(attempt["provider_outcome_type"]),
            _optional_text(attempt.get("provider_message_id")),
            _optional_text(attempt.get("error_code")),
            attempt.get("retry_after_seconds"),
            str(attempt["correlation_id"]),
        )
        expected = (
            command.task.task_id.value,
            outcome.outcome_type.value,
            outcome.provider_message_id.value if outcome.provider_message_id else None,
            outcome.error_code,
            outcome.retry_after_seconds,
            command.correlation_id.value,
        )
        if actual != expected:
            raise RuntimeError("line_delivery_attempt_idempotency_conflict")

    def cancel(
        self,
        command: CancelLineDeliveryTaskCommand,
    ) -> LineDeliveryTaskSnapshot:
        with self._connection.cursor() as cursor:
            row = self._locked_task(cursor, command.task_id)
            current = LineDeliveryStatus(str(row["processing_status"]))
            if current is LineDeliveryStatus.CANCELLED:
                return _snapshot(row)
            transition_delivery_status(current, LineDeliveryStatus.CANCELLED)
            cursor.execute(_CANCEL_SQL, (command.task_id.value, current.value))
            if cursor.rowcount != 1:
                raise RuntimeError("line_delivery_cancel_conflict")
            self._redact_invitation(cursor, command.task_id)
            cursor.execute(_SELECT_SQL, (command.task_id.value,))
            updated = cursor.fetchone()
        return _snapshot(updated)

    def next_due_at(self):
        with self._connection.cursor() as cursor:
            cursor.execute(_NEXT_DUE_SQL)
            row = optional_row(cursor.fetchone())
        due_at = None if row is None else row.get("next_due_at_utc")
        return aware_utc(due_at) if due_at is not None else None

    def cancel_pending_for_recipient(self, line_user_id) -> int:
        with self._connection.cursor() as cursor:
            cursor.execute(_CANCEL_RECIPIENT_SQL, (line_user_id.value,))
            return int(cursor.rowcount)

    def cancel_pending_for_notification_rule(
        self,
        task_ids: tuple[LineDeliveryTaskId, ...],
        *,
        reason: str,
    ) -> tuple[LineDeliveryTaskId, ...]:
        """Cancel only the task IDs handed off by the notification-intent owner."""
        require_canonical_text(reason, "LINE notification task cancellation reason", 191, allow_empty=True)
        if not isinstance(task_ids, tuple) or any(
            not isinstance(task_id, LineDeliveryTaskId) for task_id in task_ids
        ):
            raise TypeError("LINE notification task IDs must be typed")
        normalized = tuple(
            sorted(
                {task_id for task_id in task_ids},
                key=lambda task_id: task_id.value,
            )
        )
        if normalized != task_ids:
            raise ValueError("LINE notification task IDs must be sorted and unique")
        if not normalized:
            return ()
        placeholders = ",".join("%s" for _ in normalized)
        values = tuple(task_id.value for task_id in normalized)
        with self._connection.cursor() as cursor:
            cursor.execute(
                _LOCK_NOTIFICATION_RULE_TASKS_SQL.format(placeholders=placeholders),
                values,
            )
            rows = tuple(cursor.fetchall() or ())
            if len(rows) != len(normalized) or any(
                not _valid_notification_task_cancellation_row(row, task_id)
                for row, task_id in zip(rows, normalized)
            ):
                raise RuntimeError("line_notification_delivery_task_cancellation_conflict")
            cursor.execute(
                _CANCEL_NOTIFICATION_RULE_TASKS_SQL.format(placeholders=placeholders),
                (reason, *values),
            )
            if int(cursor.rowcount) != len(normalized):
                raise RuntimeError("line_notification_delivery_task_cancellation_conflict")
        return normalized

    def list_admin(self, query: LineDeliveryAdminQuery) -> LineDeliveryAdminPage:
        clauses: list[str] = [
            "processing_status<>'sent'",
            "COALESCE(JSON_UNQUOTE(JSON_EXTRACT(payload_snapshot,'$._retention_expired')),'false')<>'true'",
        ]
        parameters: list[object] = []
        if query.statuses:
            clauses.append(
                "processing_status IN ("
                + ",".join("%s" for _ in query.statuses)
                + ")"
            )
            parameters.extend(item.value for item in query.statuses)
        source_types = query.source_aggregate_types
        if query.source_aggregate_type is not None:
            source_types = (query.source_aggregate_type,)
        if source_types:
            clauses.append(
                "source_aggregate_type IN ("
                + ",".join("%s" for _ in source_types)
                + ")"
            )
            parameters.extend(source_types)
        if query.source_aggregate_identity is not None:
            clauses.append("source_aggregate_identity=%s")
            parameters.append(query.source_aggregate_identity)
        if query.source_aggregate_identity_prefix is not None:
            clauses.append("source_aggregate_identity LIKE %s ESCAPE '!'")
            prefix = query.source_aggregate_identity_prefix
            parameters.append(prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%")
        if query.latest_group_invitation_per_recipient:
            clauses.append(
                "(source_aggregate_type<>'line_order_group_invitation' OR NOT EXISTS ("
                "SELECT 1 FROM line_delivery_tasks successor "
                "WHERE successor.source_aggregate_type=line_delivery_tasks.source_aggregate_type "
                "AND successor.source_aggregate_identity=line_delivery_tasks.source_aggregate_identity "
                "AND successor.recipient_type=line_delivery_tasks.recipient_type "
                "AND successor.recipient_identity=line_delivery_tasks.recipient_identity "
                "AND successor.id>line_delivery_tasks.id))"
            )
        if query.recipient_identity is not None:
            clauses.append("recipient_identity=%s")
            parameters.append(query.recipient_identity)
        if query.scheduled_from is not None:
            clauses.append("scheduled_at_utc>=%s")
            parameters.append(database_utc(query.scheduled_from))
        if query.scheduled_to is not None:
            clauses.append("scheduled_at_utc<=%s")
            parameters.append(database_utc(query.scheduled_to))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        offset = (query.page - 1) * query.page_size
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS total FROM line_delivery_tasks" + where, parameters)
            total_row = optional_row(cursor.fetchone()) or {"total": 0}
            # Filter payload_snapshot in a non-merged derived table before sorting
            # only (id, scheduled_at_utc). A resume PNG in payload_snapshot can
            # exceed MySQL's sort buffer when filtered and sorted in the same query.
            cursor.execute(
                f"SELECT {_ADMIN_COLUMNS} FROM line_delivery_tasks JOIN ("
                f"SELECT /*+ NO_MERGE(filtered_tasks) */ filtered_tasks.id FROM ("
                f"SELECT id, scheduled_at_utc FROM line_delivery_tasks{where}"
                ") AS filtered_tasks "
                "ORDER BY filtered_tasks.scheduled_at_utc DESC, filtered_tasks.id DESC LIMIT %s OFFSET %s"
                ") AS task_page USING (id)",
                [*parameters, query.page_size, offset],
            )
            rows = sorted(
                cursor.fetchall() or (),
                key=lambda row: (row["scheduled_at_utc"], row["id"]),
                reverse=True,
            )
        return LineDeliveryAdminPage(
            tuple(_admin_record(row) for row in rows),
            int(total_row["total"]),
            query.page,
            query.page_size,
        )

    def get_admin(self, task_id: LineDeliveryTaskId) -> LineDeliveryAdminRecord | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {_ADMIN_COLUMNS} FROM line_delivery_tasks WHERE id=%s",
                (task_id.value,),
            )
            row = optional_row(cursor.fetchone())
        return None if row is None else _admin_record(row)

    def attempts(
        self,
        task_id: LineDeliveryTaskId,
    ) -> tuple[LineDeliveryAttemptRecord, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(_ADMIN_ATTEMPTS_SQL, (task_id.value,))
            rows = tuple(cursor.fetchall() or ())
        return tuple(_attempt_record(row) for row in rows)

    def summary(self, now) -> dict[str, object]:
        with self._connection.cursor() as cursor:
            cursor.execute(_ADMIN_SUMMARY_SQL, (database_utc(now),))
            row = optional_row(cursor.fetchone()) or {}
        result = {key: int(row.get(key) or 0) for key in _SUMMARY_COUNT_KEYS}
        result["next_run_at"] = _optional_utc(row.get("next_run_at"))
        return result

    def latest_group_invitation(
        self, source_identity: str, recipient: LineUserId,
    ) -> LineDeliveryTaskId | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM line_delivery_tasks WHERE source_aggregate_type='line_order_group_invitation' "
                "AND BINARY source_aggregate_identity=BINARY %s AND recipient_type='user' "
                "AND BINARY recipient_identity=BINARY %s ORDER BY id DESC LIMIT 1 FOR UPDATE",
                (source_identity, recipient.value),
            )
            row = optional_row(cursor.fetchone())
        return LineDeliveryTaskId(int(row["id"])) if row is not None else None

    def run_now(self, task_id: LineDeliveryTaskId, now) -> LineDeliveryTaskSnapshot:
        with self._connection.cursor() as cursor:
            row = self._locked_task(cursor, task_id)
            status = LineDeliveryStatus(str(row["processing_status"]))
            if status not in {
                LineDeliveryStatus.PENDING,
                LineDeliveryStatus.RETRYABLE_FAILED,
            }:
                raise RuntimeError("line_delivery_run_now_state_conflict")
            if status is LineDeliveryStatus.RETRYABLE_FAILED:
                transition_delivery_status(status, LineDeliveryStatus.PENDING)
            cursor.execute(_RUN_NOW_SQL, (database_utc(now), task_id.value))
            cursor.execute(_SELECT_SQL, (task_id.value,))
            updated = cursor.fetchone()
        return _snapshot(updated)

    def retry_failed(self, task_id: LineDeliveryTaskId, now) -> LineDeliveryTaskSnapshot:
        with self._connection.cursor() as cursor:
            row = self._locked_task(cursor, task_id)
            if str(row["source_aggregate_type"]) == REPLY_ONLY_WEBHOOK_SOURCE:
                raise ValueError("line_webhook_reply_not_retryable")
            if str(row["source_aggregate_type"]) in {"line_order_group_invitation", "service_start_invitation"}:
                raise ValueError("line_group_invitation_requires_new_command")
            status = LineDeliveryStatus(str(row["processing_status"]))
            if status is not LineDeliveryStatus.FAILED:
                raise RuntimeError("line_delivery_retry_state_conflict")
            transition_delivery_status(status, LineDeliveryStatus.PENDING)
            cursor.execute(_RETRY_FAILED_SQL, (database_utc(now), task_id.value))
            cursor.execute(_SELECT_SQL, (task_id.value,))
            updated = cursor.fetchone()
        return _snapshot(updated)

    def _insert(self, request: LineDeliveryRequest) -> int:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _INSERT_SQL,
                (
                    request.recipient.recipient_type.value,
                    request.recipient.identity.value,
                    request.message_kind.value,
                    request.payload_json,
                    request.fingerprint.value,
                    database_utc(request.scheduled_at),
                    request.source_aggregate_type,
                    request.source_aggregate_identity,
                    request.idempotency_key.value,
                    request.correlation_id.value,
                ),
            )
            return int(cursor.lastrowid)

    def _existing_enqueue(
        self,
        request: LineDeliveryRequest,
    ) -> EnqueueLineDeliveryResult:
        with self._connection.cursor() as cursor:
            cursor.execute(_SELECT_BY_KEY_SQL, (request.idempotency_key.value,))
            row = optional_row(cursor.fetchone())
        if row is None:
            raise RuntimeError("line_delivery_duplicate_missing")
        if str(row["payload_fingerprint"]) != request.fingerprint.value:
            raise RuntimeError("line_delivery_idempotency_conflict")
        return EnqueueLineDeliveryResult(
            LineDeliveryCommandOutcome.EXISTING,
            LineDeliveryTaskId(int(row["id"])),
            LineDeliveryStatus(str(row["processing_status"])),
        )

    def _locked_task(self, cursor: Any, task_id: LineDeliveryTaskId):
        cursor.execute(_SELECT_SQL + " FOR UPDATE", (task_id.value,))
        row = optional_row(cursor.fetchone())
        if row is None:
            raise LookupError("line_delivery_task_not_found")
        return row

    def _require_matching_lease(
        self,
        row: dict[str, object],
        command: RecordLineDeliveryAttemptCommand,
    ) -> None:
        actual = (
            str(row["processing_status"]),
            _optional_text(row.get("lease_owner")),
            aware_utc(row["lease_acquired_at_utc"]),
            aware_utc(row["lease_expires_at_utc"]),
        )
        expected = (
            LineDeliveryStatus.PROCESSING.value,
            command.lease.owner,
            command.lease.acquired_at,
            command.lease.expires_at,
        )
        if actual != expected or command.completed_at > command.lease.expires_at:
            raise RuntimeError("line_delivery_lease_lost")

    def _insert_attempt(self, cursor, command, attempt_number):
        outcome = command.provider_outcome
        cursor.execute(
            _ATTEMPT_INSERT_SQL,
            (
                command.task.task_id.value,
                attempt_number,
                provider_attempt_outcome(outcome).value,
                outcome.outcome_type.value,
                outcome.provider_message_id.value if outcome.provider_message_id else None,
                outcome.error_code,
                None,
                outcome.retry_after_seconds,
                database_utc(command.lease.acquired_at),
                database_utc(command.completed_at),
                command.idempotency_key.value,
                command.correlation_id.value,
            ),
        )

    def _finish_attempt(self, cursor, command, attempts, plan):
        outcome = command.provider_outcome
        cursor.execute(
            _ATTEMPT_UPDATE_TASK_SQL,
            (
                plan.resulting_status.value,
                attempts,
                database_utc(plan.next_attempt_at) if plan.next_attempt_at else None,
                outcome.provider_message_id.value if outcome.provider_message_id else None,
                outcome.error_code,
                None,
                database_utc(command.completed_at)
                if plan.resulting_status is LineDeliveryStatus.SENT else None,
                database_utc(command.completed_at)
                if plan.resulting_status is LineDeliveryStatus.FAILED else None,
                command.task.task_id.value,
                command.lease.owner,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("line_delivery_lease_lost")

    def _redact_invitation(self, cursor, task_id: LineDeliveryTaskId) -> None:
        cursor.execute(_REDACT_INVITATION_SQL, (task_id.value,))

    def _load_rows(self, cursor, task_ids):
        for task_id in task_ids:
            cursor.execute(_SELECT_SQL, (task_id,))
            row = optional_row(cursor.fetchone())
            if row is not None:
                yield row


def _snapshot(row: object) -> LineDeliveryTaskSnapshot:
    if not isinstance(row, dict):
        row = dict(row)
    task_id = LineDeliveryTaskId(int(row["id"]))
    request = LineDeliveryRequest(
        recipient(str(row["recipient_type"]), str(row["recipient_identity"])),
        LineMessageKind(str(row["message_kind"])),
        canonical_json_value(row["payload_snapshot"]),
        aware_utc(row["scheduled_at_utc"]),
        IdempotencyKey(str(row["idempotency_key"])),
        CorrelationId(str(row["correlation_id"])),
        str(row["source_aggregate_type"]),
        str(row["source_aggregate_identity"]),
    )
    lease = _lease(row, task_id)
    return LineDeliveryTaskSnapshot(
        task_id,
        request,
        LineDeliveryStatus(str(row["processing_status"])),
        int(row["completed_attempts"]),
        lease,
    )


def _lease(row: dict[str, object], task_id: LineDeliveryTaskId):
    owner = _optional_text(row.get("lease_owner"))
    if owner is None:
        return None
    return LineDeliveryLease(
        task_id,
        owner,
        aware_utc(row["lease_acquired_at_utc"]),
        aware_utc(row["lease_expires_at_utc"]),
    )


def _optional_text(value: object) -> str | None:
    return None if value is None else str(value)


def _is_expired_invitation(row: dict[str, object], now) -> bool:
    return (
        str(row.get("source_aggregate_type")) in {"line_order_group_invitation", "service_start_invitation"}
        and aware_utc(row["created_at_utc"]) + timedelta(hours=24) <= now
    )


def _admin_record(row: object) -> LineDeliveryAdminRecord:
    if not isinstance(row, dict):
        row = dict(row)
    _require_row_shape(row, _ADMIN_ROW_KEYS)
    status = LineDeliveryStatus(str(row["processing_status"]))
    payload = "{}"
    if status is not LineDeliveryStatus.SENT:
        from subsystems.line.table_image_messages import admin_picture_payload

        payload = admin_picture_payload(canonical_json_value(row["payload_snapshot"]))
        if str(row["source_aggregate_type"]) in {"line_order_group_invitation", "service_start_invitation"}:
            payload = _redact_invitation_payload(payload)
    return LineDeliveryAdminRecord(
        LineDeliveryTaskId(int(row["id"])),
        str(row["recipient_type"]),
        str(row["recipient_identity"]),
        str(row["message_kind"]),
        payload,
        status,
        aware_utc(row["scheduled_at_utc"]),
        str(row["source_aggregate_type"]),
        str(row["source_aggregate_identity"]),
        int(row["completed_attempts"]),
        int(row["max_attempts"]),
        _optional_utc(row.get("next_attempt_at_utc")),
        _optional_text(row.get("provider_message_id")),
        _optional_text(row.get("error_code")),
        _optional_text(row.get("error_message")),
        _optional_utc(row.get("sent_at_utc")),
        _optional_utc(row.get("failed_at_utc")),
        aware_utc(row["created_at_utc"]),
        aware_utc(row["updated_at_utc"]),
    )


def _attempt_record(row: object) -> LineDeliveryAttemptRecord:
    if not isinstance(row, dict):
        row = dict(row)
    _require_row_shape(row, _ATTEMPT_ROW_KEYS)
    return LineDeliveryAttemptRecord(
        int(row["attempt_number"]),
        str(row["outcome"]),
        str(row["provider_outcome_type"]),
        _optional_text(row.get("provider_message_id")),
        _optional_text(row.get("error_code")),
        _optional_text(row.get("error_message")),
        row.get("retry_after_seconds"),
        aware_utc(row["started_at_utc"]),
        aware_utc(row["completed_at_utc"]),
        str(row["correlation_id"]),
    )


def _optional_utc(value: object):
    return None if value is None else aware_utc(value)


def _require_row_shape(row: dict[str, object], expected: frozenset[str]) -> None:
    if frozenset(row) != expected:
        raise ValueError("LINE delivery admin result shape is invalid")


def _valid_notification_task_cancellation_row(
    row: object,
    task_id: LineDeliveryTaskId,
) -> bool:
    return (
        isinstance(row, dict)
        and frozenset(row) == {"id", "processing_status"}
        and isinstance(row["id"], int)
        and not isinstance(row["id"], bool)
        and row["id"] == task_id.value
        and isinstance(row["processing_status"], str)
        and row["processing_status"] in {"pending", "retryable_failed", "processing"}
    )


def _completed_payload(payload_json: str) -> str:
    from subsystems.line.table_image_messages import DOCUMENTS_KEY

    payload = json.loads(payload_json)
    completed: dict[str, object] = {"_delivery_completed": True}
    documents = payload.get(DOCUMENTS_KEY)
    if isinstance(documents, list):
        # The signed image endpoint addresses these items by their original index.
        completed[DOCUMENTS_KEY] = [
            {name: item[name] for name in ("document", "png") if name in item}
            if isinstance(item, dict) else {}
            for item in documents
        ]
    return canonical_json_value(completed)


def _redact_invitation_payload(payload_json: str) -> str:
    import json

    payload = json.loads(payload_json)
    try:
        payload["contents"]["footer"]["contents"][0]["action"]["uri"] = "[REDACTED]"
    except (KeyError, IndexError, TypeError):
        pass
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


_RETENTION_CANDIDATES_SQL = (
    "SELECT /*+ NO_MERGE(candidates) */ candidates.id FROM ("
    "SELECT task.id, task.updated_at_utc FROM line_delivery_tasks task WHERE task.processing_status IN ('sent','cancelled') "
    "AND task.updated_at_utc<%s AND task.lease_owner IS NULL AND task.lease_acquired_at_utc IS NULL "
    "AND task.lease_expires_at_utc IS NULL AND COALESCE(task.error_code,'')<>'line_reply_outcome_uncertain' "
    "AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(task.payload_snapshot,'$._retention_expired')),'false')<>'true' "
    "AND task.completed_attempts=(SELECT COUNT(*) FROM line_delivery_attempt_events a WHERE a.task_id=task.id) "
    "AND NOT EXISTS(SELECT 1 FROM line_delivery_attempt_events a WHERE a.task_id=task.id AND a.completed_at_utc>=%s) "
    "AND COALESCE((SELECT a.error_code FROM line_delivery_attempt_events a WHERE a.task_id=task.id "
    "ORDER BY a.attempt_number DESC LIMIT 1),'')<>'line_reply_outcome_uncertain' "
    "AND (task.processing_status='sent' OR NOT EXISTS("
    "SELECT 1 FROM line_delivery_attempt_events a WHERE a.task_id=task.id "
    "AND a.provider_outcome_type IN ('timeout','unavailable'))) "
    "AND NOT EXISTS(SELECT 1 FROM line_notification_intents i WHERE i.delivery_task_id=task.id "
    "AND i.intent_status<>CASE task.processing_status WHEN 'sent' THEN 'provider_accepted' ELSE 'cancelled' END)"
    ") AS candidates ORDER BY candidates.updated_at_utc, candidates.id LIMIT %s"
)


_SELECT_COLUMNS = (
    "id,recipient_type,recipient_identity,message_kind,payload_snapshot,"
    "payload_fingerprint,scheduled_at_utc,source_aggregate_type,"
    "source_aggregate_identity,idempotency_key,correlation_id,processing_status,"
    "completed_attempts,max_attempts,next_attempt_at_utc,lease_owner,"
    "lease_acquired_at_utc,lease_expires_at_utc"
)
# Keep the admin query projection separate from the worker/task projection.
# The latter contains fingerprints, idempotency, correlation, and lease state
# that are not part of the typed admin record and must not cross this boundary.
_ADMIN_COLUMNS = (
    "id,recipient_type,recipient_identity,message_kind,payload_snapshot,"
    "processing_status,scheduled_at_utc,source_aggregate_type,"
    "source_aggregate_identity,completed_attempts,max_attempts,"
    "next_attempt_at_utc,provider_message_id,error_code,error_message,"
    "sent_at_utc,failed_at_utc,created_at_utc,updated_at_utc"
)
_ADMIN_ROW_KEYS = frozenset(
    {
        "id", "recipient_type", "recipient_identity", "message_kind",
        "payload_snapshot", "processing_status", "scheduled_at_utc",
        "source_aggregate_type", "source_aggregate_identity", "completed_attempts",
        "max_attempts", "next_attempt_at_utc", "provider_message_id", "error_code",
        "error_message", "sent_at_utc", "failed_at_utc", "created_at_utc",
        "updated_at_utc",
    }
)
_INSERT_SQL = (
    "INSERT INTO line_delivery_tasks (recipient_type,recipient_identity,"
    "message_kind,payload_snapshot,payload_fingerprint,scheduled_at_utc,"
    "source_aggregate_type,source_aggregate_identity,idempotency_key,correlation_id) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_SELECT_SQL = f"SELECT {_SELECT_COLUMNS} FROM line_delivery_tasks WHERE id=%s"
_SELECT_BY_KEY_SQL = (
    f"SELECT {_SELECT_COLUMNS} FROM line_delivery_tasks WHERE idempotency_key=%s"
)
_INFORMATION_REPLY_OPPORTUNITY_SQL = (
    "SELECT payload_snapshot,received_at_utc FROM line_inbox_events "
    "WHERE event_identity=%s AND ((event_type IN ('message','postback') "
    "AND source_type IN ('user','group','room')) "
    "OR (event_type='follow' AND source_type='user'))"
)
_CLAIM_CANDIDATES_SQL = (
    "SELECT id,source_aggregate_type,created_at_utc FROM line_delivery_tasks WHERE "
    "source_aggregate_type NOT IN ('legacy_line_task','line_follow_schedule') AND "
    "((processing_status='pending' AND scheduled_at_utc<=%s) OR "
    "(processing_status='retryable_failed' AND next_attempt_at_utc<=%s) OR "
    "(processing_status='processing' AND lease_expires_at_utc<=%s)) "
    "ORDER BY COALESCE(next_attempt_at_utc,scheduled_at_utc),id LIMIT %s "
    "FOR UPDATE SKIP LOCKED"
)
_CANCEL_RETIRED_FOLLOW_SCHEDULES_SQL = (
    "UPDATE line_delivery_tasks SET processing_status='cancelled',"
    "error_code='retired_follow_schedule',"
    "error_message='Legacy follow schedule retired',"
    "lease_owner=NULL,lease_acquired_at_utc=NULL,lease_expires_at_utc=NULL "
    "WHERE source_aggregate_type='line_follow_schedule' "
    "AND processing_status IN ('pending','retryable_failed','processing')"
)
_EXPIRE_INVITATIONS_SQL = (
    "UPDATE line_delivery_tasks SET processing_status='cancelled',"
    "payload_snapshot=JSON_SET(payload_snapshot,"
    "'$.contents.footer.contents[0].action.uri','[REDACTED]'),"
    "error_code='invitation_expired',error_message='LINE group invitation expired',"
    "lease_owner=NULL,lease_acquired_at_utc=NULL,lease_expires_at_utc=NULL "
    "WHERE source_aggregate_type IN ('line_order_group_invitation','service_start_invitation') "
    "AND processing_status IN ('pending','retryable_failed') "
    "AND DATE_ADD(created_at_utc,INTERVAL 24 HOUR)<=%s"
)
_NEXT_DUE_SQL = (
    "SELECT MIN(CASE "
    "WHEN processing_status='pending' THEN scheduled_at_utc "
    "WHEN processing_status='retryable_failed' THEN next_attempt_at_utc "
    "WHEN processing_status='processing' THEN lease_expires_at_utc END) AS next_due_at_utc "
    "FROM line_delivery_tasks WHERE "
    "source_aggregate_type NOT IN ('legacy_line_task','line_follow_schedule') "
    "AND processing_status IN ('pending','retryable_failed','processing')"
)
_CLAIM_UPDATE_SQL = (
    "UPDATE line_delivery_tasks SET processing_status='processing',lease_owner=%s,"
    "lease_acquired_at_utc=%s,lease_expires_at_utc=%s WHERE id=%s"
)
_ATTEMPT_INSERT_SQL = (
    "INSERT INTO line_delivery_attempt_events (task_id,attempt_number,outcome,"
    "provider_outcome_type,provider_message_id,error_code,error_message,"
    "retry_after_seconds,started_at_utc,completed_at_utc,idempotency_key,"
    "correlation_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_ATTEMPT_SELECT_BY_KEY_SQL = (
    "SELECT task_id,attempt_number,outcome,provider_outcome_type,"
    "provider_message_id,error_code,retry_after_seconds,completed_at_utc,"
    "correlation_id FROM line_delivery_attempt_events WHERE idempotency_key=%s"
)
_ATTEMPT_UPDATE_TASK_SQL = (
    "UPDATE line_delivery_tasks SET processing_status=%s,completed_attempts=%s,"
    "next_attempt_at_utc=%s,provider_message_id=%s,error_code=%s,error_message=%s,"
    "sent_at_utc=%s,failed_at_utc=%s,lease_owner=NULL,lease_acquired_at_utc=NULL,"
    "lease_expires_at_utc=NULL WHERE id=%s AND lease_owner=%s "
    "AND processing_status='processing'"
)
_CANCEL_SQL = (
    "UPDATE line_delivery_tasks SET processing_status='cancelled',lease_owner=NULL,"
    "lease_acquired_at_utc=NULL,lease_expires_at_utc=NULL WHERE id=%s "
    "AND processing_status=%s"
)
_CANCEL_RECIPIENT_SQL = (
    "UPDATE line_delivery_tasks SET processing_status='cancelled',lease_owner=NULL,"
    "lease_acquired_at_utc=NULL,lease_expires_at_utc=NULL WHERE recipient_type='user' "
    "AND recipient_identity=%s AND processing_status IN ('pending','retryable_failed')"
)
_LOCK_NOTIFICATION_RULE_TASKS_SQL = (
    "SELECT id,processing_status FROM line_delivery_tasks "
    "WHERE id IN ({placeholders}) ORDER BY id FOR UPDATE"
)
_CANCEL_NOTIFICATION_RULE_TASKS_SQL = (
    "UPDATE line_delivery_tasks SET processing_status='cancelled',"
    "error_code=%s,error_message='notification rule disabled or removed',"
    "lease_owner=NULL,lease_acquired_at_utc=NULL,lease_expires_at_utc=NULL "
    "WHERE id IN ({placeholders}) AND processing_status IN "
    "('pending','retryable_failed','processing')"
)


def _line_event_identity(correlation_id: CorrelationId) -> str | None:
    prefix = "line-event:"
    value = correlation_id.value
    if not value.startswith(prefix):
        return None
    identity = value[len(prefix):].strip()
    return identity or None
_ADMIN_ATTEMPTS_SQL = (
    "SELECT attempt_number,outcome,provider_outcome_type,provider_message_id,"
    "error_code,error_message,retry_after_seconds,started_at_utc,completed_at_utc,"
    "correlation_id FROM line_delivery_attempt_events WHERE task_id=%s "
    "ORDER BY attempt_number DESC"
)
_ATTEMPT_ROW_KEYS = frozenset(
    {
        "attempt_number", "outcome", "provider_outcome_type", "provider_message_id",
        "error_code", "error_message", "retry_after_seconds", "started_at_utc",
        "completed_at_utc", "correlation_id",
    }
)
_SUMMARY_COUNT_KEYS = (
    "total",
    "pending",
    "processing",
    "sent",
    "retryable_failed",
    "failed",
    "cancelled",
    "overdue",
    "sent_today",
)
_ADMIN_SUMMARY_SQL = (
    "SELECT COUNT(*) AS total,"
    "SUM(processing_status='pending') AS pending,"
    "SUM(processing_status='processing') AS processing,"
    "SUM(processing_status='sent') AS sent,"
    "SUM(processing_status='retryable_failed') AS retryable_failed,"
    "SUM(processing_status='failed') AS failed,"
    "SUM(processing_status='cancelled') AS cancelled,"
    "SUM(processing_status='pending' AND scheduled_at_utc<%s) AS overdue "
    ",SUM(processing_status='sent' AND sent_at_utc>=UTC_DATE()) AS sent_today "
    ",MIN(CASE WHEN processing_status='pending' THEN scheduled_at_utc "
    "WHEN processing_status='retryable_failed' THEN next_attempt_at_utc END) AS next_run_at "
    "FROM line_delivery_tasks"
)
_RUN_NOW_SQL = (
    "UPDATE line_delivery_tasks SET processing_status='pending',scheduled_at_utc=%s,"
    "next_attempt_at_utc=NULL,lease_owner=NULL,lease_acquired_at_utc=NULL,"
    "lease_expires_at_utc=NULL WHERE id=%s"
)
_RETRY_FAILED_SQL = (
    "UPDATE line_delivery_tasks SET processing_status='pending',scheduled_at_utc=%s,"
    "completed_attempts=0,next_attempt_at_utc=NULL,lease_owner=NULL,"
    "lease_acquired_at_utc=NULL,lease_expires_at_utc=NULL,provider_message_id=NULL,"
    "error_code=NULL,error_message=NULL,sent_at_utc=NULL,failed_at_utc=NULL WHERE id=%s"
)
_REDACT_INVITATION_SQL = (
    "UPDATE line_delivery_tasks SET payload_snapshot=JSON_SET(payload_snapshot,"
    "'$.contents.footer.contents[0].action.uri','[REDACTED]') WHERE id=%s "
    "AND source_aggregate_type IN ('line_order_group_invitation','service_start_invitation')"
)


__all__ = ["MySqlLineDeliveryTaskRepository"]
