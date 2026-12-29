"""Native maintenance deployment entrypoint contracts."""
import os
import sys
from pathlib import Path

import pytest

LINUX = next(p / "deploy/linux" for p in Path(__file__).resolve().parents if (p / "deploy/linux/install.py").is_file())
sys.path.insert(0, str(LINUX))
try:
    import install
finally:
    sys.path.pop(0)


def test_prepare_installs_ops_assets_without_systemd(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "run", lambda *args, **kwargs: pytest.fail("prepare called the live host"))
    install.prepare(tmp_path, {})
    assert (tmp_path / install.OPS_STATUS).stat().st_mode & 0o777 == 0o750
    assert (tmp_path / install.OPS_STATE).stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "var/lib/union/runtime/line-config").stat().st_mode & 0o777 == 0o750
    assert (tmp_path / "var/lib/union/runtime/line-ai").stat().st_mode & 0o777 == 0o750
    assert (tmp_path / "var/lib/union/runtime/secrets").stat().st_mode & 0o777 == 0o700
    union_env = (tmp_path / "etc/union/union.env").read_text(encoding="utf-8")
    assert "LINE_CONFIG_ROOT=/var/lib/union/runtime/line-config" in union_env
    assert "LINE_AI_QA_CATALOG_PATH=/var/lib/union/runtime/line-ai/ai_qa_catalog.jsonl" in union_env
    assert "LINE_NAVIGATION_ALIASES_PATH=/var/lib/union/runtime/line-ai/navigation_aliases.json" in union_env
    assert "GEMINI_API_KEY_FILE=/var/lib/union/runtime/secrets/gemini_api_key" in union_env
    for _, (path, mode) in install.OPS_ASSETS.items():
        assert (tmp_path / path).stat().st_mode & 0o777 == mode
    assert "schema-migrate" in install.UPDATE_HOOKS
    assert not (tmp_path / "etc/union/updater.conf").exists()
    assert not (tmp_path / "etc/union/migration.env").exists()
    for name in install.UPDATE_HOOKS:
        hook = tmp_path / install.UPDATE_HOOK_DIR / name
        assert hook.stat().st_mode & 0o777 == 0o755
        assert hook.read_bytes() == (LINUX / "hooks" / name).read_bytes()
    for name in install.BACKUP_DIRS:
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o700
    custom = tmp_path / install.UPDATE_HOOK_DIR / "schema-migrate"
    custom.write_text("#!/bin/sh\nexit 9\n")
    install.prepare(tmp_path, {})
    assert custom.read_text() == "#!/bin/sh\nexit 9\n"


def test_upgrade_assets_install_missing_migrate_hook_but_preserve_local_config_and_custom_hook(tmp_path):
    assets = install.native_text_assets()
    config = tmp_path / "etc/union/updater.conf"
    config.parent.mkdir(parents=True)
    config.write_text('{"schema_gate":["/bin/schema-gate"],"mode":"notify"}')
    config.chmod(0o600)
    before = config.read_bytes()
    install.install_ops_assets(tmp_path, assets)
    migrate = tmp_path / install.UPDATE_HOOK_DIR / "schema-migrate"
    assert migrate.read_bytes() == (LINUX / "hooks/schema-migrate").read_bytes()
    assert migrate.stat().st_mode & 0o777 == 0o755
    assert migrate.stat().st_uid == os.geteuid()
    if os.geteuid() == 0:
        assert migrate.stat().st_gid == 0
    migrate.write_text("#!/bin/sh\nexit 13\n")
    custom = migrate.read_bytes()
    install.install_ops_assets(tmp_path, assets)
    assert migrate.read_bytes() == custom
    assert config.read_bytes() == before
    assert not (tmp_path / "etc/union/migration.env").exists()


def test_conflicting_upgrade_asset_not_overwritten(tmp_path):
    assets = install.native_text_assets()
    first, (path, mode) = next(iter(install.OPS_ASSETS.items()))
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text("custom local version")
    os.chmod(target, mode)
    with pytest.raises(install.InstallBlocked, match="不會覆寫"):
        install.install_ops_assets(tmp_path, assets)
    assert target.read_text() == "custom local version"
    assert not (tmp_path / install.OPS_STATUS).exists()
    assert assets[first]


def test_socket_and_workers_are_fixed_and_updater_never_auto_applies():
    assert "SocketGroup=union-app" in (LINUX / "systemd/union-ops-helper.socket").read_text()
    assert "SocketMode=0660" in (LINUX / "systemd/union-ops-helper.socket").read_text()
    app = (LINUX / "ops-dropins/union-app.conf").read_text()
    assert "UNION_NATIVE_OPS=1" in app
    assert "ReadOnlyPaths=/var/lib/union/ops-status" in app
    assert "ExecStart=/opt/union/bin/union-ops-helper apply-worker" in (LINUX / "systemd/union-ops-apply.service").read_text()
    assert "ExecStart=\nExecStart=/opt/union/bin/union-ops-helper check-worker" in (
        LINUX / "ops-dropins/union-updater.conf"
    ).read_text()
