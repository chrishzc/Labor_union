from collections import deque

import pytest

from infrastructure.mysql.rematch_final_signbacks import FinalSignbackConflict, load_final_signback


SESSION = "ces_" + "1" * 32
CLIENT = "cf_" + "2" * 32
STAFF = "cf_" + "3" * 32
FINAL = "cfd_" + "4" * 32
RECEIPT = "cesr_" + "5" * 32
CASE = "CASE-ORIGINAL"


class SnapshotCursor:
    def __init__(self, *results):
        self.results = iter(results)
        self.executed = []

    def execute(self, sql, args):
        self.rows = deque(next(self.results))
        self.executed.append((sql, args))

    def fetchone(self):
        return self.rows.popleft() if self.rows else None


def _final_rows(multiple):
    document = {
        "id": 7, "case_no": CASE, "session_case_no": CASE,
        "external_signing_session_id": SESSION, "session_state": "completed",
        "final_document_id": FINAL, "contract_identity": "original-contract",
        "controlled_file_object_id": 11, "version_number": 3,
        "content_type": "application/pdf", "size_bytes": 32, "content_sha256": "a" * 64,
    }
    receipt = {
        "id": 9, "external_signing_session_id": 5, "receipt_id": RECEIPT,
        "result_snapshot": {
            "receipt_id": RECEIPT, "session_id": SESSION, "contract_identity": "original-contract",
            "document": {
                "case_no": CASE, "final_document_id": FINAL, "file_id": CLIENT, "version": 3,
                "filename": "client.pdf", "mime_type": "application/pdf", "size_bytes": 32,
            },
        },
    }
    client = _object_row(
        11, CLIENT, "client.pdf",
        f"signed-contract:{SESSION}:client:v123" if multiple else "final-signed-contract",
    )
    staff = _object_row(13, STAFF, "staff.pdf", f"signed-contract:{SESSION}:staff:15:v124")
    if multiple:
        receipt["result_snapshot"]["documents"] = [
            {
                "scope": scope, "matching_segment_id": segment, "document_version_id": version,
                "controlled_file_id": row["opaque_object_id"], "version_number": row["version_number"],
                "filename": row["filename"], "mime_type": "application/pdf", "size_bytes": row["size_bytes"],
            }
            for scope, segment, version, row in (("staff", 15, 124, staff), ("client", None, 123, client))
        ]
    return document, receipt, client, staff


def _object_row(object_id, file_id, filename, object_key):
    return {
        "id": object_id, "opaque_object_id": file_id, "subject_reference": CASE, "object_key": object_key,
        "filename": filename, "storage_locator": f"files/{file_id}.pdf", "size_bytes": 32, "version_number": 1,
        "content_sha256": "a" * 64, "staging_id": f"cfs_{object_id:032x}",
        "staging_locator": f"staging/{object_id}",
    }


@pytest.mark.parametrize("multiple", [False, True])
def test_final_signback_captures_original_receipt_and_each_owned_file(multiple):
    document, receipt, client, staff = _final_rows(multiple)
    rows = ([document], [receipt], [client], [staff]) if multiple else ([document], [receipt], [client])
    cursor = SnapshotCursor(*rows)
    signback = load_final_signback(cursor, CASE, session_id=5, for_update=multiple)
    assert (signback.document_id, signback.receipt_id) == (7, 9)
    assert tuple(file.file_id for file in signback.files) == ((CLIENT, STAFF) if multiple else (CLIENT,))
    assert all(sql.endswith(" FOR UPDATE") == multiple for sql, _ in cursor.executed)


def test_final_signback_blocks_member_of_a_different_case():
    document, receipt, client, staff = _final_rows(True)
    staff["subject_reference"] = "CASE-OTHER"
    with pytest.raises(FinalSignbackConflict, match="scope_mismatch"):
        load_final_signback(SnapshotCursor([document], [receipt], [client], [staff]), CASE, session_id=5, for_update=True)


def test_final_signback_rejects_receipt_without_primary():
    document, receipt, _, _ = _final_rows(True)
    receipt["result_snapshot"]["documents"].pop()
    with pytest.raises(FinalSignbackConflict, match="receipt_invalid"):
        load_final_signback(SnapshotCursor([document], [receipt]), CASE, session_id=5, for_update=False)
