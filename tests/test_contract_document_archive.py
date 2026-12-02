from __future__ import annotations

import hashlib

import pytest

from infrastructure.archive.contract_documents import (
    FileSystemContractDocumentArchive,
    archive_contract_document,
    read_archived_contract_document,
    validate_contract_document_content,
)
from subsystems.controlled_files.contracts import ControlledFileStorageError


def test_contract_document_archive_is_atomic_immutable_and_digest_checked(tmp_path):
    content = b"signed contract"
    archived = archive_contract_document(
        content,
        storage_root=tmp_path,
        storage_key="contracts/CASE-1/staff/one.pdf",
    )

    assert archived.sha256 == hashlib.sha256(content).hexdigest()
    assert read_archived_contract_document(
        storage_root=tmp_path,
        storage_key=archived.storage_key,
        expected_sha256=archived.sha256,
    ) == content
    assert archive_contract_document(
        content,
        storage_root=tmp_path,
        storage_key=archived.storage_key,
    ) == archived
    with pytest.raises(FileExistsError, match="content conflict"):
        archive_contract_document(
            b"different content",
            storage_root=tmp_path,
            storage_key=archived.storage_key,
        )


def test_contract_document_archive_rejects_path_escape_and_digest_mismatch(tmp_path):
    with pytest.raises(ValueError, match="escapes"):
        archive_contract_document(
            b"content", storage_root=tmp_path, storage_key="../outside.pdf"
        )

    archived = archive_contract_document(
        b"content", storage_root=tmp_path, storage_key="contracts/CASE-1/client.pdf"
    )
    with pytest.raises(ValueError, match="integrity"):
        read_archived_contract_document(
            storage_root=tmp_path,
            storage_key=archived.storage_key,
            expected_sha256="0" * 64,
        )


@pytest.mark.parametrize(
    ("content", "mime_type", "error_code"),
    [
        (b"", "application/pdf", "contract_document_empty"),
        (b"content", "text/plain", "contract_document_type_not_allowed"),
    ],
)
def test_contract_document_policy_rejects_invalid_uploads(content, mime_type, error_code):
    with pytest.raises(ValueError, match=error_code):
        validate_contract_document_content(content, mime_type)


def test_contract_document_policy_allows_approved_pdf_and_xlsx():
    validate_contract_document_content(b"pdf", "application/pdf")
    validate_contract_document_content(
        b"xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def test_legacy_signback_purge_removes_only_the_verified_member_and_can_replay(tmp_path):
    signed = archive_contract_document(b"signed bytes", storage_root=tmp_path, storage_key="CASE-1/client/key-signed.xlsx")
    template = tmp_path / "CASE-1/client/template.xlsx"
    template.write_bytes(b"template")
    archive = FileSystemContractDocumentArchive(tmp_path)
    for _ in range(2):
        archive.purge_committed_signback(
            storage_key=signed.storage_key, expected_size=signed.file_size, expected_sha256=signed.sha256,
        )
    with pytest.raises(ValueError, match="contract_signback_was_withdrawn"):
        archive_contract_document(b"signed bytes", storage_root=tmp_path, storage_key=signed.storage_key)
    assert not (tmp_path / signed.storage_key).exists()
    assert template.read_bytes() == b"template"


def test_legacy_signback_purge_refuses_changed_content_and_absence_without_proof(tmp_path):
    signed = archive_contract_document(b"signed bytes", storage_root=tmp_path, storage_key="CASE-1/client/key-signed.xlsx")
    archive = FileSystemContractDocumentArchive(tmp_path)
    target = tmp_path / signed.storage_key
    target.write_bytes(b"other bytes!")

    with pytest.raises(ControlledFileStorageError) as mismatch:
        archive.purge_committed_signback(
            storage_key=signed.storage_key, expected_size=signed.file_size, expected_sha256=signed.sha256,
        )
    assert mismatch.value.code == "legacy_signback_content_changed"
    assert mismatch.value.retryable is False
    assert target.read_bytes() == b"other bytes!"

    target.unlink()
    with pytest.raises(ControlledFileStorageError) as missing:
        archive.purge_committed_signback(
            storage_key=signed.storage_key, expected_size=signed.file_size, expected_sha256=signed.sha256,
        )
    assert missing.value.code == "legacy_signback_storage_unavailable"
    assert missing.value.retryable is True


def test_legacy_signback_purge_refuses_link_even_under_the_archive_root(tmp_path):
    signed = archive_contract_document(b"signed bytes", storage_root=tmp_path, storage_key="CASE-1/client/key-signed.xlsx")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(tmp_path / "CASE-1", target_is_directory=True)
    except OSError:
        pytest.skip("Directory links are not available in this environment")
    with pytest.raises(ControlledFileStorageError) as error:
        FileSystemContractDocumentArchive(tmp_path).purge_committed_signback(
            storage_key="alias/client/key-signed.xlsx", expected_size=signed.file_size, expected_sha256=signed.sha256,
        )
    assert error.value.code == "legacy_signback_locator_invalid"
    assert (tmp_path / signed.storage_key).is_file()
