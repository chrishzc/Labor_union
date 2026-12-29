"""Verify the real migration hook's credentials and transient command without a host DB."""
import os
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

LINUX = next(p / "deploy/linux" for p in Path(__file__).resolve().parents if (p / "deploy/linux/install.py").is_file())


class ExecCalled(Exception):
    pass


@pytest.fixture
def hook(tmp_path, monkeypatch):
    main = runpy.run_path(str(LINUX / "hooks/schema-migrate"))["main"]
    config = tmp_path / "union"
    config.mkdir(mode=0o750)
    fallback = config / "union.env"
    fallback.write_text("DB_PASSWORD=synthetic-test-secret-do-not-log\n")
    fallback.chmod(0o600)
    monkeypatch.setitem(main.__globals__, "ENV_DIR", config)
    monkeypatch.setenv("UNION_CANDIDATE_RELEASE", "/opt/union/releases/v2.0.0")
    monkeypatch.setenv("UNION_OLD_RELEASE", "/opt/union/releases/v1.0.0")
    monkeypatch.delenv("UNION_SCHEMA_SNAPSHOT", raising=False)
    argv = []

    def execv(exe, args):
        argv.append((exe, args))
        raise ExecCalled

    monkeypatch.setattr(os, "execv", execv)
    # Filesystem types and mode bits are real on disposable files; only UID/GID
    # are synthetic so the contract runs without elevating the pytest process.
    lstat = Path.lstat
    owner = {}

    def root_stat(path, *args, **kwargs):
        info = lstat(path, *args, **kwargs)
        if path == config or path.parent == config:
            uid, gid = owner.get(path, (0, 0))
            return SimpleNamespace(st_mode=info.st_mode, st_uid=uid, st_gid=gid)
        return info

    monkeypatch.setattr(Path, "lstat", root_stat)
    return main, config, argv, owner


def test_hook_selects_root_migration_env_and_forwards_same_round_paths(hook, capsys, monkeypatch):
    main, config, calls, _ = hook
    dedicated = config / "migration.env"
    dedicated.write_text("DB_PASSWORD=dedicated-synthetic-secret\n")
    dedicated.chmod(0o600)
    snapshot = "/var/lib/union/backups/pre-update-20261229T000000Z.sql.gz"
    monkeypatch.setenv("UNION_SCHEMA_SNAPSHOT", snapshot)
    with pytest.raises(ExecCalled):
        main()
    assert len(calls) == 1
    exe, args = calls[0]
    assert exe == "/usr/bin/systemd-run"
    assert args[0] == exe
    for value in (
        "--wait", "--collect", "--pipe", "--quiet", "--property=Type=exec",
        "--property=TimeoutStartSec=10s", "--property=RuntimeMaxSec=120s", "--property=TimeoutStopSec=5s",
        "--property=ProtectSystem=strict", "--property=ProtectHome=yes", "--property=NoNewPrivileges=yes",
        "--property=StateDirectory=union-schema-migrate", "--property=StateDirectoryMode=0700",
        f"--property=EnvironmentFile={dedicated}",
        "--working-directory=/opt/union/releases/v2.0.0",
        "--setenv=PYTHONPATH=/opt/union/releases/v2.0.0:/opt/union/releases/v2.0.0/vendor",
        "--setenv=UNION_OLD_RELEASE=/opt/union/releases/v1.0.0", "--setenv=PYTHONDONTWRITEBYTECODE=1",
        f"--setenv=UNION_SCHEMA_SNAPSHOT={snapshot}",
    ):
        assert value in args
    assert args[-8:] == ["--", "/opt/union/releases/v2.0.0/runtime/bin/python3", "-m",
                         "scripts.apply_runtime_additive_schema", "--windows-production",
                         "--old-release", "/opt/union/releases/v1.0.0", f"--snapshot={snapshot}"]
    assert not any("synthetic-secret" in arg or "DB_PASSWORD" in arg for arg in args)
    assert not any(str(config / "union.env") in arg for arg in args)
    assert capsys.readouterr() == ("", "")


def test_absent_dedicated_credentials_use_only_the_existing_environment_file(hook):
    main, config, calls, _ = hook
    with pytest.raises(ExecCalled):
        main()
    assert f"--property=EnvironmentFile={config / 'union.env'}" in calls[0][1]
    assert not any(arg.startswith("--setenv=UNION_SCHEMA_SNAPSHOT=") for arg in calls[0][1])
    # Explicit no-proof sentinel prevents an EnvironmentFile from replacing
    # missing updater proof with a stale path (no-op may still succeed).
    assert calls[0][1][-3:] == ["--old-release", "/opt/union/releases/v1.0.0", "--snapshot="]


@pytest.mark.parametrize("kind", ["permissions", "uid", "gid", "symlink", "broken_symlink", "directory"])
def test_existing_unsafe_migration_env_fails_closed_without_fallback(hook, capsys, kind):
    main, config, calls, owner = hook
    path = config / "migration.env"
    if kind in {"symlink", "broken_symlink"}:
        path.symlink_to(config / ("union.env" if kind == "symlink" else "missing"))
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_text("DB_PASSWORD=dedicated-synthetic-secret\n")
        path.chmod(0o640 if kind == "permissions" else 0o600)
        if kind == "uid":
            owner[path] = (7, 0)
        if kind == "gid":
            owner[path] = (0, 7)
    assert main() != 0
    assert calls == []
    out, err = capsys.readouterr()
    assert "synthetic-secret" not in out + err
    assert "DB_PASSWORD" not in out + err


@pytest.mark.parametrize(("key", "value"), [
    ("UNION_CANDIDATE_RELEASE", ""), ("UNION_CANDIDATE_RELEASE", "relative"),
    ("UNION_OLD_RELEASE", ""), ("UNION_OLD_RELEASE", "relative"),
    ("UNION_SCHEMA_SNAPSHOT", ""), ("UNION_SCHEMA_SNAPSHOT", "relative"),
])
def test_hook_rejects_unset_or_relative_required_path_or_invalid_snapshot(hook, monkeypatch, key, value):
    main, _, calls, _ = hook
    monkeypatch.setenv(key, value)
    assert main() != 0
    assert calls == []


def test_unsafe_fallback_or_config_directory_never_invokes_systemd(hook):
    main, config, calls, _ = hook
    fallback = config / "union.env"
    fallback.chmod(0o644)
    assert main() != 0
    fallback.chmod(0o600)
    config.chmod(0o770)
    assert main() != 0
    assert calls == []
