"""Validation and atomic publication of native wizard configuration."""
import base64
import errno
import json
import os
from pathlib import Path
import pwd
import re
import runpy
import secrets
import stat
import subprocess
from subprocess import TimeoutExpired
import tempfile

import backup_schedule
import gcs_auth
from wizard_input import matches, read_file

_tools = runpy.run_path(str(Path(__file__).with_name("bin") / "union-backup-upload"))
drive_id = matches(_tools["DRIVE_ID"].pattern)


def backup_key(path):
    content = read_file(path, private=True, limit=4096)
    if len(content.rstrip(b"\r\n")) < 32:
        raise ValueError("backup key must contain at least 32 bytes")
    return content


def openssl(arguments, raw):
    proc = subprocess.run(["openssl", *arguments], input=raw, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=5, check=False)
    if proc.returncode or not proc.stdout:
        raise ValueError("invalid key")
    return proc.stdout


def service_account(path):
    raw, _, _, pem = gcs_auth.service_account_contents(path)
    der = openssl(["rsa", "-passin", "pass:", "-pubout", "-outform", "DER"], pem)
    content = openssl(["pkey", "-pubin", "-inform", "DER", "-noout", "-text"], der)
    bits = re.match(rb"Public-Key: \(([0-9]+) bit\)", content)
    if bits is None or int(bits[1]) < 2048:
        raise ValueError("RSA signing key must have at least 2048 bits")
    return raw


def updater_key(path):
    raw = read_file(path, private=False, limit=8192)
    der = openssl(["pkey", "-pubin", "-pubout", "-outform", "DER"], raw)
    if len(der) != 44 or not der.startswith(bytes.fromhex("302a300506032b6570032100")):
        raise ValueError("updater key must be Ed25519")
    return b"-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(der) + b"\n-----END PUBLIC KEY-----\n"


def updater_download_key(path):
    # Keep admission consistent with union-update. Preserve original bytes,
    # including any trailing newline, rather than printing or normalizing them.
    raw = read_file(path, private=True, limit=1024, owner=0)
    if re.fullmatch(r"[!-~]+", raw.decode("ascii").strip()) is None:
        raise ValueError("invalid download credential")
    return raw


REMOTE = "etc/union/backup-remote.json"
BACKUP = "etc/union/secrets/backup.key"
DRIVE = "etc/union/secrets/gdrive-backup-sa.json"
UPDATE = "etc/union/updater.conf"
PUB = "etc/union/update-public.pem"
DOWNLOAD_KEY = "etc/union/secrets/update-download.key"
BACKUP_TIME = "etc/systemd/system/union-backup.timer.d/10-schedule.conf"
UPDATE_TIME = "etc/systemd/system/union-updater.timer.d/10-schedule.conf"


def destinations(plan):
    result = {}
    if plan.backup:
        result.update({REMOTE: 0o600, BACKUP: 0o600, DRIVE: 0o600, BACKUP_TIME: 0o644})
    if plan.update:
        result.update({UPDATE: 0o600, PUB: 0o644})
        if plan.update.download_key_file:
            result[DOWNLOAD_KEY] = 0o600
        if plan.update.schedule_time:
            result[UPDATE_TIME] = 0o644
    return result


def document(data):
    return (json.dumps(data, sort_keys=True) + "\n").encode("ascii")


def integrations(plan):
    result = {}
    if plan.backup:
        backup = plan.backup
        result.update({
            REMOTE: document({"provider": "gdrive", "drive_id": backup.drive_id, "folder_id": backup.folder_id}),
            BACKUP: secrets.token_hex(32).encode() if backup.key_mode == "1" else backup_key(backup.key_file),
            DRIVE: service_account(backup.account_file),
            BACKUP_TIME: backup_schedule.timer_override(backup.schedule_time),
        })
    if plan.update:
        update = plan.update
        config = {"base_url": update.origin, "channel": update.channel, "mode": "notify",
                  "public_key": "/" + PUB}
        if update.download_key_file:
            result[DOWNLOAD_KEY] = updater_download_key(update.download_key_file)
            config["download_key_file"] = "/" + DOWNLOAD_KEY
        result.update({UPDATE: document(config), PUB: updater_key(update.public_key)})
        if update.schedule_time:
            result[UPDATE_TIME] = backup_schedule.timer_override(update.schedule_time)
    return result


def preflight(root, plan, installer):
    for name in ("etc/union/union.env", *destinations(plan)):
        if os.path.lexists(installer.local_path(root, name)):
            raise installer.InstallBlocked(f"wizard：已有 {Path(name).name}，不覆寫設定。")


def publish_file(target, data, mode, staging_directory=None):
    with tempfile.NamedTemporaryFile(dir=staging_directory or target.parent,
                                     prefix=".wizard-", delete=False) as stream:
        path = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.link(path, target, follow_symlinks=False)
        finally:
            path.unlink()


def packaged_redis_directory(name, info, *, native_host):
    # Ubuntu's Redis maintainer configures /etc/redis as redis:redis 2770.
    # Only this FHS directory and this exact package identity qualify.
    if not native_host or name != "etc/redis" or os.geteuid() != 0:
        return False
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o2770:
        return False
    try:
        redis = pwd.getpwnam("redis")
    except KeyError:
        return False
    return (redis.pw_uid > 0 and redis.pw_gid > 0
            and (info.st_uid, info.st_gid) == (redis.pw_uid, redis.pw_gid))


def publish(root, values, plan, installer):
    preflight(root, plan, installer)
    modes = destinations(plan)
    optional = integrations(plan)
    with tempfile.TemporaryDirectory(prefix=".union-wizard-") as temporary:
        staged = Path(temporary)
        installer.prepare(staged, values)
        files = {str(path.relative_to(staged)): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
                 for path in staged.rglob("*") if path.is_file()}
        directories = {str(path.relative_to(staged)): stat.S_IMODE(path.stat().st_mode)
                       for path in staged.rglob("*") if path.is_dir()}
    files.update({name: (data, modes[name]) for name, data in optional.items()})
    for name in files:
        for folder in Path(name).parents:
            if folder != Path("."):
                directories.setdefault(str(folder), 0o755)

    updates = {}
    for name, (data, mode) in files.items():
        target = installer.local_path(root, name)
        if not target.exists():
            updates[name] = (data, mode)
            continue
        info = target.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != mode or target.read_bytes() != data):
            raise installer.InstallBlocked(f"wizard：已有不同的 {target.name}，不覆寫設定。")
    redis_package_directory = False
    for name in directories:
        path = installer.local_path(root, name)
        if path.exists():
            info = path.stat()
            if packaged_redis_directory(name, info, native_host=root == Path("/")):
                redis_package_directory = True
                continue
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise installer.InstallBlocked(
                    f"wizard：部署目錄 /{name} 權限不符（uid={info.st_uid}，mode={stat.S_IMODE(info.st_mode):04o}）；未寫入設定。"
                )
    created = []
    folders = []
    try:
        for name, mode in sorted(directories.items(), key=lambda item: len(Path(item[0]).parts)):
            path = installer.local_path(root, name)
            if not path.exists():
                path.mkdir(mode=mode)
                folders.append(path)
                path.chmod(mode)
        for name, (data, mode) in updates.items():
            target = installer.local_path(root, name)
            if redis_package_directory and Path(name).parent == Path("etc/redis"):
                # Do not keep the source hard-link name in Redis-writable
                # space. The final link is atomic and refuses existing names.
                publish_file(target, data, mode, installer.local_path(root, "etc/union/secrets"))
            else:
                publish_file(target, data, mode)
            created.append(target)
    except BaseException as error:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        for path in reversed(folders):
            try:
                path.rmdir()
            except OSError:
                pass
        if isinstance(error, OSError):
            code = errno.errorcode.get(error.errno, "IO_ERROR")
            raise installer.InstallBlocked(f"wizard：無法發布 /{name}（{code}）；未完成的設定已回復。") from None
        raise
