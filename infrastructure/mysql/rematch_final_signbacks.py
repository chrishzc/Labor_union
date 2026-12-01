"""Read the original final-signing receipt and its exact file membership."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from domains.contract_signing.external_signing import SignedContractDocumentTarget
from subsystems.contract_signing.final_document_workflow import (
    SignedContractDocumentReadback,
    signed_contract_object_key,
)


class FinalSignbackConflict(ValueError):
    """A final signing document and its file membership could not be reconciled."""


@dataclass(frozen=True)
class FinalSignbackFile:
    file_id: str
    object_id: int
    object_key: str
    storage_locator: str
    staging_id: str
    staging_locator: str
    size_bytes: int
    content_sha256: str


@dataclass(frozen=True)
class FinalSignback:
    document_id: int
    receipt_id: int
    files: tuple[FinalSignbackFile, ...]


def load_final_signback(
    cursor: Any, case_no: str, *, session_id: int | None, for_update: bool,
) -> FinalSignback | None:
    if session_id is None:
        return None
    lock = " FOR UPDATE" if for_update else ""
    cursor.execute(
        "SELECT document.id,document.case_no,document.final_document_id,document.controlled_file_object_id,"
        "document.contract_identity,document.version_number,document.content_type,document.size_bytes,document.content_sha256,"
        "session.external_signing_session_id,session.case_no AS session_case_no,session.session_state "
        "FROM contract_final_document_versions document "
        "JOIN contract_external_signing_sessions session ON session.id=document.external_signing_session_id "
        "WHERE document.external_signing_session_id=%s" + lock, (session_id,),
    )
    document = _unique_row(cursor)
    if document is None:
        return None
    cursor.execute(
        "SELECT id,receipt_id,external_signing_session_id,result_snapshot FROM contract_external_signing_receipts "
        "WHERE final_document_version_id=%s AND command_type='apply_final_signed_contract'" + lock, (document["id"],),
    )
    receipt = _unique_row(cursor)
    external_session_id = document["external_signing_session_id"]
    if (document["case_no"] != case_no or document["session_case_no"] != case_no
            or document["session_state"] != "completed" or receipt is None
            or receipt["external_signing_session_id"] != session_id):
        raise FinalSignbackConflict("contract_signback_final_document_scope_mismatch")

    try:
        snapshot = receipt["result_snapshot"]
        if isinstance(snapshot, (str, bytes)):
            snapshot = json.loads(snapshot)
        primary = snapshot["document"]
        primary_filename = primary["filename"]
        if (snapshot["session_id"] != external_session_id or snapshot["receipt_id"] != receipt["receipt_id"]
                or snapshot["contract_identity"] != document["contract_identity"] or primary["case_no"] != case_no
                or primary["final_document_id"] != document["final_document_id"]
                or primary["version"] != document["version_number"]
                or primary["size_bytes"] != document["size_bytes"]
                or not isinstance(primary_filename, str) or not primary_filename.strip()
                or primary["mime_type"] != document["content_type"]):
            raise ValueError("final signing receipt does not match its document")
        primary_file_id = primary["file_id"]
        members = _receipt_members(snapshot, primary_file_id, external_session_id)
    except (TypeError, KeyError, ValueError) as error:
        raise FinalSignbackConflict("contract_signback_final_receipt_invalid") from error

    files = []
    for file_id, (object_key, filename, size_bytes, version) in sorted(members.items()):
        cursor.execute(
            "SELECT object.id,object.opaque_object_id,object.subject_reference,object.object_key,object.filename,"
            "object.storage_locator,object.size_bytes,object.content_sha256,object.version_number,"
            "staging.staging_id,staging.storage_locator AS staging_locator "
            "FROM controlled_file_objects object "
            "JOIN controlled_file_staging_objects staging ON staging.id=object.source_staging_id "
            "AND BINARY staging.subject_reference=BINARY object.subject_reference "
            "AND BINARY staging.object_key=BINARY object.object_key "
            "AND staging.owner_type=object.owner_type AND staging.purpose=object.purpose "
            "AND staging.content_sha256=object.content_sha256 AND staging.size_bytes=object.size_bytes "
            "AND staging.content_type=object.content_type "
            "WHERE object.opaque_object_id=%s AND object.owner_type='contract_signing' "
            "AND object.purpose='final_signed_contract' AND object.content_type='application/pdf'" + lock, (file_id,),
        )
        row = _unique_row(cursor)
        if (row is None or row["opaque_object_id"] != file_id or row["subject_reference"] != case_no
                or row["object_key"] != object_key or row["filename"] != filename or row["size_bytes"] != size_bytes
                or (version is not None and row["version_number"] != version)
                or not _valid_file_storage(row)):
            raise FinalSignbackConflict("contract_signback_final_file_scope_mismatch")
        if file_id == primary_file_id and (
            row["id"] != document["controlled_file_object_id"] or row["content_sha256"] != document["content_sha256"]
            or row["size_bytes"] != document["size_bytes"] or row["filename"] != primary_filename
        ):
            raise FinalSignbackConflict("contract_signback_final_primary_file_mismatch")
        files.append(FinalSignbackFile(
            file_id, row["id"], object_key, row["storage_locator"], row["staging_id"], row["staging_locator"],
            size_bytes, row["content_sha256"],
        ))
    return FinalSignback(document["id"], receipt["id"], tuple(files))


def _receipt_members(snapshot, primary_file_id, session_id):
    primary = snapshot["document"]
    if not isinstance(primary_file_id, str) or re.fullmatch(r"cf_[0-9a-f]{32}", primary_file_id) is None:
        raise ValueError("invalid final signing primary file ID")
    if "documents" not in snapshot:
        return {primary_file_id: ("final-signed-contract", primary["filename"], primary["size_bytes"], None)}
    members = snapshot["documents"]
    if not isinstance(members, list):
        raise ValueError("invalid final signing receipt members")
    files = {}
    targets = set()
    for row in members:
        target = SignedContractDocumentTarget(row["scope"], row["matching_segment_id"], row["document_version_id"])
        member = SignedContractDocumentReadback(
            target, row["controlled_file_id"], row["version_number"], row["filename"], row["mime_type"], row["size_bytes"],
        )
        if (member.file_id in files or target.key in targets
                or re.fullmatch(r"cf_[0-9a-f]{32}", member.file_id) is None):
            raise ValueError("duplicate or invalid final signing receipt member")
        files[member.file_id] = (
            signed_contract_object_key(session_id, target), member.filename, member.size_bytes, member.version,
        )
        targets.add(target.key)
    if primary_file_id not in files or "client" not in targets:
        raise ValueError("final signing receipt omits the primary or client file")
    return files


def _valid_file_storage(row) -> bool:
    return (
        isinstance(row["content_sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", row["content_sha256"]) is not None
        and isinstance(row["staging_id"], str) and re.fullmatch(r"cfs_[0-9a-f]{32}", row["staging_id"]) is not None
        and isinstance(row["storage_locator"], str) and bool(row["storage_locator"].strip())
        and isinstance(row["staging_locator"], str) and bool(row["staging_locator"].strip())
    )


def _unique_row(cursor):
    row = cursor.fetchone()
    if row is not None and cursor.fetchone() is not None:
        raise FinalSignbackConflict("contract_signback_final_scope_ambiguous")
    return row
