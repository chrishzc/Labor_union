"""Withdraw original signback in the caller's confirmed rematch transaction."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

from infrastructure.mysql.nas_mutations import (
    CONTRACT_SIGNBACK_DELETE_ROWS,
    CONTRACT_SIGNBACK_PURGE_PROCEDURE,
    call_mutation,
)
from infrastructure.mysql.rematch_final_signbacks import FinalSignback, FinalSignbackConflict, load_final_signback
from infrastructure.mysql.rematch_legacy_signbacks import LegacySignback, LegacySignbackConflict, load_legacy_signbacks, withdraw_legacy_signback


class ContractSignbackPurgeConflict(ValueError):
    """The original signing rows disagree with the rematch scope."""


@dataclass(frozen=True)
class SignbackFile:
    file_id: str
    object_key: str
    storage_locator: str
    staging_id: str
    staging_locator: str
    size_bytes: int
    content_sha256: str


@dataclass(frozen=True)
class ContractSignbackPurgePreview:
    scope: tuple[tuple[str, int | str], ...]
    signed_count: int


@dataclass(frozen=True)
class ContractSignbackPurgeResult:
    signed_count: int


@dataclass(frozen=True)
class _Scope:
    contract_identity: str | None
    archive_receipt_id: int | None
    archive_receipt_key: str | None
    completion_id: int | None
    completion_lifecycle_id: int | None
    completion_receipt_id: int | None
    completion_outbox_id: int | None
    session_id: int | None
    session_version: int | None
    commitment_id: int | None
    files: tuple[SignbackFile, ...]
    matching_plan_id: int | None
    legacy: tuple[LegacySignback, ...]
    final: FinalSignback | None

    def preview(self) -> ContractSignbackPurgePreview:
        identities = tuple((name, value) for name, value in (
            ("contract_identity", self.contract_identity), ("archive", self.archive_receipt_id),
            ("completion", self.completion_id),
            ("completion_lifecycle", self.completion_lifecycle_id),
            ("completion_receipt", self.completion_receipt_id),
            ("completion_outbox", self.completion_outbox_id),
            ("session", self.session_id), ("session_version", self.session_version),
            ("commitment", self.commitment_id),
            ("matching_plan", self.matching_plan_id),
        ) if value is not None)
        members = tuple(("legacy_file", f"{doc.document_id}:{doc.asset_id}:{doc.content_sha256}") for doc in self.legacy)
        if self.final is not None:
            members += (("final_document", self.final.document_id), ("final_receipt", self.final.receipt_id))
            members += tuple(("final_file", f"{file.file_id}:{file.content_sha256}") for file in self.final.files)
        return ContractSignbackPurgePreview(identities + members, self.signed_count)

    @property
    def signed_count(self) -> int:
        return len(self.files) + len(self.legacy) + (0 if self.final is None else len(self.final.files))


class MySqlContractSignbackPurgeRepository:
    """Borrow the Orders connection. The rematch command owns commit and rollback."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def preview(self, case_no: str, *, for_update: bool = False) -> ContractSignbackPurgePreview:
        with self._connection.cursor() as cursor:
            return _load_scope(cursor, case_no, for_update=for_update).preview()

    def purge_for_rematch(
        self, case_no: str, event_id: int, *, expected: ContractSignbackPurgePreview,
    ) -> ContractSignbackPurgeResult:
        with self._connection.cursor() as cursor:
            order = _one(cursor, "SELECT lifecycle_version, status FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
            event = _one(cursor, "SELECT actor, expected_version, before_status, after_status "
                         "FROM order_lifecycle_state_events WHERE id=%s AND case_no=%s "
                         "AND trigger_event='service_before_rematch_started' FOR UPDATE", (event_id, case_no))
            if (order is None or event is None or order["lifecycle_version"] != event["expected_version"]
                    or order["status"] not in {"待補件", "洽談中", "訂單成立"}
                    or event["before_status"] != order["status"] or event["after_status"] != order["status"]):
                raise ContractSignbackPurgeConflict("contract_signback_rematch_scope_invalid")
            prior_commitment = dict(expected.scope).get("commitment")
            old_plan = dict(expected.scope).get("matching_plan")
            scope = _load_scope(
                cursor, case_no, for_update=True,
                prior_commitment_id=prior_commitment if isinstance(prior_commitment, int) else None,
                prior_plan_id=old_plan if isinstance(old_plan, int) else None,
            )
            if scope.preview() != expected:
                raise ContractSignbackPurgeConflict("contract_signback_purge_scope_changed")
            cursor.execute(
                "INSERT INTO contract_signback_purge_operations "
                "(rematch_event_id,case_no,connection_id,archive_receipt_id,archive_receipt_key,"
                "completion_id,completion_lifecycle_id,completion_receipt_id,completion_outbox_id,file_count) "
                "VALUES (%s,%s,CONNECTION_ID(),%s,%s,%s,%s,%s,%s,%s)",
                (event_id, case_no, scope.archive_receipt_id, scope.archive_receipt_key,
                 scope.completion_id, scope.completion_lifecycle_id, scope.completion_receipt_id,
                 scope.completion_outbox_id, len(scope.files)),
            )
            for file in scope.files:
                cursor.execute(
                    "INSERT INTO contract_signback_purge_files "
                    "(rematch_event_id,file_id,object_key,storage_locator,staging_id,staging_locator,size_bytes,content_sha256) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (event_id, file.file_id, file.object_key, file.storage_locator, file.staging_id, file.staging_locator,
                     file.size_bytes, file.content_sha256),
                )
            _queue_existing_signbacks(cursor, scope, event_id)
            cursor.execute("SET @contract_signback_purge_event=%s", (event_id,))
            try:
                _withdraw_signing(cursor, scope, case_no, event_id, str(event["actor"]))
                cursor.execute(
                    "UPDATE contract_signback_purge_operations SET sealed_at_utc=UTC_TIMESTAMP(6) "
                    "WHERE rematch_event_id=%s AND case_no=%s AND sealed_at_utc IS NULL", (event_id, case_no),
                )
                if cursor.rowcount != 1:
                    raise ContractSignbackPurgeConflict("contract_signback_purge_scope_changed")
            finally:
                cursor.execute("SET @contract_signback_purge_event=NULL")
        return ContractSignbackPurgeResult(scope.signed_count)


def _load_scope(cursor, case_no: str, *, for_update: bool, prior_commitment_id: int | None = None,
                prior_plan_id: int | None = None) -> _Scope:
    lock = " FOR UPDATE" if for_update else ""
    order = _one(cursor, "SELECT contract_identity FROM orders WHERE case_no=%s" + lock, (case_no,))
    if order is None:
        raise ContractSignbackPurgeConflict("contract_signback_rematch_scope_invalid")
    archive = _one(cursor, "SELECT id,idempotency_key,result_snapshot FROM contract_signing_command_receipts "
                   "WHERE case_no=%s AND command_kind='archive_signed_contract'" + lock, (case_no,))
    flow = _one(cursor, "SELECT id,idempotency_key FROM order_contract_flow_events "
                "WHERE case_no=%s AND event_type='contract_completed'" + lock, (case_no,))
    lifecycle_id = receipt_id = outbox_id = None
    if flow is not None:
        key = flow["idempotency_key"]
        lifecycle = _one(cursor, "SELECT id FROM order_lifecycle_state_events WHERE case_no=%s "
                         "AND trigger_event='contract_completed' AND idempotency_key=%s" + lock, (case_no, key))
        lifecycle_id = _id(lifecycle)
        receipt = _one(cursor, "SELECT id,lifecycle_event_id FROM order_contract_completion_apply_receipts "
                       "WHERE case_no=%s AND contract_event_id=%s" + lock, (case_no, flow["id"]))
        if receipt is not None and receipt["lifecycle_event_id"] != lifecycle_id:
            raise ContractSignbackPurgeConflict("contract_signback_completion_receipt_mismatch")
        receipt_id = _id(receipt)
        if lifecycle_id is not None:
            outbox = _one(cursor, "SELECT id,intent_type,intent_key FROM orders_domain_outbox WHERE case_no=%s "
                          "AND lifecycle_event_id=%s" + lock, (case_no, lifecycle_id))
            if outbox is not None and (outbox["intent_type"] != "lifecycle_projection_changed"
                                       or outbox["intent_key"] != f"contract-completed:{key}"):
                raise ContractSignbackPurgeConflict("contract_signback_completion_outbox_mismatch")
            outbox_id = _id(outbox)
    session = _one(cursor, "SELECT id,aggregate_version,matching_plan_id FROM contract_external_signing_sessions "
                   "WHERE active_case_key=%s" + lock, (case_no,))
    plan = _one(cursor, "SELECT id FROM caregiver_matching_plans WHERE case_no=%s "
                "AND (is_active=1 OR id=%s) ORDER BY is_active DESC,id DESC LIMIT 1" + lock,
                (case_no, prior_plan_id))
    if plan is None and session is None:
        plan = _one(cursor, "SELECT id FROM caregiver_matching_plans WHERE case_no=%s ORDER BY id DESC LIMIT 1" + lock,
                    (case_no,))
    plan_id = _id(plan)
    plan_ids = tuple(sorted({value for value in (plan_id, None if session is None else int(session["matching_plan_id"]))
                             if value is not None}))
    commitment = _one(cursor, "SELECT commitment.id FROM precontract_service_commitments commitment "
                      "JOIN caregiver_matching_plans plan ON plan.id=commitment.matching_plan_id "
                      "LEFT JOIN precontract_service_commitment_events terminal ON terminal.commitment_id=commitment.id "
                      "WHERE commitment.case_no=%s AND terminal.id IS NULL "
                      "AND (plan.is_active=1 OR plan.id=%s OR commitment.id=%s)" + lock,
                      (case_no, None if session is None else session["matching_plan_id"], prior_commitment_id))
    files = () if archive is None else _archive_files(cursor, case_no, archive["result_snapshot"], lock)
    try:
        legacy = load_legacy_signbacks(cursor, case_no, plan_ids, for_update=for_update)
        final = load_final_signback(cursor, case_no, session_id=_id(session), for_update=for_update)
    except (LegacySignbackConflict, FinalSignbackConflict) as error:
        raise ContractSignbackPurgeConflict(str(error)) from error
    cursor.execute(
        "SELECT obj.opaque_object_id FROM controlled_file_objects obj "
        "WHERE obj.owner_type='contract_signing' AND obj.subject_reference=%s AND obj.purpose='final_signed_contract' "
        "AND LEFT(obj.object_key,15)='signed-archive:' "
        "AND NOT EXISTS (SELECT 1 FROM contract_signback_purge_files withdrawn WHERE withdrawn.file_id=obj.opaque_object_id)"
        + lock, (case_no,),
    )
    if {row["opaque_object_id"] for row in cursor.fetchall()} != {file.file_id for file in files}:
        raise ContractSignbackPurgeConflict("contract_signback_archive_file_scope_mismatch")
    return _Scope(order["contract_identity"], _id(archive),
                  None if archive is None else str(archive["idempotency_key"]), _id(flow),
                  lifecycle_id, receipt_id, outbox_id, _id(session),
                  None if session is None else int(session["aggregate_version"]), _id(commitment), files,
                  plan_id, legacy, final)


def _queue_existing_signbacks(cursor, scope: _Scope, event_id: int) -> None:
    insert = (
        "INSERT INTO contract_signback_purge_extra_files "
        "(rematch_event_id,source_kind,source_document_id,storage_object_id,file_id,object_key,storage_locator,"
        "staging_id,staging_locator,size_bytes,content_sha256,legacy_receipt_keys) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
    )
    for file in scope.legacy:
        cursor.execute(insert, (
            event_id, "legacy_return", file.document_id, file.asset_id, f"legacy:{file.document_id}",
            file.storage_key, file.storage_key, None, None, file.size_bytes, file.content_sha256,
            json.dumps(file.receipt_keys),
        ))
    if scope.final is not None:
        for file in scope.final.files:
            cursor.execute(insert, (
                event_id, "final_document", scope.final.document_id, file.object_id, file.file_id, file.object_key,
                file.storage_locator, file.staging_id, file.staging_locator, file.size_bytes, file.content_sha256, "[]",
            ))


def _archive_files(cursor, case_no: str, snapshot: Any, lock: str) -> tuple[SignbackFile, ...]:
    try:
        snapshot = json.loads(snapshot) if isinstance(snapshot, (str, bytes)) else snapshot
    except (ValueError, UnicodeError) as exc:
        raise ContractSignbackPurgeConflict("contract_signback_archive_invalid") from exc
    members = snapshot.get("files") if isinstance(snapshot, dict) else None
    if not isinstance(members, list) or not members:
        raise ContractSignbackPurgeConflict("contract_signback_archive_invalid")
    files = []
    seen = set()
    targets = set()
    for member in members:
        target = member.get("target") if isinstance(member, dict) else None
        file_id = member.get("file_id") if isinstance(member, dict) else None
        if (not isinstance(target, str) or not re.fullmatch(r"client|staff:[1-9][0-9]*", target)
                or not isinstance(file_id, str) or file_id in seen or target in targets):
            raise ContractSignbackPurgeConflict("contract_signback_archive_invalid")
        row = _one(cursor, "SELECT obj.storage_locator,staging.staging_id,staging.storage_locator AS staging_locator,"
                   "obj.size_bytes,obj.content_sha256 FROM controlled_file_objects obj "
                   "JOIN controlled_file_staging_objects staging ON staging.id=obj.source_staging_id "
                   "WHERE obj.opaque_object_id=%s AND obj.owner_type='contract_signing' "
                   "AND obj.purpose='final_signed_contract' AND obj.subject_reference=%s AND obj.object_key=%s" + lock,
                   (file_id, case_no, f"signed-archive:{target}"))
        if row is None:
            raise ContractSignbackPurgeConflict("contract_signback_archive_file_scope_mismatch")
        seen.add(file_id)
        targets.add(target)
        files.append(SignbackFile(file_id, f"signed-archive:{target}", str(row["storage_locator"]),
                                  str(row["staging_id"]), str(row["staging_locator"]),
                                  int(row["size_bytes"]), str(row["content_sha256"])))
    if "client" not in targets:
        raise ContractSignbackPurgeConflict("contract_signback_archive_invalid")
    return tuple(files)


def _withdraw_signing(cursor, scope: _Scope, case_no: str, event_id: int, actor: str) -> None:
    if scope.final is not None:
        cursor.execute("DELETE FROM contract_external_signing_receipts WHERE id=%s AND final_document_version_id=%s",
                       (scope.final.receipt_id, scope.final.document_id))
        if cursor.rowcount != 1:
            raise ContractSignbackPurgeConflict("contract_signback_final_scope_changed")
        cursor.execute("DELETE FROM contract_final_document_versions WHERE id=%s AND case_no=%s",
                       (scope.final.document_id, case_no))
        if cursor.rowcount != 1:
            raise ContractSignbackPurgeConflict("contract_signback_final_scope_changed")
    for document in scope.legacy:
        withdraw_legacy_signback(cursor, case_no, document.document_id)
    if os.getenv("DEPLOYMENT_PROFILE") == "nas":
        call_mutation(cursor, CONTRACT_SIGNBACK_PURGE_PROCEDURE, case_no, event_id)
    else:
        for table, column in CONTRACT_SIGNBACK_DELETE_ROWS:
            row_id = getattr(scope, column)
            if row_id is not None:
                cursor.execute(f"DELETE FROM {table} WHERE id=%s AND case_no=%s", (row_id, case_no))
                if cursor.rowcount != 1:
                    raise ContractSignbackPurgeConflict("contract_signback_purge_scope_changed")
    if scope.session_id is not None:
        cursor.execute("UPDATE contract_external_signing_sessions SET session_state='superseded',"
                       "aggregate_version=aggregate_version+1 WHERE id=%s AND case_no=%s AND aggregate_version=%s",
                       (scope.session_id, case_no, scope.session_version))
        if cursor.rowcount != 1:
            raise ContractSignbackPurgeConflict("contract_signback_purge_scope_changed")
    if scope.commitment_id is not None:
        cursor.execute("INSERT INTO precontract_service_commitment_events "
                       "(commitment_id,event_type,event_key,actor,payload) VALUES (%s,'cancelled',%s,%s,%s)",
                       (scope.commitment_id, f"signback-rematch:{event_id}", actor,
                        json.dumps({"rematch_event_id": event_id})))
    cursor.execute("UPDATE orders SET contract_identity=NULL WHERE case_no=%s AND contract_identity IS NOT NULL", (case_no,))


def _one(cursor, sql: str, params: tuple[Any, ...]):
    cursor.execute(sql, params)
    row = cursor.fetchone()
    if row is not None and cursor.fetchone() is not None:
        raise ContractSignbackPurgeConflict("contract_signback_purge_scope_ambiguous")
    return row


def _id(row) -> int | None:
    return None if row is None else int(row["id"])
