"""Static local-container topology guard; target-host evidence remains manual."""

import os
from pathlib import Path
import subprocess

import pytest
import yaml


ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())


def test_local_stateful_services_bind_only_to_loopback() -> None:
    source = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert '"127.0.0.1:${DB_PORT:-3306}:3306"' in source
    assert '"127.0.0.1:${REDIS_PORT:-6379}:6379"' in source
    assert '"127.0.0.1:${REGISTRATION_REDIS_PORT:-6380}:6379"' in source
    assert '"127.0.0.1:${REGISTRATION_INTAKE_PORT:-8080}:8080"' in source
    compose = yaml.safe_load(source)
    services = compose["services"]
    assert set(services) == {
        "db",
        "redis",
        "registration-redis",
        "registration-intake",
        "registration-loopback",
        "registration-token-verifier",
    }
    assert "no-new-privileges:true" in services["db"]["security_opt"]
    assert "mysql-data:/var/lib/mysql" in services["db"]["volumes"]
    for service in services.values():
        for binding in service.get("ports", ()):
            assert binding.startswith("127.0.0.1:")

    networks = compose["networks"]
    for name, service in services.items():
        attached = set(service.get("networks", ()))
        if service.get("ports"):
            assert any(not networks[net].get("internal", False) for net in attached), (
                f"{name} publishes ports without any non-internal network"
            )
    intake = services["registration-intake"]
    assert not intake.get("ports")
    assert all(networks[net].get("internal", False) for net in intake.get("networks", ()))


@pytest.mark.parametrize(("failure", "message"), [
    ("", ""),
    ("time", "admin TIME failed"),
    ("zrange", "admin staff_application read failed"),
])
def test_registration_redis_health_requires_admin_time_and_read(tmp_path, failure, message):
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    shell, probe = compose["services"]["registration-redis"]["healthcheck"]["test"]
    assert shell == "CMD-SHELL"
    (tmp_path / "registration_intake_password").write_text("fake-intake")
    (tmp_path / "registration_admin_password").write_text("fake-admin")
    redis_cli = tmp_path / "redis-cli"
    redis_cli.write_text("""#!/bin/sh
case "$*:$REDISCLI_AUTH" in
  "-e --raw -h 127.0.0.1 --user registration-intake PING:fake-intake") printf 'PONG\n' ;;
  "-e --raw -h 127.0.0.1 --user registration-admin TIME:fake-admin")
    test "$PROBE_FAILURE" != time ;;
  "-e --raw -h 127.0.0.1 --user registration-admin ZRANGE staff_application:processing 0 0:fake-admin")
    test "$PROBE_FAILURE" != zrange ;;  # successful empty array produces no lines
  *) exit 2 ;;
esac
""")
    redis_cli.chmod(0o700)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "PROBE_FAILURE": failure}
    probe = probe.replace("$$", "$").replace("/run/secrets/", str(tmp_path) + "/")
    result = subprocess.run(["/bin/sh", "-c", probe], capture_output=True, text=True, env=env)
    assert result.returncode == (1 if failure else 0)
    assert message in result.stdout
    assert "fake-" not in result.stdout + result.stderr
