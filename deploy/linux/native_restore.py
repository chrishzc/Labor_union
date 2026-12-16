"""One-time restore into an unused Ubuntu installation; never replace a deployment."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import pwd
import re
import runpy
import secrets
import shutil
import stat
import subprocess
import tempfile
import time


OPT = Path("/opt/union")
CONFIG = Path("/etc/union")
DATA = Path("/var/lib/union")
REG = Path("/var/lib/redis-registration")
LINK = Path("/usr/local/bin/unionctl")
CONFIRM = "RESTORE union_db"
PRIVATE_MYSQL_INITIALIZE_TIMEOUT = 1800
SCOPED_MYSQL_IMPORT_TIMEOUT = 1800
SCOPED_MYSQL_IMPORT_CLEANUP_GRACE = 30
KEY_RE = re.compile(rb"[A-Za-z0-9_-]{43}")
ROOT_MYSQL = ["mysql", "--no-defaults", "--protocol=socket", "--user=root", "--batch"]
KEY_ARGS = ("backup_key_file", "totp_key_file", "receipt_hmac_key_file", "receipt_hmac_sha256")
GCS_ARGS = ("restore_receipt", "remote_config", "gcs_read_sa_file", "gcs_read_token_file")
REMOTE_ARGS = (*GCS_ARGS, "gdrive_read_token_file")
ARGS = ("backup_file", "archive_sha256", *KEY_ARGS, *REMOTE_ARGS, "confirm_restore")
RESTORE_WRITES = ("MySQL", "storage", "registration Redis", "native installation and services")


class RestoreBlocked(ValueError):
    """Operator-facing refusal with no backup bytes or credentials."""


def require(safe, message):
    if not safe:
        raise RestoreBlocked(message)


def add_restore_arguments(parser):
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--backup-file", type=Path, help="exact local encrypted backup")
    source.add_argument("--restore-receipt", type=Path, help="trusted upload receipt for an exact GCS generation or Drive file")
    parser.add_argument("--remote-config", type=Path, help="GCS or Workspace Shared Drive destination for receipt restore")
    credential = parser.add_mutually_exclusive_group()
    credential.add_argument("--gcs-read-sa-file", type=Path, help="independent root-owned 0600 read-only GCS service account")
    credential.add_argument("--gcs-read-token-file", type=Path, help="root-owned 0600 short-lived read-only GCS access token")
    credential.add_argument("--gdrive-read-token-file", type=Path, help="root-owned 0600 short-lived Shared Drive Viewer access token")
    parser.add_argument("--archive-sha256", help="archive SHA-256 from the trusted receipt")
    parser.add_argument("--backup-key-file", type=Path)
    parser.add_argument("--totp-key-file", type=Path, help="original offline native totp-key")
    parser.add_argument("--receipt-hmac-key-file", type=Path, help="original offline native account-receipt-hmac-key")
    parser.add_argument("--receipt-hmac-sha256", help="independently kept SHA-256 of the original account receipt key file")
    parser.add_argument("--confirm-restore", help="exact write confirmation: RESTORE union_db; omit to preview")
    parser.add_argument("--restore-mysql-timeout-seconds", type=int,
                        help="MySQL private initialization and scoped import timeout (1800–7200; default 1800)")
    parser.add_argument("--root-password-file", type=Path, help="original root password; used once for localhost sign-in before boot enable")


def validate_restore_mode(args):
    require(args.restore or not any(getattr(args, key, None) is not None for key in (*ARGS, "root_password_file", "restore_mysql_timeout_seconds")),
            "restore：復原專用參數不可作為安裝或設定選項。")
    timeout = getattr(args, "restore_mysql_timeout_seconds", None)
    require(timeout is None or 1800 <= timeout <= 7200, "restore：MySQL 逾時必須介於 1800 與 7200 秒。")


def gcs_plan(args, installer):
    from gcs_restore_stage import plan

    uploader = runpy.run_path(str(installer.HERE / "bin/union-backup-upload"))
    backend = uploader["load_backup"]()
    try:
        return plan(receipt=args.restore_receipt, remote_config=args.remote_config,
                    service_account_path=args.gcs_read_sa_file, token_path=args.gcs_read_token_file,
                    uploader=uploader, backend=backend)
    except (ValueError, OSError, uploader["UploadError"], backend["Blocked"]):
        raise RestoreBlocked("restore：無法核對 GCS 收據、遠端設定或唯讀憑證權限／格式。") from None


def gcs_identity(plan):
    return {"bucket": plan.bucket, "object": plan.object_name, "generation": plan.generation,
            "bytes": plan.size, "sha256": plan.sha256}


def drive_plan(args, installer):
    from gcs_restore_stage import drive_plan as read_plan

    uploader = runpy.run_path(str(installer.HERE / "bin/union-backup-upload"))
    backend = uploader["load_backup"]()
    try:
        return read_plan(receipt=args.restore_receipt, remote_config=args.remote_config,
                         token_path=args.gdrive_read_token_file, uploader=uploader, backend=backend)
    except (ValueError, OSError, uploader["UploadError"], backend["Blocked"]):
        raise RestoreBlocked("restore：無法核對共用雲端硬碟收據、遠端設定或唯讀憑證權限／格式。") from None


def drive_identity(plan):
    return {"provider": "gdrive", "drive_id": plan.drive_id, "folder_id": plan.folder_id,
            "file_id": plan.file_id, "archive": plan.archive, "bytes": plan.size, "sha256": plan.sha256}


def absent(path):
    return not os.path.lexists(path)


def fresh_boundaries(installer):
    # A prior installer or interrupted restore is not ours to adopt. Neither
    # symlinks nor pre-existing directories in the managed layout are accepted.
    units = tuple(Path("/etc/systemd/system") / source.name for source in (installer.HERE / "systemd").iterdir())
    for path in (OPT, CONFIG, DATA, REG, LINK, Path("/var/lib/redis-main"),
                 Path("/etc/redis/redis-main.conf"), Path("/etc/redis/redis-registration.conf"),
                 Path("/etc/redis/union-registration-users.acl"), Path("/etc/mysql/mysql.conf.d/99-union-mysql.cnf"),
                 Path("/etc/systemd/journald.conf.d/80-union.conf"), *units):
        require(absent(path), "restore：目標已有受管路徑或前次操作；保留現況，不覆寫或重跑。")


def private_input(path, max_size):
    require(not any(x.is_symlink() for x in (path, *path.parents)), "restore：離線金鑰不可含符號連結。")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(info.st_uid == os.geteuid() and stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077,
                "restore：離線金鑰必須是執行者持有的私有普通檔案。")
        return stream.read(max_size + 1)


def original_native_key(path):
    data = private_input(path, 128)
    require(KEY_RE.fullmatch(data) and base64.urlsafe_b64encode(base64.urlsafe_b64decode(data + b"=")) == data + b"=",
            "restore：離線金鑰不合原生安裝格式。")
    return data.decode("ascii")


def keys_for(args):
    totp = original_native_key(args.totp_key_file.absolute())
    receipt = original_native_key(args.receipt_hmac_key_file.absolute())
    digest = hashlib.sha256(receipt.encode("ascii")).hexdigest()
    require(re.fullmatch(r"[0-9a-f]{64}", args.receipt_hmac_sha256) and
            hmac.compare_digest(digest, args.receipt_hmac_sha256),
            "restore：回執金鑰與獨立保存的指紋不一致。")
    return {"totp-key": totp, "account-receipt-hmac-key": receipt}


def runtime(package):
    return str(package / "runtime/bin/python3"), {
        "PYTHONPATH": f"{package}:{package}/vendor", "PYTHONDONTWRITEBYTECODE": "1",
    }


def verify_snapshot(installer, package, args, destination, *, remote=None):
    # Cryptography and canonical zip format run in the verified release Python.
    # It receives paths only; keys are read from their private files.
    command = r'''
import hashlib, hmac, json, os, re, runpy, shutil, sys
from pathlib import Path
from contextlib import ExitStack
keypath, target, tools = map(Path, sys.argv[1:4])
source = json.loads(sys.argv[4])
module = runpy.run_path("deploy/linux/bin/union-backup")
with ExitStack() as cleanup:
    if "bucket" in source or source.get("provider") == "gdrive":
        # The tools below are from the invoking installer, not from the archive.
        sys.path.insert(0, str(tools))
        from gcs_restore_stage import drive_plan, plan, staged_archive
        uploader = runpy.run_path(str(tools / "bin/union-backup-upload"))
        remote_args = dict(receipt=Path(source["receipt"]), remote_config=Path(source["config"]),
                           token_path=Path(source["token"]) if source["token"] else None,
                           uploader=uploader, backend=module)
        if source.get("provider") == "gdrive":
            remote = drive_plan(**remote_args)
            assert (remote.drive_id, remote.folder_id, remote.file_id, remote.archive, remote.size, remote.sha256) == (
                source["drive_id"], source["folder_id"], source["file_id"], source["archive"], source["bytes"], source["sha256"])
        else:
            remote = plan(**remote_args, service_account_path=Path(source["sa"]) if source["sa"] else None)
            assert (remote.bucket, remote.object_name, remote.generation, remote.size, remote.sha256) == (
                source["bucket"], source["object"], source["generation"], source["bytes"], source["sha256"])
        # Authentication and internal manifest checks run in staged_restore below.
        pinned = cleanup.enter_context(staged_archive(remote, staging_root=target,
                                     backup_key_file=keypath, uploader=uploader, backend=module,
                                     verify_archive=False))
    else:
        backup = Path(source["backup"]).absolute()
        assert module["BACKUP_NAME"].fullmatch(backup.name)
        owner = backup.parent.stat()
        assert owner.st_uid == os.geteuid() and not owner.st_mode & 0o077
        pinned = target / backup.name
        with module["readonly"](backup) as stream, pinned.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            shutil.copyfileobj(stream, out)
        cleanup.callback(pinned.unlink)
        with pinned.open("rb") as stream:
            assert re.fullmatch(r"[0-9a-f]{64}", source["sha256"]) and hmac.compare_digest(
                hashlib.file_digest(stream, "sha256").hexdigest(), source["sha256"])
    try:
        m, sql, rdb, storage = cleanup.enter_context(
            module["staged_restore"](pinned, module["read_key"](keypath))
        )
    except module.get("UnsupportedRedisRdb", ()) as error:
        print(json.dumps({"unsupported_redis_rdb_version": error.version}))
    else:
        (target / sql.parent.name).mkdir(mode=0o700)
        shutil.copy2(sql, target / sql.parent.name / sql.name)
        shutil.copy2(rdb, target / "registration.rdb")
        shutil.copytree(storage, target / "storage")
        (target / "manifest.json").write_text(json.dumps(m, sort_keys=True), encoding="utf-8")
        from scripts.nas_database_maintenance import validate_backup
        receipt = validate_backup(sql)
        assert isinstance(receipt["inventory"], dict) and receipt["inventory"]["tables"]
        assert receipt["inventory"].get("charset") == "utf8mb4"
        assert receipt["inventory"].get("events") == []  # No replayed SQL schedulers.
        print(json.dumps({"sql": sql.name, "month": sql.parent.name}))
'''
    py, env = runtime(package)
    if remote is None:
        source = {"backup": str(args.backup_file.absolute()), "sha256": args.archive_sha256}
    elif getattr(args, "gdrive_read_token_file", None) is not None:
        source = {**drive_identity(remote), "receipt": str(args.restore_receipt.absolute()),
                  "config": str(args.remote_config.absolute()), "token": str(args.gdrive_read_token_file.absolute())}
    else:
        source = {**gcs_identity(remote), "receipt": str(args.restore_receipt.absolute()),
                  "config": str(args.remote_config.absolute()),
                  "sa": str(args.gcs_read_sa_file.absolute()) if args.gcs_read_sa_file else None,
                  "token": str(args.gcs_read_token_file.absolute()) if args.gcs_read_token_file else None}
    raw = installer.run("backup authenticity, database receipt and Redis RDB gate", [
        py, "-c", command, str(args.backup_key_file.absolute()), str(destination), str(installer.HERE),
        json.dumps(source),
    ], cwd=package, env=env, capture=True)
    sql = json.loads(raw)
    version = sql.get("unsupported_redis_rdb_version")
    if type(version) is int and 0 <= version <= 9999:
        raise RestoreBlocked(
            f"復原已停止：目前 Ubuntu 的 Redis 無法讀取備份的 RDB 格式 {version}。"
            "請先準備能驗證並載入此格式的 Redis 版本；未匯入目標資料庫。"
        )
    return destination / sql["month"] / sql["sql"]


def recovery_journal(installer, phase, metadata):
    payload = (json.dumps({"phase": phase, **metadata}, sort_keys=True) + "\n").encode()
    path = installer.create_file(DATA, "restore-" + phase + ".json", payload, 0o600)
    with path.open("rb") as handle:
        os.fsync(handle.fileno())
    fd = os.open(DATA, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def redis_snapshot_to_aof(snapshot, target):
    account = pwd.getpwnam("redis")
    # Temp redis receives only the verified snapshot. It has no TCP listener,
    # runs as the unprivileged redis account and is always reaped.
    with tempfile.TemporaryDirectory(prefix=".union-redis-restore-", dir="/var/tmp") as directory:
        root = Path(directory)
        root.chmod(0o711)
        work = root / "redis"
        work.mkdir(mode=0o700)
        os.chown(work, account.pw_uid, account.pw_gid)
        sock = work / "socket"
        shutil.copyfile(snapshot, work / "dump.rdb")
        os.chown(work / "dump.rdb", account.pw_uid, account.pw_gid)
        (work / "dump.rdb").chmod(0o600)
        proc = subprocess.Popen([
            "redis-server", "--bind", "127.0.0.1", "--port", "0",
            "--unixsocket", str(sock), "--unixsocketperm", "700", "--dir", str(work),
            "--protected-mode", "yes", "--save", "", "--appendonly", "no", "--daemonize", "no",
            "--appendfsync", "always",
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
           user=account.pw_uid, group=account.pw_gid, extra_groups=())

        def redis(*argv):
            result = subprocess.run(["redis-cli", "-s", str(sock), "--raw", *argv], capture_output=True,
                                    text=True, stdin=subprocess.DEVNULL, timeout=5, check=False)
            return result.stdout if result.returncode == 0 else ""

        try:
            for _ in range(100):
                require(proc.poll() is None, "restore：暫存 Redis 無法載入原 RDB。")
                if redis("PING").strip() == "PONG":
                    break
                time.sleep(0.2)
            else:
                raise RestoreBlocked("restore：暫存 Redis 未就緒。")
            require(redis("CONFIG", "SET", "appendonly", "yes").strip() == "OK",
                    "restore：暫存 Redis 無法建立 AOF。")
            for _ in range(150):
                state = redis("INFO", "persistence").splitlines()
                if all(item in state for item in ("aof_enabled:1", "aof_rewrite_in_progress:0", "aof_rewrite_scheduled:0",
                                                   "aof_last_bgrewrite_status:ok", "aof_last_write_status:ok")):
                    break
                time.sleep(0.2)
            else:
                raise RestoreBlocked("restore：暫存 Redis 未完成轉換。")
            redis("SHUTDOWN", "NOSAVE")
            require(proc.wait(timeout=10) == 0, "restore：暫存 Redis 未正常結束。")
            source = work / "appendonlydir"
            require((source / "appendonly.aof.manifest").is_file(), "restore：暫存 AOF 缺少清單。")
            staged_aof = target / "appendonlydir"
            staged_aof.mkdir(mode=0o700)
            for file in sorted(source.iterdir()):
                require(file.is_file() and not file.is_symlink(), "restore：暫存 AOF 含非法檔案。")
                with file.open("rb") as src, (staged_aof / file.name).open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                    os.fchmod(dst.fileno(), 0o600)
                    dst.flush()
                    os.fsync(dst.fileno())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


def adopt_files(source, target, account):
    require(target.is_dir() and not target.is_symlink() and not any(target.iterdir()),
            "restore：操作目錄不再是空目錄；不接管或覆寫。")
    for parent, dirs, files in os.walk(source):
        relative = Path(parent).relative_to(source)
        for dirname in sorted(dirs):
            directory = target / relative / dirname
            directory.mkdir(mode=0o750)
            os.chown(directory, account.pw_uid, account.pw_gid)
        for filename in sorted(files):
            with (Path(parent) / filename).open("rb") as src, (target / relative / filename).open("xb") as dst:
                shutil.copyfileobj(src, dst)
                os.fchmod(dst.fileno(), 0o600)
                os.fchown(dst.fileno(), account.pw_uid, account.pw_gid)
                dst.flush()
                os.fsync(dst.fileno())
    for parent, _, _ in os.walk(target, topdown=False):
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


SQL_ACCOUNT = "'union_app'@'127.0.0.1'"
APP_GRANTS = "SELECT,INSERT,UPDATE,DELETE,SHOW VIEW,TRIGGER,EXECUTE,CREATE ROUTINE,ALTER ROUTINE"
IMPORT_GRANTS = APP_GRANTS + ",CREATE,ALTER,DROP,INDEX,REFERENCES,LOCK TABLES,CREATE VIEW"


@contextmanager
def temporary_mysql(installer, scratch, *, timeout=PRIVATE_MYSQL_INITIALIZE_TIMEOUT):
    """Verify exact schema in a private MySQL instance without touching host DB."""
    account = pwd.getpwnam("mysql")
    data, sockets = scratch / "schema-check-data", scratch / "schema-check-run"
    for path in (data, sockets):
        path.mkdir(mode=0o700)
        os.chown(path, account.pw_uid, account.pw_gid)
    require(Path("/var/lib/mysql").is_dir() and Path("/run/mysqld").is_dir(),
            "restore：MySQL 套件未準備暫存查核所需的目錄。")
    # Bind only inside a private mount namespace. Standard paths keep Ubuntu's
    # MySQL AppArmor policy in force; the host mount, socket and DB are unchanged.
    command = [
        "unshare", "--mount", "--propagation", "private", "sh", "-ec",
        'mount --bind "$1" /var/lib/mysql; mount --bind "$2" /run/mysqld; shift 2; exec "$@"',
        "restore-mysql", str(data), str(sockets), "mysqld", "--no-defaults",
        "--user=mysql", "--datadir=/var/lib/mysql", "--socket=/run/mysqld/mysqld.sock",
        "--pid-file=/run/mysqld/mysqld.pid", "--skip-networking", "--mysqlx=OFF",
        "--skip-log-bin", "--event-scheduler=OFF", "--performance-schema=OFF",
        "--local-infile=OFF", "--secure-file-priv=NULL",
        "--innodb-buffer-pool-size=128M",
        # The schema verification data directory is disposable. Do not apply
        # these settings to the host MySQL daemon or its configuration.
        "--innodb-flush-log-at-trx-commit=2", "--innodb-doublewrite=OFF",
    ]
    installer.run("initialize private schema verification MySQL", [*command, "--initialize-insecure"],
                  capture=True, timeout=timeout)
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    socket = sockets / "mysqld.sock"
    try:
        for _ in range(150):
            require(proc.poll() is None, "restore：暫存 MySQL 未成功啟動。")
            if socket.exists():
                output = subprocess.run([*ROOT_MYSQL, "--socket=" + str(socket), "--skip-column-names", "-e",
                                         "SELECT @@skip_networking,@@event_scheduler"],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                        timeout=5, check=False)
                if output.returncode == 0 and output.stdout.strip() == "1\tOFF":
                    break
            time.sleep(0.2)
        else:
            raise RestoreBlocked("restore：無法核對暫存 MySQL 的隔離 socket。")
        yield socket
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def import_database(installer, package, prod, sql, scratch, *, staging_socket=None,
                    timeout=None):
    timeout = SCOPED_MYSQL_IMPORT_TIMEOUT if timeout is None else timeout
    password = prod["DB_PASSWORD"]
    require(re.fullmatch(r"[A-Za-z0-9_-]{43}", password), "restore：應用資料庫密碼格式不正確。")
    collation = "utf8mb4_unicode_ci"
    socket_args = [] if staging_socket is None else ["--socket=" + str(staging_socket)]
    root = [*ROOT_MYSQL, *socket_args]
    account = SQL_ACCOUNT if staging_socket is None else "'union_app'@'localhost'"
    installer.run("create new schema and scoped import user", root, input_text=f"""
CREATE DATABASE `union_db` CHARACTER SET utf8mb4 COLLATE {collation};
CREATE USER {account} IDENTIFIED BY '{password}';
GRANT {IMPORT_GRANTS} ON `union_db`.* TO {account};
""", capture=True)
    ini = scratch / "mysql.cnf"
    installer.create_file(scratch, ini.name, f"[client]\nuser=union_app\npassword={password}\n".encode(), 0o600)
    py, env = runtime(package)
    command = r'''
import re, signal, subprocess, sys
from pathlib import Path
sql, defaults, socket, wait_budget = Path(sys.argv[1]), *sys.argv[2:]
wait_budget = int(wait_budget)
def timed_out(_signum, _frame):
    raise TimeoutError("scoped MySQL import exceeded its budget")
signal.signal(signal.SIGALRM, timed_out)
# Bound startup validation, pipe writes and the client wait on one budget.
signal.alarm(wait_budget)
from scripts.nas_database_maintenance import validate_backup
from scripts.migrate_preserved_database_additive_schema import _open_decompressed_dump_stream
receipt = validate_backup(sql)
assert re.fullmatch(r"[A-Za-z0-9_]{1,64}", receipt["database"])
assert receipt["database"].casefold() not in {"mysql", "sys", "performance_schema", "information_schema"}
transport = ["--protocol=socket", "--socket=" + socket] if socket else ["--protocol=tcp", "--host=127.0.0.1"]
cmd = ["mysql", "--defaults-file=" + defaults, *transport, "--binary-mode",
       "--one-database", "--batch", "--local-infile=0", "--skip-reconnect", "union_db"]
# mysqldump prints source-owner DEFINER only in DDL directives at the start
# of a line. Replace that owner with the target schema-only user. No SQL is
# sent through the locally privileged root connection.
owner = rb"`(?:[^`\r\n]|``)+`@`(?:[^`\r\n]|``)+`"
directive = re.compile(rb"^(?P<prefix>(?:(?:/\*!\d{5} CREATE\*/ )?/\*!\d{5} |CREATE ))DEFINER=" + owner)
with _open_decompressed_dump_stream(sql) as dump:
    process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for line in dump:
            line = directive.sub(rb"\g<prefix>DEFINER=CURRENT_USER", line, count=1)
            process.stdin.write(line)
        process.stdin.close()
        assert process.wait(timeout=wait_budget) == 0
    finally:
        signal.alarm(0)
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
'''
    try:
        # Give the wrapper some time to reap the client if its own wait expires.
        installer.run("scoped MySQL import", [
            py, "-c", command, str(sql), str(ini), str(staging_socket or ""), str(timeout),
        ], cwd=package, env={**env, **prod}, capture=True,
            timeout=timeout + SCOPED_MYSQL_IMPORT_CLEANUP_GRACE,
            kill_group_on_timeout=True)
    finally:
        ini.unlink(missing_ok=True)
        # Do not retain schema DROP/CREATE TABLE privileges after this phase,
        # even when the import fails. Preserve the partial schema for diagnosis.
        installer.run("restrict restored app database grants", root,
                      input_text=f"REVOKE ALL PRIVILEGES, GRANT OPTION FROM {account};"
                                 f"GRANT {APP_GRANTS} ON `union_db`.* TO {account};", capture=True)

    check = r'''
import os, sys, pymysql
from pathlib import Path
from scripts.nas_database_maintenance import validate_backup, schema_inventory, verify_restored_inventory
from scripts import update_local_database as updater
from subsystems.access.totp import EncryptedTotpSecret, totp_cipher_from_environment
from subsystems.access.account_receipt_fingerprints import account_receipt_key, require_protected_account_receipts
expected = validate_backup(Path(sys.argv[1]))
socket = sys.argv[2] or "/run/mysqld/mysqld.sock"
class LocalRoot:
    host, port = "localhost", 3306
    def connect(self, database=None, *, timeout_seconds=None):
        return pymysql.connect(user="root", database=database, unix_socket=socket,
                               charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
                               autocommit=True, init_command="SET SESSION TRANSACTION READ ONLY",
                               read_timeout=timeout_seconds or 90, write_timeout=30)
if sys.argv[2]:
    result = updater.build_additive_preview(LocalRoot(), "union_db", updater.DEFAULT_RECEIPT_ROOT)
    updater.require_current_database(result)
source = expected["database"]
aliases = () if source.casefold() == "union_db" else (source,)
actual = schema_inventory(LocalRoot(), "union_db", aliases, reject_source_references=True)
verify_restored_inventory(actual, expected["inventory"])
with LocalRoot().connect("union_db") as connection:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT seed_ciphertext, encryption_key_version FROM admin_totp_factors "
            "JOIN admin_root_account ON admin_totp_factors.admin_user_id=admin_root_account.admin_user_id "
            "WHERE factor_state='active'")
        factors = cursor.fetchall()
        assert factors, "no enrolled root"
        for row in factors:
            totp_cipher_from_environment().decrypt(EncryptedTotpSecret(row["seed_ciphertext"], row["encryption_key_version"]))
        account_receipt_key()
        require_protected_account_receipts(cursor)
'''
    installer.run("restored schema inventory and existing administrator key check", [py, "-c", check, str(sql), str(staging_socket or "")],
                  cwd=package, env={**env, **prod}, capture=True)
    if staging_socket is None:
        installer.run("canonical read-only schema gate", [py, "-m", "scripts.check_runtime_database", "--windows-production"],
                      cwd=package, env={**env, **prod}, capture=True)


def verify_registered_storage(installer, package, snapshot_storage, socket, *, timeout):
    # Use the same DB predicate, metadata reader, and SHA-256 check as
    # authenticated downloads. Missing objects must fail before host writes.
    command = r'''
import sys
import pymysql
from infrastructure.db.controlled_file_repository import DOWNLOAD_SNAPSHOT_SELECT_SQL
from infrastructure.file.controlled_file_storage import FileSystemControlledFileStorage
storage = FileSystemControlledFileStorage(sys.argv[1])
with pymysql.connect(user="root", database="union_db", unix_socket=sys.argv[2],
                     cursorclass=pymysql.cursors.SSDictCursor, read_timeout=90,
                     init_command="SET SESSION TRANSACTION READ ONLY") as conn:
    with conn.cursor() as rows:
        rows.execute(DOWNLOAD_SNAPSHOT_SELECT_SQL)
        for row in rows:
            item = storage.read_registered_staged(row["staging_id"], expected_sha256=row["content_sha256"])
            if len(item.content) != row["size_bytes"]:
                raise ValueError("controlled file size differs from registry")
'''
    py, env = runtime(package)
    installer.run("restore：受控檔案與資料庫登錄核對（缺漏時請用新版工具重新打包）",
                  [py, "-c", command, str(snapshot_storage), str(socket)], cwd=package, env=env,
                  capture=True, timeout=timeout)


def verify_local_root_login(installer, prod, password):
    """One real password/MFA check against the new loopback server, then revoke."""
    command = r"""
import json, sys, time
from datetime import datetime, timezone
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import pymysql
from subsystems.access.totp import EncryptedTotpSecret, _totp_code, totp_cipher_from_environment, totp_step
password = sys.stdin.read()
with pymysql.connect(user="root", database="union_db", unix_socket="/run/mysqld/mysqld.sock",
                     cursorclass=pymysql.cursors.DictCursor, read_timeout=10) as conn:
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT u.username, f.seed_ciphertext, f.encryption_key_version, f.last_successful_step "
            "FROM admin_root_account r JOIN admin_users u ON u.id=r.admin_user_id "
            "JOIN admin_totp_factors f ON f.admin_user_id=u.id "
            "WHERE r.singleton_key=1 AND u.enabled=1 AND f.factor_state='active'")
        row = cursor.fetchone()
assert row
seed = totp_cipher_from_environment().decrypt(EncryptedTotpSecret(row["seed_ciphertext"], row["encryption_key_version"]))
deadline = time.monotonic() + 35
while True:
    step = totp_step(datetime.now(timezone.utc))
    if row["last_successful_step"] is None or step > row["last_successful_step"]:
        break
    assert time.monotonic() < deadline, "restored root TOTP step is ahead of target"
    time.sleep(1)
origin = "http://127.0.0.1:8000"
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
opener = build_opener(ProxyHandler({}), NoRedirect())
def post(path, payload, token=None):
    headers = {"Content-Type": "application/json", "Origin": origin}
    if token:
        headers["Authorization"] = "Bearer " + token
    with opener.open(Request(origin + "/api/v1/admin/auth" + path, data=json.dumps(payload).encode(), headers=headers),
                     timeout=8) as response:
        return json.load(response)["data"]
challenge = post("/login/challenges", {"username": row["username"], "password": password})
assert challenge["challenge_type"] == "factor_verification"
session = post("/login/challenges/" + challenge["challenge_id"] + "/verify",
               {"challenge_token": challenge["challenge_token"], "factor_code": _totp_code(seed, step)})
assert session["admin"]["username"] == row["username"] and session["admin"]["is_root"]
assert post("/logout", {}, session["access_token"]) == {"logged_out": True}
"""
    package = OPT / "current"
    py, env = runtime(package)
    installer.run("original administrator password／MFA sign-in and logout gate", [py, "-c", command],
                  cwd=package, env={**env, **prod}, capture=True, input_text=password)


def root_password(path):
    data = private_input(path.absolute(), 1024).rstrip(b"\r\n")
    decoded = data.decode("utf-8")
    require(1 <= len(decoded) <= 256 and not any(char in decoded for char in ("\x00", "\r", "\n")),
            "restore：最高管理員密碼檔格式不正確。")
    return decoded



def restore(args, values, installer):
    require(args.confirm_restore is None or args.confirm_restore == CONFIRM,
            "restore：寫入必須明確確認 RESTORE union_db。")
    remote = None
    if args.restore_receipt is not None:
        require(args.archive_sha256 is None and args.remote_config is not None,
                "restore：遠端來源需要遠端設定，SHA-256 必須來自收據，不接受 --archive-sha256。")
        drive = getattr(args, "gdrive_read_token_file", None) is not None
        remote = drive_plan(args, installer) if drive else gcs_plan(args, installer)
        if args.confirm_restore is None:
            print(json.dumps({"status": "gdrive_plan_only" if drive else "gcs_plan_only", "target": "union_db",
                              "source": drive_identity(remote) if drive else gcs_identity(remote),
                              "writes": RESTORE_WRITES, "download_verified": False, "restored": False}))
            return
    else:
        require(not any(getattr(args, key, None) is not None for key in REMOTE_ARGS)
                and args.backup_file is not None and args.archive_sha256 is not None,
                "restore：指定本機備份與 SHA-256，或使用遠端收據與對應唯讀憑證。")
    require(all(getattr(args, value) is not None for value in KEY_ARGS),
            "restore：需要原備份加密金鑰、原登入金鑰與回執金鑰／獨立指紋。")
    require(all(shutil.which(tool) for tool in ("redis-cli", "redis-check-rdb", "unshare", "mount")),
            "restore：缺少 Ubuntu Redis 或私有 MySQL 驗證工具。")
    installer.first_install_preflight()
    fresh_boundaries(installer)
    keys = keys_for(args)
    password = None
    if args.confirm_restore is not None:
        installer.native_text_assets()
        require(args.root_password_file is not None, "restore：套用前需要原最高管理員私有密碼檔。")
        password = root_password(args.root_password_file)
    with tempfile.TemporaryDirectory(prefix=".union-recovery-", dir="/var/tmp") as directory:
        work = Path(directory)
        staged = installer.verified_releases(args, work, OPT)
        package = staged[1]
        snapshot = work / "snapshot"
        snapshot.mkdir(mode=0o700)
        sql = verify_snapshot(installer, package, args, snapshot, remote=remote)
        validation = {
            "DB_PASSWORD": secrets.token_urlsafe(32),
            "ACCESS_CONTROL_TOTP_KEYRING": "v1:" + keys["totp-key"] + "=",
            "ACCESS_CONTROL_TOTP_ACTIVE_KEY_VERSION": "v1",
            "ACCESS_CONTROL_ACCOUNT_RECEIPT_HMAC_KEY": keys["account-receipt-hmac-key"] + "=",
        }
        requested_timeout = getattr(args, "restore_mysql_timeout_seconds", None)
        import_timeout = requested_timeout or SCOPED_MYSQL_IMPORT_TIMEOUT
        with temporary_mysql(installer, work, timeout=requested_timeout or PRIVATE_MYSQL_INITIALIZE_TIMEOUT) as isolated_socket:
            import_database(installer, package, validation, sql, work, staging_socket=isolated_socket,
                            timeout=import_timeout)
            verify_registered_storage(installer, package, snapshot / "storage", isolated_socket, timeout=import_timeout)
        if args.confirm_restore is None:
            print(json.dumps({"status": "verified_preflight_only", "target": "union_db", "release": staged[0],
                              "previous": staged[2], "writes": ["MySQL", "storage", "registration Redis"], "restored": False}))
            return
        converted = work / "converted"
        converted.mkdir(mode=0o700)
        redis_snapshot_to_aof(snapshot / "registration.rdb", converted)
        source_fingerprint = hashlib.sha256((snapshot / "manifest.json").read_bytes()).hexdigest()
        lock_fd = os.open("/run/lock/union-native-restore.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "wb") as lock:
            lock_info = os.fstat(lock.fileno())
            require(stat.S_ISREG(lock_info.st_mode) and lock_info.st_uid == os.geteuid()
                    and not lock_info.st_mode & 0o077, "restore：操作鎖無法確認所有權。")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RestoreBlocked("restore：另一次復原正在執行。") from None
            installer.first_install_preflight()
            fresh_boundaries(installer)
            installer.bound_mkdir(Path("/"), "var/lib/union", 0o755)
            metadata = {"manifest_sha256": source_fingerprint, "release": staged[0]}
            recovery_journal(installer, "started", metadata)
            try:
                installer.prepare(Path("/"), values, recovery_keys=keys)
                prod = installer.parse_config(CONFIG / "union.env")
                installer.set_runtime_ownership()
                installer.run("mysql native configuration", ["systemctl", "restart", "mysql.service"])
                import_database(installer, package, prod, sql, work, timeout=import_timeout)
                adopt_files(converted, REG, pwd.getpwnam("redis"))
                adopt_files(snapshot / "storage", DATA / "storage", pwd.getpwnam("union-app"))
                manifest = json.loads((snapshot / "manifest.json").read_text())
                for name, file_info in manifest["files"].items():
                    if not name.startswith("storage/"):
                        continue
                    with (DATA / name).open("rb") as file:
                        require(os.fstat(file.fileno()).st_size == file_info["bytes"] and
                                hashlib.file_digest(file, "sha256").hexdigest() == file_info["sha256"],
                                "restore：已安裝附件讀回不一致。")
                recovery_journal(installer, "data-verified", metadata)
                # Signed releases were verified outside the destination to keep
                # preview clean. Copy into private staging on its own filesystem.
                with tempfile.TemporaryDirectory(prefix=".restore-publish-", dir=OPT / "releases") as tmp:
                    shadow = Path(tmp)
                    for version, folder in ((staged[0], staged[1]), (staged[2], staged[3])):
                        shutil.copytree(folder, shadow / version, symlinks=True)
                    installer.publish_releases(OPT, (staged[0], shadow / staged[0], staged[2], shadow / staged[2]))
                try:
                    installer.activate_local(verify_recovery=lambda: verify_local_root_login(installer, prod, password))
                    recovery_journal(installer, "completed", metadata)
                except (installer.InstallBlocked, OSError):
                    # The distro's MySQL might already be enabled when the
                    # operation starts. Disable/stop only this restore's units.
                    try:
                        installer.run("disable unfinished local deployment",
                                      ["systemctl", "disable", "--now", *installer.CORE_UNITS[1:]])
                    except installer.InstallBlocked:
                        print("restore：無法確認受管服務已停用，必須人工核對 systemd。")
                    raise
            except (installer.InstallBlocked, ValueError, OSError, subprocess.SubprocessError) as error:
                phase = str(error) if isinstance(error, (installer.InstallBlocked, RestoreBlocked)) else type(error).__name__
                raise RestoreBlocked(
                    "restore：未完成；保留本次日誌與資料。不可重跑或接管半成品。"
                    f" 請核對 /var/lib/union/restore-*.json，或使用另一台乾淨 Ubuntu。階段：{phase}"
                ) from None
        print(json.dumps({"status": "restored", "target": "union_db", "release": staged[0]}))
