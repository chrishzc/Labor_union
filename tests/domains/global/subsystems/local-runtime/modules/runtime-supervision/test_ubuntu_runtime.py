"""Pure-Linux operator contract tests: no host systemd or SQL writes."""

from io import BytesIO
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
from types import SimpleNamespace
from time import monotonic, sleep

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
    assert "UNION_RUNTIME_FAILURE_LOG_DIR=/var/lib/union/logs/runtime-failures\n" in env
    assert stat.S_IMODE((target / "var/lib/union/logs/runtime-failures").stat().st_mode) == 0o750
    assert stat.S_IMODE((root / "union.env").stat().st_mode) == 0o600
    assert stat.S_IMODE((root / "secrets").stat().st_mode) == 0o700
    names = sorted((root / "secrets").iterdir())
    secret_values = {p.name: p.read_bytes() for p in names}
    assert sorted(secret_values) == [
        "account-receipt-hmac-key", "db-password", "internal-shared-key", "reg-admin-redis-pass",
        "reg-backup-redis-pass", "reg-intake-redis-pass", "totp-key",
    ]
    assert len(set(secret_values.values())) == len(secret_values)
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
    unit = (target / "etc/systemd/system/union-app.service").read_text()
    assert [line for line in unit.splitlines() if line.startswith(("MemoryHigh=", "MemoryMax="))] == [
        "MemoryHigh=768M", "MemoryMax=1G",
    ]
    worker_env = (root / "worker.env").read_text()
    worker = (target / "etc/systemd/system/union-worker.service").read_text()
    assert "User=union-worker\n" in worker
    assert "EnvironmentFile=/etc/union/worker.env" in worker
    assert "EnvironmentFile=/etc/union/union.env" not in worker
    assert "LoadCredential=internal-shared-key:" in worker
    assert "UI_HEALTH_URL=http://127.0.0.1:8000/admin/\n" in worker_env
    assert "DB_" not in worker_env and "TOTP" not in worker_env and "HMAC" not in worker_env
    assert all(value.decode() not in worker_env for value in secret_values.values())
    for unit in ("union-app", "union-worker", "union-reg-intake", "union-reg-verifier"):
        contents = (target / "etc/systemd/system" / f"{unit}.service").read_text()
        assert "ConditionFileIsExecutable=/opt/union/current/runtime/bin/python3" in contents



def test_native_app_uses_local_management_entrypoint_without_public_line(tmp_path):
    python = tmp_path / "python"
    python.write_text("#!/bin/sh\nprintf '%s\n' \"$@\"\n")
    python.chmod(0o700)
    launcher = tmp_path / "union-runtime"
    launcher.write_text((LINUX / "bin/union-runtime").read_text().replace(
        "python=/opt/union/current/runtime/bin/python3", f'python="{python}"',
    ))
    result = subprocess.run(
        ["bash", str(launcher), "app"],
        env={"PATH": os.environ["PATH"], "CREDENTIALS_DIRECTORY": str(tmp_path), "APP_ENV": "production"},
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "-m", "uvicorn", "api.nas_apps:management_app", "--factory",
        "--host", "127.0.0.1", "--port", "8000", "--no-access-log",
    ]


def test_native_worker_launches_only_private_api_workers(tmp_path):
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "internal-shared-key").write_text("x" * 43)
    launch_log = tmp_path / "launches"
    launch_log.mkdir()
    python = tmp_path / "python"
    python.write_text(
        "#!/bin/bash\n"
        'touch "$LAUNCH_LOG/$2"\n'
        'while true; do sleep 0.1; done\n'
    )
    python.chmod(0o700)
    launcher = tmp_path / "union-runtime"
    launcher.write_text((LINUX / "bin/union-runtime").read_text().replace(
        "python=/opt/union/current/runtime/bin/python3", f'python="{python}"',
    ))
    environment = {
        "PATH": os.environ["PATH"],
        "CREDENTIALS_DIRECTORY": str(credentials),
        "LAUNCH_LOG": str(launch_log),
    }
    trace = tmp_path / "trace"
    with trace.open("w") as diagnostics:
        process = subprocess.Popen(
            ["bash", "-x", str(launcher), "worker"], env=environment, stderr=diagnostics,
        )
        try:
            expected = {"scripts.run_durable_job_worker", "scripts.run_service_monitor", "scripts.run_incident_worker"}
            deadline = monotonic() + 5
            while monotonic() < deadline:
                names = {path.name for path in launch_log.iterdir()}
                waits = re.findall(r"^\+ wait -n(.*)$", trace.read_text(), re.MULTILINE)
                if names.issuperset(expected) and waits:
                    break
                sleep(0.02)
            assert names == expected
            assert waits and len(waits[0].split()) == len(expected)
            assert process.poll() is None
        finally:
            process.terminate()
            process.wait(timeout=5)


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


def test_packaged_runtime_rejects_incompatible_cpu_before_install(tmp_path):
    runtime = tmp_path / "runtime/bin"
    runtime.mkdir(parents=True)
    python = runtime / "python3"
    python.write_text("#!/bin/sh\nprintf 'synthetic loader detail\n' >&2\nexit 1\n")
    python.chmod(0o700)

    with pytest.raises(installer.InstallBlocked, match="x86-64-v2") as error:
        installer.verify_release_runtime(tmp_path)
    assert "未建立資料庫或啟動服務" in str(error.value)
    assert "synthetic loader detail" not in str(error.value)

    # Exercise the second preflight with an executable fixture, not a shell
    # mock that rejects any call other than the exact CPU import string.
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    for module in ("numpy", "pandas"):
        (vendor / (module + ".py")).touch()
    qa = tmp_path / "api/dependencies/line_ai_qa_catalog.py"
    qa.parent.mkdir(parents=True)
    (tmp_path / "api/__init__.py").touch()
    (qa.parent / "__init__.py").touch()
    qa.write_text(
        "from pathlib import Path\n"
        "def load_line_ai_qa_catalog():\n"
        "    return Path('document/line/AI客服QA題庫.jsonl').read_text(encoding='utf-8')\n"
    )
    with pytest.raises(installer.InstallBlocked, match="bundled startup QA catalog"):
        installer.verify_release_runtime(tmp_path)
    catalog = tmp_path / "document/line/AI客服QA題庫.jsonl"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"id":"synthetic"}\n', encoding="utf-8")
    installer.verify_release_runtime(tmp_path)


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
        input="https://portal.example.test\nhttps://line.example.test\n" + "\n" * 5 + "INSTALL union_db\n",
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    config = root / "etc/union"
    assert "ALLOWED_ORIGINS=https://portal.example.test\n" in (config / "union.env").read_text()
    assert "hostname: line.example.test" in (config / "cloudflared.yml.review").read_text()
    assert not (config / "cloudflared.yml").exists()
    assert not (root / "etc/systemd/system/multi-user.target.wants").exists()

class RedisProbeConnection:
    def __init__(self, replies):
        self.reply = BytesIO(replies)
        self.commands = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.reply.close()

    def makefile(self, mode):
        assert mode == "rb"
        return self.reply

    def sendall(self, wire):
        self.commands.append(wire)


@pytest.mark.parametrize("rows", [b"*0\r\n", b"*1\r\n$4\r\nitem\r\n"])
def test_native_registration_admin_probe_accepts_empty_or_present_processing_index(monkeypatch, rows):
    redis = installer.registration_redis
    connection = RedisProbeConnection(b"+OK\r\n+PONG\r\n*2\r\n$1\r\n1\r\n$1\r\n2\r\n" + rows)
    monkeypatch.setattr(redis.socket, "create_connection", lambda address, timeout: connection)
    redis.probe(6380, redis.ADMIN, b"fake-password")
    assert len(connection.commands) == 4
    assert b"TIME" in connection.commands[2]
    assert b"ZRANGE" in connection.commands[3] and b"staff_application:processing" in connection.commands[3]


@pytest.mark.parametrize(("replies", "message"), [
    (b"-NOPERM private-value-in-reply\r\n", "TIME failed"),
    (b"*2\r\n$1\r\n1\r\n$1\r\n2\r\n-NOPERM private-value-in-reply\r\n", "staff_application read failed"),
])
def test_native_registration_admin_probe_rejects_ping_only_acl_without_leaking_response(monkeypatch, replies, message):
    redis = installer.registration_redis
    connection = RedisProbeConnection(b"+OK\r\n+PONG\r\n" + replies)
    monkeypatch.setattr(redis.socket, "create_connection", lambda address, timeout: connection)
    with pytest.raises(redis.RedisReadinessError, match=message) as error:
        redis.probe(6380, redis.ADMIN, b"fake-password")
    assert "private-value-in-reply" not in str(error.value)
    assert "fake-password" not in str(error.value)


def test_signed_candidate_acl_rejects_old_disk_rules_before_contacting_redis(tmp_path, monkeypatch):
    redis = installer.registration_redis
    template = tmp_path / "deploy/linux/configs/redis-registration-users.acl.tmpl"
    template.parent.mkdir(parents=True)
    template.write_bytes((LINUX / "configs/redis-registration-users.acl.tmpl").read_bytes())
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "reg-intake-redis-pass").write_bytes(b"fake-intake")
    (secrets / "reg-admin-redis-pass").write_bytes(b"fake-admin")
    (secrets / "reg-backup-redis-pass").write_bytes(b"fake-backup")
    expected = redis.render_acl(template.read_bytes(), b"fake-intake", b"fake-admin", b"fake-backup")
    acl = tmp_path / "users.acl"
    acl.write_bytes(expected.replace(b" +time ~staff_application:*", b" ~registration:legacy:*"))
    checks = []
    monkeypatch.setattr(redis, "probe", lambda port, user, password: checks.append((port, user)))
    with pytest.raises(redis.RedisReadinessError, match="differs from the signed template"):
        redis.require_candidate_acl(tmp_path, acl, secrets)
    assert not checks
    assert acl.read_bytes() != expected
    acl.write_bytes(expected)
    redis.require_candidate_acl(tmp_path, acl, secrets)
    assert checks == [(6380, redis.INTAKE), (6380, redis.ADMIN)]


def test_host_check_reports_missing_system_python_at_shell_entry(tmp_path):
    dirname = Path("/usr/bin/dirname")
    (tmp_path / "dirname").symlink_to(dirname)
    result = subprocess.run(
        [LINUX / "install.sh", "--check-host"],
        env={**os.environ, "PATH": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "缺少系統 python3" in result.stderr
    assert "未執行安裝" in result.stderr


def test_host_check_lists_all_missing_tools_before_running_commands(monkeypatch, capsys):
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0)
    monkeypatch.setattr(Path, "read_text", lambda path: (
        "ID=ubuntu\nVERSION=24.04 LTS\n" if path == Path("/etc/os-release") else "MemTotal: 3000000 kB\n"
    ))
    monkeypatch.setattr(installer.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 3 * 1024**3})())
    missing = {"mysql", "mysqld", "redis-server"}
    monkeypatch.setattr(installer.shutil, "which", lambda name: None if name in missing else f"/bin/{name}")
    monkeypatch.setattr(installer, "run", lambda *_args, **_kw: pytest.fail("must not run commands after missing tools"))
    assert installer.cli(["--check-host"]) == 1
    error = capsys.readouterr().err
    assert "mysql、mysqld、redis-server" in error


def test_host_check_uses_only_read_only_probes_and_does_not_read_release(monkeypatch, capsys):
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0)
    monkeypatch.setattr(Path, "read_text", lambda path: (
        "ID=ubuntu\nVERSION=24.04 LTS\n" if path == Path("/etc/os-release") else "MemTotal: 3000000 kB\n"
    ))
    monkeypatch.setattr(installer.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 3 * 1024**3})())
    monkeypatch.setattr(installer.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(installer, "apply", lambda *_args: pytest.fail("host check must never provision"))
    monkeypatch.setattr(installer, "prepare", lambda *_args: pytest.fail("host check must not write configuration"))
    probes = []

    def check_probe(phase, argv, **kwargs):
        probes.append(phase)
        if phase == "mysql version":
            assert argv == ["mysqld", "--version"]
            return "mysqld Ver 8.0.46\n"
        if phase == "loopback ports":
            assert argv == ["ss", "-ltnH"]
            return "LISTEN 0 70 127.0.0.1:3306 0.0.0.0:*\n"
        if phase == "mysql existing database inventory":
            assert argv[:3] == ["mysql", "--no-defaults", "--protocol=socket"]
            sql = kwargs["input_text"]
            assert [statement.strip().split()[0] for statement in sql.split(";") if statement.strip()] == [
                "SELECT", "SELECT"
            ]
            return "0\n"
        pytest.fail(f"unexpected host operation: {phase}")

    monkeypatch.setattr(installer, "run", check_probe)
    assert installer.cli(["--check-host"]) == 0
    assert probes == ["mysql version", "loopback ports", "mysql existing database inventory"]
    notice = capsys.readouterr().out
    assert "未寫入" in notice and "尚未驗證簽章套件" in notice


def test_host_check_rejects_provisioning_options(monkeypatch, capsys):
    monkeypatch.setattr(installer, "host_preflight", lambda: pytest.fail("do not probe mixed-mode invocation"))
    assert installer.cli(["--check-host", "--release", "/unused"]) == 1
    assert "不可搭配安裝或設定選項" in capsys.readouterr().err


def test_configuration_preview_masks_secrets_and_writes_nothing(tmp_path):
    config = tmp_path / "external"
    put_config(config, "LINE_PUBLIC_BASE_URL=https://line.example.test\nLINE_CHANNEL_SECRET=synthetic-not-public\n")
    result = run_installer("--plan-config", "--config", config)
    assert result.returncode == 0, result.stderr
    assert "LINE_CHANNEL_SECRET=<已設定，已遮罩>" in result.stdout
    assert "LINE_PUBLIC_BASE_URL=https://line.example.test" in result.stdout
    assert "synthetic-not-public" not in result.stdout + result.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == ["external"]


def test_wizard_keeps_file_origin_if_skipped_and_does_not_echo_credentials(tmp_path):
    config = tmp_path / "external"
    put_config(config, "LINE_PUBLIC_BASE_URL=https://line.example.test\nLINE_CHANNEL_SECRET=synthetic-not-public\n")
    target = tmp_path / "target"
    target.mkdir()
    result = subprocess.run(
        [LINUX / "install.sh", "--wizard", "--prepare-only", "--root", target, "--config", config],
        input="\n" * 6 + "INSTALL union_db\n", text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    env = target / "etc/union/union.env"
    assert "LINE_CHANNEL_SECRET=synthetic-not-public\n" in env.read_text()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert "synthetic-not-public" not in result.stdout + result.stderr
    existing = env.read_bytes()
    put_config(config, "LINE_CHANNEL_SECRET=other-not-public\n")
    changed = run_installer("--prepare-only", "--root", target, "--config", config)
    assert changed.returncode == 1
    assert env.read_bytes() == existing


def test_review_ingress_only_lists_registration_router_endpoints():
    source = (ROOT / "api/registration_intake.py").read_text()
    paths = re.findall(r'@app.post\("(/api/v1/line/identity/registration/[^"]+)"\)', source)
    rules = installer.cloudflare.registration_routes()
    assert len(rules) == 4
    assert set(rules) == set(paths)
    preview = installer.cloudflare.review_ingress("line.example.test")
    assert preview.count("hostname: line.example.test") == len(paths)
    assert preview.count("service: http://127.0.0.1:8080") == len(paths)
    assert preview.endswith("  - service: http_status:404\n")
    assert "(/.*)" not in preview and "127.0.0.1:8000" not in preview


def test_native_assets_are_lf_in_windows_style_checkout_and_git_archive(tmp_path):
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "deploy/linux"], cwd=ROOT,
    ).decode().rstrip("\0").split("\0")
    required = ("deploy/linux/bin/", "deploy/linux/systemd/", "deploy/linux/configs/")
    assert all(any(name.startswith(prefix) for name in tracked) for prefix in required)
    for name in tracked:
        assert b"\r" not in (ROOT / name).read_bytes(), name
    attrs = subprocess.check_output(
        ["git", "check-attr", "-z", "text", "eol", "--", *tracked], cwd=ROOT,
    ).decode().rstrip("\0").split("\0")
    assert attrs == [part for path in tracked for part in (path, "text", "set", path, "eol", "lf")]

    # Exercise checkout conversion regardless of the CI host's Git defaults.
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(
        ["git", "-c", "core.autocrlf=true", "checkout-index", f"--prefix={checkout.as_posix()}/", "--", *tracked],
        cwd=ROOT, check=True,
    )
    archived = subprocess.check_output(
        ["git", "-c", "core.autocrlf=true", "archive", "HEAD", "deploy/linux"], cwd=ROOT,
    )
    with tarfile.open(fileobj=BytesIO(archived)) as bundle:
        for name in tracked:
            with bundle.extractfile(name) as stream:
                assert b"\r" not in stream.read(), name
            assert b"\r" not in (checkout / name).read_bytes(), name


@pytest.mark.parametrize("bad_path", [
    "bin/union-runtime", "bin/union-backup", "systemd/union-app.service",
    "configs/redis-main.conf", "configs/99-union-mysql.cnf", "configs/redis-registration-users.acl.tmpl",
])
def test_prepare_rejects_damaged_native_assets_before_writes(tmp_path, bad_path):
    source = tmp_path / "input"
    shutil.copytree(LINUX, source, ignore=shutil.ignore_patterns("__pycache__"))
    asset = source / bad_path
    asset.write_bytes(asset.read_bytes().replace(b"\n", b"\r\n"))
    target = tmp_path / "prefix"
    target.mkdir()
    result = subprocess.run(
        ["bash", str(source / "install.sh"), "--prepare-only", "--root", str(target)],
        check=False, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert f"{bad_path} 含 CR／CRLF" in result.stderr
    assert not list(target.iterdir())


def test_run_keeps_default_timeout_and_honors_per_phase_override(monkeypatch):
    observed = []

    def run_child(argv, **kwargs):
        observed.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout="ok")

    monkeypatch.setattr(installer.subprocess, "run", run_child)
    assert installer.run("ordinary", ["synthetic"], capture=True) == "ok"
    assert installer.run("slow", ["synthetic"], capture=True, timeout=1800) == "ok"
    assert observed == [300, 1800]


def test_private_mysql_uses_fast_disposable_innodb_settings_only(tmp_path, monkeypatch):
    import native_restore

    sockets = tmp_path / "schema-check-run"
    ran = []
    launched = []

    class FakeProcess:
        def poll(self):
            return None

        def terminate(self):
            launched.append("terminate")

        def wait(self, timeout):
            assert timeout == 20
            return 0

    def spawn(command, **kwargs):
        launched.append(command)
        (sockets / "mysqld.sock").touch()
        return FakeProcess()

    original_is_dir = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda path: str(path) in {"/var/lib/mysql", "/run/mysqld"}
                        or original_is_dir(path))
    monkeypatch.setattr(native_restore.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=2, pw_gid=2))
    monkeypatch.setattr(native_restore.os, "chown", lambda *_: None)
    monkeypatch.setattr(native_restore.subprocess, "Popen", spawn)
    monkeypatch.setattr(native_restore.subprocess, "run", lambda *_, **__: SimpleNamespace(
        returncode=0, stdout="1\tOFF\n",
    ))
    with native_restore.temporary_mysql(
        SimpleNamespace(run=lambda phase, argv, **kw: ran.append((phase, argv, kw))), tmp_path,
    ) as socket:
        assert socket == sockets / "mysqld.sock"

    phase, initialize, kwargs = ran[0]
    assert phase == "initialize private schema verification MySQL"
    assert kwargs["timeout"] == 1800
    process_args = launched[0]
    assert initialize == [*process_args, "--initialize-insecure"]
    assert process_args[:4] == ["unshare", "--mount", "--propagation", "private"]
    assert "--skip-networking" in process_args
    assert "--no-defaults" in process_args
    assert "--innodb-flush-log-at-trx-commit=2" in process_args
    assert "--innodb-doublewrite=OFF" in process_args
    assert launched[-1] == "terminate"
    native_config = (LINUX / "configs/99-union-mysql.cnf").read_text()
    assert not re.search(r"innodb[-_]flush[-_]log[-_]at[-_]trx[-_]commit\s*=\s*2", native_config)
    assert not re.search(r"innodb[-_]doublewrite\s*=\s*OFF", native_config, re.I)


@pytest.mark.parametrize("socket", [None, Path("/isolated/mysql.sock")])
def test_scoped_restore_import_alone_gets_longer_budget_and_revokes_grants(tmp_path, monkeypatch, socket):
    import native_restore

    seen = []

    def run(phase, argv, **kwargs):
        seen.append((phase, argv, kwargs))
        if phase == "scoped MySQL import":
            assert argv[-2:] == [str(socket or ""), "1800"]
            assert "process.wait(timeout=wait_budget)" in argv[2]
            assert argv[2].index("signal.alarm(wait_budget)") < argv[2].index("validate_backup(sql)")
            assert kwargs["kill_group_on_timeout"] is True
            assert (tmp_path / "mysql.cnf").is_file()
            raise installer.InstallBlocked("synthetic import failure")
        return ""

    monkeypatch.setattr(native_restore, "runtime", lambda _: ("python3", {}))
    with pytest.raises(installer.InstallBlocked, match="synthetic import failure"):
        native_restore.import_database(
            SimpleNamespace(run=run, create_file=installer.create_file),
            tmp_path, {"DB_PASSWORD": "a" * 43}, tmp_path / "db.zip", tmp_path, staging_socket=socket,
        )
    assert [(name, opts.get("timeout")) for name, _, opts in seen] == [
        ("create new schema and scoped import user", None),
        ("scoped MySQL import", 1830),
        ("restrict restored app database grants", None),
    ]
    assert "REVOKE ALL PRIVILEGES" in seen[-1][2]["input_text"]
    assert not (tmp_path / "mysql.cnf").exists()



def test_scoped_import_stalled_pipe_is_bounded_and_client_reaped(tmp_path, monkeypatch):
    import native_restore

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "__init__.py").touch()
    (scripts / "nas_database_maintenance.py").write_text(
        'def validate_backup(sql): return {"database": "lu_nas_fixture"}\n',
    )
    (scripts / "migrate_preserved_database_additive_schema.py").write_text(
        'def _open_decompressed_dump_stream(sql): return sql.open("rb")\n',
    )
    sql = tmp_path / "db.zip"
    sql.write_bytes(b"x" * (1024 * 1024) + b"\n")
    pid_file = tmp_path / "mysql.pid"
    fake = tmp_path / "mysql"
    fake.write_text(
        f"#!{sys.executable}\nimport os, time\nfrom pathlib import Path\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\ntime.sleep(60)\n",
    )
    fake.chmod(0o755)
    monkeypatch.setattr(native_restore, "runtime", lambda _: (sys.executable, {}))
    monkeypatch.setattr(native_restore, "SCOPED_MYSQL_IMPORT_TIMEOUT", 1)

    def run(phase, argv, **kwargs):
        if phase != "scoped MySQL import":
            return ""
        child_env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
        child = subprocess.run(argv, cwd=tmp_path, env=child_env, capture_output=True, timeout=8, check=False)
        assert child.returncode != 0
        assert b"scoped MySQL import exceeded its budget" in child.stderr
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
        raise installer.InstallBlocked("scope timeout handled")

    with pytest.raises(installer.InstallBlocked, match="scope timeout handled"):
        native_restore.import_database(
            SimpleNamespace(run=run, create_file=installer.create_file),
            tmp_path, {"DB_PASSWORD": "a" * 43}, sql, tmp_path,
        )



def test_outer_import_timeout_terminates_worker_and_client(tmp_path):
    pid_file = tmp_path / "child.pid"
    worker = """
import pathlib, subprocess, sys, time
client = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(sys.argv[1]).write_text(str(client.pid))
time.sleep(60)
"""
    with pytest.raises(installer.InstallBlocked, match="逾時"):
        installer.run("scoped MySQL import", [sys.executable, "-c", worker, str(pid_file)],
                      timeout=1, capture=True, kill_group_on_timeout=True)
    # A child without a parent may briefly remain a zombie until PID 1 reaps
    # it; either gone or a zombie means it can no longer access the scope.
    client_stat = Path(f"/proc/{int(pid_file.read_text())}/stat")
    deadline = monotonic() + 2
    while client_stat.exists():
        try:
            if client_stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                break
        except FileNotFoundError:
            break
        if monotonic() >= deadline:
            pytest.fail("mysql client is still running after wrapper timed out")
        sleep(0.01)


@pytest.mark.parametrize("value,restore,allowed", [(None, True, True), (2400, True, True),
                                                   (1799, True, False), (7201, True, False), (2400, False, False)])
def test_restore_mysql_timeout_is_bounded_and_restore_only(value, restore, allowed):
    import native_restore

    args = SimpleNamespace(restore=restore, restore_mysql_timeout_seconds=value)
    if allowed:
        native_restore.validate_restore_mode(args)
    else:
        with pytest.raises(native_restore.RestoreBlocked):
            native_restore.validate_restore_mode(args)


def test_union_app_service_and_runtime_export_intake_and_admin_redis_credentials(tmp_path):
    target = tmp_path / "prefix"
    target.mkdir()
    result = run_installer("--prepare-only", "--root", target)
    assert result.returncode == 0, result.stderr

    unit = (target / "etc/systemd/system/union-app.service").read_text(encoding="utf-8")
    assert "LoadCredential=reg-admin-redis-pass:/etc/union/secrets/reg-admin-redis-pass" in unit
    assert "LoadCredential=reg-intake-redis-pass:/etc/union/secrets/reg-intake-redis-pass" in unit

    python = tmp_path / "python"
    python.write_text(
        "#!/bin/sh\n"
        "printf 'ADMIN=%s\nINTAKE=%s\n' "
        "\"$REGISTRATION_REDIS_ADMIN_PASSWORD_FILE\" \"$REGISTRATION_REDIS_INTAKE_PASSWORD_FILE\"\n"
        "printf 'ARGS=%s\n' \"$*\"\n",
        encoding="utf-8",
    )
    python.chmod(0o700)
    launcher = tmp_path / "union-runtime"
    launcher.write_text(
        (target / "opt/union/bin/union-runtime").read_text(encoding="utf-8").replace(
            "python=/opt/union/current/runtime/bin/python3", f'python="{python}"',
        ),
        encoding="utf-8",
    )
    creds = tmp_path / "creds"
    creds.mkdir()
    env = {"PATH": os.environ["PATH"], "CREDENTIALS_DIRECTORY": str(creds), "APP_ENV": "production"}

    app_run = subprocess.run(["bash", str(launcher), "app"], env=env, capture_output=True, text=True, timeout=5)
    assert app_run.returncode == 0, app_run.stderr
    assert f"ADMIN={creds}/reg-admin-redis-pass" in app_run.stdout.splitlines()
    assert f"INTAKE={creds}/reg-intake-redis-pass" in app_run.stdout.splitlines()

    check_run = subprocess.run(
        ["bash", str(launcher), "schema-check"], env=env, capture_output=True, text=True, timeout=5,
    )
    assert check_run.returncode == 0, check_run.stderr
    assert f"ADMIN={creds}/reg-admin-redis-pass" in check_run.stdout.splitlines()
    assert f"INTAKE={creds}/reg-intake-redis-pass" in check_run.stdout.splitlines()
    assert "--check-staff-application-intake" in check_run.stdout
