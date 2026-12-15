"""Package a quiesced Windows/Linux snapshot without contacting either host."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import stat
import sys
import tempfile
from zoneinfo import ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from infrastructure.file.storage_layout import (  # noqa: E402
    CLIENT_PASSBOOK_DIRECTORY, MEDIA_DIRECTORY, ORDERS_DIRECTORY, STAFF_DIRECTORY,
)

ARCHIVE = runpy.run_path(str(ROOT / "deploy/linux/bin/union-backup"))
Blocked = ARCHIVE["Blocked"]
require = ARCHIVE["require"]
STORAGE = (ORDERS_DIRECTORY, CLIENT_PASSBOOK_DIRECTORY, STAFF_DIRECTORY, MEDIA_DIRECTORY)
PRIVATE_NAMES = {
    "secrets", "_staging", "union.env", "registration.env", "backup-passphrase",
    "backup.key", "totp-key", "account-receipt-hmac-key", "internal-shared-key",
    "access_control_totp_keyring", "access_control_account_receipt_hmac_key",
}
MFA_VERSION = "ACCESS_CONTROL_TOTP_ACTIVE_KEY_VERSION"
MFA_KEYS = "ACCESS_CONTROL_TOTP_KEYRING"
RECEIPT_KEY = "ACCESS_CONTROL_ACCOUNT_RECEIPT_HMAC_KEY"
KEY = re.compile(rb"[A-Za-z0-9_-]{43}\Z")
def windows_acl_status(path):
    """Inspect numeric SIDs and ordinary NTFS DACL entries, independent of locale."""
    import ctypes as c
    from ctypes import wintypes as w

    ptr = c.c_void_p
    out = c.POINTER(ptr)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    security = c.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.GetDriveTypeW.argtypes = [w.LPCWSTR]
    kernel.GetDriveTypeW.restype = w.UINT
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    kernel.LocalFree.argtypes = [ptr]
    kernel.LocalFree.restype = ptr
    security.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, out]
    security.OpenProcessToken.restype = w.BOOL
    security.GetTokenInformation.argtypes = [w.HANDLE, w.DWORD, ptr, w.DWORD, c.POINTER(w.DWORD)]
    security.GetTokenInformation.restype = w.BOOL
    security.GetNamedSecurityInfoW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, out, out, out, out, out]
    security.GetNamedSecurityInfoW.restype = w.DWORD
    security.ConvertSidToStringSidW.argtypes = [ptr, out]
    security.ConvertSidToStringSidW.restype = w.BOOL
    security.GetAce.argtypes = [ptr, w.DWORD, out]
    security.GetAce.restype = w.BOOL

    class ACLHeader(c.Structure):
        _fields_ = [("revision", c.c_ubyte), ("reserved", c.c_ubyte),
                    ("size", c.c_ushort), ("count", c.c_ushort), ("reserved2", c.c_ushort)]

    class ACEHeader(c.Structure):
        _fields_ = [("kind", c.c_ubyte), ("flags", c.c_ubyte), ("size", c.c_ushort)]

    def sid_string(sid):
        value = ptr()
        if not sid or not security.ConvertSidToStringSidW(sid, c.byref(value)):
            return None
        try:
            return c.wstring_at(value)
        finally:
            kernel.LocalFree(value)

    # Private handoff/key files must live on a local fixed filesystem.
    if kernel.GetDriveTypeW(path.anchor) != 3:
        return "non-local"
    token = ptr()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, c.byref(token)):  # TOKEN_QUERY
        return "token"
    try:
        length = w.DWORD()
        security.GetTokenInformation(token, 1, None, 0, c.byref(length))  # TokenUser
        if not 0 < length.value <= 65536:
            return "token"
        data = c.create_string_buffer(length.value)
        if not security.GetTokenInformation(token, 1, data, length, c.byref(length)):
            return "token"
        user = sid_string(ptr.from_buffer(data).value)
        if user is None:
            return "token"
    finally:
        kernel.CloseHandle(token)

    owner, acl, descriptor = ptr(), ptr(), ptr()
    # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION.
    error = security.GetNamedSecurityInfoW(str(path), 1, 5, c.byref(owner), None,
                                           c.byref(acl), None, c.byref(descriptor))
    if error:
        return "acl-check"
    try:
        if not acl:
            return "missing-dacl"
        allowed = {user, "S-1-5-18", "S-1-5-32-544"}
        if sid_string(owner) not in allowed:
            return "owner"
        allowed.add("S-1-3-4")  # OWNER RIGHTS only applies to the validated owner.
        for index in range(ACLHeader.from_address(acl.value).count):
            ace = ptr()
            if not security.GetAce(acl, index, c.byref(ace)) or not ace:
                return "ace"
            header = ACEHeader.from_address(ace.value)
            if header.kind == 1:  # ACCESS_DENIED_ACE_TYPE confers no access.
                continue
            if header.kind != 0 or header.size < 16:
                return "ace"
            # Ordinary ACCESS_ALLOWED_ACE: 4-byte header, 4-byte mask, then SID.
            if sid_string(ace.value + 8) not in allowed:
                return "extra-principal"
        return "ok"
    finally:
        kernel.LocalFree(descriptor)


def checked(path, *, directory=False):
    path = Path(path).absolute()
    require(".." not in path.parts, "路徑不可含上層跳轉")
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        require(not stat.S_ISLNK(info.st_mode) and not (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ), "路徑不接受符號連結或 Windows 轉接點")
    require((stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode), "來源類型不符")
    return path


def identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def readonly(path):
    path = checked(path)
    before = path.lstat()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        same_entry = identity(before)[:3] == identity(opened)[:3] if os.name == "nt" else identity(before) == identity(opened)
        require(stat.S_ISREG(opened.st_mode) and same_entry, "來源在開啟時改變")
        yield stream
        if os.name == "nt":
            # Windows path and descriptor timestamps can differ in precision.
            # Compare descriptor timestamps to another descriptor for the same path.
            with os.fdopen(os.open(checked(path), flags), "rb") as after:
                unchanged = identity(os.fstat(after.fileno())) == identity(opened)
        else:
            unchanged = identity(checked(path).lstat()) == identity(opened)
        require(unchanged, "來源在打包期間改變，未發布")


def private(path, *, directory=False):
    path = checked(path, directory=directory)
    if os.name == "nt":
        status = windows_acl_status(path)
        require(status == "ok", f"Windows NTFS 私有權限未通過（{status}）；只允許本人、SYSTEM 和 Administrators")
    else:
        info = path.lstat()
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "請使用本人持有的 0600 檔案／0700 目錄")
    return path


def offline_keys(path):
    values = {}
    with readonly(private(path)) as stream:
        raw = stream.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024, "舊站環境檔超出可驗範圍")
    for line in raw.decode("utf-8-sig").splitlines():
        name, eq, value = line.strip().partition("=")
        name = name.strip()
        if not eq or name not in {MFA_VERSION, MFA_KEYS, RECEIPT_KEY}:
            continue
        require(name not in values, "舊站登入金鑰欄位重複")
        value = value.strip()
        if value and value[0] in "'\"" and value[-1] == value[0]:
            value = value[1:-1]
        values[name] = value
    require(values.get(MFA_VERSION) == "v1", "目前只支援原生復原可接收的單一 v1 TOTP 金鑰")
    mfa = values.get(MFA_KEYS, "")
    hmac = values.get(RECEIPT_KEY, "")
    require(mfa.startswith("v1:") and mfa.endswith("=") and hmac.endswith("="), "舊站金鑰格式不符")
    keys = {"totp-key": mfa[3:-1].encode("ascii"), "account-receipt-hmac-key": hmac[:-1].encode("ascii")}
    for key in keys.values():
        require(KEY.fullmatch(key) and base64.urlsafe_b64encode(base64.urlsafe_b64decode(key + b"=")) == key + b"=",
                "舊站金鑰不是正規的原生格式")
    return keys


def storage_entries(root):
    result = {}
    for label in STORAGE:
        start = root / label
        if not start.exists() and not start.is_symlink():
            continue
        checked(start, directory=True)
        pending = [start]
        while pending:
            for path in pending.pop().iterdir():
                if label == ORDERS_DIRECTORY and path.name == ".catalog.lock":
                    # The contract template writer creates this transient lock
                    # (not a document); keep all other hidden content rejected.
                    require(checked(path).lstat().st_nlink == 1, "合約鎖檔不可是硬連結")
                    continue
                require(not path.name.startswith(".") and path.name.casefold() not in PRIVATE_NAMES,
                        "業務快照含隱藏或金鑰／設定路徑")
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    pending.append(checked(path, directory=True))
                else:
                    checked(path)
                    require(info.st_nlink == 1, "業務檔案不接受硬連結")
                    result["storage/" + path.relative_to(root).as_posix()] = path
    return result


def execute(args):
    require(args.dry_run or args.quiesced, "須停止舊站寫入、備妥同一截點快照後，才可加 --quiesced")
    out = private(args.handoff_dir, directory=True)
    storage = checked(args.storage_root, directory=True)
    require(not storage.is_relative_to(out) and not out.is_relative_to(storage), "業務目錄與移交目錄必須分開")
    require(not any(out.iterdir()), "移交目錄必須為空，不覆寫")
    old_env = checked(args.old_env)
    require(not old_env.is_relative_to(storage), "舊站環境檔不可位於業務目錄")
    keys = offline_keys(old_env)
    key_file = private(args.backup_key_file) if args.backup_key_file else None
    if key_file:
        require(not key_file.is_relative_to(storage), "備份金鑰不可位於業務目錄")
        with readonly(key_file) as stream:
            key = stream.read(4097).rstrip(b"\r\n")
        require(32 <= len(key) <= 4096, "備份金鑰長度不符")
    else:
        key = secrets.token_hex(32).encode("ascii")
    sql = checked(args.mysql_backup)
    source_db, sql_sha = ARCHIVE["check_sql"](sql)
    require(source_db.casefold() not in {"mysql", "sys", "performance_schema", "information_schema"},
            "不可封存 MySQL 系統庫")
    from scripts.nas_database_maintenance import validate_backup
    inventory = validate_backup(sql)["inventory"]
    require(inventory.get("charset") == "utf8mb4" and inventory.get("events") == [] and inventory.get("tables"),
            "SQL 只接受 UTF-8 業務表且不可含事件排程")
    rdb = checked(args.redis_rdb)
    with readonly(rdb) as stream:
        require(re.fullmatch(rb"REDIS[0-9]{4}", stream.read(9)), "需提供已完成的登記 Redis RDB")
        stream.seek(0)
        rdb_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    entries = storage_entries(storage)
    if args.dry_run:
        return {"status": "plan_only", "source_database": source_db, "attachments": len(entries), "written": False}
    snapshot = {name: identity(path.stat()) for name, path in entries.items()}

    def unchanged():
        result = storage_entries(storage)
        require({name: identity(path.stat()) for name, path in result.items()} == snapshot, "業務快照在打包期間改變")

    with tempfile.TemporaryDirectory(prefix=".migration-", dir=out) as stage_name:
        stage = Path(stage_name)
        archive = ARCHIVE["write_archive"](
            stage, key, source_db, {"mysql.zip": sql, "registration.rdb": rdb, **entries}, sql_sha, rdb_sha, unchanged,
            reader=readonly, verifier=lambda path, secret: ARCHIVE["verify"](path, secret, reader=readonly),
            sync_directory=os.name != "nt",
        )
        with readonly(archive) as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        keys["receipt-hmac.sha256"] = hashlib.sha256(keys["account-receipt-hmac-key"]).hexdigest().encode("ascii")
        if key_file is None:
            keys["backup.key"] = key
        keys["archive.sha256"] = digest.encode("ascii")
        for name, value in keys.items():
            fd = os.open(stage / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(value)
                handle.flush()
                os.fsync(handle.fileno())
        published = []
        try:
            for name in (*keys, archive.name):
                target = out / name
                os.link(stage / name, target)
                published.append(target)
        except BaseException:
            for target in reversed(published):
                target.unlink()
            raise
    return {"status": "verified_local_package", "source_database": source_db, "archive": archive.name, "sha256": digest}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("mysql-backup", "storage-root", "redis-rdb", "old-env", "handoff-dir"):
        parser.add_argument("--" + option, required=True, type=Path)
    parser.add_argument("--backup-key-file", type=Path)
    parser.add_argument("--quiesced", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(execute(args), ensure_ascii=False))
    except Blocked as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ZoneInfoNotFoundError:
        print("缺少 Asia/Taipei 時區資料；請使用已安裝 tzdata 的專案 Python 環境。", file=sys.stderr)
        return 1
    except Exception:
        print("離線打包失敗；請核對來源、權限與可用容量，未使用雲端或修改舊站。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
