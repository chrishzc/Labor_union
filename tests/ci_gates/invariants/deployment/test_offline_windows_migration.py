"""Offline Windows packaging contract; no production credentials or sockets."""
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import zipfile

import pytest

from scripts import windows_migration_backup as migration

ROOT = Path(__file__).resolve().parents[4]
TIME = "20261215_034000"


def private_dir(path):
    path.mkdir(mode=0o700)
    if os.name == "nt":
        sid = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value"], text=True,
        ).strip()
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
                       check=True, stdout=subprocess.DEVNULL)
    return path


def source_zip(root, db="lu_nas_window_fixture"):
    folder = root / "2026-12"
    folder.mkdir()
    stem = f"union_db_{TIME}"
    payload = b"CREATE TABLE example (id INT);\nINSERT INTO example VALUES (42);\n-- Dump completed on 2026-12-15\n"
    sql = gzip.compress(payload, mtime=0)
    sha = hashlib.sha256(sql).hexdigest()
    path = folder / f"{stem}.zip"
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr(stem + ".sql.gz", sql)
        bundle.writestr(stem + ".sql.gz.sha256", f"{sha}  {stem}.sql.gz\n")
        bundle.writestr(stem + ".json", json.dumps({
            "format": "nas-sql-backup/v2", "status": "completed", "database": db, "host": "localhost",
            "bundle": path.name, "archive": stem + ".sql.gz", "month": folder.name,
            "size": len(sql), "sha256": sha, "sql_size": len(payload),
            "sql_sha256": hashlib.sha256(payload).hexdigest(),
            "inventory": {"charset": "utf8mb4", "events": [], "tables": [{"name": "example", "kind": "BASE TABLE"}]},
        }))
    return path


@pytest.fixture
def given(tmp_path):
    private = private_dir(tmp_path / "private")
    output = private_dir(tmp_path / "transfer")
    old = private / "old.env"
    old.write_text(
        "ACCESS_CONTROL_TOTP_ACTIVE_KEY_VERSION=v1\nACCESS_CONTROL_TOTP_KEYRING=v1:"
        + base64.urlsafe_b64encode(b"t" * 32).decode()
        + "\nACCESS_CONTROL_ACCOUNT_RECEIPT_HMAC_KEY=" + base64.urlsafe_b64encode(b"h" * 32).decode()
        + "\nDB_PASSWORD=synthetic-not-for-export\n", encoding="utf-8",
    )
    old.chmod(0o600)
    storage = tmp_path / "storage"
    for name in (*migration.STORAGE[:1], "05_資料庫冷備份 (db_backups)", "_staging"):
        (storage / name).mkdir(parents=True)
    (storage / migration.STORAGE[0] / "合約.txt").write_bytes(b"local only")
    (storage / "_staging" / "excluded.txt").write_bytes(b"do not copy")
    (storage / migration.STORAGE[0] / ".catalog.lock").write_bytes(b"0")
    rdb = tmp_path / "dump.rdb"
    rdb.write_bytes(b"REDIS0009\xff" + bytes(8))
    sql = source_zip(tmp_path)
    return ["--mysql-backup", str(sql), "--storage-root", str(storage), "--redis-rdb", str(rdb),
            "--old-env", str(old), "--handoff-dir", str(output)], output, old, storage, sql


def test_offline_inputs_and_truthful_archive(given, capsys):
    args, out, old, storage, sql = given
    before = (old.read_bytes(), sql.read_bytes())
    assert migration.main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["written"] is False
    assert not list(out.iterdir())
    assert migration.main([*args, "--quiesced"]) == 0
    observed = capsys.readouterr()
    result = json.loads(observed.out)
    assert result["source_database"] == "lu_nas_window_fixture"
    assert "synthetic-not-for-export" not in observed.out + observed.err
    envelope = runpy.run_path(str(ROOT / "deploy/linux/bin/union-backup"))
    file = out / result["archive"]
    manifest = envelope["verify"](file, (out / "backup.key").read_bytes(), reader=migration.readonly)
    assert manifest["source_database"] == "lu_nas_window_fixture"
    assert set(manifest["files"]) == {"mysql.zip", "registration.rdb", f"storage/{migration.STORAGE[0]}/合約.txt"}
    assert (out / "archive.sha256").read_text() == hashlib.sha256(file.read_bytes()).hexdigest()
    assert len((out / "totp-key").read_bytes()) == 43
    assert len((out / "account-receipt-hmac-key").read_bytes()) == 43
    assert before == (old.read_bytes(), sql.read_bytes())
    assert migration.main([*args, "--quiesced"]) == 1
    assert hashlib.sha256(file.read_bytes()).hexdigest() == result["sha256"]


@pytest.mark.parametrize("fault", ["unconfirmed", "hidden-file", "legacy-key-version"])
def test_bad_input_leaves_output_empty(given, fault, capsys):
    args, out, old, storage, _ = given
    if fault == "hidden-file":
        (storage / migration.STORAGE[0] / ".env").write_bytes(b"do not package")
    if fault == "legacy-key-version":
        old.write_text(old.read_text().replace("=v1\n", "=v2\n"))
    assert migration.main(args if fault == "unconfirmed" else [*args, "--quiesced"]) == 1
    assert not list(out.iterdir())
    diagnostic = capsys.readouterr().err
    expected = {
        "unconfirmed": "--quiesced",
        "hidden-file": "隱藏",
        "legacy-key-version": "單一 v1",
    }
    assert expected[fault] in diagnostic and "do not package" not in diagnostic


def test_shared_handoff_denied_even_for_dry_run(given, capsys):
    args, out, _, _, _ = given
    if os.name == "nt":
        subprocess.run(["icacls", str(out), "/grant", "*S-1-1-0:(R)"], check=True, stdout=subprocess.DEVNULL)
        reason = "extra-principal"
    else:
        out.chmod(0o755)
        reason = "0700"
    assert migration.main([*args, "--dry-run"]) == 1
    assert reason in capsys.readouterr().err
    assert not list(out.iterdir())


@pytest.mark.parametrize("staging_root", ["_staging", ".controlled-file-staging"])
def test_windows_archive_includes_only_controlled_staging_objects(given, capsys, staging_root):
    args, out, _, storage, _ = given
    staging_id = "cfs_00000000000040008000000000000000"
    record = storage / staging_root / "objects" / "cf" / staging_id
    record.mkdir(parents=True)
    (record / "metadata.json").write_text('{"staging_id":"' + staging_id + '"}')
    (record / "payload.bin").write_bytes(b"synthetic staged attachment")
    (record / "union.env").write_text("not a recovery asset")
    assert migration.main([*args, "--quiesced"]) == 0
    manifest = migration.ARCHIVE["verify"](out / json.loads(capsys.readouterr().out)["archive"],
                                           (out / "backup.key").read_bytes(), reader=migration.readonly)
    prefix = f"storage/_staging/objects/cf/{staging_id}/"
    assert {name for name in manifest["files"] if name.startswith("storage/_staging")} == {
        prefix + "metadata.json", prefix + "payload.bin",
    }
