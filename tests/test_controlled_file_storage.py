"""
File: test_controlled_file_storage.py
Description: 驗證受控 NAS 唯讀探索、路徑隔離、穩定檔案判定及 digest 讀取契約。
"""

from __future__ import annotations

import hashlib
import os
from datetime import timedelta
from pathlib import Path
from stat import ST_INO
import uuid

import pytest

from infrastructure.file import controlled_file_storage
from infrastructure.file.controlled_file_storage import FileSystemControlledFileStorage
from subsystems.controlled_files.contracts import (
    ControlledFileStorageError,
    ControlledFileStorageStatus,
    ControlledFileStagingCleanupReason,
    ControlledFileStagingRegistrationStatus,
)


def _write_stable(path: Path, content: bytes, *, modified_at: float = 100.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (modified_at, modified_at))


@pytest.mark.parametrize("finalized", [False, True])
def test_committed_signback_purge_removes_exact_pdf_and_can_replay(tmp_path: Path, finalized: bool) -> None:
    storage = FileSystemControlledFileStorage(tmp_path)
    content = b"%PDF-1.4 original signed contract"
    digest = hashlib.sha256(content).hexdigest()
    staged = storage.put_staged(
        idempotency_key="contract-rematch-purge-1", filename="signed.pdf", mime_type="application/pdf", content=content,
    )
    locator = "orders/DEMO-REF/old-signed.pdf" if finalized else staged.staging_id
    if finalized:
        storage.finalize_staged(staged.staging_id, expected_sha256=digest, object_reference=locator)
    unrelated = tmp_path / "orders" / "OTHER" / "signed.pdf"
    _write_stable(unrelated, content)
    request = {
        "staging_id": staged.staging_id, "storage_locator": locator,
        "expected_size": len(content), "expected_sha256": digest,
    }
    storage.purge_committed_signback(**request)
    storage.purge_committed_signback(**request)
    if finalized:
        assert not (tmp_path / locator).exists()
    assert unrelated.read_bytes() == content
    with pytest.raises(ControlledFileStorageError):
        storage.read_registered_staged(staged.staging_id, expected_sha256=digest)


def test_unconfigured_or_missing_root_is_explicit_and_never_created(tmp_path: Path) -> None:
    missing_root = tmp_path / "not-mounted"

    unconfigured = FileSystemControlledFileStorage(None)
    missing = FileSystemControlledFileStorage(missing_root)

    assert unconfigured.readiness().status is ControlledFileStorageStatus.UNCONFIGURED
    assert missing.readiness().status is ControlledFileStorageStatus.MOUNT_UNAVAILABLE
    assert not missing_root.exists()

    with pytest.raises(ControlledFileStorageError) as captured:
        missing.discover(limit=10)

    assert captured.value.code == "controlled_file_storage_mount_unavailable"
    assert str(missing_root) not in str(captured.value)


def test_discovery_projects_only_stable_folder_and_file_names_with_bounded_paging(
    tmp_path: Path,
) -> None:
    _write_stable(tmp_path / "contracts" / "signed.pdf", b"pdf")
    _write_stable(tmp_path / "staff" / "resume.docx", b"resume")
    _write_stable(tmp_path / ".private" / "hidden.txt", b"hidden")
    _write_stable(tmp_path / "contracts" / "upload.tmp", b"partial")
    fresh = tmp_path / "contracts" / "still-writing.pdf"
    fresh.write_bytes(b"fresh")
    os.utime(fresh, (199.0, 199.0))
    storage = FileSystemControlledFileStorage(tmp_path, clock=lambda: 200.0)

    first_page = storage.discover(limit=1)
    second_page = storage.discover(limit=1, after=first_page.next_after)

    assert first_page.items[0].logical_folder == "contracts"
    assert first_page.items[0].filename == "signed.pdf"
    assert first_page.items[0].object_reference == "contracts/signed.pdf"
    assert first_page.next_after == "contracts/signed.pdf"
    assert second_page.items[0].logical_folder == "staff"
    assert second_page.items[0].filename == "resume.docx"
    assert second_page.next_after is None


@pytest.mark.parametrize("reference", ["../outside.pdf", "/absolute.pdf", "C:/drive.pdf", "a\\b.pdf"])
def test_invalid_object_reference_fails_closed(tmp_path: Path, reference: str) -> None:
    storage = FileSystemControlledFileStorage(tmp_path, settle_seconds=0)

    with pytest.raises(ControlledFileStorageError) as captured:
        storage.read_verified(reference)

    assert captured.value.code == "controlled_file_reference_invalid"
    assert not captured.value.retryable


def test_verified_read_returns_content_and_rejects_digest_mismatch(tmp_path: Path) -> None:
    content = b"signed-contract"
    target = tmp_path / "contracts" / "final.pdf"
    _write_stable(target, content)
    expected = hashlib.sha256(content).hexdigest()
    storage = FileSystemControlledFileStorage(tmp_path, clock=lambda: 200.0)

    result = storage.read_verified("contracts/final.pdf", expected_sha256=expected)

    assert result.filename == "final.pdf"
    assert result.content_type == "application/pdf"
    assert result.content == content
    assert result.content_sha256 == expected

    with pytest.raises(ControlledFileStorageError) as captured:
        storage.read_verified("contracts/final.pdf", expected_sha256="0" * 64)

    assert captured.value.code == "controlled_file_digest_mismatch"
    assert not captured.value.retryable


def test_fresh_file_is_retryable_and_not_discovered(tmp_path: Path) -> None:
    target = tmp_path / "baby-log" / "meal.jpg"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"photo")
    os.utime(target, (198.0, 198.0))
    storage = FileSystemControlledFileStorage(tmp_path, settle_seconds=5, clock=lambda: 200.0)

    assert storage.discover(limit=10).items == ()
    with pytest.raises(ControlledFileStorageError) as captured:
        storage.read_verified("baby-log/meal.jpg")

    assert captured.value.code == "controlled_file_still_writing"
    assert captured.value.retryable


def test_discovery_reports_file_permission_failure_instead_of_hiding_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "contracts" / "denied.pdf"
    _write_stable(target, b"denied")
    original_stat = Path.stat

    def deny_selected_file(path: Path, *args, **kwargs):
        if path == target:
            raise PermissionError("test deny")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", deny_selected_file)
    storage = FileSystemControlledFileStorage(tmp_path, clock=lambda: 200.0)

    with pytest.raises(ControlledFileStorageError) as captured:
        storage.discover(limit=10)

    assert captured.value.code == "controlled_file_storage_read_denied"
    assert captured.value.retryable
    assert str(target) not in str(captured.value)


def test_symlink_is_never_used_as_a_controlled_object_reference(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_bytes(b"outside")
    link = tmp_path / "linked.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("current platform does not allow test symlinks")
    storage = FileSystemControlledFileStorage(tmp_path, settle_seconds=0)

    assert storage.discover(limit=10).items == ()
    with pytest.raises(ControlledFileStorageError) as captured:
        storage.read_verified("linked.txt")

    assert captured.value.code == "controlled_file_reference_invalid"
    assert str(outside) not in str(captured.value)


def test_staging_is_idempotent_digest_verified_and_cleanup_is_registration_scoped(
    tmp_path: Path,
) -> None:
    content = b"controlled-upload"
    digest = hashlib.sha256(content).hexdigest()
    storage = FileSystemControlledFileStorage(tmp_path, clock=lambda: 200.0)

    created = storage.put_staged(
        idempotency_key="controlled-file:test-001",
        filename="signed.pdf",
        mime_type="application/pdf",
        content=content,
    )
    replayed = storage.put_staged(
        idempotency_key="controlled-file:test-001",
        filename="signed.pdf",
        mime_type="application/pdf",
        content=content,
    )

    assert created.staging_id.startswith("cfs_")
    assert len(created.staging_id) == 36
    assert created.sha256_digest == digest
    assert not created.replayed
    assert replayed.staging_id == created.staging_id
    assert replayed.replayed
    assert storage.read_staged(created.staging_id, expected_sha256=digest).content == content

    with pytest.raises(ControlledFileStorageError) as captured:
        storage.cleanup_staged(
            created.staging_id,
            registration_status=ControlledFileStagingRegistrationStatus.REGISTERED,
            reason=ControlledFileStagingCleanupReason.ABANDONED,
            expected_sha256=digest,
        )
    assert captured.value.code == "controlled_file_staging_cleanup_forbidden"

    assert storage.cleanup_staged(
        created.staging_id,
        registration_status=ControlledFileStagingRegistrationStatus.UNREGISTERED,
        reason=ControlledFileStagingCleanupReason.ABANDONED,
        expected_sha256=digest,
    )
    assert not storage.cleanup_staged(
        created.staging_id,
        registration_status=ControlledFileStagingRegistrationStatus.UNREGISTERED,
        reason=ControlledFileStagingCleanupReason.ABANDONED,
        expected_sha256=digest,
    )


def test_finalize_moves_registered_staging_to_durable_case_locator(tmp_path: Path) -> None:
    content = b"case-photo"
    digest = hashlib.sha256(content).hexdigest()
    storage = FileSystemControlledFileStorage(tmp_path)
    staged = storage.put_staged(
        idempotency_key="controlled-file:case-photo-001",
        filename="photo.png",
        mime_type="image/png",
        content=content,
    )
    object_reference = (
        f"scheduling/cases/v1/CASE-1/2026-09-18/baby_log_photo/1/{digest}.png"
    )

    finalized = storage.finalize_staged(
        staged.staging_id,
        expected_sha256=digest,
        object_reference=object_reference,
    )

    assert finalized.content == content
    assert (tmp_path / object_reference).read_bytes() == content
    staging_payload = (
        tmp_path
        / "_staging"
        / "objects"
        / "cf"
        / staged.staging_id
        / "payload.bin"
    )
    assert not staging_payload.exists()
    assert storage.read_registered_staged(
        staged.staging_id, expected_sha256=digest
    ).content == content
    replayed = storage.put_staged(
        idempotency_key="controlled-file:case-photo-001",
        filename="photo.png",
        mime_type="image/png",
        content=content,
    )
    assert replayed.staging_id == staged.staging_id
    assert replayed.replayed is True


def test_staff_profile_finalize_does_not_create_unused_staff_directories(tmp_path: Path) -> None:
    from infrastructure.file.storage_layout import STAFF_DIRECTORY

    storage = FileSystemControlledFileStorage(tmp_path)
    staff_root = tmp_path / STAFF_DIRECTORY / "ID7_fixture"
    for version in (1, 2):
        content = f"photo-{version}".encode()
        digest = hashlib.sha256(content).hexdigest()
        filename = f"photo_v{version}_{digest[:6]}.png"
        staged = storage.put_staged(
            idempotency_key=f"staff-profile-picture-{version}",
            filename=filename,
            mime_type="image/png",
            content=content,
        )
        locator = f"{STAFF_DIRECTORY}/ID7_fixture/web_profile/{filename}"
        storage.finalize_staged(staged.staging_id, expected_sha256=digest, object_reference=locator)
        assert storage.read_registered_staged(staged.staging_id, expected_sha256=digest).content == content
        assert (tmp_path / locator).read_bytes() == content
        assert {child.name for child in staff_root.iterdir()} == {"web_profile"}


def test_registered_staging_read_remains_available_after_staging_ttl(tmp_path: Path) -> None:
    current = [200.0]
    content = b"registered-content"
    digest = hashlib.sha256(content).hexdigest()
    storage = FileSystemControlledFileStorage(tmp_path, clock=lambda: current[0])
    staged = storage.put_staged(
        idempotency_key="controlled-file:registered-001",
        filename="signed.pdf",
        mime_type="application/pdf",
        content=content,
    )
    current[0] += 25 * 60 * 60

    with pytest.raises(ControlledFileStorageError) as expired:
        storage.read_staged(staged.staging_id, expected_sha256=digest)
    registered = storage.read_registered_staged(
        staged.staging_id, expected_sha256=digest
    )

    assert expired.value.code == "controlled_file_staging_expired"
    assert registered.content == content


def test_registered_finalized_missing_requires_known_root_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = b"registered-content"
    digest = hashlib.sha256(content).hexdigest()
    storage = FileSystemControlledFileStorage(tmp_path)
    staged = storage.put_staged(
        idempotency_key="controlled-file:registered-identity",
        filename="contract.pdf",
        mime_type="application/pdf",
        content=content,
    )
    reference = "orders/CASE-IDENTITY/contract.pdf"
    storage.finalize_staged(staged.staging_id, expected_sha256=digest, object_reference=reference)
    final_path = tmp_path / reference
    original_stat = Path.stat

    def stat_without_root_identity(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        result = original_stat(path, follow_symlinks=follow_symlinks)
        if path != tmp_path:
            return result
        fields = list(result)
        fields[ST_INO] = 0
        return os.stat_result(fields)

    with monkeypatch.context() as root_identity:
        root_identity.setattr(Path, "stat", stat_without_root_identity)
        assert storage.read_registered_staged(staged.staging_id, expected_sha256=digest).content == content
        final_path.unlink()
        with pytest.raises(ControlledFileStorageError) as unconfirmed:
            storage.read_registered_staged(staged.staging_id, expected_sha256=digest)
        assert unconfirmed.value.code == "controlled_file_staging_reconciliation_required"

    with pytest.raises(ControlledFileStorageError) as missing:
        storage.read_registered_staged(staged.staging_id, expected_sha256=digest)
    assert missing.value.code == "controlled_file_not_found"


def test_registered_finalized_missing_rechecks_root_after_metadata_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    content = b"registered-content"
    digest = hashlib.sha256(content).hexdigest()
    storage = FileSystemControlledFileStorage(root)
    staged = storage.put_staged(
        idempotency_key="controlled-file:registered-late-replacement",
        filename="contract.pdf",
        mime_type="application/pdf",
        content=content,
    )
    reference = "orders/CASE-IDENTITY/contract.pdf"
    storage.finalize_staged(staged.staging_id, expected_sha256=digest, object_reference=reference)
    (root / reference).unlink()
    metadata_suffix = Path("_staging", "objects", staged.staging_id[:2], staged.staging_id, "metadata.json")
    replacement = tmp_path / "replacement"
    replacement_metadata = replacement / metadata_suffix
    replacement_metadata.parent.mkdir(parents=True)
    replacement_metadata.write_bytes((root / metadata_suffix).read_bytes())
    original_root = root.stat()
    reads = 0
    read_metadata = controlled_file_storage._read_json

    def replace_root_on_reread(path: Path) -> dict[str, object]:
        nonlocal reads
        metadata = read_metadata(path)
        assert path == root / metadata_suffix
        reads += 1
        if reads == 2:
            root.rename(tmp_path / "original")
            replacement.rename(root)
        return metadata

    monkeypatch.setattr(controlled_file_storage, "_read_json", replace_root_on_reread)
    with pytest.raises(ControlledFileStorageError) as unconfirmed:
        storage.read_registered_staged(staged.staging_id, expected_sha256=digest)
    assert reads == 2
    assert not os.path.samestat(original_root, root.stat())
    assert unconfirmed.value.code == "controlled_file_staging_reconciliation_required"


def test_staging_ttl_is_configurable_and_defaults_are_not_mutated(tmp_path: Path) -> None:
    current = [200.0]
    storage = FileSystemControlledFileStorage(
        tmp_path,
        staging_ttl=timedelta(hours=2),
        clock=lambda: current[0],
    )

    staged = storage.put_staged(
        idempotency_key="controlled-file:ttl-001",
        filename="signed.pdf",
        mime_type="application/pdf",
        content=b"payload",
    )

    assert storage.staging_ttl == timedelta(hours=2)
    assert staged.expires_at.timestamp() == 7_400.0


@pytest.mark.parametrize("idempotency_key", ["Uppercase", " leading", "bad/key", "a" * 192])
def test_staging_rejects_noncanonical_idempotency_keys(
    tmp_path: Path,
    idempotency_key: str,
) -> None:
    storage = FileSystemControlledFileStorage(tmp_path)

    with pytest.raises(ControlledFileStorageError) as captured:
        storage.put_staged(
            idempotency_key=idempotency_key,
            filename="signed.pdf",
            mime_type="application/pdf",
            content=b"payload",
        )

    assert captured.value.code == "controlled_file_staging_idempotency_invalid"
    assert not captured.value.retryable


def test_verify_staged_checks_valid_finalized_expired_missing_and_corrupted_payloads(tmp_path: Path) -> None:
    current = [200.0]
    storage = FileSystemControlledFileStorage(tmp_path, clock=lambda: current[0])
    content = b"stream-verify-contract-bytes" * 10
    digest = hashlib.sha256(content).hexdigest()
    staged = storage.put_staged(
        idempotency_key="controlled-file:verify-001",
        filename="contract.pdf",
        mime_type="application/pdf",
        content=content,
    )

    verified = storage.verify_staged(staged.staging_id, expected_sha256=digest)
    assert verified.staging_id == staged.staging_id
    assert verified.size_bytes == len(content)
    assert verified.sha256_digest == digest

    storage.finalize_staged(staged.staging_id, expected_sha256=digest, object_reference="orders/CASE-V/final.pdf")
    finalized_verified = storage.verify_staged(staged.staging_id, expected_sha256=digest)
    assert finalized_verified.sha256_digest == digest

    with pytest.raises(ControlledFileStorageError) as missing:
        storage.verify_staged(f"cfs_{uuid.uuid4().hex}", expected_sha256=digest)
    assert missing.value.code == "controlled_file_staging_not_found"

    # Corrupt finalized payload keeping exact size
    final_path = tmp_path / "orders/CASE-V/final.pdf"
    final_path.write_bytes(b"X" * len(content))
    with pytest.raises(ControlledFileStorageError) as mismatch:
        storage.verify_staged(staged.staging_id, expected_sha256=digest)
    assert mismatch.value.code == "controlled_file_staging_digest_mismatch"

    expired_stage = storage.put_staged(
        idempotency_key="controlled-file:verify-002",
        filename="contract2.pdf",
        mime_type="application/pdf",
        content=content,
    )
    current[0] += 25 * 60 * 60
    with pytest.raises(ControlledFileStorageError) as expired:
        storage.verify_staged(expired_stage.staging_id, expected_sha256=digest)
    assert expired.value.code == "controlled_file_staging_expired"
