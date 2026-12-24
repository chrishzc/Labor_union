"""Cross-platform contract tests for native backup snapshot timeout, diagnostics redaction, and AOF-only RDB capture."""

from __future__ import annotations

import json
import os
import runpy
import sys
import types
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


LINUX = Path(__file__).resolve().parents[1] / "deploy" / "linux"


def _load_linux_modules(monkeypatch: pytest.MonkeyPatch):
    if "fcntl" not in sys.modules:
        fake_fcntl = types.ModuleType("fcntl")
        fake_fcntl.LOCK_EX = 2  # type: ignore[attr-defined]
        fake_fcntl.LOCK_NB = 4  # type: ignore[attr-defined]
        fake_fcntl.flock = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    if "pwd" not in sys.modules:
        fake_pwd = types.ModuleType("pwd")
        fake_pwd.struct_passwd = object  # type: ignore[attr-defined]
        fake_pwd.getpwnam = lambda _name: SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_shell="/usr/sbin/nologin")  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "pwd", fake_pwd)

    monkeypatch.syspath_prepend(str(LINUX))
    import backup_snapshot  # type: ignore[import-not-found]
    import install  # type: ignore[import-not-found]

    entry = runpy.run_path(str(LINUX / "bin" / "union-backup-snapshot"))
    return backup_snapshot, install, entry


def test_wait_for_writer_health_uses_120s_timeout_and_allows_45s_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_snapshot, install, entry = _load_linux_modules(monkeypatch)
    assert entry["WRITER_HEALTH_TIMEOUT"] == 120

    resume_writers = entry["resume_writers"]
    runtime = resume_writers.__globals__
    active = ["union-app.service"]
    record = tmp_path / "previously-active.json"
    record.write_text(json.dumps(active), encoding="utf-8")
    calls: list[float] = []
    now = [0.0]

    def probe_ready_at_45s(units: list[str]) -> None:
        assert units == active
        calls.append(now[0])
        if now[0] < 45:
            raise install.InstallBlocked("app schema check in progress")

    monkeypatch.setitem(runtime, "WORK", tmp_path)
    monkeypatch.setitem(runtime, "systemctl", lambda *_, **__: "active")
    monkeypatch.setitem(
        runtime,
        "time",
        SimpleNamespace(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)),
    )
    monkeypatch.setattr(install, "probe_writer_endpoints", probe_ready_at_45s)
    resume_writers()
    assert calls[-1] == 45
    assert not record.exists()

    # Verify timeout triggers at 120s with SafeBackupError metadata
    record.write_text(json.dumps(active), encoding="utf-8")
    now[0] = 0.0
    calls.clear()

    def probe_never_ready(_units: list[str]) -> None:
        calls.append(now[0])
        raise OSError("connection refused")

    monkeypatch.setattr(install, "probe_writer_endpoints", probe_never_ready)
    with pytest.raises(backup_snapshot.SafeBackupError) as err_info:
        resume_writers()
    assert calls[-1] == 120
    assert err_info.value.stage == "resume_writers"
    assert err_info.value.safe_code == "writer_health_timeout"


def test_backup_snapshot_safe_diagnostics_and_cli_stderr_redact_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    backup_snapshot, _install, entry = _load_linux_modules(monkeypatch)
    assert backup_snapshot.safe_error_code(TimeoutError("db_pass=XYZ")) == "timeout"
    assert backup_snapshot.safe_error_code(RuntimeError("token=SECRET_VALUE")) == "unexpected_error"

    cli = entry["cli"]
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "umask", lambda _: None, raising=False)
    monkeypatch.setitem(
        sys.modules,
        "native_ops",
        SimpleNamespace(reserved_operation=lambda: None, refresh_cli=lambda *_: None),
    )
    monkeypatch.setitem(cli.__globals__, "lock_file", lambda *_, **__: nullcontext())
    monkeypatch.setitem(cli.__globals__, "Native", lambda: SimpleNamespace())
    monkeypatch.setitem(cli.__globals__, "retention", lambda _: 14)

    def fail_capture(*_args, **_kwargs):
        raise backup_snapshot.SnapshotFailure(
            "quiesce/capture",
            stage="capture_mysql",
            error_type="RuntimeError",
            safe_code="unexpected_error",
        )

    monkeypatch.setitem(cli.__globals__, "snapshot", fail_capture)
    assert cli(["capture"]) == 1
    assert (
        capsys.readouterr().err.strip()
        == "Native backup failed: stage=capture_mysql error=RuntimeError:unexpected_error; no successful backup reported."
    )

    def fail_recover():
        raise backup_snapshot.SafeBackupError(
            "Authorization: Bearer SECRET_TOKEN_123",
            code="writer_health_timeout",
            stage="resume_writers",
        )

    monkeypatch.setitem(cli.__globals__, "resume_writers", fail_recover)
    assert cli(["recover"]) == 1
    recover_err = capsys.readouterr().err.strip()
    assert "SECRET_TOKEN_123" not in recover_err
    assert (
        recover_err
        == "Native backup failed: stage=resume_writers error=SafeBackupError:writer_health_timeout; no successful backup reported."
    )


def test_capture_fresh_redis_succeeds_without_preexisting_dump_rdb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_snapshot, _install, entry = _load_linux_modules(monkeypatch)
    assert backup_snapshot.fresh_rdb(
        backup_snapshot.SaveState(False, True, 100, None),
        backup_snapshot.SaveState(False, True, 100, (1, 99)),
        accepted=True,
    )

    runtime = entry["Native"].capture_fresh_redis.__globals__
    rdb_path = tmp_path / "dump.rdb"
    (tmp_path / "appendonlydir").mkdir()
    monkeypatch.setitem(runtime, "RDB", rdb_path)

    poll = [0]
    validated: list[bytes] = []

    class FakeRedis:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def info(self, _section: str) -> dict[str, object]:
            busy = poll[0] == 1
            if poll[0] == 2 and not rdb_path.exists():
                rdb_path.write_bytes(b"REDIS0011aof-bgsave-rdb")
            return {"rdb_bgsave_in_progress": busy, "rdb_last_bgsave_status": "ok"}

        def lastsave(self) -> datetime:
            return datetime(2026, 12, 17, 9, 30, tzinfo=timezone.utc)

        def bgsave(self) -> bool:
            poll[0] = 1
            return True

    @contextmanager
    def fake_readonly(path: Path):
        with path.open("rb") as handle:
            yield handle

    monkeypatch.setitem(
        runtime,
        "time",
        SimpleNamespace(monotonic=lambda: float(poll[0]), sleep=lambda _s: poll.__setitem__(0, 2)),
    )
    port = SimpleNamespace(
        redis=lambda: FakeRedis(),
        local={"readonly": fake_readonly, "check_rdb": lambda target: validated.append(target.read_bytes())},
    )
    target = tmp_path / "captured.rdb"
    entry["Native"].capture_fresh_redis(port, target)
    assert target.read_bytes() == b"REDIS0011aof-bgsave-rdb"
    assert validated == [b"REDIS0011aof-bgsave-rdb"]


def test_storage_files_ignores_template_catalog_lock_and_rejects_other_hidden_or_symlink(tmp_path: Path) -> None:
    scope = runpy.run_path(str(LINUX / "bin" / "union-backup"))
    storage_files = scope["storage_files"]
    blocked = scope["Blocked"]

    storage = tmp_path / "storage"
    catalog = storage / "01_案件合約 (orders)" / "template-catalog" / "contract_client_copy"
    catalog.mkdir(parents=True)
    catalog_json = catalog / "catalog.json"
    catalog_json.write_text('{"version":1}', encoding="utf-8")
    (catalog / ".catalog.lock").write_bytes(b"0")

    entries = storage_files(storage)
    assert entries == {
        "storage/01_案件合約 (orders)/template-catalog/contract_client_copy/catalog.json": catalog_json,
    }

    for idx, invalid_rel in enumerate((
        Path(".env"),
        Path(".secret"),
        Path("01_案件合約 (orders)/.foo.lock"),
        Path("01_案件合約 (orders)/template-catalog/.catalog.lock"),
        Path("01_案件合約 (orders)/template-catalog/contract_client_copy/.other.lock"),
        Path("secrets/template-catalog/contract_client_copy/.catalog.lock"),
    )):
        bad_storage = tmp_path / f"bad_{idx}"
        bad_file = bad_storage / invalid_rel
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_text("x", encoding="utf-8")
        with pytest.raises(blocked, match="隱藏或安全設定目錄"):
            storage_files(bad_storage)

    sym_storage = tmp_path / "sym_storage"
    sym_dir = sym_storage / "01_案件合約 (orders)" / "template-catalog" / "contract_client_copy"
    sym_dir.mkdir(parents=True)
    target = tmp_path / "outside.txt"
    target.write_text("x", encoding="utf-8")
    try:
        (sym_dir / ".catalog.lock").symlink_to(target)
    except OSError:
        if os.name != "nt":
            raise
    else:
        with pytest.raises(blocked, match="符號連結"):
            storage_files(sym_storage)


@pytest.mark.skipif(os.name == "nt", reason="native capture and authenticated restore use POSIX file descriptors")
def test_shared_shift_templates_capture_archive_manifest_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import zipfile

    _, _, entry = _load_linux_modules(monkeypatch)
    scope = runpy.run_path(str(LINUX / "bin" / "union-backup"))
    storage = tmp_path / "storage"
    storage.mkdir()
    templates = storage / ".shared-shift-templates.json"
    payload = b'{"version":1,"templates":[{"name":"synthetic"}]}'
    templates.write_bytes(payload)
    (storage / ".shared-shift-templates.lock").write_bytes(b"")

    capture = entry["Native"].capture_storage
    monkeypatch.setitem(capture.__globals__, "STORAGE", storage)
    captured = tmp_path / "captured"
    capture(SimpleNamespace(local=scope), captured)
    assert (captured / templates.name).read_bytes() == payload
    assert not (captured / ".shared-shift-templates.lock").exists()

    # The unrelated database snapshots are synthetic fixtures with fixed hashes;
    # exercise the real archive, verification and staging logic without a DB or
    # Redis instance or any live storage.
    sql = tmp_path / "union_db_20261223_010203.zip"
    with zipfile.ZipFile(sql, "w") as archive:
        archive.writestr("union_db_20261223_010203.sql.gz", b"synthetic SQL")
        archive.writestr("receipt.json", b"synthetic receipt")
        archive.writestr("checksum.txt", b"synthetic checksum")
    redis = tmp_path / "registration.rdb"
    redis.write_bytes(b"REDIS0011synthetic")
    sql_hash = hashlib.sha256(sql.read_bytes()).hexdigest()
    redis_hash = hashlib.sha256(redis.read_bytes()).hexdigest()

    def check_sql_fixture(path: Path):
        assert path.name == sql.name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sql_hash
        return "union_db", sql_hash

    def check_rdb_fixture(path: Path):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == redis_hash
        return redis_hash

    runtime = scope["create"].__globals__
    monkeypatch.setitem(runtime, "check_sql", check_sql_fixture)
    monkeypatch.setitem(runtime, "check_rdb", check_rdb_fixture)
    root = tmp_path / "archives"
    root.mkdir()
    key = b"k" * 32
    key_file = tmp_path / "synthetic-key"
    key_file.write_bytes(key)
    key_file.chmod(0o600)
    args = SimpleNamespace(
        key_file=key_file, mysql_backup=sql, storage=captured, redis_rdb=redis, quiesced=True
    )

    archive = scope["create"](args, root, key)
    manifest = scope["verify"](archive, key)
    assert set(manifest["files"]) == {"mysql.zip", "registration.rdb", "storage/.shared-shift-templates.json"}
    assert manifest["files"]["storage/.shared-shift-templates.json"] == {
        "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
    }
    with scope["staged_restore"](archive, key) as (restored, _, _, restored_storage):
        assert restored == manifest
        assert (restored_storage / templates.name).read_bytes() == payload
        assert json.loads((restored_storage / templates.name).read_bytes()) == json.loads(payload)
        assert not (restored_storage / ".shared-shift-templates.lock").exists()
    assert not list(root.glob(".restore-*"))
