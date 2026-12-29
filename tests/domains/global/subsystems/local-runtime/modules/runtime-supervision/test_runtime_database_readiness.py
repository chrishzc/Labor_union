"""Protect NAS target selection and read-only readiness before runtime startup."""

from unittest.mock import Mock

import pytest

from scripts import check_runtime_database as readiness
from scripts import nas_database_maintenance as nas


@pytest.fixture
def database_environment(monkeypatch, tmp_path):
    values = {
        "APP_ENV": "development",
        "DB_HOST": "nas.test",
        "DB_PORT": "3307",
        "DB_USER": "test_app",
        "DB_PASSWORD": "synthetic-private-value",
        "DB_DATABASE": "lu_test_nas",
        "DB_SSL_MODE": "disabled",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(readiness, "restore_startup_blocked", lambda *target: nas.restore_startup_blocked(
        *target, environment_file=tmp_path / ".env",
    ))
    return values


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST.", "127.0.0.1", "::1"])
def test_nas_rejects_local_target_before_connecting(database_environment, monkeypatch, host):
    monkeypatch.setenv("DB_HOST", host)
    with pytest.raises(readiness.RuntimeDatabaseBlocked, match="remote DB_HOST"):
        readiness.configured_database(require_remote=True)


def test_dry_run_uses_process_target_without_opening_connection(database_environment, monkeypatch):
    connect = Mock(side_effect=AssertionError("dry-run connected"))
    monkeypatch.setattr(readiness.pymysql, "connect", connect)
    config, database = readiness.configured_database(require_remote=True)
    assert (config.host, config.port, database) == ("nas.test", 3307, "lu_test_nas")
    assert readiness.check_database(dry_run=True, require_remote=True) == {
        "status": "configured", "connection": "not_run", "schema": "not_run",
    }
    connect.assert_not_called()


def test_only_windows_production_check_accepts_production_loopback(database_environment, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    connect = Mock(side_effect=AssertionError("dry-run connected"))
    monkeypatch.setattr(readiness.pymysql, "connect", connect)
    with pytest.raises(readiness.RuntimeDatabaseBlocked, match="development launcher"):
        readiness.check_database(dry_run=True)
    assert readiness.check_database(dry_run=True, windows_production=True)["status"] == "configured"
    monkeypatch.setenv("DB_HOST", "nas.test")
    with pytest.raises(readiness.RuntimeDatabaseBlocked, match="loopback DB_HOST"):
        readiness.check_database(dry_run=True, windows_production=True)
    connect.assert_not_called()


@pytest.mark.parametrize("key,value", [
    ("APP_ENV", "production"), ("DB_DATABASE", "mysql"),
    ("DB_DATABASE", "bad;database"), ("DB_PORT", "65536"), ("DB_PASSWORD", ""),
])
def test_invalid_target_stops_before_connection(database_environment, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(readiness.RuntimeDatabaseBlocked):
        readiness.configured_database(require_remote=True)


def test_schema_connection_preserves_tls_and_is_read_only(database_environment, monkeypatch):
    for key, value in {
        "DB_SSL_MODE": "verify_identity", "DB_SSL_CA": "ca.pem",
        "DB_SSL_CERT": "client.pem", "DB_SSL_KEY": "client.key",
    }.items():
        monkeypatch.setenv(key, value)
    connect = Mock()
    monkeypatch.setattr(readiness.pymysql, "connect", connect)
    config, database = readiness.configured_database(require_remote=True)
    config.connect(database)
    kwargs = connect.call_args.kwargs
    assert kwargs["host"] == "nas.test"
    assert kwargs["port"] == 3307
    assert kwargs["database"] == database
    assert kwargs["ssl"] == {
        "ca": "ca.pem", "cert": "client.pem", "key": "client.key", "check_hostname": True,
    }
    assert kwargs["init_command"] == (
        "SET SESSION time_zone = '+00:00', SESSION transaction_read_only = ON"
    )
    assert kwargs["connect_timeout"] == 5
    assert kwargs["read_timeout"] == kwargs["write_timeout"] == 30


@pytest.mark.parametrize("requested,connect_timeout,query_timeout", [(0.5, 0.5, 0.5), (7, 5, 7), (60, 5, 30)])
def test_schema_connection_respects_explicit_timeout_budget(database_environment, monkeypatch, requested, connect_timeout, query_timeout):
    connect = Mock()
    monkeypatch.setattr(readiness.pymysql, "connect", connect)
    config, database = readiness.configured_database(require_remote=True)
    config.connect(database, timeout_seconds=requested)
    assert connect.call_args.kwargs["connect_timeout"] == connect_timeout
    assert connect.call_args.kwargs["read_timeout"] == query_timeout
    assert connect.call_args.kwargs["write_timeout"] == query_timeout


@pytest.mark.parametrize("status", ["ready", "blocked", "preview"])
def test_pending_or_drifted_schema_blocks_runtime(database_environment, monkeypatch, status):
    monkeypatch.setattr(readiness.updater, "build_additive_preview", lambda *args: {"status": status})
    with pytest.raises(readiness.RuntimeDatabaseBlocked, match="schema is not current"):
        readiness.check_database(require_remote=True)


def test_current_schema_must_pass_canonical_gate(database_environment, monkeypatch):
    preview = {"status": "current"}
    monkeypatch.setattr(readiness.updater, "build_additive_preview", lambda *args: preview)
    gate = Mock()
    monkeypatch.setattr(readiness.updater, "require_current_database", gate)
    audit = Mock(return_value=[])
    monkeypatch.setattr(readiness, "read_matching_lifecycle_violations", audit)
    result = readiness.check_database(require_remote=True)
    assert result["schema"] == "current"
    assert result["matching_lifecycle"] == "passed"
    audit.assert_called_once()
    gate.assert_called_once_with(preview)
    audit.return_value = [{"violation": "orphan_availability_lock", "case_no": "synthetic", "plan_id": 3, "lock_id": 4}]
    result = readiness.check_database(require_remote=True)
    assert result["status"] == "blocked"
    assert result["violations"] == audit.return_value
    gate.side_effect = RuntimeError("canonical release mismatch")
    with pytest.raises(RuntimeError, match="canonical release mismatch"):
        readiness.check_database(require_remote=True)


def test_driver_error_does_not_print_credentials(database_environment, monkeypatch, capsys):
    monkeypatch.setattr(readiness, "check_database", Mock(side_effect=RuntimeError(
        database_environment["DB_PASSWORD"],
    )))
    monkeypatch.setattr("sys.argv", ["check_runtime_database"])
    assert readiness.main() == 1
    output = capsys.readouterr().out
    assert database_environment["DB_PASSWORD"] not in output
    assert '"status": "blocked"' in output


def test_restore_startup_blocked_is_always_false_for_single_run_restore(database_environment, tmp_path):
    assert nas.restore_startup_blocked("nas.test", 3307, "lu_test_nas", environment_file=tmp_path / ".env") is False
    assert readiness.check_database(dry_run=True)["status"] == "configured"


def test_staff_application_intake_gate_blocks_missing_credential_without_leaking_secrets(
    database_environment, monkeypatch, tmp_path, capsys,
):
    from api.dependencies import staff_applications as staff_app_deps

    staff_app_deps._workflow.cache_clear()
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ACCESS_CONTROL_PROFILE", "production")
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("REGISTRATION_REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("REGISTRATION_REDIS_PORT", "6380")
    monkeypatch.delenv("REGISTRATION_USE_SHARED_REDIS_FOR_TEST", raising=False)
    monkeypatch.delenv("REGISTRATION_REDIS_INTAKE_PASSWORD_FILE", raising=False)

    with pytest.raises(readiness.RuntimeDatabaseBlocked, match="REGISTRATION_REDIS_INTAKE_PASSWORD_FILE"):
        readiness.check_database(
            dry_run=True, windows_production=True, check_staff_application_intake=True,
        )

    secret_value = "synthetic-intake-secret-never-log-me-12345"
    secret_file = tmp_path / "reg-intake-redis-pass"
    secret_file.write_text(secret_value, encoding="utf-8")
    monkeypatch.setenv("REGISTRATION_REDIS_INTAKE_PASSWORD_FILE", str(secret_file))
    staff_app_deps._workflow.cache_clear()
    try:
        monkeypatch.setattr(
            "sys.argv",
            ["check_runtime_database", "--dry-run", "--windows-production", "--check-staff-application-intake"],
        )
        assert readiness.main() == 0
        output = capsys.readouterr().out
        assert '"staff_application_intake": "configured"' in output
        assert secret_value not in output
    finally:
        staff_app_deps._workflow.cache_clear()
