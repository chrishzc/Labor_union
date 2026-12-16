"""Ubuntu recovery bundle uses only isolated files; no running DB or provider."""
import argparse
import gzip
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import runpy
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


def test_remote_fetch_round_trip_uses_real_encrypted_backup_verifier(local_backup, tmp_path):
    root, key, _, _, _, call, create = local_backup
    created = create("--quiesced")
    assert created.returncode == 0, created.stderr
    filename = json.loads(created.stdout)["archive"]
    encrypted = (root / filename).read_bytes()
    (root / filename).unlink()
    receipt = tmp_path / "upload.json"
    receipt.write_text(json.dumps({
        "status": "verified_upload", "bucket": "fixture-backups", "object": f"fixture/{filename}",
        "generation": "51", "bytes": len(encrypted), "local_sha256": sha(encrypted),
    }))
    token_file = tmp_path / "token"
    token_file.write_text("fixture-read-token")
    token_file.chmod(0o600)

    class ReadOnlyProvider:
        def __init__(self):
            self.media = BytesIO(encrypted)

        def request(self, method, _endpoint, *, headers):
            assert method == "GET" and headers["Authorization"] == "Bearer fixture-read-token"

        def getresponse(self):
            return self

        def close(self):
            pass

        status = 200

        def read(self, maximum):
            return self.media.read(maximum)

    app = runpy.run_path(str(CLI.with_name("union-backup-upload")))
    args = argparse.Namespace(
        root=root, key_file=key, token_file=token_file,
        bucket="fixture-backups", prefix="fixture", fetch_receipt=receipt,
    )
    assert app["run_fetch"](args, connect=lambda *_args, **_kwargs: ReadOnlyProvider())["restored"] is False
    assert (root / filename).read_bytes() == encrypted
    assert json.loads(call("verify", filename).stdout)["source_database"] == "lu_test_source"


def test_restore_plan_authenticates_all_components_before_admitting_backup(local_backup):
    root, _, _, _, _, call, create = local_backup
    created = create("--quiesced")
    assert created.returncode == 0, created.stderr
    name = json.loads(created.stdout)["archive"]
    # Re-run the actual restore-plan entry after the destination's RDB checker
    # rejects the same file (e.g. the target Redis version cannot load it).
    checker = root.parent / "bin" / "redis-check-rdb"
    checker.write_text("#!/bin/sh\nexit 1\n")
    result = call("restore-plan", name, "--target-db", "lu_test_new")
    assert result.returncode == 1
    assert "RDB" in result.stderr
    # Verification/inspection stays separate from admission for restoration.
    assert call("verify", name).returncode == 0
    assert [p.name for p in root.iterdir()] == [name]


def test_registered_photo_and_signed_contract_download_after_empty_restore(local_backup, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from infrastructure.file.controlled_file_storage import FileSystemControlledFileStorage
    from subsystems.controlled_files.contracts import ControlledFileStorageError
    from subsystems.controlled_files.workflow import ControlledFileWorkflow

    root, key, storage, _, _, _, create = local_backup
    source = FileSystemControlledFileStorage(storage)
    photo = source.put_staged(idempotency_key="photo", filename="profile.png", mime_type="image/png",
                              content=b"synthetic staff photo")
    contract = source.put_staged(idempotency_key="signed", filename="signed.pdf", mime_type="application/pdf",
                                 content=b"synthetic signed contract")
    (storage / "staff").mkdir()
    source.finalize_staged(photo.staging_id, expected_sha256=photo.sha256_digest,
                           object_reference="staff/profile.png")
    (storage / "_staging" / "secrets").mkdir()
    (storage / "_staging" / "secrets" / "union.env").write_text("not in archive")
    result = create("--quiesced")
    assert result.returncode == 0, result.stderr
    archive = root / json.loads(result.stdout)["archive"]
    backend = runpy.run_path(str(CLI))
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    with backend["staged_restore"](archive, backend["read_key"](key)) as (manifest, _, _, restored):
        files = manifest["files"]
        photo_dir = f"storage/_staging/objects/cf/{photo.staging_id}"
        contract_dir = f"storage/_staging/objects/cf/{contract.staging_id}"
        assert {f"{photo_dir}/metadata.json", f"{contract_dir}/metadata.json",
                f"{contract_dir}/payload.bin", "storage/staff/profile.png"} <= files.keys()
        assert f"{photo_dir}/payload.bin" not in files
        assert not any("union.env" in path or "idempotency" in path for path in files)
        ids = ("cf_" + "1" * 32, "cf_" + "2" * 32)
        references = {identity: SimpleNamespace(staging_id=record.staging_id, readback=record)
                      for identity, record in zip(ids, (photo, contract), strict=True)}
        workflow = ControlledFileWorkflow(SimpleNamespace(get_download_reference=references.get),
                                          FileSystemControlledFileStorage(restored), None, None)
        assert workflow.download(ids[0]).content == b"synthetic staff photo"
        assert workflow.download(ids[1]).content == b"synthetic signed contract"
        snapshot_check = FileSystemControlledFileStorage(restored, max_staging_bytes=1)
        for record in (photo, contract):
            snapshot_check.verify_registered_size(record.staging_id,
                                                  expected_sha256=record.sha256_digest, expected_size=record.size_bytes)
        (restored / "staff" / "profile.png").write_bytes(b"not the registered photo")
        with pytest.raises(ControlledFileStorageError):
            snapshot_check.verify_registered_size(photo.staging_id, expected_sha256=photo.sha256_digest,
                                                  expected_size=photo.size_bytes)
        with pytest.raises(ControlledFileStorageError, match="完整性"):
            workflow.download(ids[0])


@pytest.mark.parametrize("member", ["metadata.json", "payload.bin"])
def test_backup_rejects_linked_staging_records(local_backup, member):
    root, key, storage, _, _, _, create = local_backup
    record = storage / "_staging" / "objects" / "cf" / "cfs_00000000000040008000000000000000"
    record.mkdir(parents=True)
    (record / "metadata.json").write_text("{}")
    (record / member).unlink(missing_ok=True)
    (record / member).symlink_to(key)
    result = create("--quiesced")
    assert result.returncode == 1
    assert not list(root.iterdir())
    assert key.read_text() not in result.stderr
