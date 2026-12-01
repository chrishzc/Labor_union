"""Atomically archive immutable contract document bytes outside the database."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from subsystems.controlled_files.contracts import ControlledFileStorageError


MAXIMUM_CONTRACT_DOCUMENT_SIZE = 20 * 1024 * 1024
ALLOWED_CONTRACT_DOCUMENT_MIME_TYPES = frozenset({
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
})


@dataclass(frozen=True, slots=True)
class ArchivedContractDocument:
    storage_key: str
    file_size: int
    sha256: str


class FileSystemContractDocumentArchive:
    def __init__(self, storage_root: Path) -> None:
        self._root = storage_root.absolute()

    def purge_committed_signback(
        self, *, storage_key: str, expected_size: int, expected_sha256: str,
    ) -> None:
        """Delete the exact legacy archive member of a committed rematch."""
        parts = storage_key.split("/")
        if (
            not 0 < expected_size <= MAXIMUM_CONTRACT_DOCUMENT_SIZE
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
            or any(not part or part.endswith((" ", ".")) or re.search(r'[\\:*?"<>|\x00-\x1f]', part)
                   for part in parts)
        ):
            raise ControlledFileStorageError(
                "legacy_signback_locator_invalid", "原簽回檔案識別無效", retryable=False,
            )
        target = self._root.joinpath(*parts)
        marker = _signback_purge_marker(target, storage_key)
        proof = f"legacy-signback-purge.v1\n{expected_size}\n{expected_sha256}\n".encode("ascii")
        directories = tuple(
            path for path in reversed(target.parents) if path == self._root or path != Path(path.anchor)
        )

        try:
            before = tuple(_purge_stat(path, stat.S_ISDIR) for path in directories)
            try:
                stored_proof, _ = _read_purge_file(marker, len(proof))
            except FileNotFoundError:
                proof_exists = False
            else:
                if stored_proof != proof:
                    raise ControlledFileStorageError(
                        "legacy_signback_purge_proof_changed", "原簽回檔案清除證明不符", retryable=False,
                    )
                proof_exists = True

            try:
                content, file_before = _read_purge_file(target, expected_size)
            except FileNotFoundError:
                if not proof_exists:
                    raise
                _require_purge_directories_unchanged(directories, before)
                return

            if len(content) != expected_size or _sha256(content) != expected_sha256:
                raise ControlledFileStorageError(
                    "legacy_signback_content_changed", "原簽回檔案內容已變更", retryable=False,
                )
            _require_purge_directories_unchanged(directories, before)
            if not proof_exists:
                _write_purge_proof(marker, proof)
            file_now = _purge_stat(target, stat.S_ISREG)
            if (
                not os.path.samestat(file_before, file_now)
                or file_before.st_size != file_now.st_size
                or file_before.st_mtime_ns != file_now.st_mtime_ns
            ):
                raise ControlledFileStorageError(
                    "legacy_signback_content_changed", "原簽回檔案身分已變更", retryable=False,
                )
            _require_purge_directories_unchanged(directories, before)
            target.unlink()
            _require_purge_directories_unchanged(directories, before)
        except OSError as error:
            raise ControlledFileStorageError(
                "legacy_signback_storage_unavailable", "無法確認原簽回儲存位置，請稍後接續", retryable=True,
            ) from error


def _signback_purge_marker(target: Path, storage_key: str) -> Path:
    return target.with_name(f".signback-purge-{_sha256(storage_key.encode('utf-8'))}")


def _purge_stat(path: Path, expected_kind: Callable[[int], bool]) -> os.stat_result:
    identity = path.lstat()
    reparse = getattr(identity, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if reparse or not expected_kind(identity.st_mode):
        raise ControlledFileStorageError(
            "legacy_signback_locator_invalid", "原簽回檔案儲存邊界無效", retryable=False,
        )
    return identity


def _read_purge_file(path: Path, expected_size: int) -> tuple[bytes, os.stat_result]:
    identity = _purge_stat(path, stat.S_ISREG)
    with path.open("rb") as stream:
        if not os.path.samestat(identity, os.fstat(stream.fileno())):
            raise OSError("legacy signback archive identity changed")
        return stream.read(expected_size + 1), identity


def _require_purge_directories_unchanged(paths: tuple[Path, ...], identities: tuple[os.stat_result, ...]) -> None:
    if not all(os.path.samestat(identity, _purge_stat(path, stat.S_ISDIR))
               for path, identity in zip(paths, identities, strict=True)):
        raise OSError("legacy signback archive directories changed")


def _write_purge_proof(marker: Path, proof: bytes) -> None:
    descriptor, name = tempfile.mkstemp(dir=marker.parent, prefix=".signback-purge-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(proof)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, marker)
    finally:
        temporary.unlink(missing_ok=True)


def archive_contract_document(
    content: bytes,
    *,
    storage_root: Path,
    storage_key: str,
) -> ArchivedContractDocument:
    if not content:
        raise ValueError("contract document content must not be empty")
    target = _safe_target(storage_root, storage_key)
    from infrastructure.file.storage_layout import prepare_component_write
    prepare_component_write(storage_root)
    digest = _sha256(content)
    if target.exists():
        existing_content = target.read_bytes()
        if _sha256(existing_content) != digest:
            raise FileExistsError("contract document archive target content conflict")
        return ArchivedContractDocument(storage_key, len(existing_content), digest)
    # Committed cleanup writes its proof before unlinking. Check after the
    # absence observation so an old command cannot republish a purged file.
    if os.path.lexists(_signback_purge_marker(target, storage_key)):
        raise ValueError("contract_signback_was_withdrawn")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, target)
        digest = _sha256(target.read_bytes())
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return ArchivedContractDocument(storage_key, len(content), digest)


def read_archived_contract_document(
    *, storage_root: Path, storage_key: str, expected_sha256: str
) -> bytes:
    target = _safe_target(storage_root, storage_key)
    content = target.read_bytes()
    if _sha256(content) != expected_sha256:
        raise ValueError("contract document archive integrity check failed")
    return content


def discard_uncommitted_contract_document(
    *, storage_root: Path, storage_key: str
) -> None:
    """Remove an archive only after its owning database transaction rolled back."""
    _safe_target(storage_root, storage_key).unlink(missing_ok=True)


def validate_contract_document_content(content: bytes, mime_type: str) -> None:
    if not content:
        raise ValueError("contract_document_empty")
    if len(content) > MAXIMUM_CONTRACT_DOCUMENT_SIZE:
        raise ValueError("contract_document_too_large")
    if mime_type not in ALLOWED_CONTRACT_DOCUMENT_MIME_TYPES:
        raise ValueError("contract_document_type_not_allowed")


def _safe_target(storage_root: Path, storage_key: str) -> Path:
    if not storage_key or Path(storage_key).is_absolute():
        raise ValueError("contract document storage key is invalid")
    root = storage_root.resolve()
    target = (root / storage_key).resolve()
    try:
        target.relative_to(root)
    except ValueError as error:
        raise ValueError("contract document storage key escapes archive root") from error
    return target


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()
