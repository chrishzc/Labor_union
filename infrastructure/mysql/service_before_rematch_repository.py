"""Borrow Orders, Scheduling and signback writers for service-before rematching."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.archive.contract_documents import FileSystemContractDocumentArchive
from infrastructure.file.controlled_file_storage import FileSystemControlledFileStorage
from infrastructure.mysql.contract_signback_purge_repository import MySqlContractSignbackPurgeRepository
from infrastructure.mysql.service_before_rematch_payroll import (
    close_service_before_rematch_payroll,
    load_pending_rematch_assignment_ids,
)
from infrastructure.mysql.service_before_rematch_scheduling import (
    apply_service_before_rematch_scheduling,
    load_service_before_rematch_scheduling_state,
    lock_service_before_rematch_staff,
)
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import IdempotencyKey
from subsystems.controlled_files.contracts import ControlledFileStorageError
from subsystems.scheduling.matching_plan_protection import (
    has_current_formal_assignment, has_precontract_signing_or_commitment,
)
from subsystems.orders.service_before_rematch import (
    RematchApply,
    RematchOrdersState,
    RematchReceipt,
    ServiceBeforeRematchError,
)


class MySqlServiceBeforeRematchRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self._signbacks = MySqlContractSignbackPurgeRepository(connection)

    def lock_case(self, case_no: str) -> None:
        with self._connection.cursor() as cursor:
            lock_service_before_rematch_staff(cursor, case_no)
            cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
            cursor.fetchone()

    def load(self, case_no: str, *, lock: bool, require_unsigned: bool = False) -> RematchOrdersState | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT status,lifecycle_version FROM orders WHERE case_no=%s" + (" FOR UPDATE" if lock else ""),
                (case_no,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            status = OrderLifecycleStatus(row["status"])
            if status not in {
                OrderLifecycleStatus.PENDING_COMPLETION,
                OrderLifecycleStatus.DISCUSSION,
                OrderLifecycleStatus.ESTABLISHED,
            }:
                return RematchOrdersState(case_no, status, int(row["lifecycle_version"]), None, None, (), (), 0)
            scheduling = load_service_before_rematch_scheduling_state(cursor, case_no, lock=lock)
            # Actual service facts and active cancellation are hard guards,
            # not inferred from an optional waiting lock or generation.
            suffix = " FOR UPDATE" if lock else ""
            for sql in (
                "SELECT case_no FROM order_service_data_locks WHERE case_no=%s LIMIT 1",
                "SELECT id FROM scheduling_service_day_logs WHERE case_no=%s LIMIT 1",
            ):
                cursor.execute(sql + suffix, (case_no,))
                if cursor.fetchone() is not None:
                    raise ServiceBeforeRematchError("service_before_rematch_in_service")
            cursor.execute(
                "SELECT case_no FROM order_lifecycle_control_state WHERE case_no=%s "
                "AND control_type='cancellation' AND control_key='order_cancelled' AND state='active' LIMIT 1"
                + suffix, (case_no,),
            )
            if cursor.fetchone() is not None:
                raise ServiceBeforeRematchError("service_before_rematch_case_closed")
            if require_unsigned:
                self._require_unsigned_recommendation(cursor, case_no, lock=lock)
        signing = self._signbacks.preview(case_no, for_update=lock)
        if require_unsigned:
            self._require_unsigned_signing_scope(signing)
        return RematchOrdersState(
            case_no, status, int(row["lifecycle_version"]),
            scheduling.generation_id, scheduling.scheduling_version, scheduling.fingerprint_scope,
            signing.scope, signing.signed_count, require_unsigned,
        )

    @staticmethod
    def _require_unsigned_recommendation(cursor, case_no, *, lock):
        suffix = " FOR UPDATE" if lock else ""
        cursor.execute(
            "SELECT id FROM caregiver_matching_plans WHERE case_no=%s AND is_active=1 "
            "AND status IN ('proposed','accepted') ORDER BY id" + suffix, (case_no,),
        )
        plans = tuple(cursor.fetchall())
        if len(plans) != 1:
            raise ServiceBeforeRematchError("service_before_rematch_recommendation_unavailable")
        if has_current_formal_assignment(cursor, case_no, lock=lock):
            raise ServiceBeforeRematchError("service_before_rematch_assignment_present")
        if has_precontract_signing_or_commitment(
            cursor, case_no, lock=lock, current_plan_id=int(plans[0]["id"]),
        ):
            raise ServiceBeforeRematchError("service_before_rematch_signing_protected")

    @staticmethod
    def _require_unsigned_signing_scope(signing):
        if signing.signed_count or any(kind != "matching_plan" for kind, _ in signing.scope):
            raise ServiceBeforeRematchError("service_before_rematch_signing_protected")

    def find_receipt(self, case_no: str, key: IdempotencyKey, *, lock: bool) -> RematchReceipt | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT event.id,event.facts_snapshot,EXISTS ("
                "SELECT 1 FROM contract_signback_purge_files AS file "
                "WHERE file.rematch_event_id=event.id AND file.state='pending' UNION ALL "
                "SELECT 1 FROM contract_signback_purge_extra_files AS file "
                "WHERE file.rematch_event_id=event.id AND file.state='pending') AS cleanup_pending,EXISTS ("
                "SELECT 1 FROM contract_signback_purge_files AS file "
                "WHERE file.rematch_event_id=event.id AND file.state='failed' UNION ALL "
                "SELECT 1 FROM contract_signback_purge_extra_files AS file "
                "WHERE file.rematch_event_id=event.id AND file.state='failed') AS cleanup_failed "
                "FROM order_lifecycle_state_events AS event WHERE event.case_no=%s "
                "AND event.trigger_event='service_before_rematch_started' AND event.idempotency_key=%s"
                + (" FOR UPDATE" if lock else ""),
                (case_no, key.value),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        snapshot = row["facts_snapshot"]
        if isinstance(snapshot, (bytes, str)):
            snapshot = json.loads(snapshot)
        return RematchReceipt(
            case_no, key, int(row["id"]), PreviewFingerprint(snapshot["command_fingerprint"]),
            "failed" if row["cleanup_failed"] else "pending" if row["cleanup_pending"] else "complete",
        )

    def persist(
        self,
        command: RematchApply,
        state: RematchOrdersState,
        command_fingerprint: PreviewFingerprint,
        business_date: date,
    ) -> RematchReceipt:
        signing = self._signbacks.preview(command.case_no, for_update=True)
        if command.require_unsigned:
            self._require_unsigned_signing_scope(signing)
        if signing.scope != state.signing_scope or signing.signed_count != state.signed_document_count:
            raise ServiceBeforeRematchError("service_before_rematch_stale")
        with self._connection.cursor() as cursor:
            if command.require_unsigned:
                self._require_unsigned_recommendation(cursor, command.case_no, lock=True)
            scheduling = load_service_before_rematch_scheduling_state(cursor, command.case_no, lock=True)
            if scheduling.fingerprint_scope != state.scheduling_scope:
                raise ServiceBeforeRematchError("service_before_rematch_stale")
            pending_payroll_assignments = load_pending_rematch_assignment_ids(cursor, command.case_no)
            result = apply_service_before_rematch_scheduling(
                cursor, case_no=command.case_no, actor=command.actor, idempotency_key=command.idempotency_key,
                correlation_id=command.correlation_id, expected_order_version=state.order_version,
                expected_scheduling=scheduling, preview_fingerprint=command.preview_fingerprint,
                command_fingerprint=command_fingerprint,
            )
            cursor.execute(
                "INSERT INTO order_lifecycle_state_events "
                "(case_no,trigger_event,before_status,after_status,actor,business_date,"
                "expected_version,idempotency_key,facts_snapshot) "
                "VALUES (%s,'service_before_rematch_started',%s,%s,%s,%s,%s,%s,%s)",
                (
                    command.case_no, state.order_status.value, state.order_status.value,
                    command.actor.actor_id, business_date, state.order_version, command.idempotency_key.value,
                    json.dumps({
                        "command_fingerprint": command_fingerprint.value,
                        "scheduling_generation_id": result.generation_id,
                        "scheduling_version": result.scheduling_version,
                        "matching_plan_id_floor": scheduling.plan_id_floor,
                        "signed_document_count": state.signed_document_count,
                        **({"require_unsigned": True} if command.require_unsigned else {}),
                    }),
                ),
            )
            event_id = int(cursor.lastrowid)
            close_service_before_rematch_payroll(
                cursor, case_no=command.case_no, retired_assignment_ids=pending_payroll_assignments,
                actor=command.actor, idempotency_key=command.idempotency_key,
                correlation_id=command.correlation_id, source_event_id=event_id,
            )
        if command.require_unsigned:
            # This confirmation promises only recommendation retirement.
            # No purge is permitted in this mode, even for an empty file set.
            signed_count = 0
        else:
            purged = self._signbacks.purge_for_rematch(command.case_no, event_id, expected=signing)
            signed_count = purged.signed_count
        if signed_count != state.signed_document_count:
            raise ServiceBeforeRematchError("service_before_rematch_stale")
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET actual_start_date=NULL,actual_end_date=NULL,contract_identity=NULL,"
                "lifecycle_version=lifecycle_version+1 WHERE case_no=%s AND lifecycle_version=%s AND status=%s",
                (command.case_no, state.order_version, state.order_status.value),
            )
            if cursor.rowcount != 1:
                raise ServiceBeforeRematchError("service_before_rematch_stale")
        return RematchReceipt(
            command.case_no, command.idempotency_key, event_id, command_fingerprint,
            "pending" if signed_count else "complete",
        )

    def pending_signback_cleanups(self) -> tuple[int, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT file.rematch_event_id FROM ("
                "SELECT rematch_event_id FROM contract_signback_purge_files WHERE state='pending' "
                "UNION SELECT rematch_event_id FROM contract_signback_purge_extra_files WHERE state='pending'"
                ") AS file "
                "JOIN contract_signback_purge_operations AS operation ON operation.rematch_event_id=file.rematch_event_id "
                "WHERE operation.sealed_at_utc IS NOT NULL "
                "ORDER BY file.rematch_event_id LIMIT 20"
            )
            return tuple(int(row["rematch_event_id"]) for row in cursor.fetchall())

    def cleanup_signbacks(
        self, event_id: int, storage: FileSystemControlledFileStorage, *,
        legacy_archive: FileSystemContractDocumentArchive | None = None,
    ) -> int:
        """Process committed items one at a time. An interrupted item remains eligible for replay."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT file_id,0 AS is_extra FROM contract_signback_purge_files "
                "WHERE rematch_event_id=%s AND state<>'removed' UNION ALL "
                "SELECT file_id,1 AS is_extra FROM contract_signback_purge_extra_files "
                "WHERE rematch_event_id=%s AND state<>'removed' ORDER BY file_id",
                (event_id, event_id),
            )
            files = cursor.fetchall()
        removed = 0
        for file in files:
            file_id = str(file["file_id"])
            extra = bool(file["is_extra"])
            table = "contract_signback_purge_extra_files" if extra else "contract_signback_purge_files"
            with MySqlUnitOfWork(self._connection) as transaction, self._connection.cursor() as cursor:
                extra_fields = "file.source_kind,file.storage_object_id," if extra else ""
                cursor.execute(
                    f"SELECT {extra_fields}operation.case_no,file.staging_id,file.staging_locator,file.object_key,"
                    f"file.storage_locator,file.size_bytes,file.content_sha256 FROM {table} AS file "
                    "JOIN contract_signback_purge_operations AS operation ON operation.rematch_event_id=file.rematch_event_id "
                    "WHERE file.rematch_event_id=%s AND file.file_id=%s AND file.state<>'removed' "
                    "AND operation.sealed_at_utc IS NOT NULL FOR UPDATE",
                    (event_id, file_id),
                )
                row = cursor.fetchone()
                if row is None:
                    continue
                try:
                    if extra and row["source_kind"] == "legacy_return":
                        _purge_legacy_signback_file(cursor, row, legacy_archive)
                    else:
                        _purge_controlled_signback_file(cursor, file_id, row, storage)
                except ControlledFileStorageError as error:
                    if error.retryable:
                        continue
                    state, reason = "failed", error.code
                except OSError:
                    continue
                except ValueError:
                    state, reason = "failed", "controlled_file_signback_purge_invalid"
                else:
                    state, reason = "removed", "controlled_file_signback_purged"
                cursor.execute(
                    f"UPDATE {table} SET state=%s,outcome_code=%s,finished_at_utc=UTC_TIMESTAMP(6) "
                    "WHERE rematch_event_id=%s AND file_id=%s",
                    (state, reason, event_id, file_id),
                )
                transaction.commit()
                removed += state == "removed"
        return removed


def _purge_controlled_signback_file(cursor, file_id, file, storage):
    cursor.execute(
        "SELECT obj.id FROM controlled_file_objects AS obj "
        "JOIN controlled_file_staging_objects AS staging ON staging.id=obj.source_staging_id "
        "WHERE obj.opaque_object_id=%s AND obj.owner_type='contract_signing' "
        "AND obj.purpose='final_signed_contract' AND BINARY obj.subject_reference=BINARY %s "
        "AND BINARY obj.object_key=BINARY %s AND BINARY obj.storage_locator=BINARY %s "
        "AND obj.size_bytes=%s AND BINARY obj.content_sha256=BINARY %s "
        "AND staging.staging_id=%s AND BINARY staging.storage_locator=BINARY %s FOR UPDATE",
        (file_id, file["case_no"], file["object_key"], file["storage_locator"], file["size_bytes"],
         file["content_sha256"], file["staging_id"], file["staging_locator"]),
    )
    obj = cursor.fetchone()
    if obj is None or ("storage_object_id" in file and obj["id"] != file["storage_object_id"]):
        raise ControlledFileStorageError(
            "controlled_file_signback_scope_changed", "原簽回檔案識別已變更", retryable=False,
        )
    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM controlled_file_references ref WHERE ref.controlled_file_object_id=%s) "
        "OR EXISTS (SELECT 1 FROM contract_final_document_versions doc WHERE doc.controlled_file_object_id=%s) "
        "OR EXISTS (SELECT 1 FROM contract_signing_command_receipts receipt "
        "WHERE receipt.command_kind='archive_signed_contract' AND JSON_CONTAINS("
        "JSON_EXTRACT(receipt.result_snapshot,'$.files'),JSON_OBJECT('file_id',%s))) "
        "OR EXISTS (SELECT 1 FROM contract_external_signing_receipts receipt "
        "WHERE receipt.command_type='apply_final_signed_contract' "
        "AND (JSON_UNQUOTE(JSON_EXTRACT(receipt.result_snapshot,'$.document.file_id'))=%s "
        "OR JSON_CONTAINS(JSON_EXTRACT(receipt.result_snapshot,'$.documents'),"
        "JSON_OBJECT('controlled_file_id',%s)))) AS referenced",
        (obj["id"], obj["id"], file_id, file_id, file_id),
    )
    _require_unreferenced(cursor)
    storage.purge_committed_signback(
        staging_id=str(file["staging_id"]), storage_locator=str(file["storage_locator"]),
        expected_size=int(file["size_bytes"]), expected_sha256=str(file["content_sha256"]),
    )


def _purge_legacy_signback_file(cursor, file, archive):
    if archive is None:
        raise ControlledFileStorageError(
            "legacy_signback_storage_unavailable", "原簽回檔案儲存位置尚未設定", retryable=True,
        )
    asset_id = file["storage_object_id"]
    cursor.execute(
        "SELECT id FROM media_assets WHERE id=%s AND category='contract' "
        "AND owner_type='contract_signing' AND BINARY owner_id=BINARY %s AND storage_provider='local' "
        "AND BINARY storage_key=BINARY %s AND file_size=%s AND BINARY sha256=BINARY %s FOR UPDATE",
        (asset_id, file["case_no"], file["storage_locator"], file["size_bytes"], file["content_sha256"]),
    )
    if cursor.fetchone() is None:
        raise ControlledFileStorageError(
            "legacy_signback_scope_changed", "原簽回檔案識別已變更", retryable=False,
        )
    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM contract_document_versions doc WHERE doc.media_asset_id=%s) "
        "OR EXISTS (SELECT 1 FROM line_rich_menu_publications publication WHERE publication.image_asset_id=%s) "
        "OR EXISTS (SELECT 1 FROM line_media_records record WHERE record.legacy_media_asset_id=%s) AS referenced",
        (asset_id, asset_id, asset_id),
    )
    _require_unreferenced(cursor)
    archive.purge_committed_signback(
        storage_key=str(file["storage_locator"]), expected_size=int(file["size_bytes"]),
        expected_sha256=str(file["content_sha256"]),
    )
    cursor.execute("DELETE FROM media_assets WHERE id=%s", (asset_id,))


def _require_unreferenced(cursor) -> None:
    if cursor.fetchone()["referenced"]:
        raise ControlledFileStorageError(
            "controlled_file_signback_still_referenced", "原簽回檔案仍被有效紀錄引用", retryable=False,
        )
