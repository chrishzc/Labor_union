"""Cross-platform contract tests for Ubuntu updater status & schema_gate exit codes."""

from __future__ import annotations

import importlib
import os
import runpy
import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
LINUX_DIR = ROOT / "deploy" / "linux"
UPDATER_PATH = LINUX_DIR / "bin" / "union-update"


def _ensure_posix_stubs() -> None:
    for name in ("fcntl", "pwd", "grp"):
        if name not in sys.modules:
            try:
                importlib.import_module(name)
                continue
            except ModuleNotFoundError:
                pass
            mod = ModuleType(name)
            if name == "fcntl":
                mod.LOCK_EX = 2  # type: ignore[attr-defined]
                mod.LOCK_NB = 4  # type: ignore[attr-defined]
                mod.flock = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
            elif name == "pwd":
                mod.getpwnam = lambda _name: SimpleNamespace(pw_uid=0, pw_gid=0)  # type: ignore[attr-defined]
            elif name == "grp":
                mod.getgrnam = lambda _name: SimpleNamespace(gr_gid=0)  # type: ignore[attr-defined]
            sys.modules[name] = mod


def _load_updater_scope() -> dict:
    _ensure_posix_stubs()
    return runpy.run_path(str(UPDATER_PATH))


def _load_native_ops():
    if "native_ops" in sys.modules:
        return sys.modules["native_ops"]
    _ensure_posix_stubs()
    sys.path.insert(0, str(LINUX_DIR))
    try:
        return importlib.import_module("native_ops")
    finally:
        sys.path.pop(0)


def test_union_update_schema_gate_failed_exit_codes(monkeypatch, tmp_path):
    scope = _load_updater_scope()
    cfg = tmp_path / "updater.conf"
    cfg.write_text("{}", encoding="utf-8")

    monkeypatch.setitem(scope["main"].__globals__, "secure_file", lambda _p: None)
    monkeypatch.setitem(scope["main"].__globals__, "read_small", lambda _p, _n: b"{}")
    monkeypatch.setitem(scope["main"].__globals__, "load_json", lambda _raw: {})

    def raise_schema_gate(_args, _cfg):
        raise scope["SchemaGateFailed"]("schema gate failed; no release switched")

    monkeypatch.setitem(scope["main"].__globals__, "execute", raise_schema_gate)

    # With --operation-id -> exit code 6
    monkeypatch.setattr(
        sys,
        "argv",
        [str(UPDATER_PATH), "update", "--root", str(tmp_path), "--config", str(cfg), "--operation-id", "op123"],
    )
    assert scope["main"]() == 6

    # Without --operation-id -> exit code 1 (and refresh_cli skipped because root != NATIVE_ROOT)
    monkeypatch.setattr(
        sys,
        "argv",
        [str(UPDATER_PATH), "update", "--root", str(tmp_path), "--config", str(cfg)],
    )
    assert scope["main"]() == 1


def test_union_update_execute_raises_schema_gate_failed_on_hook_failure(monkeypatch, tmp_path):
    scope = _load_updater_scope()
    execute = scope["execute"]
    g = execute.__globals__

    root = tmp_path / "opt_union"
    (root / "releases" / "v1.0.0").mkdir(parents=True)
    current = root / "releases" / "v1.0.0"

    monkeypatch.setitem(g, "guarded_dir", lambda _p: None)
    monkeypatch.setitem(g, "active", lambda _r, role: current if role == "current" else None)
    monkeypatch.setitem(g, "hook", lambda _cfg, name: f"/bin/{name}")
    monkeypatch.setitem(g, "NATIVE_ROOT", root)
    monkeypatch.setitem(g, "ReleaseSource", lambda _cfg: object())
    monkeypatch.setitem(
        g,
        "verify_manifest",
        lambda _src, _pub: (
            {"version": "1.1.0", "min_compatible_version": "1.0.0", "sha256": "0" * 64},
            "stable/release.tar.gz",
        ),
    )
    monkeypatch.setitem(g, "exclusive_lock", lambda _r: nullcontext())
    monkeypatch.setitem(g, "download", lambda *_a, **_kw: None)
    monkeypatch.setitem(g, "extract_archive", lambda *_a, **_kw: None)
    monkeypatch.setitem(g, "validate_payload", lambda *_a, **_kw: None)
    hook_calls: list[tuple[str, int]] = []

    def fake_run_hook(cmd, _old, _new, timeout):
        hook_calls.append((str(cmd), timeout))
        return not str(cmd).endswith("schema_gate")

    monkeypatch.setitem(g, "run_hook", fake_run_hook)
    monkeypatch.setattr(scope["registration_redis"], "require_candidate_acl", lambda *_a, **_kw: None)

    assert scope["SCHEMA_GATE_TIMEOUT"] == 120
    hook_script = (LINUX_DIR / "hooks" / "schema-gate").read_text(encoding="utf-8")
    assert "--property=RuntimeMaxSec=120s" in hook_script
    assert "RuntimeMaxSec=55s" not in hook_script

    args = SimpleNamespace(
        action="update",
        root=str(root),
        config="/etc/union/updater.conf",
        check=False,
        auto=False,
        version=None,
        expected_current="v1.0.0",
        operation_id="op123",
    )
    config = {"public_key": "/etc/union/pub.pem", "registration_redis_acl_required": False}
    fake_ops = SimpleNamespace(reserved_operation=lambda: "op123")
    with patch.dict(sys.modules, {"native_ops": fake_ops}):
        with pytest.raises(scope["SchemaGateFailed"], match="schema gate failed"):
            execute(args, config)
    assert ("/bin/schema_gate", 120) in hook_calls


@pytest.mark.parametrize(
    ("action", "opt_in", "failure", "expected_hooks"),
    [
        ("update", False, None, ["snapshot", "schema_gate", "restart", "readiness"]),
        ("update", True, None, ["snapshot", "schema_migrate", "schema_gate", "restart", "readiness"]),
        ("update", True, "snapshot", ["snapshot"]),
        ("update", True, "schema_migrate", ["snapshot", "schema_migrate"]),
        ("update", True, "schema_migrate_timeout", ["snapshot", "schema_migrate"]),
        ("update", True, "config", []),
        ("update", True, "schema_gate", ["snapshot", "schema_migrate", "schema_gate"]),
        ("rollback", True, None, ["snapshot", "schema_gate", "restart", "readiness"]),
    ],
)
def test_union_update_optional_schema_migrate_pipeline(
    monkeypatch, tmp_path, capsys, action, opt_in, failure, expected_hooks,
):
    scope = _load_updater_scope()
    execute = scope["execute"]
    g = execute.__globals__
    root = tmp_path / "union"
    current = Path("releases/v1.0.0")
    previous = Path("releases/v0.9.0")
    for path in (current, previous):
        (root / path).mkdir(parents=True)
    pointers = {"current": current, "previous": previous}
    config = {"public_key": "/etc/union/pub.pem"}
    names = ("snapshot", "schema_gate", "restart", "readiness")
    if opt_in:
        names += ("schema_migrate",)
    # Administrator-owned hook argv, with real parser and fake executable
    # result only. No database connection or production paths are opened.
    for name in names:
        path = tmp_path / name
        path.write_text("synthetic hook")
        config[name] = [str(path)]
    if failure == "config":
        # The option is disabled only when it is omitted, not malformed.
        config["schema_migrate"] = []
    monkeypatch.setitem(g, "secure_file", lambda _p: None)
    monkeypatch.setitem(g, "guarded_dir", lambda _p: None)
    monkeypatch.setitem(g, "active", lambda _r, role: pointers[role])
    monkeypatch.setitem(g, "select", lambda _r, role, path: pointers.__setitem__(role, path))
    monkeypatch.setitem(g, "exclusive_lock", lambda _root: nullcontext())
    monkeypatch.setitem(g, "ReleaseSource", lambda _cfg: object())
    monkeypatch.setitem(
        g, "verify_manifest",
        lambda *_a: (
            {"version": "1.1.0", "min_compatible_version": "1.0.0", "sha256": "0" * 64},
            "stable/release.tar.gz",
        ),
    )
    monkeypatch.setitem(g, "download", lambda *_a: None)
    monkeypatch.setitem(g, "extract_archive", lambda *_a: None)
    monkeypatch.setitem(g, "validate_payload", lambda *_a: None)
    hook_calls = []

    def run(cmd, *, env, timeout, **kwargs):
        assert "UNION_SCHEMA_SNAPSHOT" not in env
        name = Path(cmd[0]).name
        new_path = Path(env["UNION_CANDIDATE_RELEASE"])
        old_path = Path(env["UNION_OLD_RELEASE"])
        hook_calls.append(name)
        if name in ("schema_migrate", "schema_gate", "snapshot"):
            assert pointers == {"current": current, "previous": previous}
            assert old_path == root.resolve() / current
            assert new_path.is_dir()
        if name == "schema_migrate":
            assert timeout == 140
            assert old_path != new_path
            assert "DB_PASSWORD" not in env
            assert kwargs["stdout"] == kwargs["stderr"] == scope["subprocess"].DEVNULL
            if failure == "schema_migrate_timeout":
                # Real run_hook maps a subprocess timeout to hook failure.
                raise scope["subprocess"].TimeoutExpired(cmd, timeout, output=b"private-db-value")
        return SimpleNamespace(returncode=int(failure == name))

    monkeypatch.setattr(scope["subprocess"], "run", run)
    args = SimpleNamespace(
        action=action, root=str(root), check=False, auto=False, version=None,
    )
    if failure is None:
        execute(args, config)
        expected_current = previous if action == "rollback" else Path("releases/v1.1.0")
        assert pointers == {"current": expected_current, "previous": current}
    else:
        expected_error = {
            "snapshot": lambda: scope["UpdateError"],
            "schema_migrate": lambda: scope["SchemaMigrateFailed"],
            "schema_migrate_timeout": lambda: scope["SchemaMigrateFailed"],
            "config": lambda: scope["UpdateError"],
            "schema_gate": lambda: scope["SchemaGateFailed"],
        }[failure]()
        message = "schema_migrate" if failure == "config" else "no release switched"
        with pytest.raises(expected_error, match=message):
            execute(args, config)
        assert pointers == {"current": current, "previous": previous}
        assert not (root / "releases/v1.1.0").exists()
    assert hook_calls == expected_hooks
    stdio = capsys.readouterr()
    assert "private-db-value" not in stdio.out + stdio.err


@pytest.mark.parametrize("value", [None, [], {}, "relative", ["relative"], ["/absolute", ""]])
def test_schema_migrate_present_config_requires_valid_argv(monkeypatch, tmp_path, value):
    scope = _load_updater_scope()
    monkeypatch.setitem(scope["hook"].__globals__, "secure_file", lambda _p: None)
    with pytest.raises(scope["UpdateError"], match="schema_migrate"):
        scope["hook"]({"root": tmp_path, "schema_migrate": value}, "schema_migrate")


def test_union_update_schema_migrate_failed_exit_codes(monkeypatch, tmp_path, capsys):
    scope = _load_updater_scope()
    g = scope["main"].__globals__
    monkeypatch.setitem(g, "secure_file", lambda _p: None)
    monkeypatch.setitem(g, "read_small", lambda _p, _n: b"{}")

    def fail(_args, _cfg):
        raise scope["SchemaMigrateFailed"]("schema_migrate_failed; no release switched")

    monkeypatch.setitem(g, "execute", fail)
    base_argv = [
        str(UPDATER_PATH), "update", "--root", str(tmp_path),
        "--config", str(tmp_path / "updater.conf"),
    ]
    monkeypatch.setattr(sys, "argv", base_argv + ["--operation-id", "op123"])
    assert scope["main"]() == 7
    monkeypatch.setattr(sys, "argv", base_argv)
    assert scope["main"]() == 1
    assert capsys.readouterr().err.count("schema_migrate_failed; no release switched") == 2


def test_ops_worker_maps_returncode_6_to_schema_gate_failed(monkeypatch, tmp_path):
    ops = _load_native_ops()
    updater = _load_updater_scope()
    monkeypatch.setattr(ops.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=getattr(os, "getegid", lambda: 0)()))

    instance = ops.Ops()
    for name in ("etc", "status", "state", "backups", "root", "timers", "schedule_locks"):
        p = tmp_path / name
        p.mkdir(exist_ok=True)
        setattr(instance, name, p)

    monkeypatch.setattr(ops, "boot_id", lambda: "test-boot-id")
    storage: dict[str, dict] = {}
    op = {
        "operation_id": "op123",
        "status": "running",
        "target_version": "v1.0.6",
        "expected_current_version": "v1.0.5",
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": None,
        "error": None,
        "boot_id": ops.boot_id(),
    }
    storage[".operation.json"] = dict(op)

    monkeypatch.setattr(ops, "lock", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(instance, "private_state", lambda name: dict(storage.get(name, {})))
    monkeypatch.setattr(instance, "save_state", lambda name, val: storage.__setitem__(name, dict(val)))
    monkeypatch.setattr(instance, "publish", lambda *_a, **_kw: None)
    monkeypatch.setattr(instance, "updater_settings", lambda: (b"", updater, {
        "configured": False, "base_url": None, "channel": None, "mode": None,
        "public_key_ready": False, "download_key_ready": False, "hooks_ready": False, "missing_hooks": [],
    }))
    monkeypatch.setattr(instance, "timer", lambda _kind: (None, None, b"", False, "02:00"))
    monkeypatch.setattr(instance, "active", lambda _mod, role: "v1.0.5" if role == "current" else None)
    monkeypatch.setattr(ops, "run", lambda *_a, **_kw: SimpleNamespace(returncode=6))

    instance.worker()
    assert storage[".operation.json"]["status"] == "failed"
    assert storage[".operation.json"]["error"] == "schema_gate_failed"


@pytest.mark.parametrize(
    ("current", "op_status", "target", "expect_hidden"),
    [
        ("v1.0.6", "failed", "v1.0.6", True),
        ("v1.0.7", "failed", "v1.0.6", True),
        ("v1.0.6", "rolled_back", "v1.0.6", True),
        ("v1.0.5", "failed", "v1.0.6", False),
        ("v1.0.6", "succeeded", "v1.0.6", False),
        ("v1.0.6", "running", "v1.0.6", False),
    ],
)
def test_ops_updater_status_hides_superseded_failed_or_rolled_back(
    monkeypatch, tmp_path, current, op_status, target, expect_hidden
):
    ops = _load_native_ops()
    updater = _load_updater_scope()

    monkeypatch.setattr(ops, "boot_id", lambda: "test-boot-id")
    monkeypatch.setattr(ops.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=getattr(os, "getegid", lambda: 0)()))
    instance = ops.Ops()
    op = {
        "operation_id": "op123",
        "status": op_status,
        "target_version": target,
        "expected_current_version": "v1.0.5",
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": None if op_status == "running" else "2026-01-01T00:01:00Z",
        "error": "schema_gate_failed" if op_status in {"failed", "rolled_back"} else None,
        "boot_id": ops.boot_id(),
    }
    monkeypatch.setattr(instance, "timer", lambda _kind: (None, None, b"", False, "02:00"))
    monkeypatch.setattr(instance, "updater_settings", lambda: (b"", updater, {
        "configured": False, "base_url": None, "channel": None, "mode": None,
        "public_key_ready": False, "download_key_ready": False, "hooks_ready": False, "missing_hooks": [],
    }))
    monkeypatch.setattr(instance, "active", lambda _mod, role: current if role == "current" else "v1.0.4")
    monkeypatch.setattr(instance, "private_state", lambda name: dict(op) if name == ".operation.json" else {})
    saved_paths: list[str] = []
    monkeypatch.setattr(
        instance,
        "save_state",
        lambda name, _val: pytest.fail("updater_status must not mutate .operation.json here")
        if name == ".operation.json"
        else saved_paths.append(name),
    )

    status = instance.updater_status()
    if expect_hidden:
        assert status["operation"] is None
    else:
        assert status["operation"] is not None
        assert status["operation"]["status"] == op_status
        assert status["operation"]["target_version"] == target
