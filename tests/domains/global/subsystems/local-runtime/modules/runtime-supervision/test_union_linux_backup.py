"""Ubuntu recovery bundle uses only isolated files; no running DB or provider."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

CLI = Path.cwd() / "deploy/linux/bin/union-backup"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def local_backup(tmp_path):
    root = tmp_path / "backups"
    root.mkdir(mode=0o700)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    key = secrets / "backup-passphrase"
    key.write_bytes(b"fixture-only-passphrase-32-bytes-plus")
    key.chmod(0o600)
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "document.pdf").write_bytes(b"synthetic-business-file-only")
    rdb = tmp_path / "dump.rdb"
    rdb.write_bytes(b"REDIS0010fixture-rdb-content")
    tools = tmp_path / "bin"
    tools.mkdir()
    validator = tools / "redis-check-rdb"
    # Replaces external Redis binary only; exact bytes must be passed via open fd.
    validator.write_text("#!/bin/sh\ntest \"$(cat \"$1\")\" = REDIS0010fixture-rdb-content\n")
    validator.chmod(0o755)
    sql_parent = tmp_path / "2026-12"
    sql_parent.mkdir()
    base = "union_db_20261212_180000"
    bundle = sql_parent / f"{base}.zip"
    sql = b"CREATE TABLE test (n INT);\n-- Dump completed on 2026-12-12\n"
    encoded = gzip.compress(sql, mtime=0)
    receipt = {
        "format": "nas-sql-backup/v2", "status": "completed",
        "bundle": bundle.name, "archive": f"{base}.sql.gz", "month": sql_parent.name,
        "sha256": sha(encoded), "size": len(encoded), "sql_sha256": sha(sql), "sql_size": len(sql),
        "database": "lu_test_source", "host": "127.0.0.1", "port": 3306,
    }
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr(f"{base}.sql.gz", encoded)
        archive.writestr(f"{base}.sql.gz.sha256", sha(encoded) + f"  {base}.sql.gz\n")
        archive.writestr(f"{base}.json", json.dumps(receipt))

    def call(*args):
        env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"])
        return subprocess.run([sys.executable, str(CLI), "--root", str(root), "--key-file", str(key), *args],
                              text=True, capture_output=True, env=env, check=False)

    def create(*extra):
        return call("now", "--mysql-backup", str(bundle), "--storage", str(storage), "--redis-rdb", str(rdb), *extra)

    return root, key, storage, rdb, bundle, call, create


def test_encrypted_bundle_reads_back_and_plans_only_distinct_disposable_target(local_backup):
    root, key, _, _, _, call, create = local_backup
    result = create("--quiesced")
    assert result.returncode == 0, result.stderr
    filename = json.loads(result.stdout)["archive"]
    encrypted = root / filename
    assert encrypted.stat().st_mode & 0o777 == 0o600
    assert b"synthetic-business-file-only" not in encrypted.read_bytes()
    assert key.read_bytes() not in encrypted.read_bytes()
    verified = call("verify", filename)
    assert json.loads(verified.stdout) == {"status": "verified_local", "source_database": "lu_test_source"}
    planned = call("restore-plan", filename, "--target-db", "lu_test_new")
    assert json.loads(planned.stdout) == {
        "status": "verified_preflight_only", "source_database": "lu_test_source",
        "target_database": "lu_test_new", "database_checked": False, "restored": False,
    }
    for invalid in ("union_db", "LU_TEST_SOURCE", "lu_test_source"):
        assert call("restore-plan", filename, "--target-db", invalid).returncode == 1
    assert json.loads(call("list").stdout)["candidates"] == [filename]


@pytest.mark.parametrize("cause", ["no-quiesce", "redis", "sql", "secret-link", "symlink", "key-mode", "secret-name"])
def test_backup_checks_inputs_and_never_publishes_on_failure(local_backup, cause):
    root, key, storage, rdb, bundle, _, create = local_backup
    if cause == "redis":
        rdb.write_bytes(b"REDIS0010truncated")
    elif cause == "sql":
        bundle.write_bytes(b"not a zip")
    elif cause == "secret-link":
        os.link(key, storage / "innocent")
    elif cause == "symlink":
        (storage / "symlink").symlink_to(key)
    elif cause == "key-mode":
        key.chmod(0o644)
    elif cause == "secret-name":
        (storage / "union.env").touch()
    result = create(*(() if cause == "no-quiesce" else ("--quiesced",)))
    assert result.returncode == 1
    assert not result.stdout
    assert list(root.iterdir()) == []
    assert key.read_text() not in result.stderr


@pytest.mark.parametrize("cause", ["ciphertext", "different-key", "truncate"])
def test_verify_rejects_tampered_envelope_without_done_receipt(local_backup, cause):
    root, key, _, _, _, call, create = local_backup
    out = create("--quiesced")
    assert out.returncode == 0, out.stderr
    filename = json.loads(out.stdout)["archive"]
    path = root / filename
    data = bytearray(path.read_bytes())
    if cause == "ciphertext":
        data[len(data) // 2] ^= 1
        path.write_bytes(data)
    elif cause == "truncate":
        path.write_bytes(data[:-20])
    else:
        key.write_bytes(b"different-passphrase-with-fixture-length")
    result = call("restore-plan", filename, "--target-db", "lu_test_new")
    assert result.returncode == 1
    assert not result.stdout
    assert list(root.iterdir()) == [path]
