"""Native root-side contracts. No systemd, network, or production data."""
import importlib
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

LINUX = next(p / "deploy/linux" for p in Path(__file__).resolve().parents if (p / "deploy/linux/native_ops.py").is_file())
sys.path.insert(0, str(LINUX))
try:
    ops = importlib.import_module("native_ops")
finally:
    sys.path.pop(0)

REQUEST = {"target_version": "v1.1.0", "expected_current_version": "v1.0.0"}


@pytest.fixture
def native(tmp_path, monkeypatch):
    monkeypatch.setattr(ops.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=os.getegid()))
    # /tmp is shared; the actual files and all direct parents in this test are private.
    monkeypatch.setattr(ops, "guard_dir", lambda path: path.stat())
    monkeypatch.setattr(ops, "boot_id", lambda: "synthetic-boot-id")
    instance = ops.Ops()
    for name in ("etc", "status", "state", "backups", "root", "timers", "schedule_locks"):
        path = tmp_path / name
        path.mkdir(mode=0o700)
        setattr(instance, name, path)
    (instance.etc / "secrets").mkdir(mode=0o700)
    return instance


def test_request_validation_allowlist():
    assert ops.validate(ops.decode(b'{"action":"backup.run","payload":{}}')) == ("backup.run", {})
    with pytest.raises(ops.OpsError, match="invalid_request"):
        ops.validate(ops.decode(b'{"action":"unlisted","payload":{}}'))
    with pytest.raises(ops.OpsError, match="invalid_request"):
        ops.decode(b'{"action":"backup.run","action":"updater.apply","payload":{}}')
    for bad in (
        REQUEST | {"totp_code": "999999"},
        REQUEST | {"target_version": "latest"},
        REQUEST | {"target_version": "v1.1.0\n"},
    ):
        with pytest.raises(ops.OpsError, match="invalid_request"):
            ops.validate({"action": "updater.apply", "payload": bad})


def test_atomic_private_secret_rejects_invalid_replacement(native):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM,
                            serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    if os.geteuid() != 0:
        # Production credential reader requires literal UID 0. Preserve real
        # crypto validation while representing root-owned temporary test files.
        from gcs_auth import _private_read
        assert _private_read
        monkey = pytest.MonkeyPatch()
        monkey.setattr("gcs_auth._private_read", lambda path: ops.read(path, private=True))
    else:
        monkey = pytest.MonkeyPatch()
    with monkey.context():
        dest = native.credential()
        doc = {"type": "service_account", "client_email": "test@example.org", "private_key_id": "id",
               "token_uri": "https://oauth2.googleapis.com/token", "private_key": pem}
        try:
            ops.atomic(dest, doc, verifier=ops.load_service_account)
            assert stat.S_IMODE(dest.stat().st_mode) == 0o600
            before = dest.read_bytes()
            with pytest.raises(ops.CredentialsError):
                ops.atomic(dest, doc | {"private_key": "not-a-key"}, verifier=ops.load_service_account)
            assert dest.read_bytes() == before
        finally:
            monkey.undo()


def test_status_is_atomic_redacted_and_revision_is_js_safe(native, monkeypatch):
    monkeypatch.setattr(native, "timer", lambda _: ("unit", None, b"", False, "02:30"))
    first = native.backup_status()
    native.publish("backup-status.json", first)
    path = native.status / "backup-status.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert json.loads(path.read_text()) == first
    assert 0 <= first["version"] < 2**52
    assert native.backup_status()["version"] == first["version"]
    assert "fingerprint" not in path.read_text() and "private_key" not in path.read_text()
    with pytest.raises(ops.OpsError, match="stale_version"):
        native.dispatch("backup.schedule", {"expected_version": (first["version"] + 1) % 2**52,
                                           "enabled": True, "time": "10:30"})


def ready(native, monkeypatch):
    def snapshot():
        return {"current": "v1.0.0", "configured": True, "hooks_ready": True, "check_fresh": True,
                "last_check": {"status": "available", "target_version": "v1.1.0"},
                "operation": native.private_state(".operation.json")}
    monkeypatch.setattr(native, "updater_status", snapshot)


def test_apply_conflicts_then_dispatches_once_and_is_pinned(native, monkeypatch):
    ready(native, monkeypatch)
    blocked = {ops.BACKUP}
    monkeypatch.setattr(native, "busy", lambda unit: unit in blocked)
    sends = []
    monkeypatch.setattr(ops, "ctl", lambda *args, **kw: sends.append(args))
    monkeypatch.setattr(ops, "reserved_operation", lambda: native.private_state(".operation.json").get("operation_id"))
    with pytest.raises(ops.OpsError, match="stale_version"):
        native.dispatch("updater.apply", REQUEST | {"expected_current_version": "v0.0.0"})
    with pytest.raises(ops.OpsError, match="conflict"):
        native.dispatch("updater.apply", REQUEST)
    blocked.clear()
    result = native.dispatch("updater.apply", REQUEST)
    assert result["target_version"] == REQUEST["target_version"]
    assert sends == [("start", "--no-block", ops.APPLY)]
    with pytest.raises(ops.OpsError, match="conflict"):
        native.dispatch("updater.apply", REQUEST)
    assert len(sends) == 1


@pytest.mark.parametrize(("returncode", "actual", "expected", "expected_error"), [
    (0, "v1.1.0", "succeeded", None), (0, "v1.0.0", "failed", "update_failed"),
    (4, "v1.0.0", "rolled_back", "candidate_health_failed"), (4, "v1.1.0", "failed", "update_failed"),
    (6, "v1.0.0", "failed", "schema_gate_failed"), (6, "v1.1.0", "failed", "update_failed"),
    (7, "v1.0.0", "failed", "schema_migrate_failed"), (7, "v1.1.0", "failed", "update_failed"),
])
def test_worker_only_reports_verified_target_or_healthy_rollback(
    native, monkeypatch, returncode, actual, expected, expected_error
):
    ready(native, monkeypatch)
    op = REQUEST | {"status": "running", "operation_id": "a" * 32, "boot_id": ops.boot_id()}
    native.save_state(".operation.json", op)
    monkeypatch.setattr(native, "updater_settings", lambda: (b"", {}, {}))
    monkeypatch.setattr(native, "active", lambda *_: actual)
    calls = []
    def run(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=returncode)
    monkeypatch.setattr(ops, "run", run)
    native.worker()
    assert calls == [(str(native.control), "update", "--version", "v1.1.0", "--expected-current", "v1.0.0",
                      "--operation-id", "a" * 32)]
    saved_op = native.private_state(".operation.json")
    assert saved_op["status"] == expected
    assert saved_op["error"] == expected_error
    with pytest.raises(ops.OpsError, match="no_pending_operation"):
        native.worker()


@pytest.mark.parametrize(("opt_in", "expected_timeout"), [
    ({}, 1200),
    ({"schema_migrate": ["/trusted/migrate"]}, 1385),
    ({"schema_migrate": None}, 1200),
    ({"schema_migrate": []}, 1200),
    ({"schema_migrate": ["relative"]}, 1200),
])
def test_worker_timeout_budget_only_extends_for_valid_schema_migrate(
    native, monkeypatch, opt_in, expected_timeout
):
    import runpy
    module = runpy.run_path(str(LINUX / "bin/union-update"))
    config = native.etc / "updater.conf"
    config.write_text(json.dumps(opt_in))
    config.chmod(0o600)
    monkeypatch.setattr(native, "entry", lambda _: module)
    monkeypatch.setitem(module["hook"].__globals__, "secure_file", lambda *args, **kwargs: None)
    ready(native, monkeypatch)
    native.save_state(".operation.json", REQUEST | {
        "status": "running", "operation_id": "a" * 32, "boot_id": ops.boot_id(),
    })
    monkeypatch.setattr(native, "active", lambda *_: "v1.1.0")
    called = []
    def run(*args, timeout):
        called.append((args[1], timeout))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(ops, "run", run)
    native.worker()
    assert called == [("update", expected_timeout)]
    assert native.private_state(".operation.json")["status"] == "succeeded"


@pytest.mark.parametrize(("opt_in", "expected"), [
    ({}, []),
    ({"schema_migrate": ["/trusted/migrate"]}, []),
    ({"schema_migrate": None}, ["schema_migrate"]),
    ({"schema_migrate": []}, ["schema_migrate"]),
    ({"schema_migrate": ["relative"]}, ["schema_migrate"]),
])
def test_optional_schema_migrate_readiness(native, monkeypatch, opt_in, expected):
    import runpy
    module = runpy.run_path(str(LINUX / "bin/union-update"))
    mandatory = ("snapshot", "schema_gate", "restart", "readiness")
    cfg = {name: [f"/trusted/{name}"] for name in mandatory}
    cfg.update(opt_in)
    config = native.etc / "updater.conf"
    config.write_text(json.dumps(cfg))
    config.chmod(0o600)
    monkeypatch.setattr(native, "entry", lambda _: module)
    monkeypatch.setitem(module["hook"].__globals__, "secure_file", lambda *args, **kwargs: None)
    _, _, status = native.updater_settings()
    assert status["missing_hooks"] == expected
    assert status["hooks_ready"] == (not expected)


@pytest.mark.parametrize(("current", "op_status", "target", "expect_hidden"), [
    ("v1.0.6", "failed", "v1.0.6", True),
    ("v1.0.7", "failed", "v1.0.6", True),
    ("v1.0.6", "rolled_back", "v1.0.6", True),
    ("v1.0.5", "failed", "v1.0.6", False),
    ("v1.0.6", "succeeded", "v1.0.6", False),
    ("v1.0.6", "running", "v1.0.6", False),
])
def test_updater_status_hides_superseded_failed_or_rolled_back_operation(
    native, monkeypatch, current, op_status, target, expect_hidden
):
    import runpy
    updater = runpy.run_path(str(LINUX / "bin/union-update"))
    op = {
        "operation_id": "a" * 32,
        "status": op_status,
        "target_version": target,
        "expected_current_version": "v1.0.5",
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": None if op_status == "running" else "2026-01-01T00:01:00Z",
        "error": "schema_gate_failed" if op_status in {"failed", "rolled_back"} else None,
        "boot_id": ops.boot_id(),
    }
    native.save_state(".operation.json", op)
    monkeypatch.setattr(native, "timer", lambda _: (None, None, b"", False, "02:00"))
    monkeypatch.setattr(native, "updater_settings", lambda: (b"", updater, {
        "configured": False, "base_url": None, "channel": None, "mode": None,
        "public_key_ready": False, "download_key_ready": False, "hooks_ready": False, "missing_hooks": [],
    }))
    monkeypatch.setattr(native, "active", lambda _, role: current if role == "current" else "v1.0.4")
    status = native.updater_status()
    if expect_hidden:
        assert status["operation"] is None
    else:
        assert status["operation"] is not None
        assert status["operation"]["status"] == op_status
        assert status["operation"]["target_version"] == target
    assert native.private_state(".operation.json")["status"] == op_status


def test_known_unit_refusal_releases_reservation(native, monkeypatch):
    ready(native, monkeypatch)
    monkeypatch.setattr(native, "busy", lambda _: False)
    monkeypatch.setattr(ops, "reserved_operation", lambda: None)
    def refused(*_):
        raise ops.OpsError("service_command_failed")
    monkeypatch.setattr(ops, "ctl", refused)
    with pytest.raises(ops.OpsError, match="service_command_failed"):
        native.apply(REQUEST)
    assert native.private_state(".operation.json")["status"] == "failed"


def test_drive_probe_checks_shared_drive_and_does_not_follow_redirect(monkeypatch):
    calls, status = [], [200]
    token = "synthetic"
    doc = {"id": "examplefolder", "driveId": "sampledrive", "trashed": False,
           "mimeType": "application/vnd.google-apps.folder", "capabilities": {"canAddChildren": True}}
    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("www.googleapis.com", 443)
        def request(self, method, **kwargs):
            raise AssertionError(method)  # overridden below
        def getresponse(self):
            return SimpleNamespace(status=status[0], read=lambda _: json.dumps(doc).encode())
        def close(self):
            pass
    def request(self, method, path, **kwargs):
        calls.append((method, path, kwargs["headers"]["Authorization"] == "Bearer " + token))
    monkeypatch.setattr(Connection, "request", request)
    monkeypatch.setattr(ops.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(ops, "access_token", lambda _, purpose: token if purpose == "drive_upload" else "")
    remote = {"folder_id": "examplefolder", "drive_id": "sampledrive"}
    ops.drive_probe(remote, None)
    assert calls[0][0] == "GET" and calls[0][2] and "supportsAllDrives=true" in calls[0][1]
    doc["driveId"] = "differentdrive"
    with pytest.raises(ops.OpsError, match="drive_destination_mismatch"):
        ops.drive_probe(remote, None)
    status[0] = 302
    with pytest.raises(ops.OpsError, match="drive_unavailable"):
        ops.drive_probe(remote, None)
    assert len(calls) == 3


def test_direct_native_check_records_only_current_generation(native, monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(ops, "Ops", lambda: native)
    monkeypatch.setattr(ops.os, "geteuid", lambda: 0)
    monkeypatch.setattr(Path, "is_dir", lambda _: True)
    monkeypatch.setattr(ops, "lock", lambda *_: nullcontext())
    monkeypatch.setattr(native, "updater_settings", lambda: (b"trusted-config", {}, {}))
    monkeypatch.setattr(native, "active", lambda *_: "v1.0.0")
    records = {}
    monkeypatch.setattr(native, "save_state", lambda name, value: records.update({name: value}))
    monkeypatch.setattr(native, "publish", lambda *_: None)
    monkeypatch.setattr(native, "updater_status", lambda: {})
    ops.refresh_cli("updater", result=("available", "v1.1.0", "v1.0.0"), config=b"trusted-config", checked=True)
    assert records[".update-check.json"]["target_version"] == "v1.1.0"
    ops.refresh_cli("updater", result=("available", "v1.1.0", "v0.9.0"), config=b"trusted-config", checked=True)
    assert records[".update-check.json"]["target_version"] is None
    assert records[".update-check.json"]["status"] == "failed"


def test_updater_schedule_accepts_only_the_mode_enum_and_preserves_legacy_request():
    payload = {"enabled": True, "time": "06:00", "expected_version": 3}
    for accepted in (payload, payload | {"mode": "notify"}, payload | {"mode": "auto"}):
        assert ops.validate({"action": "updater.schedule", "payload": accepted}) == ("updater.schedule", accepted)
    for bad in (None, True, {}, "latest", "auto\n"):
        with pytest.raises(ops.OpsError, match="invalid_request"):
            ops.validate({"action": "updater.schedule", "payload": payload | {"mode": bad}})
    for action, extra in (("backup.schedule", {"mode": "auto"}), ("updater.schedule", {"snapshot": ["/tmp/unsafe"]})):
        with pytest.raises(ops.OpsError, match="invalid_request"):
            ops.validate({"action": action, "payload": payload | extra})


@pytest.fixture
def schedule_updater(native, monkeypatch):
    import runpy
    module = runpy.run_path(str(LINUX / "bin/union-update"))
    monkeypatch.setattr(native, "entry", lambda _: module)
    monkeypatch.setattr(native, "active", lambda _module, name: "v1.0.0" if name == "current" else None)
    monkeypatch.setattr(native, "busy", lambda _: False)
    monkeypatch.setattr(ops, "reserved_operation", lambda: None)
    pub = native.etc / "public.pem"
    pub.write_text("synthetic fixture")
    source = native.etc / "source"
    source.mkdir(mode=0o700)
    cfg = {"public_key": str(pub), "source_directory": str(source), "channel": "stable", "mode": "notify"}
    for name in ops.HOOKS:
        hook = native.etc / name
        hook.write_text("synthetic hook")
        hook.chmod(0o700)
        cfg[name] = [str(hook)]
    config = native.etc / "updater.conf"
    original_bytes = json.dumps(cfg, indent=2).encode() + b"\n"
    config.write_bytes(original_bytes)
    config.chmod(0o600)
    folder = native.timers / "union-updater.timer.d"
    folder.mkdir()
    state = {"enabled": True, "time": "06:00"}
    monkeypatch.setattr(native, "timer", lambda _: ("union-updater.timer", folder, b"", state["enabled"], state["time"]))
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        assert args == (str(native.control), "update", "--check")
        return SimpleNamespace(returncode=0, stdout="signed release available: v1.1.0")

    monkeypatch.setattr(ops, "run", run)
    monkeypatch.setattr(ops, "ctl", lambda *args, **kwargs: pytest.fail(f"unexpected systemctl: {args}"))
    return config, original_bytes, cfg, state, calls


def test_save_auto_mode_round_trip_changes_only_mode_and_validates_signed_check(native, schedule_updater):
    path, raw, cfg, state, calls = schedule_updater
    initial = native.updater_status()
    assert initial["mode"] == "notify"
    payload = {"enabled": True, "time": "06:00", "expected_version": initial["version"], "mode": "auto"}
    result = native.dispatch("updater.schedule", payload)
    assert result["mode"] == "auto" and result["version"] != initial["version"]
    assert result["enabled"] and result["time"] == "06:00"
    assert result["last_check"]["status"] == "available" and result["check_fresh"]
    assert json.loads(path.read_bytes()) == cfg | {"mode": "auto"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads((native.status / "updater-status.json").read_text()) == result
    assert calls == [(str(native.control), "update", "--check")]
    with pytest.raises(ops.OpsError, match="stale_version"):
        native.dispatch("updater.schedule", payload | {"mode": "notify"})
    # Old clients save schedules without changing auto mode.
    saved_bytes = path.read_bytes()
    native.dispatch("updater.schedule", {k: v for k, v in (payload | {"expected_version": result["version"]}).items() if k != "mode"})
    assert path.read_bytes() == saved_bytes
    result = native.dispatch("updater.schedule", payload | {"expected_version": result["version"], "mode": "notify"})
    assert result["mode"] == "notify" and json.loads(path.read_bytes()) == cfg
    assert len(calls) == 1  # No network dependency for switching back to notify.


@pytest.mark.parametrize("missing_hook", ops.HOOKS)
def test_enabling_auto_rejects_missing_hook_or_failed_check_without_writing(native, schedule_updater, monkeypatch, missing_hook):
    path, raw, cfg, state, calls = schedule_updater
    # The mode is not applied while the mandatory or configured optional hook is missing.
    Path(cfg[missing_hook][0]).unlink()
    version = native.updater_status()["version"]
    payload = {"enabled": True, "time": "06:00", "expected_version": version, "mode": "auto"}
    with pytest.raises(ops.OpsError, match="updater_not_configured"):
        native.dispatch("updater.schedule", payload)
    assert path.read_bytes() == raw and calls == []
    Path(cfg[missing_hook][0]).write_text("synthetic hook")
    Path(cfg[missing_hook][0]).chmod(0o700)
    monkeypatch.setattr(ops, "run", lambda *a, **kw: SimpleNamespace(returncode=1, stdout=""))
    with pytest.raises(ops.OpsError, match="updater_not_configured"):
        native.dispatch("updater.schedule", payload)
    assert path.read_bytes() == raw
    assert native.updater_status()["version"] == version


def test_mode_and_timer_rollback_together_if_enable_fails(native, schedule_updater, monkeypatch):
    path, raw, cfg, state, calls = schedule_updater
    state["enabled"] = False
    attempts = []

    def ctl(*args, **kwargs):
        attempts.append(args)
        if args[0] == "enable":
            # The selected mode must be persisted before systemd can run a timer.
            assert json.loads(path.read_bytes())["mode"] == "auto"
            raise ops.OpsError("service_command_failed")
        assert args[0] == "disable"

    monkeypatch.setattr(ops, "ctl", ctl)
    version = native.updater_status()["version"]
    with pytest.raises(ops.OpsError, match="service_command_failed"):
        native.dispatch("updater.schedule", {"enabled": True, "time": "06:00", "expected_version": version, "mode": "auto"})
    assert path.read_bytes() == raw
    assert native.updater_status()["version"] == version
    assert attempts == [("enable", "--now", "union-updater.timer"), ("disable", "--now", "union-updater.timer")]


def test_running_updater_prevents_schedule_mutation(native, schedule_updater, monkeypatch):
    path, raw, cfg, state, calls = schedule_updater
    version = native.updater_status()["version"]
    payload = {"enabled": True, "time": "06:00", "expected_version": version, "mode": "auto"}
    monkeypatch.setattr(native, "busy", lambda unit: unit == ops.UPDATER)
    with pytest.raises(ops.OpsError, match="conflict"):
        native.dispatch("updater.schedule", payload)
    assert path.read_bytes() == raw and calls == []


@pytest.mark.parametrize(("outcome", "current", "error"), [
    ("succeeded", "v1.1.0", None),
    ("failed", "v1.0.0", "schema_gate_failed"),
    ("rolled_back", "v1.0.0", "candidate_health_failed"),
])
def test_scheduled_attempt_status_is_read_back_and_notify_does_not_overwrite_it(
        native, schedule_updater, monkeypatch, outcome, current, error):
    path, raw, cfg, state, calls = schedule_updater
    monkeypatch.setattr(native, "active", lambda _module, role: current if role == "current" else None)
    report = {"operation_id": "a" * 32, "status": outcome, "target_version": "v1.1.0",
              "expected_current_version": "v1.0.0", "started_at": "2026-12-31T00:00:00+00:00",
              "finished_at": "2026-12-31T00:01:00+00:00", "error": error}
    check = ("current", None, current) if outcome == "succeeded" else ("available", "v1.1.0", current)
    native.refresh_updater_cli(result=check, config=raw, checked=True, automatic_operation=report)
    assert native.private_state(".operation.json") == report
    assert json.loads((native.status / "updater-status.json").read_text())["operation"] == report
    native.refresh_updater_cli(result=check, config=raw, checked=True, automatic_operation=None)
    assert native.private_state(".operation.json") == report

@pytest.mark.parametrize("prior_status", ["running", "succeeded"])
def test_scheduled_receipt_cannot_overwrite_newer_manual_operation(
        native, schedule_updater, monkeypatch, prior_status):
    path, raw, _, _, _ = schedule_updater
    monkeypatch.setattr(native, "active", lambda _module, role: "v1.1.0" if role == "current" else "v1.0.0")
    report = {"operation_id": "a" * 32, "status": "succeeded", "target_version": "v1.1.0",
              "expected_current_version": "v1.0.0", "started_at": "2026-12-31T00:00:00+00:00",
              "finished_at": "2026-12-31T00:01:00+00:00", "error": None}
    manual = report | {"operation_id": "b" * 32, "status": prior_status,
                       "started_at": "2026-12-31T00:02:00+00:00",
                       "finished_at": None if prior_status == "running" else "2026-12-31T00:03:00+00:00",
                       "boot_id": ops.boot_id()}
    native.save_state(".operation.json", manual)
    native.refresh_updater_cli(result=("current", None, "v1.1.0"), config=raw, checked=True,
                               automatic_operation=report)
    assert native.private_state(".operation.json") == manual


def test_enabling_auto_does_not_enable_optional_schema_migration(native, schedule_updater):
    path, _, cfg, _, calls = schedule_updater
    del cfg["schema_migrate"]
    path.write_text(json.dumps(cfg))
    version = native.updater_status()["version"]
    result = native.dispatch("updater.schedule", {"enabled": True, "time": "06:00",
                                                   "expected_version": version, "mode": "auto"})
    assert result["mode"] == "auto" and result["hooks_ready"]
    assert json.loads(path.read_text()) == cfg | {"mode": "auto"}
    assert calls == [(str(native.control), "update", "--check")]
