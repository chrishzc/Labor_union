from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from deploy.linux.backup_snapshot import SaveState, fresh_rdb, snapshot


class Fake:
    def __init__(self, root, *, upload_fails=False, bad_receipt=False, quiesce_fails=False):
        self.root = root
        self.events = []
        self.quiesced = False
        self.upload_fails = upload_fails
        self.bad_receipt = bad_receipt
        self.quiesce_fails = quiesce_fails

    def validate_configuration(self):
        return True

    @contextmanager
    def quiesce_writers(self):
        if self.quiesce_fails:
            raise RuntimeError("cannot prove quiesced")
        self.quiesced = True
        try:
            yield
        finally:
            self.quiesced = False

    def capture_canonical_mysql(self, directory):
        assert self.quiesced
        self.events.append("mysql")
        return directory / "canonical.zip"

    def validate_canonical_mysql(self, archive):
        assert self.quiesced
        self.events.append("sql validated")

    def capture_storage(self, destination):
        assert self.quiesced
        self.events.append("storage")

    def capture_fresh_redis(self, destination):
        assert self.quiesced
        self.events.append("redis")

    def encrypt_and_verify(self, mysql, storage, redis):
        assert not self.quiesced
        self.events.append("encrypt")
        result = self.root / "union-20261215T033000Z-aaaaaaaaaaaa.backup"
        result.write_bytes(b"synthetic ciphertext")
        return result

    def upload_verified(self, archive):
        assert not self.quiesced
        self.events.append("upload")
        if self.upload_fails:
            raise RuntimeError("SECRET")
        return {"status": "verified_upload", "bucket": "test-bucket", "object": f"backup/{archive.name}",
                "generation": "123", "bytes": archive.stat().st_size,
                "local_sha256": "0" * 64 if self.bad_receipt else hashlib.sha256(archive.read_bytes()).hexdigest()}


class BackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        self.root, self.stage = directory / "archives", directory / "staging"
        self.root.mkdir(mode=0o700)
        self.old = self.root / "union-20261214T033000Z-bbbbbbbbbbbb.backup"
        self.old.write_bytes(b"old")

    def test_success_order_receipt_and_rotation(self):
        fake = Fake(self.root)
        current = snapshot(fake, self.root, self.stage, keep=1)
        self.assertEqual(fake.events, ["mysql", "sql validated", "storage", "redis", "encrypt", "upload"])
        receipt = self.root / "receipts" / f"{current.name}.receipt.json"
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.old.exists())
        self.assertTrue(current.is_file())
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_upload_failure_redacts_secret_and_preserves_old(self):
        fake = Fake(self.root, upload_fails=True)
        with self.assertRaisesRegex(RuntimeError, "^snapshot failed during remote verification$"):
            snapshot(fake, self.root, self.stage, keep=1)
        self.assertTrue(self.old.is_file())
        self.assertEqual(len(list(self.root.glob("*.backup"))), 2)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_wrong_receipt_does_not_rotate(self):
        fake = Fake(self.root, bad_receipt=True)
        with self.assertRaisesRegex(RuntimeError, "remote verification"):
            snapshot(fake, self.root, self.stage, keep=1)
        self.assertTrue(self.old.is_file())
        self.assertEqual(list((self.root / "receipts").iterdir()), [])

    def test_unconfirmed_quiesce_fails_before_data_capture(self):
        fake = Fake(self.root, quiesce_fails=True)
        with self.assertRaisesRegex(RuntimeError, "quiesce/capture"):
            snapshot(fake, self.root, self.stage, keep=1)
        self.assertEqual(fake.events, [])
        self.assertTrue(self.old.is_file())

    def test_drive_receipt_is_verified_and_published_before_rotation(self):
        class Drive(Fake):
            def upload_verified(self, archive):
                raw = archive.read_bytes()
                return {"status": "verified_upload", "provider": "gdrive", "archive": archive.name,
                        "drive_id": "shared-drive-0001", "folder_id": "backup-folder-001", "file_id": "drive-file-00001",
                        "bytes": len(raw), "local_sha256": hashlib.sha256(raw).hexdigest(),
                        "md5_hex": hashlib.md5(raw, usedforsecurity=False).hexdigest()}

        class InvalidDrive(Drive):
            def upload_verified(self, archive):
                return {**super().upload_verified(archive), "md5_hex": "0" * 32}

        with self.assertRaisesRegex(RuntimeError, "remote verification"):
            snapshot(InvalidDrive(self.root), self.root, self.stage, keep=1)
        self.assertTrue(self.old.is_file())
        self.assertEqual(list((self.root / "receipts").iterdir()), [])
        working = Drive(self.root)
        archive = snapshot(working, self.root, self.stage, keep=1)
        receipt = self.root / "receipts" / f"{archive.name}.receipt.json"
        self.assertFalse(self.old.exists())
        self.assertEqual(json.loads(receipt.read_bytes()), working.upload_verified(archive))
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def test_redis_same_second_fresh_inode_only(self):
        before = SaveState(False, True, 123, (1, 15))
        self.assertTrue(fresh_rdb(before, SaveState(False, True, 123, (1, 16)), accepted=True))
        self.assertTrue(fresh_rdb(SaveState(False, True, 123, None), SaveState(False, True, 123, (1, 16)), accepted=True))
        for after in [before, SaveState(False, False, 124, (1, 16)), SaveState(True, True, 124, (1, 16)),
                      SaveState(False, True, 122, (1, 16))]:
            self.assertFalse(fresh_rdb(before, after, accepted=True))
        self.assertFalse(fresh_rdb(before, SaveState(False, True, 124, (1, 16)), accepted=False))

    def test_snapshot_failure_captures_stage_and_redacts_secrets(self):
        fake = Fake(self.root)

        def fail_redis(_destination):
            raise RuntimeError("redis password=SUPER_SECRET_VALUE")

        fake.capture_fresh_redis = fail_redis
        with self.assertRaises(RuntimeError) as error_info:
            snapshot(fake, self.root, self.stage, keep=1)
        failure = error_info.exception
        self.assertEqual(failure.stage, "capture_redis")
        self.assertEqual(failure.error_type, "RuntimeError")
        self.assertEqual(failure.safe_code, "unexpected_error")
        self.assertNotIn("SUPER_SECRET_VALUE", str(failure))


def test_native_acl_is_dedicated_without_data_commands():
    from pathlib import Path
    from deploy.linux.registration_redis import render_acl

    template = Path("deploy/linux/configs/redis-registration-users.acl.tmpl").read_bytes()
    rendered = render_acl(template, b"fixture-intake", b"fixture-admin", b"fixture-backup")
    row = next(line for line in rendered.splitlines() if line.startswith(b"user registration-backup "))
    _, _, on, digest, *grants = row.split()
    assert on == b"on" and digest.startswith(b"#") and len(digest) == 65
    assert set(grants) == {b"-@all", b"+ping", b"+info", b"+lastsave", b"+bgsave"}
    assert b"fixture-backup" not in rendered
    assert b"@BACKUP@" not in rendered
    for user in (b"registration-admin", b"registration-intake"):
        original = next(line for line in template.splitlines() if line.startswith(b"user " + user))
        actual = next(line for line in rendered.splitlines() if line.startswith(b"user " + user))
        assert original.split()[4:] == actual.split()[4:]


def test_services_expose_same_capture_and_keep_timer_disabled():
    from pathlib import Path

    linux = Path("deploy/linux")
    service = (linux / "systemd/union-backup.service").read_text()
    ctl = (linux / "bin/unionctl").read_text()
    install = (linux / "install.py").read_text()
    assert "ExecStart=/opt/union/bin/unionctl backup _capture\n" in service
    assert "ExecStopPost=/opt/union/bin/unionctl backup _recover\n" in service
    assert "ConditionPathIsExecutable" not in service
    assert "OnFailure=union-alert@union-backup.service" in service
    assert 'delegate backup-snapshot run "$@"' in ctl
    assert '"var/lib/union/backup-staging", 0o700' in install
    assert '"union-backup.timer"' not in install


def test_storage_files_ignores_contract_template_catalog_lock_only(tmp_path: Path):
    import os
    import runpy
    import pytest

    scope = runpy.run_path("deploy/linux/bin/union-backup")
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


def test_storage_snapshot_admits_only_root_shared_shift_template_files(tmp_path: Path):
    import os
    import runpy
    import pytest

    scope = runpy.run_path("deploy/linux/bin/union-backup")
    storage_files = scope["storage_files"]
    archive_name_is_safe = scope["archive_name_is_safe"]
    blocked = scope["Blocked"]

    storage = tmp_path / "storage"
    storage.mkdir()
    template = storage / ".shared-shift-templates.json"
    template.write_text('{"version":1}', encoding="utf-8")
    (storage / ".shared-shift-templates.lock").write_bytes(b"")
    assert storage_files(storage) == {"storage/.shared-shift-templates.json": template}

    assert archive_name_is_safe("storage/.shared-shift-templates.json")
    assert not archive_name_is_safe("storage/sub/.shared-shift-templates.json")
    assert not archive_name_is_safe("storage/.shared-shift-templates.lock")
    assert not archive_name_is_safe("storage/sub/.shared-shift-templates.lock")

    subdir = storage / "sub"
    subdir.mkdir()
    for name in (".shared-shift-templates.json", ".shared-shift-templates.lock"):
        unexpected = subdir / name
        unexpected.write_bytes(b"synthetic")
        with pytest.raises(blocked, match="隱藏或安全設定目錄"):
            storage_files(storage)
        unexpected.unlink()

    # A normal lock file is ignored, not arbitrary links or special files.
    lock = storage / ".shared-shift-templates.lock"
    lock.unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(lock)
        with pytest.raises(blocked, match="非普通檔"):
            storage_files(storage)
        lock.unlink()

    outside = tmp_path / "outside"
    outside.write_bytes(b"synthetic")
    try:
        lock.symlink_to(outside)
    except OSError:
        if os.name != "nt":
            raise
    else:
        with pytest.raises(blocked, match="符號連結"):
            storage_files(storage)
