"""Synthetic Ubuntu source and target checks; runs only inside the isolated VM pair."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

import pymysql
from infrastructure.db.controlled_file_repository import MySqlControlledFileWorkflowRepository
from infrastructure.file.controlled_file_storage import FileSystemControlledFileStorage
from infrastructure.file.storage_layout import MEDIA_DIRECTORY
from scripts import nas_database_maintenance as nas
from subsystems.controlled_files.workflow import ControlledFileWorkflow
from subsystems.access.totp import _totp_code, totp_step


ROOT = Path(sys.argv[2]).absolute()
PASSWORD = "synthetic-restore-fixture-only-9574"
USER = "synthetic-restore-ci"
MARKER = "Ubuntu restore sentinel 603"
ORIGIN = "http://127.0.0.1:8000"
OFFLINE = sys.argv[1] in {"source-offline", "target-offline"}
ATTACHMENT = Path("01_案件合約 (orders)/ci-fixture.txt" if OFFLINE else "ci-fixture.txt")

CONTROLLED_FIXTURES = (
    ("cf_" + "4" * 32, "staff", "staff_profile_photo", "profile.png", "image/png", b"synthetic fixture photo"),
    ("cf_" + "5" * 32, "contract_signing", "final_signed_contract", "signed.pdf", "application/pdf",
     b"synthetic fixture contract"),
)


def http(path, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    req = Request(ORIGIN + path, data=body, headers={"Content-Type": "application/json", "Origin": ORIGIN})
    with urlopen(req, timeout=8) as response:
        return json.load(response)


class NativeSocketBackup:
    host, port, user, password = "localhost", 3306, "root", ""

    def client_prefix(self, executable):
        return [executable, "--no-defaults", "--protocol=socket"]

    def connect(self, database=None):
        return pymysql.connect(user="root", unix_socket="/run/mysqld/mysqld.sock", database=database,
                               cursorclass=pymysql.cursors.DictCursor, read_timeout=90)


def write_private(path, value):
    if isinstance(value, str):
        value = value.encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(value)


def seed_controlled_files(storage_root):
    storage = FileSystemControlledFileStorage(storage_root)
    with NativeSocketBackup().connect("union_db") as conn, conn.cursor() as cursor:
        for file_id, owner, purpose, filename, mime, content in CONTROLLED_FIXTURES:
            key = f"restore-fixture-{purpose}"
            staged = storage.put_staged(idempotency_key=key, filename=filename, mime_type=mime, content=content)
            folder = MEDIA_DIRECTORY if owner == "staff" else ATTACHMENT.parent.as_posix()
            folder = folder if folder != "." else "contracts"
            (storage_root / folder).mkdir(exist_ok=True)
            locator = (Path(folder) / filename).as_posix() if owner == "staff" else staged.staging_id
            if owner == "staff":
                storage.finalize_staged(staged.staging_id, expected_sha256=staged.sha256_digest,
                                        object_reference=locator)
            values = (owner, "1", key, purpose, folder, filename, mime, len(content), staged.sha256_digest)
            cursor.execute(
                "INSERT INTO controlled_file_staging_objects (staging_id,storage_locator,owner_type,subject_reference,"
                "object_key,purpose,logical_folder,original_filename,content_type,size_bytes,content_sha256,"
                "staging_state,staging_version,idempotency_key,command_fingerprint,created_by_actor,"
                "expires_at_utc,applied_at_utc) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'applied',2,%s,%s,'restore-ci',"
                "UTC_TIMESTAMP(6)+INTERVAL 1 DAY,UTC_TIMESTAMP(6))",
                (staged.staging_id, staged.staging_id, *values, key, staged.sha256_digest),
            )
            cursor.execute(
                "INSERT INTO controlled_file_objects (opaque_object_id,source_staging_id,owner_type,subject_reference,"
                "object_key,purpose,logical_folder,filename,content_type,size_bytes,content_sha256,"
                "storage_locator,version_number,created_by_actor) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,'restore-ci')",
                (file_id, cursor.lastrowid, *values, locator),
            )
        conn.commit()



def source():
    enrollment = http("/api/v1/admin/setup", {"username": USER, "password": PASSWORD, "display_name": MARKER})["enrollment"]
    seed = parse_qs(urlsplit(enrollment["provisioning_uri"]).query)["secret"][0]
    setup_code = _totp_code(seed, totp_step(datetime.now(timezone.utc)))
    completed = http("/api/v1/admin/auth/enrollment/challenges/" + enrollment["challenge_id"] + "/verify",
                     {"challenge_token": enrollment["challenge_token"], "totp_code": setup_code})
    assert len(completed["data"]["recovery_codes"]) > 0
    ROOT.mkdir(mode=0o700)
    write_private(ROOT / "source-totp", Path("/etc/union/secrets/totp-key").read_bytes())
    write_private(ROOT / "source-hmac", Path("/etc/union/secrets/account-receipt-hmac-key").read_bytes())
    write_private(ROOT / "synthetic-verifier-seed", seed)
    write_private(ROOT / "synthetic-root-password", PASSWORD)
    write_private(ROOT / "pack-key", os.urandom(48).hex())
    storage = Path("/var/lib/union/storage")
    (storage / ATTACHMENT).parent.mkdir(parents=True, exist_ok=True)
    (storage / ATTACHMENT).write_text(MARKER)
    (storage / ATTACHMENT).chmod(0o600)
    # Freeze app writers and use the canonical export transport against the
    # source's local MySQL socket, never an imported/off-box data set.
    subprocess.run(["systemctl", "stop", "union-app", "union-worker", "union-reg-intake", "union-reg-verifier"], check=True)
    copied = ROOT / "storage"
    copied.mkdir(mode=0o700)
    (copied / ATTACHMENT).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(storage / ATTACHMENT, copied / ATTACHMENT)
    seed_controlled_files(copied)
    mysql = ROOT / "mysql"
    mysql.mkdir(mode=0o700)
    nas.reader = lambda _: NativeSocketBackup()
    sql = nas.backup({"database": "union_db"}, operation_root=mysql)
    rdb = ROOT / "rdb"
    rdb.mkdir(mode=0o700)
    sock = rdb / "socket"
    subprocess.run(["redis-server", "--port", "0", "--unixsocket", str(sock), "--unixsocketperm", "700",
                    "--dir", str(rdb), "--save", "", "--daemonize", "yes", "--pidfile", str(rdb / "redis.pid")], check=True)
    try:
        def cli(*args):
            return subprocess.check_output(["redis-cli", "-s", str(sock), "--raw", *args], text=True).strip()

        assert cli("SET", "registration:restore-ci-603", MARKER) == "OK"
        assert cli("SAVE") == "OK"
    finally:
        subprocess.run(["redis-cli", "-s", str(sock), "SHUTDOWN", "NOSAVE"], check=True)
    env = {**os.environ, "PYTHONPATH": "/opt/union/current:/opt/union/current/vendor"}
    def pack(folder, dump):
        subprocess.run([sys.executable, "/opt/union/current/deploy/linux/bin/union-backup", "--root", str(folder),
                        "--key-file", str(ROOT / "pack-key"), "now", "--quiesced", "--mysql-backup", str(dump),
                        "--storage", str(copied), "--redis-rdb", str(rdb / "dump.rdb")], env=env, check=True)

    compatible = ROOT / "compatible"
    compatible.mkdir(mode=0o700)
    if OFFLINE:
        legacy = "lu_nas_offline_fixture"
        config = NativeSocketBackup()
        with config.connect() as conn, conn.cursor() as cursor:
            cursor.execute("CREATE DATABASE lu_nas_offline_fixture CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        nas._restore_import(config, legacy, sql)
        with config.connect(legacy) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT display_name FROM admin_users WHERE username=%s", (USER,))
            assert cursor.fetchone() == {"display_name": MARKER}
        legacy_export = mysql / "legacy"
        legacy_export.mkdir(mode=0o700)
        legacy_zip = nas.backup({"database": legacy}, operation_root=legacy_export)
        assert nas.validate_backup(legacy_zip)["database"] == legacy
        migration = "/opt/union/current/scripts/windows_migration_backup.py"
        subprocess.run([sys.executable, migration, "--mysql-backup", str(legacy_zip),
                        "--storage-root", str(copied), "--redis-rdb", str(rdb / "dump.rdb"),
                        "--old-env", "/etc/union/union.env", "--handoff-dir", str(compatible),
                        "--backup-key-file", str(ROOT / "pack-key"), "--quiesced"], env=env, check=True)
        assert (compatible / "totp-key").read_bytes() == (ROOT / "source-totp").read_bytes()
        assert (compatible / "account-receipt-hmac-key").read_bytes() == (ROOT / "source-hmac").read_bytes()
        for name in ("totp-key", "account-receipt-hmac-key", "receipt-hmac.sha256"):
            (compatible / name).unlink()  # use the independently saved recovery keys
    else:
        pack(compatible, sql)
    # Authentic encryption and canonical ZIP, but not current-release schema.
    with NativeSocketBackup().connect("union_db") as conn, conn.cursor() as cursor:
        cursor.execute("ALTER TABLE admin_totp_factors DROP COLUMN seed_ciphertext")
    incompatible = ROOT / "incompatible"
    incompatible.mkdir(mode=0o700)
    # Canonical ZIP names use second precision, independent of the source schema.
    incompatible_export = mysql / "incompatible"
    incompatible_export.mkdir(mode=0o700)
    incompatible_sql = nas.backup({"database": "union_db"}, operation_root=incompatible_export)
    pack(incompatible, incompatible_sql)
    for disposable in (mysql, copied, rdb):
        shutil.rmtree(disposable)
    print("Source: real MySQL export, controlled file and Redis snapshots packaged.")


def target():
    assert json.loads(Path("/var/lib/union/restore-completed.json").read_text())["phase"] == "completed"
    with NativeSocketBackup().connect("union_db") as conn, conn.cursor() as cursor:
        cursor.execute("SELECT display_name FROM admin_users WHERE username=%s", (USER,))
        assert cursor.fetchone() == {"display_name": MARKER}
    file = Path("/var/lib/union/storage") / ATTACHMENT
    assert file.read_text() == MARKER and file.stat().st_mode & 0o777 == 0o600 and file.owner() == "union-app"
    with NativeSocketBackup().connect("union_db") as conn:
        workflow = ControlledFileWorkflow(MySqlControlledFileWorkflowRepository(conn),
                                          FileSystemControlledFileStorage(Path("/var/lib/union/storage")),
                                          None, None)
        for file_id, _, _, filename, mime, content in CONTROLLED_FIXTURES:
            downloaded = workflow.download(file_id)
            assert (downloaded.filename, downloaded.content_type, downloaded.content) == (filename, mime, content)
    for staged, installed in (("source-totp", "totp-key"), ("source-hmac", "account-receipt-hmac-key")):
        assert hashlib.file_digest((ROOT / staged).open("rb"), "sha256").hexdigest() == hashlib.file_digest(
            (Path("/etc/union/secrets") / installed).open("rb"), "sha256").hexdigest()
    auth = (Path("/etc/union/secrets") / "reg-admin-redis-pass").read_text()
    command = ["redis-cli", "--no-auth-warning", "--user", "registration-admin", "-p", "6380",
               "GET", "registration:restore-ci-603"]
    assert subprocess.check_output(command, text=True, env={**os.environ, "REDISCLI_AUTH": auth}).strip() == MARKER
    assert http("/api/v1/admin/setup") == {"required": False}
    seed = (ROOT / "synthetic-verifier-seed").read_text()
    challenge = http("/api/v1/admin/auth/login/challenges", {"username": USER, "password": PASSWORD})["data"]
    result = http("/api/v1/admin/auth/login/challenges/" + challenge["challenge_id"] + "/verify",
                  {"challenge_token": challenge["challenge_token"],
                   "factor_code": _totp_code(seed, totp_step(datetime.now(timezone.utc)))})
    assert result["data"]["admin"]["is_root"] and result["data"]["admin"]["username"] == USER
    print("Target: real MySQL, original root login, Redis, and photo and signed contract downloads match.")


{"source": source, "source-offline": source, "target": target, "target-offline": target}[sys.argv[1]]()
