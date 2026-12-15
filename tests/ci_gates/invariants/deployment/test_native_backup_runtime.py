"""Native command orchestration under synthetic systemd/SQL ports only."""

from pathlib import Path
from types import SimpleNamespace
import runpy

import pytest

LINUX = Path(__file__).resolve().parents[4] / "deploy/linux"


@pytest.mark.parametrize("failure", ["stop", "sql_lock", "mysql", "storage", "redis", None])
def test_capture_restores_only_previously_active_managed_writers(tmp_path, monkeypatch, failure):
    entry = runpy.run_path(str(LINUX / "bin/union-backup-snapshot"))
    runtime = entry["Native"].quiesce_writers.__wrapped__.__globals__
    units = entry["UNITS"]
    previously_running = {units[0], units[-1]}
    running = set(previously_running)
    statements = []
    restarted = []

    def systemctl(action, *requested, **_):
        assert all(unit in units for unit in requested)
        if action == "is-active":
            return "active" if requested[0] in running else "inactive"
        if action == "stop":
            running.difference_update(requested)
            if failure == "stop":
                raise RuntimeError("synthetic interruption")
            return ""
        assert action == "start"
        restarted.extend(requested)
        running.update(requested)
        return ""

    class Cursor:
        def execute(self, statement):
            statements.append(statement)
            if failure == "sql_lock" and statement.startswith("FLUSH"):
                raise RuntimeError("synthetic lock error")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    class Connection(Cursor):
        def cursor(self):
            return Cursor()

        def __exit__(self, *_):
            statements.append("close")

    monkeypatch.setitem(runtime, "WORK", tmp_path)
    monkeypatch.setitem(runtime, "systemctl", systemctl)
    def verify_ready(active):
        assert set(active) == running == previously_running
        assert (tmp_path / "previously-active.json").exists()

    monkeypatch.setitem(runtime, "wait_for_writer_health", verify_ready)
    port = SimpleNamespace(mysql=SimpleNamespace(connect=Connection))

    def do_capture():
        with entry["Native"].quiesce_writers(port):
            assert not running
            assert statements[-1] == "FLUSH TABLES WITH READ LOCK"
            for phase in ("mysql", "storage", "redis"):
                if failure == phase:
                    raise RuntimeError("synthetic capture error")

    if failure:
        with pytest.raises(RuntimeError, match="synthetic"):
            do_capture()
    else:
        do_capture()
    assert set(restarted) == previously_running
    assert running == previously_running
    assert not (tmp_path / "previously-active.json").exists()
    if failure in {"mysql", "storage", "redis", None}:
        assert statements[-2:] == ["UNLOCK TABLES", "close"]
    elif failure == "sql_lock":
        assert statements[-1] == "close"


@pytest.mark.parametrize("becomes_healthy", [True, False])
def test_backup_writer_recovery_is_bounded_by_actual_health(monkeypatch, tmp_path, becomes_healthy):
    import json

    entry = runpy.run_path(str(LINUX / "bin/union-backup-snapshot"))
    import install

    recovery = entry["resume_writers"]
    runtime = recovery.__globals__
    active = ["union-app.service"]
    record = tmp_path / "previously-active.json"
    record.write_text(json.dumps(active))
    calls = []
    now = [0.0]

    def probe(units):
        assert units == active
        assert record.exists()
        calls.append(now[0])
        if not becomes_healthy or len(calls) == 1:
            raise install.InstallBlocked("synthetic HTTP listener not ready")

    monkeypatch.setitem(runtime, "WORK", tmp_path)
    monkeypatch.setitem(runtime, "systemctl", lambda *_, **__: "active")
    monkeypatch.setitem(runtime, "time", SimpleNamespace(monotonic=lambda: now[0],
                         sleep=lambda second: now.__setitem__(0, now[0] + second)))
    monkeypatch.setattr(install, "probe_writer_endpoints", probe)
    if becomes_healthy:
        recovery()
        assert calls == [0, 1]
        assert not record.exists()
    else:
        with pytest.raises(RuntimeError, match="health check did not pass"):
            recovery()
        assert calls[-1] == 30
        assert record.exists()


@pytest.mark.parametrize("provider", ["gcs", "gdrive"])
def test_remote_upload_passes_token_only_in_memory_and_pins_approved_destination(monkeypatch, provider):
    entry = runpy.run_path(str(LINUX / "bin/union-backup-snapshot"))
    function = entry["Native"].upload_verified
    credentials = object()
    token = "fixture-token-never-print"
    seen = []

    def access_token(account, purpose):
        assert account is credentials and purpose == ("upload" if provider == "gcs" else "drive_upload")
        return token

    def upload(archive, bucket, name, credential):
        assert credential == token
        seen.append((archive, bucket, name))
        return {"status": "verified_upload"}

    def upload_drive(archive, drive, folder, name, credential):
        assert credential == token
        seen.append((archive, drive, folder, name))
        return {"status": "verified_upload", "provider": "gdrive"}

    monkeypatch.setitem(function.__globals__, "access_token", access_token)
    destination = ("fixture-bucket", "prefix/subdir") if provider == "gcs" else ("fixture_drive1", "fixture_folder1")
    ports = SimpleNamespace(provider=provider, destination=destination, account=credentials,
                            remote={"upload": upload, "upload_drive": upload_drive})
    path = Path("/synthetic/union-20261215T023000Z-000000000001.backup")
    if provider == "gcs":
        assert function(ports, path) == {"status": "verified_upload"}
        assert seen == [(path, "fixture-bucket", f"prefix/subdir/{path.name}")]
    else:
        assert function(ports, path) == {"status": "verified_upload", "provider": "gdrive"}
        assert seen == [(path, *destination, path.name)]


@pytest.mark.parametrize(("config_type", "accounts", "result"), [
    (None, (), False), (None, ("gdrive",), None), ("gdrive", (), None),
    ("gdrive", ("gcs",), None), ("gdrive", ("gdrive", "gcs"), None),
    ("gdrive", ("gdrive",), True), ("gcs", ("gcs",), True),
])
def test_timer_configuration_requires_only_the_matching_provider_identity(tmp_path, monkeypatch, config_type, accounts, result):
    from contextlib import nullcontext

    entry = runpy.run_path(str(LINUX / "bin/union-backup-snapshot"))
    validate = entry["Native"].validate_configuration
    runtime = validate.__globals__
    calls = []
    paths = {"REMOTE": tmp_path / "remote.json", "SA": tmp_path / "gcs", "DRIVE_SA": tmp_path / "gdrive"}
    for name, path in paths.items():
        monkeypatch.setitem(runtime, name, path)
    if config_type:
        paths["REMOTE"].touch()
    for account in accounts:
        (tmp_path / account).touch()
    monkeypatch.setitem(runtime, "load_service_account", lambda path: calls.append(path.name) or object())
    redis = SimpleNamespace(ping=lambda: None, lastsave=lambda: None, info=lambda *_: None)
    native = SimpleNamespace(private=lambda p: b"key", redis=lambda: nullcontext(redis),
                             local={"read_key": lambda p: b"key", "checked_path": lambda p, **k: p},
                             remote={"remote_destination": lambda *args: (config_type, ("dest-12345", "folder-12345"))})
    if result is None:
        with pytest.raises(RuntimeError, match="configuration"):
            validate(native)
    else:
        assert validate(native) is result
    assert calls == ([config_type] if result is True else [])


@pytest.mark.parametrize(("arguments", "expected"), [
    (["status"], [("list-timers", "--all", "union-backup.timer")]),
    (["on"], [("validate",), ("enable", "--now", "union-backup.timer")]),
    (["off"], [("disable", "--now", "union-backup.timer")]),
    (["set", "02:30"], [("schedule", "02:30")]),
    (["run"], [("start", "union-backup.service")]),
])
def test_native_backup_commands_have_fixed_systemd_targets(monkeypatch, arguments, expected):
    from contextlib import nullcontext
    import os

    entry = runpy.run_path(str(LINUX / "bin/union-backup-snapshot"))
    cli = entry["cli"]
    seen = []

    def register(*args):
        seen.append(args)
        return ""

    configure = SimpleNamespace(validate_configuration=lambda: register("validate"))
    for point, fake in {
        "Native": lambda: configure,
        "systemctl": register,
        "retention": lambda _: 14,
        "lock_file": lambda _: nullcontext(),
        "update_schedule": lambda hour: register("schedule", hour),
    }.items():
        monkeypatch.setitem(cli.__globals__, point, fake)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "umask", lambda _: None)
    assert cli(arguments) == 0
    assert seen == expected


def test_timer_on_does_not_enable_incomplete_configuration(monkeypatch, capsys):
    from contextlib import nullcontext
    import os

    cli = runpy.run_path(str(LINUX / "bin/union-backup-snapshot"))["cli"]

    def invalid():
        raise RuntimeError("fixture-secret-never-print")

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "umask", lambda _: None)
    monkeypatch.setitem(cli.__globals__, "lock_file", lambda _: nullcontext())
    monkeypatch.setitem(cli.__globals__, "Native", lambda: SimpleNamespace(validate_configuration=invalid))
    monkeypatch.setitem(cli.__globals__, "systemctl", lambda *_: pytest.fail("unready timer cannot start"))
    assert cli(["on"]) == 1
    captured = capsys.readouterr()
    assert "fixture-secret-never-print" not in captured.err
    assert "Backup timer not enabled" in captured.err
