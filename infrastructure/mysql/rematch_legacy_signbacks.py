"""Identify legacy returned workbooks and remove only their signing relationships."""

import re
from dataclasses import dataclass


class LegacySignbackConflict(ValueError):
    """A legacy signing row cannot be tied to the same case and stored workbook."""


@dataclass(frozen=True)
class LegacySignback:
    document_id: int
    asset_id: int
    storage_key: str
    size_bytes: int
    content_sha256: str
    receipt_keys: tuple[str, ...]


def load_legacy_signbacks(cursor, case_no: str, plan_ids: tuple[int, ...], *, for_update: bool) -> tuple[LegacySignback, ...]:
    if not plan_ids:
        return ()
    lock = " FOR UPDATE" if for_update else ""
    placeholders = ",".join(["%s"] * len(plan_ids))
    cursor.execute(
        "SELECT doc.id,doc.media_asset_id,doc.document_scope,doc.matching_segment_id,"
        "asset.category,asset.owner_type,asset.owner_id,asset.storage_provider,"
        "asset.storage_key,asset.file_size,asset.sha256 FROM contract_document_versions doc "
        "JOIN media_assets asset ON asset.id=doc.media_asset_id "
        "WHERE doc.case_no=%s AND doc.document_role='signed_return' "
        f"AND doc.matching_plan_id IN ({placeholders}) ORDER BY doc.id DESC" + lock,
        (case_no, *plan_ids),
    )
    documents = cursor.fetchall()
    result = []
    for doc in documents:
        document_id = int(doc["id"])
        cursor.execute(
            "SELECT receipt.idempotency_key,receipt.command_kind FROM contract_signing_command_receipts receipt "
            "LEFT JOIN contract_signing_events event ON event.id=receipt.signing_event_id AND event.event_type='signed_received' "
            "WHERE receipt.case_no=%s AND (receipt.document_version_id=%s "
            "OR (event.case_no=receipt.case_no AND event.document_version_id=%s)) ORDER BY receipt.id" + lock,
            (case_no, document_id, document_id),
        )
        receipts = cursor.fetchall()
        key = str(doc["storage_key"])
        scope = "client" if doc["document_scope"] == "client_contract" else f"staff/{doc['matching_segment_id']}"
        permitted_keys = {
            f"{case_no}/{scope}/{row['idempotency_key']}"
            + ("-manual-signed.xlsx" if row["command_kind"].startswith("record_manual_") else "-signed.xlsx")
            for row in receipts
        }
        if (doc["category"] != "contract" or doc["owner_type"] != "contract_signing"
                or doc["owner_id"] != case_no or doc["storage_provider"] != "local"
                or key not in permitted_keys or int(doc["file_size"]) <= 0
                or not re.fullmatch(r"[0-9a-f]{64}", str(doc["sha256"]))):
            raise LegacySignbackConflict("contract_signback_legacy_file_scope_mismatch")
        result.append(LegacySignback(
            document_id, int(doc["media_asset_id"]), key, int(doc["file_size"]),
            str(doc["sha256"]), tuple(str(row["idempotency_key"]) for row in receipts),
        ))
    return tuple(result)


def withdraw_legacy_signback(cursor, case_no: str, document_id: int) -> None:
    """Remove receipt and event children before the original signed document."""
    cursor.execute(
        "DELETE receipt FROM contract_external_signing_receipts receipt "
        "JOIN contract_external_completion_reports report ON report.id=receipt.completion_report_id "
        "WHERE report.case_no=%s AND report.document_version_id=%s", (case_no, document_id),
    )
    cursor.execute(
        "DELETE task FROM contract_final_pdf_recovery_tasks task "
        "JOIN contract_external_completion_reports report "
        "ON report.id=task.client_report_id "
        "WHERE report.case_no=%s AND report.document_version_id=%s", (case_no, document_id),
    )
    cursor.execute(
        "DELETE FROM contract_external_completion_reports WHERE case_no=%s AND document_version_id=%s",
        (case_no, document_id),
    )
    cursor.execute(
        "DELETE outbox FROM contract_signing_outbox outbox "
        "JOIN contract_signing_events event ON event.id=outbox.signing_event_id "
        "WHERE outbox.case_no=%s AND event.case_no=outbox.case_no AND event.document_version_id=%s",
        (case_no, document_id),
    )
    cursor.execute(
        "DELETE receipt FROM contract_signing_command_receipts receipt "
        "LEFT JOIN contract_signing_events event ON event.id=receipt.signing_event_id "
        "WHERE receipt.case_no=%s AND (receipt.document_version_id=%s "
        "OR (event.case_no=receipt.case_no AND event.document_version_id=%s)) "
        "AND receipt.command_kind<>'archive_signed_contract'", (case_no, document_id, document_id),
    )
    cursor.execute(
        "DELETE FROM contract_signing_events WHERE case_no=%s AND document_version_id=%s AND event_type='signed_received'",
        (case_no, document_id),
    )
    cursor.execute(
        "DELETE FROM contract_document_access_grants WHERE case_no=%s AND document_version_id=%s",
        (case_no, document_id),
    )
    cursor.execute(
        "UPDATE contract_document_versions SET replaces_document_version_id=NULL "
        "WHERE case_no=%s AND replaces_document_version_id=%s", (case_no, document_id),
    )
    cursor.execute(
        "DELETE FROM contract_document_versions WHERE case_no=%s AND id=%s AND document_role='signed_return'",
        (case_no, document_id),
    )
    if cursor.rowcount != 1:
        raise LegacySignbackConflict("contract_signback_legacy_scope_changed")
