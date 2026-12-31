"""Fixed, local root operations for native Ubuntu. The web app never runs systemctl."""
from __future__ import annotations

import fcntl
import grp
import hashlib
import http.client
import json
import os
import pwd
import re
import runpy
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from backup_schedule import timer_override, write_timer_override
from gcs_auth import CredentialsError, access_token, load_service_account

LIMIT = 65536
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{10,128}")
VERSION = re.compile(r"v(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
ARCHIVE = re.compile(r"union-\d{8}T\d{6}Z-[0-9a-f]{12}\.backup")
HOOKS = ("snapshot", "schema_migrate", "schema_gate", "restart", "readiness")
UPDATE_WORKER_TIMEOUT = 1200
# Match union-update SNAPSHOT_ARTIFACT_VERIFY_TIMEOUT + SCHEMA_MIGRATE_TIMEOUT.
SCHEMA_MIGRATE_WORKER_EXTRA = 45 + 140
APPLY = "union-ops-apply.service"
UPDATER = "union-updater.service"
BACKUP = "union-backup.service"
REQUEST_FIELDS = {
    "backup.schedule": {"enabled", "time", "expected_version"},
    "backup.run": set(),
    "drive.configure": {"drive_id", "folder_id", "expected_version"},
    "drive.credentials": {"credentials", "expected_version"},
    "drive.check": set(),
    "updater.schedule": {"enabled", "time", "expected_version"},
    "updater.check": set(),
    "updater.apply": {"target_version", "expected_current_version"},
}
ACCOUNT_FIELDS = {
    "type", "project_id", "private_key_id", "private_key", "client_email", "client_id",
    "auth_uri", "token_uri", "auth_provider_x509_cert_url", "client_x509_cert_url", "universe_domain",
}


class OpsError(Exception):
    pass


def utcnow(value=None):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else datetime.now(timezone.utc).isoformat()


def unique_object(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise OpsError("invalid_request")
        data[key] = value
    return data


def decode(raw):
    if not raw or len(raw) > LIMIT:
        raise OpsError("invalid_request")
    try:
        doc = json.loads(raw, object_pairs_hook=unique_object, parse_constant=lambda _: None)
    except (ValueError, RecursionError):
        raise OpsError("invalid_request") from None
    if not isinstance(doc, dict):
        raise OpsError("invalid_request")
    return doc


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def validate(message):
    if set(message) != {"action", "payload"}:
        raise OpsError("invalid_request")
    action, payload = message["action"], message["payload"]
    if (not isinstance(action, str) or action not in REQUEST_FIELDS
            or not isinstance(payload, dict)
            or not REQUEST_FIELDS[action] <= set(payload) <= (
                REQUEST_FIELDS[action] | ({"mode"} if action == "updater.schedule" else set())
            )):
        raise OpsError("invalid_request")
    if "expected_version" in payload and (type(payload["expected_version"]) is not int
            or not 0 <= payload["expected_version"] < 2**52):
        raise OpsError("invalid_request")
    if action.endswith(".schedule"):
        if type(payload["enabled"]) is not bool or not matches(re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"), payload["time"]):
            raise OpsError("invalid_request")
    if "mode" in payload and payload["mode"] not in ("notify", "auto"):
        raise OpsError("invalid_request")
    if action == "drive.configure" and not all(matches(DRIVE_ID, payload[k]) for k in ("drive_id", "folder_id")):
        raise OpsError("invalid_request")
    if action == "drive.credentials":
        doc = payload["credentials"]
        if (not isinstance(doc, dict) or set(doc) - ACCOUNT_FIELDS
                or not {"type", "private_key_id", "private_key", "client_email", "token_uri"} <= set(doc)
                or any(not isinstance(v, str) or len(v) > 8192 for v in doc.values())
                or len(doc.get("client_email", "")) > 254):
            raise OpsError("invalid_credentials")
    if action == "updater.apply" and not all(matches(VERSION, payload[k]) for k in payload):
        raise OpsError("invalid_request")
    return action, payload


def guard_dir(path):
    # All these paths are fixed deployment locations created by the installer.
    for directory in (path, *path.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise OpsError("untrusted_local_state")


def read(path, *, private=False, optional=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        if optional:
            return b""
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (stat.S_IMODE(info.st_mode) != 0o600 if private else info.st_mode & 0o022)):
            raise OpsError("untrusted_local_state")
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise OpsError("untrusted_local_state")
    return raw


def atomic(path, data, *, mode=0o600, group=None, verifier=None):
    guard_dir(path.parent)
    if os.path.lexists(path):
        read(path)  # Refuse symlinks, foreign files, and unsafe permission modes.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".ops-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), mode)
            if group is not None:
                os.fchown(stream.fileno(), -1, group)
            stream.write(data if isinstance(data, bytes) else json.dumps(data, separators=(",", ":")).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
            if verifier:
                verifier(temp)
            os.replace(temp, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def lock(path, *, waiting=False):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise OpsError("untrusted_local_state")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if waiting else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise OpsError("conflict") from exc
        yield
    finally:
        os.close(fd)


def run(*argv, timeout=25):
    return subprocess.run(argv, check=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, timeout=timeout,
                          env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})


def ctl(*args, accepted=(0,)):
    result = run("/usr/bin/systemctl", *args)
    if result.returncode not in accepted:
        raise OpsError("service_command_failed")
    return result.stdout.strip()


def drive_probe(remote, account):
    connection = None
    try:
        token = access_token(account, purpose="drive_upload")
        # drives.get needs a broader scope; files.get proves this folder belongs
        # to the intended drive and can be written using the configured account.
        query = urlencode({"supportsAllDrives": "true", "fields": "id,driveId,mimeType,trashed,capabilities(canAddChildren)"})
        connection = http.client.HTTPSConnection("www.googleapis.com", 443, timeout=8)
        connection.request("GET", f"/drive/v3/files/{remote['folder_id']}?{query}",
                           headers={"Authorization": "Bearer " + token, "Accept-Encoding": "identity"})
        response = connection.getresponse()
        if response.status in {403, 404}:
            raise OpsError("drive_access_denied")
        if response.status != 200:
            raise OpsError("drive_unavailable")
        info = decode(response.read(LIMIT + 1))
        if (info.get("id") != remote["folder_id"] or info.get("driveId") != remote["drive_id"]
                or info.get("mimeType") != "application/vnd.google-apps.folder" or info.get("trashed") is not False
                or not isinstance(info.get("capabilities"), dict)
                or info["capabilities"].get("canAddChildren") is not True):
            raise OpsError("drive_destination_mismatch")
    except CredentialsError:
        raise OpsError("drive_credentials_invalid") from None
    except (OSError, http.client.HTTPException):
        raise OpsError("drive_unavailable") from None
    finally:
        if connection is not None:
            connection.close()


class Ops:
    def __init__(self):
        self.etc = Path("/etc/union")
        self.status = Path("/var/lib/union/ops-status")
        self.state = Path("/var/lib/union/ops-private")
        self.backups = Path("/var/lib/union/backups")
        self.root = Path("/opt/union")
        self.timers = Path("/etc/systemd/system")
        self.control = self.root / "bin/unionctl"
        self.schedule_locks = Path("/run/lock")
        self.group = grp.getgrnam("union-app").gr_gid

    def private_state(self, name):
        raw = read(self.state / name, private=True, optional=True)
        return decode(raw) if raw else {}

    def save_state(self, name, value):
        atomic(self.state / name, value)

    def publish(self, name, value):
        atomic(self.status / name, value, mode=0o640, group=self.group)

    def timer(self, kind):
        unit = {"backup": "union-backup.timer", "updater": "union-updater.timer"}[kind]
        folder = self.timers / (unit + ".d")
        raw = read(folder / "10-schedule.conf", optional=True)
        text = raw.decode("ascii") if raw else ""
        found = re.fullmatch(r"\[Timer\]\nOnCalendar=\nOnCalendar=\*-\*-\* (\d\d:\d\d):00 Asia/Taipei\n", text)
        if raw and found is None:
            raise OpsError("unsupported_timer_configuration")
        state = ctl("is-enabled", unit, accepted=(0, 1))
        return unit, folder, raw, state in {"enabled", "enabled-runtime"}, found[1] if found else {"backup": "02:30", "updater": "03:30"}[kind]

    def schedule(self, kind, payload):
        if kind == "updater":
            return self.schedule_updater(payload)
        return self.schedule_timer(kind, payload)

    def schedule_updater(self, payload):
        # The updater reads the same root-owned JSON for its scheduled --auto run.
        # Serialize writes with the existing release/backup lock; do not start an
        # update from this request or change any source, credential or hook.
        with lock(self.root / ".update.lock"):
            if self.busy(UPDATER) or self.busy(APPLY) or reserved_operation() is not None:
                raise OpsError("conflict")
            raw, module, status = self.updater_settings()
            mode = payload.get("mode", status["mode"])
            if mode == "auto" and payload["enabled"] and (
                    not status["configured"] or not status["hooks_ready"]):
                raise OpsError("updater_not_configured")
            if "mode" not in payload or mode == status["mode"]:
                return self.schedule_timer("updater", payload)
            if not raw:
                raise OpsError("updater_not_configured")
            try:
                config = module["load_json"](raw)
            except module["UpdateError"]:
                raise OpsError("updater_not_configured") from None
            path = self.etc / "updater.conf"
            info = path.stat()
            file_mode, group = stat.S_IMODE(info.st_mode), info.st_gid
            # A mode-only change must be visible to the timer before enable/restart.
            # If validating or changing the schedule fails, restore the original
            # bytes (including its revision), not a reconstructed configuration.
            try:
                atomic(path, config | {"mode": mode}, mode=file_mode, group=group)
                validated = False
                if mode == "auto" and payload["enabled"]:
                    if self.check_update()["status"] == "failed":
                        raise OpsError("updater_not_configured")
                    validated = True
                self.schedule_timer("updater", payload, validated=validated)
            except (OpsError, OSError, subprocess.SubprocessError):
                atomic(path, raw, mode=file_mode, group=group)
                raise

    def schedule_timer(self, kind, payload, *, validated=False):
        unit, folder, prior, enabled, hour = self.timer(kind)
        if payload["enabled"] and not enabled and not validated:
            if kind == "backup":
                # Reuse native validation without starting a backup or timer.
                self.backup_entry()["Native"]().validate_configuration()
            elif self.check_update()["status"] == "failed":
                raise OpsError("updater_not_configured")
        if hour == payload["time"] and enabled == payload["enabled"]:
            return
        if os.path.lexists(folder):
            guard_dir(folder)
        else:
            guard_dir(folder.parent)
        try:
            if hour != payload["time"]:
                write_timer_override(folder, timer_override(payload["time"]))
                ctl("daemon-reload")
            if enabled != payload["enabled"]:
                ctl("enable" if payload["enabled"] else "disable", "--now", unit)
            elif enabled:
                ctl("restart", unit)
        except (OpsError, OSError, subprocess.SubprocessError):
            if hour != payload["time"]:
                write_timer_override(folder, prior or None)
                ctl("daemon-reload")
            ctl("enable" if enabled else "disable", "--now", unit)
            raise

    def entry(self, name):
        # Fixed file in the signed current release; CLI enforces immutable selectors.
        return runpy.run_path(str(self.root / "current/deploy/linux/bin" / name))

    def backup_entry(self):
        return self.entry("union-backup-snapshot")

    def remote(self):
        raw = read(self.etc / "backup-remote.json", private=True, optional=True)
        return raw, decode(raw) if raw else {}

    def credential(self):
        return self.etc / "secrets/gdrive-backup-sa.json"

    def recent_backups(self, remote):
        archives = []
        if self.backups.exists():
            guard_dir(self.backups)
            for path in self.backups.iterdir():
                if not ARCHIVE.fullmatch(path.name):
                    continue
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid():
                    archives.append((info.st_mtime, path.name, info.st_size))
        recent, last_upload = [], None
        for date, name, size in sorted(archives, reverse=True)[:20]:
            raw = read(self.backups / "receipts" / (name + ".receipt.json"), private=True, optional=True)
            receipt = decode(raw) if raw else {}
            item = {"archive": name, "bytes": size, "created_at": utcnow(date),
                    "uploaded": receipt.get("status") == "verified_upload" and receipt.get("bytes") == size}
            if (last_upload is None and item["uploaded"] and receipt.get("provider") == "gdrive"
                    and receipt.get("drive_id") == remote.get("drive_id") and receipt.get("folder_id") == remote.get("folder_id")):
                last_upload = item
            recent.append(item)
        return recent, last_upload

    @staticmethod
    def revision(*values):
        return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()

    def backup_status(self):
        _, _, raw, enabled, hour = self.timer("backup")
        remote_raw, remote = self.remote()
        credential_raw = read(self.credential(), private=True, optional=True)
        version = self.revision(raw, enabled, remote_raw, hashlib.sha256(credential_raw).hexdigest())
        configured = (set(remote) == {"provider", "drive_id", "folder_id"} and remote["provider"] == "gdrive"
                      and all(matches(DRIVE_ID, remote[k]) for k in ("drive_id", "folder_id")))
        email = None
        if credential_raw:
            from gcs_auth import service_account_contents
            try:
                _, email, _, _ = service_account_contents(self.credential())
            except CredentialsError:
                pass
        # Status revision exposes no credential hash (even indirectly).
        # A root-only revision token changes when input fingerprints change.
        version = self.public_revision("backup", version)
        info = self.private_state(".backup-result.json")
        drive_test = self.private_state(".drive-test.json")
        recent, upload = self.recent_backups(remote)
        retention = read(self.etc / "backup-retention", private=True, optional=True).strip()
        key = read(self.etc / "secrets/backup.key", private=True, optional=True)
        storage = self.backups.parent / "storage"
        storage_ready = storage.is_dir() and not storage.is_symlink()
        return {"enabled": enabled, "time": hour, "timezone": "Asia/Taipei",
                "configured": 32 <= len(key.rstrip(b"\r\n")) <= 4096, "storage_ready": storage_ready,
                "retention": int(retention) if retention.isdigit() and len(retention) <= 3 else 14,
                "version": version, "last_run": info or None, "recent_backups": recent,
                "drive": {"configured": configured, "provider": "gdrive",
                          "drive_id": remote["drive_id"] if configured else None,
                          "folder_id": remote["folder_id"] if configured else None,
                          "credential_configured": email is not None, "client_email": email,
                          "last_test": drive_test if drive_test.get("version") == version else None,
                          "last_upload": upload, "version": version}}

    def public_revision(self, key, fingerprint):
        path = ".revision-" + key + ".json"
        current = self.private_state(path)
        if current.get("fingerprint") != fingerprint:
            current = {"fingerprint": fingerprint, "version": int.from_bytes(os.urandom(7), "big") >> 4}
            self.save_state(path, current)
        return current["version"]

    def updater_settings(self):
        raw = read(self.etc / "updater.conf", optional=True)
        module = self.entry("union-update")
        try:
            config = module["load_json"](raw) if raw else {}
        except module["UpdateError"]:
            config = {}
        config["root"] = self.root
        missing = []
        for name in HOOKS:
            if name == "schema_migrate" and name not in config:
                continue
            try:
                module["hook"](config, name)
            except (OSError, ValueError, KeyError, module["UpdateError"]):
                missing.append(name)
        def file_ready(name, *, secret=False):
            value = config.get(name)
            if not isinstance(value, str) or not Path(value).is_absolute():
                return False
            try:
                module["secure_file"](Path(value), secret=secret)
            except (OSError, module["UpdateError"]):
                return False
            return True
        key_ready = file_ready("public_key")
        download_ready = file_ready("download_key_file", secret=True)
        source_ok = False
        base = None
        if raw:
            try:
                source = module["ReleaseSource"](config)
                source_ok = True
                if source.https:
                    parsed = urlsplit(source.https)
                    base = f"{parsed.scheme}://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
            except (OSError, ValueError, KeyError, TypeError, module["UpdateError"]):
                pass
        return raw, module, {"configured": key_ready and source_ok, "base_url": base,
            "channel": config.get("channel", "stable") if source_ok else None,
            "mode": config.get("mode", "notify") if config.get("mode", "notify") in ("notify", "auto") else None,
            "public_key_ready": key_ready, "download_key_ready": download_ready,
            "hooks_ready": not missing, "missing_hooks": missing}

    def active(self, module, name):
        active = module["active"](self.root, name)
        return active.name if active else None

    def updater_status(self):
        _, _, raw, enabled, hour = self.timer("updater")
        config, module, result = self.updater_settings()
        current = self.active(module, "current")
        saved = self.private_state(".update-check.json")
        version = self.public_revision("updater", self.revision(raw, enabled, config))
        try:
            fresh = (datetime.now(timezone.utc) - datetime.fromisoformat(saved.get("checked_at", ""))).total_seconds()
        except (ValueError, TypeError):
            fresh = -1
        last = ({k: saved[k] for k in ("status", "target_version", "checked_at")}
                if saved.get("fingerprint") == self.revision(config, current) else None)
        op = self.private_state(".operation.json")
        if op.get("status") == "running" and op.get("boot_id") != boot_id():
            op |= {"status": "failed", "finished_at": utcnow(), "error": "update_worker_interrupted"}
            self.save_state(".operation.json", op)
        operation = {k: v for k, v in op.items() if k != "boot_id"} or None
        if (operation is not None and operation.get("status") in {"failed", "rolled_back"}
                and isinstance(current, str) and isinstance(operation.get("target_version"), str)):
            parse_version = module.get("parse_version")
            if callable(parse_version):
                update_error = module.get("UpdateError")
                version_errors = ((ValueError, TypeError, update_error)
                                  if isinstance(update_error, type) and issubclass(update_error, Exception)
                                  else (ValueError, TypeError))
                try:
                    if parse_version(current) >= parse_version(operation["target_version"]):
                        operation = None
                except version_errors:
                    pass
        return result | {"current": current, "previous": self.active(module, "previous"),
                "enabled": enabled, "time": hour, "timezone": "Asia/Taipei", "version": version,
                "last_check": last, "check_fresh": 0 <= fresh <= 1800 and last is not None,
                "operation": operation}

    def check_update(self):
        raw, module, status = self.updater_settings()
        current = self.active(module, "current")
        outcome, target = "failed", None
        if status["configured"] and current is not None:
            try:
                result = run(str(self.control), "update", "--check", timeout=35)
                prefix = "signed release available: "
                output = result.stdout.strip()
                if result.returncode == 0 and output == "no newer signed release":
                    outcome = "current"
                elif result.returncode == 0 and output.startswith(prefix) and matches(VERSION, output[len(prefix):]):
                    outcome, target = "available", output[len(prefix):]
            except (OSError, subprocess.SubprocessError):
                pass
        record = {"fingerprint": self.revision(raw, current), "status": outcome, "target_version": target,
                  "checked_at": utcnow()}
        self.save_state(".update-check.json", record)
        return {key: record[key] for key in ("status", "target_version", "checked_at")}

    def refresh_updater_cli(self, *, result, config, checked, automatic_operation):
        if checked:
            raw, module, _ = self.updater_settings()
            current = self.active(module, "current")
            # Do not publish a previous installation's check after a race.
            if result and result[2] == current and config == raw:
                outcome, target, _ = result
            else:
                outcome, target = "failed", None
            self.save_state(".update-check.json", {"fingerprint": self.revision(raw, current),
                "status": outcome, "target_version": target, "checked_at": utcnow()})
        if automatic_operation:
            # Only record a real scheduled attempt, never a notify check/no-op.
            # Preserve a newer manual operation or one reserved in this gap.
            prior = self.private_state(".operation.json")
            _, module, _ = self.updater_settings()
            current = self.active(module, "current")
            expected = (automatic_operation["target_version"]
                        if automatic_operation["status"] == "succeeded"
                        else automatic_operation["expected_current_version"])
            if (current == expected and prior.get("status") != "running"
                    and (prior.get("finished_at") or "") <= automatic_operation["started_at"]):
                self.save_state(".operation.json", automatic_operation)
        self.publish("updater-status.json", self.updater_status())

    def busy(self, unit):
        return ctl("show", "-p", "ActiveState", "--value", unit) not in {"inactive", "failed"}

    def apply(self, payload):
        value = self.updater_status()
        if payload["expected_current_version"] != value["current"]:
            raise OpsError("stale_version")
        if not value["configured"] or not value["hooks_ready"]:
            raise OpsError("updater_not_configured")
        check = value["last_check"]
        if not value["check_fresh"] or check["status"] != "available" or check["target_version"] != payload["target_version"]:
            raise OpsError("stale_version")
        with lock(self.root / ".update.lock"):
            if self.busy(BACKUP) or self.busy(APPLY) or reserved_operation() is not None:
                raise OpsError("conflict")
            record = {"operation_id": uuid.uuid4().hex, "status": "running", "target_version": payload["target_version"],
                      "expected_current_version": value["current"], "started_at": utcnow(),
                      "finished_at": None, "error": None, "boot_id": boot_id()}
            self.save_state(".operation.json", record)
            try:
                self.publish("updater-status.json", self.updater_status())
                ctl("start", "--no-block", APPLY)
            except OpsError:
                self.save_state(".operation.json", record | {"status": "failed",
                    "finished_at": utcnow(), "error": "service_command_failed"})
                self.publish("updater-status.json", self.updater_status())
                raise
            except (OSError, subprocess.SubprocessError):
                # A timed out systemctl reply does not establish that the unit
                # wasn't queued. Keep the operation reserved for the worker.
                raise OpsError("dispatch_unknown") from None
        return {k: record[k] for k in ("operation_id", "target_version")}

    def update_worker_timeout(self):
        # Optional preflight only chooses the outer wait budget. union-update
        # remains responsible for accepting or rejecting the actual config.
        try:
            raw = read(self.etc / "updater.conf", optional=True)
            if not raw:
                return UPDATE_WORKER_TIMEOUT
            module = self.entry("union-update")
        except (OSError, OpsError):
            return UPDATE_WORKER_TIMEOUT
        try:
            config = module["load_json"](raw)
            config["root"] = self.root
            if "schema_migrate" in config:
                module["hook"](config, "schema_migrate")
                return UPDATE_WORKER_TIMEOUT + SCHEMA_MIGRATE_WORKER_EXTRA
        except (OSError, ValueError, KeyError, module["UpdateError"]):
            pass
        return UPDATE_WORKER_TIMEOUT

    def worker(self):
        with lock(self.state / ".ops.lock", waiting=True):
            op = self.private_state(".operation.json")
            if op.get("status") != "running" or op.get("boot_id") != boot_id():
                raise OpsError("no_pending_operation")
        outcome, error = "failed", "update_failed"
        try:
            result = run(str(self.control), "update", "--version", op["target_version"],
                         "--expected-current", op["expected_current_version"],
                         "--operation-id", op["operation_id"], timeout=self.update_worker_timeout())
            _, module, _ = self.updater_settings()
            current = self.active(module, "current")
            if result.returncode == 0 and current == op["target_version"]:
                outcome, error = "succeeded", None
            elif result.returncode == 4 and current == op["expected_current_version"]:
                outcome, error = "rolled_back", "candidate_health_failed"
            elif result.returncode == 5:
                error = "stale_version"
            elif result.returncode == 6 and current == op["expected_current_version"]:
                error = "schema_gate_failed"
            elif result.returncode == 7 and current == op["expected_current_version"]:
                error = "schema_migrate_failed"
        except (OSError, subprocess.SubprocessError):
            error = "update_worker_interrupted"
        finally:
            with lock(self.state / ".ops.lock", waiting=True):
                if self.private_state(".operation.json").get("operation_id") == op["operation_id"]:
                    self.save_state(".operation.json", op | {"status": outcome, "error": error, "finished_at": utcnow()})
                    self.publish("updater-status.json", self.updater_status())

    def dispatch(self, action, payload):
        with lock(self.state / ".ops.lock"):
            if action in {"backup.schedule", "updater.schedule"}:
                name = "union-" + action.split(".")[0] + "-schedule.lock"
                with lock(self.schedule_locks / name):
                    return self.handle(action, payload)
            return self.handle(action, payload)

    def handle(self, action, payload):
        kind = "updater" if action.startswith("updater.") else "backup"
        status_fn = self.updater_status if kind == "updater" else self.backup_status
        if "expected_version" in payload and payload["expected_version"] != status_fn()["version"]:
            raise OpsError("stale_version")
        result = None
        if action.endswith(".schedule"):
            self.schedule(kind, payload)
        elif action == "backup.run":
            with lock(self.root / ".update.lock"):
                if self.busy(BACKUP) or self.busy(APPLY) or reserved_operation() is not None:
                    raise OpsError("conflict")
                ctl("start", "--no-block", BACKUP)
            result = {"accepted": True}
        elif action in {"drive.configure", "drive.credentials"}:
            _, remote = self.remote()
            if ((remote and remote.get("provider", "gcs") != "gdrive")
                    or os.path.lexists(self.etc / "secrets/gcs-backup-sa.json")):
                raise OpsError("different_backup_provider")
            if action == "drive.credentials":
                try:
                    atomic(self.credential(), payload["credentials"], verifier=load_service_account)
                except CredentialsError:
                    raise OpsError("invalid_credentials") from None
            else:
                atomic(self.etc / "backup-remote.json",
                       {"provider": "gdrive", "drive_id": payload["drive_id"], "folder_id": payload["folder_id"]})
        elif action == "drive.check":
            status = self.backup_status()["drive"]
            reason = None
            try:
                if not status["configured"] or not status["credential_configured"]:
                    raise OpsError("drive_not_configured")
                drive_probe(self.remote()[1], load_service_account(self.credential()))
            except (OpsError, CredentialsError) as exc:
                reason = str(exc) if isinstance(exc, OpsError) else "drive_credentials_invalid"
            result = {"version": status["version"], "status": "failed" if reason else "succeeded",
                      "checked_at": utcnow(), "error": reason}
            self.save_state(".drive-test.json", result)
        elif action == "updater.check":
            result = self.check_update()
        elif action == "updater.apply":
            return self.apply(payload)
        state = status_fn()
        self.publish(kind + "-status.json", state)
        return result if result is not None else state["drive"] if action.startswith("drive.") else state

def boot_id():
    value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if not matches(re.compile(r"[0-9a-f-]{36}"), value):
        raise OpsError("cannot_verify_host_boot")
    return value


def reserved_operation():
    """Read a fixed root-only reservation under the update/backup flock."""
    raw = read(Path("/var/lib/union/ops-private/.operation.json"), private=True, optional=True)
    if not raw:
        return None
    record = decode(raw)
    if record.get("status") != "running" or record.get("boot_id") != boot_id():
        return None
    operation_id = record.get("operation_id")
    if not matches(re.compile(r"[a-f0-9]{32}"), operation_id):
        raise OpsError("invalid_local_operation")
    return operation_id


def serve(ops):
    uid = pwd.getpwnam("union-app").pw_uid
    # One systemd Accept=yes instance per call, pinned to one signed release.
    # fd 0 is the connected Unix socket, never a listen fd or a trusted claim.
    with socket.socket(fileno=os.dup(0)) as connection:
        connection.settimeout(4)
        try:
            _, peer, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if peer != uid:
                raise OpsError("permission_denied")
            with connection.makefile("rb") as request:
                raw = request.readline(LIMIT + 2)
                if not raw.endswith(b"\n") or request.read(1):
                    raise OpsError("invalid_request")
            action, payload = validate(decode(raw))
            message = {"ok": True, "result": ops.dispatch(action, payload)}
        except OpsError as exc:
            message = {"ok": False, "error": str(exc)}
        except Exception:
            message = {"ok": False, "error": "operation_failed"}
        try:
            connection.sendall(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        except OSError:
            pass  # Never repeat a command to compensate for a lost reply.


def refresh_cli(kind, *, result=None, config=None, checked=False, automatic_operation=None):
    """Record a direct native CLI action; never interrupt it for status I/O."""
    if os.geteuid() != 0 or not Path("/var/lib/union/ops-private").is_dir():
        return
    try:
        instance = Ops()
        with lock(instance.state / ".ops.lock"):
            if kind == "backup":
                instance.publish("backup-status.json", instance.backup_status())
                return
            instance.refresh_updater_cli(result=result, config=config, checked=checked,
                                         automatic_operation=automatic_operation)
    except Exception:
        # A helper-led action holds the lock and writes its own result.
        pass


def main():
    os.umask(0o077)
    if os.geteuid() != 0 or len(sys.argv) != 2:
        return 2
    try:
        ops = Ops()
        command = sys.argv[1]
        if command == "serve":
            serve(ops)
        elif command == "apply-worker":
            ops.worker()
        elif command == "check-worker":
            with lock(ops.state / ".ops.lock"):
                result = ops.check_update()
                ops.publish("updater-status.json", ops.updater_status())
            return int(result["status"] == "failed")
        elif command == "backup-status":
            with lock(ops.state / ".ops.lock", waiting=True):
                ops.save_state(".backup-result.json", {
                    "status": "succeeded" if os.environ.get("SERVICE_RESULT") == "success" else "failed",
                    "finished_at": utcnow(),
                })
                ops.publish("backup-status.json", ops.backup_status())
        elif command == "refresh-status":
            with lock(ops.state / ".ops.lock", waiting=True):
                ops.publish("backup-status.json", ops.backup_status())
                ops.publish("updater-status.json", ops.updater_status())
        elif command == "apply-stopped":
            # Systemd stop-post: if the worker died before recording a result,
            # release the reservation without re-running a version change.
            with lock(ops.state / ".ops.lock", waiting=True):
                op = ops.private_state(".operation.json")
                if op.get("status") == "running":
                    ops.save_state(".operation.json", op | {"status": "failed",
                        "error": "update_worker_interrupted", "finished_at": utcnow()})
                    ops.publish("updater-status.json", ops.updater_status())
        else:
            return 2
    except Exception:
        print("Native maintenance operation did not complete; inspect non-secret status.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
