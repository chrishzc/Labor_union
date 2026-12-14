"""Pure-Linux operator contract tests: no host systemd or SQL writes."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import os
import re
import stat
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[7]
LINUX = ROOT / "deploy/linux"
MODULE_SPEC = spec_from_file_location("ubuntu_install", LINUX / "install.py")
installer = module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(installer)


def run_installer(*args):
    return subprocess.run([str(LINUX / "install.sh"), *map(str, args)], capture_output=True, text=True)


def put_config(path, contents):
    path.write_text(contents)
    path.chmod(0o600)


def test_prepare_writes_native_profiles_and_preserves_generated_secrets(tmp_path):
    config = tmp_path / "external"
    put_config(config, "LINE_PUBLIC_BASE_URL=https://line.example.test\nALLOWED_ORIGINS=https://portal.example.test\n")
    target = tmp_path / "prefix"
    target.mkdir()
    first = run_installer("--prepare-only", "--root", target, "--config", config)
    assert first.returncode == 0, first.stderr
    root = target / "etc/union"
    env = (root / "union.env").read_text()
    assert "ALLOWED_ORIGINS=https://portal.example.test\n" in env
    assert "APP_ENV=production\n" in env
    assert "ENABLE_ADMIN_AUTH=true\n" in env
    assert "DB_HOST=127.0.0.1\n" in env
    assert stat.S_IMODE((root / "union.env").stat().st_mode) == 0o600
    assert stat.S_IMODE((root / "secrets").stat().st_mode) == 0o700
    names = sorted((root / "secrets").iterdir())
    secret_values = {p.name: p.read_bytes() for p in names}
    assert len(secret_values) == len(set(secret_values.values())) == 6
    for path in names:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.read_text() not in first.stdout + first.stderr
    second = run_installer("--prepare-only", "--root", target, "--config", config)
    assert second.returncode == 0, second.stderr
    assert secret_values == {p.name: p.read_bytes() for p in names}
    assert "127.0.0.1:8080" in (root / "cloudflared.yml.review").read_text()
    assert not (root / "cloudflared.yml").exists()
    assert not (target / "etc/systemd/system/multi-user.target.wants").exists()
    acl = (target / "etc/redis/union-registration-users.acl").read_text()
    assert re.search(r"registration-intake on #[0-9a-f]{64} -@all ", acl)
    assert all(v.decode() not in acl for v in secret_values.values())
    assert "IPAddressDeny=any" in (target / "etc/systemd/system/union-reg-intake.service").read_text()
    assert "EnvironmentFile=/etc/union/union.env" not in (target / "etc/systemd/system/union-reg-intake.service").read_text()
    assert "appendfsync always" in (target / "etc/redis/redis-registration.conf").read_text()
    worker_env = (root / "worker.env").read_text()
    worker = (target / "etc/systemd/system/union-worker.service").read_text()
    assert "User=union-worker\n" in worker
    assert "EnvironmentFile=/etc/union/worker.env" in worker
    assert "EnvironmentFile=/etc/union/union.env" not in worker
    assert "LoadCredential=internal-shared-key:" in worker
    assert "UI_HEALTH_URL=http://127.0.0.1:8000/admin/\n" in worker_env
    assert "DB_" not in worker_env and "TOTP" not in worker_env and "HMAC" not in worker_env
    assert all(value.decode() not in worker_env for value in secret_values.values())



@pytest.mark.parametrize("inject", [
    "DB_HOST=203.0.113.5\n",
    "LINE_CHANNEL_SECRET=$(echo not-allowed)\n",
    "LINE_PUBLIC_BASE_URL=http://line.example.test\n",
    "LINE_PUBLIC_BASE_URL=https://line.example.test/path\n",
])
def test_alias_or_shell_config_cannot_reach_filesystem(tmp_path, inject):
    config = tmp_path / "external"
    put_config(config, inject)
    target = tmp_path / "prefix"
    target.mkdir()
    result = run_installer("--prepare-only", "--root", target, "--config", config)
    assert result.returncode == 1
    assert "configuration" in result.stderr
    assert list(target.iterdir()) == []


def test_prepare_preserves_optional_staff_liff_ids_only_if_configured(tmp_path):
    config = tmp_path / "external"
    keys = ("LINE_STAFF_SCHEDULE_LIFF_ID", "LINE_STAFF_ENTRY_LIFF_ID", "LINE_STAFF_APPLICATION_LIFF_ID")
    configured = "".join(f"{key}=test-liff-{index}\n" for index, key in enumerate(keys))
    put_config(config, configured)
    target = tmp_path / "with-ids"
    target.mkdir()
    result = run_installer("--prepare-only", "--root", target, "--config", config)
    assert result.returncode == 0, result.stderr
    env = (target / "etc/union/union.env").read_text()
    assert all(line in env.splitlines() for line in configured.splitlines())

    target = tmp_path / "without-ids"
    target.mkdir()
    result = run_installer("--prepare-only", "--root", target)
    assert result.returncode == 0, result.stderr
    env = (target / "etc/union/union.env").read_text()
    assert all(f"{key}=" not in env for key in keys)


def test_prepare_refuses_symlink_and_existing_config_conflict(tmp_path):
    area = tmp_path / "prefix"
    stock = tmp_path / "stock"
    area.mkdir()
    stock.mkdir()
    (area / "etc").symlink_to(stock)
    result = run_installer("--prepare-only", "--root", area)
    assert result.returncode == 1
    assert list(stock.iterdir()) == []
    (area / "etc").unlink()
    assert run_installer("--prepare-only", "--root", area).returncode == 0
    env = area / "etc/union/union.env"
    secret = (area / "etc/union/secrets/totp-key").read_bytes()
    original = env.read_text()
    env.write_text(original.replace("ENABLE_ADMIN_AUTH=true", "ENABLE_ADMIN_AUTH=false"))
    assert run_installer("--prepare-only", "--root", area).returncode == 1
    assert "ENABLE_ADMIN_AUTH=false" in env.read_text()  # no rewrites even if the operator edited badly
    assert (area / "etc/union/secrets/totp-key").read_bytes() == secret


def test_one_bundle_cannot_apply_and_schema_commands_are_scoped(tmp_path, monkeypatch):
    output = run_installer("--apply", "--release", tmp_path)
    assert output.returncode == 1
    assert "兩個不同的已簽版本" in output.stderr
    calls = []
    monkeypatch.setattr(installer, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    passphrase = "a" * 43
    installer.install_database(tmp_path, {"DB_HOST": "127.0.0.1", "DB_PASSWORD": passphrase})
    assert [c[0][0] for c in calls] == [
        "canonical fresh schema", "scoped application DB grants", "canonical read-only schema gate",
    ]
    assert "create_missing=True" in calls[0][0][1][2]
    assert "--protocol=socket" in calls[1][0][1]
    assert "ON `union_db`.* TO 'union_app'@'127.0.0.1'" in calls[1][1]["input_text"]
    assert passphrase not in str([c[0] for c in calls])
    assert "--windows-production" in calls[2][0][1]


def test_unionctl_logs_only_resolves_named_service_and_safe_flags(tmp_path):
    journal = tmp_path / "journalctl"
    journal.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    journal.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:" + os.environ["PATH"]}
    def command(*args):
        return subprocess.run([LINUX / "bin/unionctl", *args], env=env, capture_output=True, text=True)
    accepted = command("logs", "intake", "-n", "27", "-f")
    assert accepted.returncode == 0
    assert accepted.stdout.splitlines() == ["--no-pager", "--unit=union-reg-intake.service", "--lines=27", "--follow"]
    assert command("logs", "-f", "-n", "27").returncode == 2
    assert command("logs", "app", "-n", "-1").returncode == 2


@pytest.mark.parametrize("version", ["1.2.3", "v1.2.3"])
def test_installer_staging_matches_packager_manifest_and_version(tmp_path, monkeypatch, version):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    stage = tmp_path / "staging"
    stage.mkdir()
    (bundle / "manifest.json").write_text('{"version":"' + version + '"}')
    (bundle / "union-v1.2.3-linux-x64.tar.gz").touch()

    def verify(phase, args):
        assert phase == "signed release verification" and args[2] == "verify"
        assert Path(args[args.index("--public-key") + 1]) == tmp_path / "trust.pem"
        output = Path(args[args.index("--prepare-dir") + 1])
        assert output == stage / "v1.2.3"
        output.mkdir()
        (output / "VERSION").write_text("1.2.3\n")

    monkeypatch.setattr(installer, "run", verify)
    assert installer.stage_release(bundle, tmp_path / "trust.pem", stage) == ("v1.2.3", stage / "v1.2.3")


def test_scheduled_update_preflight_uses_bundled_unionctl():
    ctl = (LINUX / "bin/unionctl").read_text()
    assert "/opt/union/bin/unionctl update --check" in ctl
    assert "/opt/union/current/deploy/linux/bin/union-update update --check" not in ctl


def test_wizard_records_domains_but_does_not_enable_public_ingress(tmp_path):
    root = tmp_path / "prefix"
    root.mkdir()
    result = subprocess.run(
        [LINUX / "install.sh", "--wizard", "--prepare-only", "--root", root],
        input="https://portal.example.test\nhttps://line.example.test\n",
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    config = root / "etc/union"
    assert "ALLOWED_ORIGINS=https://portal.example.test\n" in (config / "union.env").read_text()
    assert "hostname: line.example.test" in (config / "cloudflared.yml.review").read_text()
    assert not (config / "cloudflared.yml").exists()
    assert not (root / "etc/systemd/system/multi-user.target.wants").exists()
