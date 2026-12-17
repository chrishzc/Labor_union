"""Isolated draft: cross-store capture, verified upload receipt and retention."""
from contextlib import AbstractContextManager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Protocol

ARCHIVE_NAME = re.compile(r"union-\d{8}T\d{6}Z-[0-9a-f]{12}\.backup\Z")
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{10,128}\Z")
SAFE_CODE = re.compile(r"[a-z0-9_]{1,64}\Z")
SAFE_STAGE = re.compile(r"[a-z0-9_/-]{1,64}\Z")


class SafeBackupError(RuntimeError):
    """Error carrying only non-sensitive stage and safe code metadata."""

    def __init__(self, message: str, *, code: str, stage: str | None = None) -> None:
        super().__init__(message)
        self.safe_code = code if SAFE_CODE.fullmatch(code) else "internal_error"
        self.stage = stage if (stage is not None and SAFE_STAGE.fullmatch(stage)) else None


def safe_error_code(error: BaseException) -> str:
    """Return a bounded, credential-free code describing an exception."""
    explicit = getattr(error, "safe_code", None)
    if isinstance(explicit, str) and SAFE_CODE.fullmatch(explicit):
        return explicit
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, BlockingIOError):
        return "lock_busy"
    if isinstance(error, FileNotFoundError):
        return "not_found"
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, OSError) and isinstance(error.errno, int):
        return f"errno_{error.errno}"
    return "unexpected_error"


class SnapshotFailure(RuntimeError):
    """Redacted phase-only diagnostics from the capture pipeline."""

    def __init__(
        self,
        phase: str,
        *,
        stage: str | None = None,
        error_type: str = "RuntimeError",
        safe_code: str = "unexpected_error",
    ) -> None:
        super().__init__(f"snapshot failed during {phase}")
        self.phase = phase
        normalized_stage = stage or phase
        self.stage = normalized_stage if SAFE_STAGE.fullmatch(normalized_stage) else "unknown"
        self.error_type = error_type if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z", error_type) else "Error"
        self.safe_code = safe_code if SAFE_CODE.fullmatch(safe_code) else "unexpected_error"


class Ports(Protocol):
    def validate_configuration(self) -> bool: ...
    def quiesce_writers(self) -> AbstractContextManager[None]: ...
    def capture_canonical_mysql(self, directory: Path) -> Path: ...
    def validate_canonical_mysql(self, archive: Path) -> None: ...
    def capture_storage(self, destination: Path) -> None: ...
    def capture_fresh_redis(self, destination: Path) -> None: ...
    def encrypt_and_verify(self, mysql: Path, storage: Path, redis: Path) -> Path: ...
    def upload_verified(self, archive: Path) -> dict: ...


@dataclass(frozen=True)
class SaveState:
    busy: bool
    healthy: bool
    lastsave: int
    inode: tuple[int, int] | None


def fresh_rdb(before: SaveState, after: SaveState, *, accepted: bool) -> bool:
    return (accepted and not before.busy and not after.busy and after.healthy
            and after.lastsave >= before.lastsave and after.inode is not None
            and after.inode != before.inode)


def private_directory(path: Path) -> None:
    path.mkdir(exist_ok=True, mode=0o700)
    metadata = path.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0o700):
        raise RuntimeError("snapshot directory is not owned and private")


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def publish_receipt(folder: Path, archive: Path, receipt: dict) -> None:
    private_directory(folder)
    is_drive = receipt.get("provider") == "gdrive"
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = os.fstat(stream.fileno()).st_size
        if is_drive:
            stream.seek(0)
            md5 = hashlib.file_digest(stream, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()
    if (receipt.get("status") != "verified_upload" or type(receipt.get("bytes")) is not int or receipt["bytes"] != size
            or receipt.get("local_sha256") != digest):
        raise RuntimeError("verified upload receipt does not match archive")
    if is_drive:
        ids = ("drive_id", "folder_id", "file_id")
        if (receipt.get("archive") != archive.name or receipt.get("md5_hex") != md5
                or not all(isinstance(receipt.get(key), str) and DRIVE_ID.fullmatch(receipt[key]) for key in ids)):
            raise RuntimeError("verified Drive upload receipt does not match archive")
        fields = ("provider", *ids, "archive", "md5_hex")
    else:
        name, generation = receipt.get("object"), receipt.get("generation")
        if (receipt.get("provider", "gcs") != "gcs"
                or not isinstance(name, str) or name.rsplit("/", 1)[-1] != archive.name
                or not isinstance(receipt.get("bucket"), str) or not receipt["bucket"]
                or not isinstance(generation, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", generation)):
            raise RuntimeError("verified GCS upload receipt does not match archive")
        fields = ("bucket", "object", "generation")
    record = {key: receipt[key] for key in ("status", *fields, "bytes", "local_sha256")}
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(record, sort_keys=True).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, folder / f"{archive.name}.receipt.json")
        finally:
            temporary.unlink()
    sync_directory(folder)


def rotate(root: Path, current: Path, keep: int) -> None:
    previous = []
    for candidate in root.iterdir():
        if candidate != current and ARCHIVE_NAME.fullmatch(candidate.name):
            metadata = candidate.lstat()
            if stat.S_ISREG(metadata.st_mode) and metadata.st_uid == os.geteuid():
                previous.append((metadata.st_mtime_ns, candidate))
    for _, candidate in sorted(previous, reverse=True)[keep - 1:]:
        candidate.unlink()
    sync_directory(root)


def snapshot(ports: Ports, root: Path, stage_root: Path, *, keep: int = 14) -> Path:
    if type(keep) is not int or keep < 1:
        raise ValueError("invalid local retention")
    private_directory(root)
    private_directory(stage_root)
    # Only trusted private dirs are accepted at these injected deployment paths.
    if root.resolve().is_relative_to(stage_root.resolve()) or stage_root.resolve().is_relative_to(root.resolve()):
        raise ValueError("staging and backups must be disjoint")
    descriptor = os.open(root / ".snapshot.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        phase = "configuration"
        stage = "configuration"
        try:
            upload = ports.validate_configuration()
            phase = "quiesce/capture"
            stage = "quiesce_writers"
            with tempfile.TemporaryDirectory(prefix="capture-", dir=stage_root) as tmp:
                capture_dir = Path(tmp)
                sql = capture_dir / "sql"
                sql.mkdir(mode=0o700)
                storage, redis = capture_dir / "storage", capture_dir / "dump.rdb"
                with ports.quiesce_writers():
                    stage = "capture_mysql"
                    mysql = ports.capture_canonical_mysql(sql)
                    stage = "validate_mysql"
                    ports.validate_canonical_mysql(mysql)
                    stage = "capture_storage"
                    ports.capture_storage(storage)
                    stage = "capture_redis"
                    ports.capture_fresh_redis(redis)
                    stage = "resume_writers"
                phase = "encryption"
                stage = "encryption"
                archive = ports.encrypt_and_verify(mysql, storage, redis)
                if (archive.parent != root or not ARCHIVE_NAME.fullmatch(archive.name)
                        or not stat.S_ISREG(archive.lstat().st_mode)):
                    raise SafeBackupError("unexpected archive", code="unexpected_archive", stage="encryption")
                if upload:
                    phase = "remote verification"
                    stage = "remote_verification"
                    publish_receipt(root / "receipts", archive, ports.upload_verified(archive))
                phase = "local retention"
                stage = "local_retention"
                rotate(root, archive, keep)
                return archive
        except Exception as exc:
            # Never emit dependency output that may contain credentials.
            error_stage = getattr(exc, "stage", None) or stage
            raise SnapshotFailure(
                phase,
                stage=error_stage,
                error_type=type(exc).__name__,
                safe_code=safe_error_code(exc),
            ) from None
    finally:
        os.close(descriptor)
