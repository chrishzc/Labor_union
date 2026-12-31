from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import get_access_control_connection_factory, require_admin
from api.exception_handlers.typed_errors import install_typed_error_handlers
from api.routes import database_backup, ubuntu_ops
from subsystems.access.authentication_session import AdminPrincipal

ADMIN = AdminPrincipal(2, "admin", "Admin", "system_admin", is_root=False)
BASE = "/api/v1/system/ubuntu-ops"
APPLY = {"target_version": "v2.0.0", "expected_current_version": "v1.0.0"}


@pytest.fixture
def fixture(monkeypatch):
    app = FastAPI()
    install_typed_error_handlers(app)
    app.include_router(ubuntu_ops.router)
    app.include_router(database_backup.router)
    app.dependency_overrides[require_admin] = lambda: ADMIN
    monkeypatch.setattr(ubuntu_ops.ops, "available", lambda: True)
    return app, TestClient(app)


SCHEDULE = {"time": "02:30", "expected_version": 0, "enabled": True}
DRIVE = {"drive_id": "drive_test_1", "folder_id": "folder_test_1", "expected_version": 0}
CREDENTIALS = {"expected_version": 0, "credentials": {
    "type": "service_account", "client_email": "sample@example.test",
    "private_key": "synthetic-private-key", "token_uri": "https://oauth2.googleapis.com/token",
}}
DRIVE_STATUS = {
    "provider": "gdrive", "configured": False, "drive_id": None, "folder_id": None,
    "credential_configured": False, "client_email": None, "last_upload": None, "last_test": None,
    "version": 0,
}
BACKUP_STATUS = {
    "enabled": True, "time": "02:30", "timezone": "Asia/Taipei", "retention": 14,
    "version": 0, "last_run": None, "recent_backups": [], "drive": DRIVE_STATUS,
}
UPDATER_STATUS = {
    "current": "v1.0.0", "previous": None, "configured": False, "base_url": None,
    "channel": None, "mode": None, "public_key_ready": False, "download_key_ready": False,
    "hooks_ready": False, "missing_hooks": [], "enabled": False, "time": "02:30",
    "timezone": "Asia/Taipei", "version": 0, "check_fresh": False, "last_check": None, "operation": None,
}

WRITE_ROUTES = [
    ("PUT", BASE + "/backup", SCHEDULE, "backup.schedule", 200),
    ("POST", BASE + "/backup/run", None, "backup.run", 202),
    ("PUT", BASE + "/drive", DRIVE, "drive.configure", 200),
    ("POST", BASE + "/drive/credentials", CREDENTIALS, "drive.credentials", 200),
    ("POST", BASE + "/drive/check", None, "drive.check", 200),
    ("PUT", BASE + "/updater", SCHEDULE, "updater.schedule", 200),
    ("PUT", BASE + "/updater", SCHEDULE | {"mode": "auto"}, "updater.schedule", 200),
    ("PUT", BASE + "/updater", SCHEDULE | {"mode": "notify"}, "updater.schedule", 200),
    ("POST", BASE + "/updater/check", None, "updater.check", 200),
    ("POST", BASE + "/updater/apply", APPLY, "updater.apply", 202),
    ("PUT", "/api/v1/system/database-backup/schedule",
     {"time": "02:30", "expected_version": 0}, "backup.schedule", 200),
]


@pytest.mark.parametrize(("method", "path", "body", "action", "success"), WRITE_ROUTES)
@pytest.mark.parametrize("principal", ["admin", "anonymous", "unpersisted", "disabled"])
def test_write_requires_persisted_admin(fixture, monkeypatch, method, path, body, action, success, principal):
    app, client = fixture
    calls = []

    if principal == "anonymous":
        del app.dependency_overrides[require_admin]
        app.dependency_overrides[get_access_control_connection_factory] = (
            lambda: lambda: pytest.fail("anonymous request reached database")
        )
    elif principal == "unpersisted":
        app.dependency_overrides[require_admin] = lambda: replace(ADMIN, id=None)
    elif principal == "disabled":
        app.dependency_overrides[require_admin] = lambda: replace(ADMIN, enabled=False)

    def invoke(actual_action, payload):
        calls.append((actual_action, payload))
        return {"operation_id": "op_12", "target_version": "v2.0.0"}

    monkeypatch.setattr(ubuntu_ops.ops, "invoke", invoke)
    monkeypatch.setattr(ubuntu_ops.ops, "status_snapshot",
                        lambda name: {"backup": BACKUP_STATUS, "updater": UPDATER_STATUS}[name])
    response = client.request(method, path, json=body)
    assert response.status_code == {"admin": success, "anonymous": 401, "unpersisted": 403, "disabled": 403}[principal]
    if principal == "admin":
        expected = SCHEDULE if path.endswith("/database-backup/schedule") else body or {}
        assert calls == [(action, expected)]
        assert "synthetic-private-key" not in response.text
    else:
        assert calls == []


@pytest.mark.parametrize("hooks", [[], ["schema_migrate"], ["snapshot", "schema_migrate"]])
def test_updater_status_exposes_opt_in_hook_without_changing_response_shape(fixture, monkeypatch, hooks):
    _, client = fixture
    status = UPDATER_STATUS | {"hooks_ready": not hooks, "missing_hooks": hooks}
    monkeypatch.setattr(ubuntu_ops.ops, "status_snapshot", lambda _: status)
    response = client.get(f"{BASE}/updater")
    assert response.status_code == 200
    assert response.json() == status


def test_apply_returns_202_and_filters_helper_result(fixture, monkeypatch):
    _, client = fixture

    def invoke(action, payload):
        assert action == "updater.apply"
        assert payload == {"target_version": "v2.0.0", "expected_current_version": "v1.0.0"}
        return {"operation_id": "op_12", "target_version": "v2.0.0", "private_key": "not-public"}

    monkeypatch.setattr(ubuntu_ops.ops, "invoke", invoke)
    response = client.post(f"{BASE}/updater/apply", json=APPLY)
    assert response.status_code == 202
    assert response.json() == {"operation_id": "op_12", "target_version": "v2.0.0"}


@pytest.mark.parametrize("reason", ["busy", "current_version_mismatch", "hooks_missing"])
def test_helper_conflict_is_typed(fixture, monkeypatch, reason):
    _, client = fixture

    def reject(*_):
        raise ubuntu_ops.ops.OpsRejected(reason)

    monkeypatch.setattr(ubuntu_ops.ops, "invoke", reject)
    response = client.post(f"{BASE}/updater/apply", json=APPLY)
    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == reason


def test_credentials_validation_does_not_echo_private_key(fixture):
    _, client = fixture
    response = client.post(f"{BASE}/drive/credentials", json={
        "expected_version": 0,
        "credentials": {"private_key": "never-return-this", "token_uri": "https://invalid.example",
                        "arbitrary-credential-like-field": "do-not-echo-either"},
    })
    assert response.status_code == 422
    assert "never-return-this" not in response.text
    assert "arbitrary-credential-like-field" not in response.text
    assert "do-not-echo-either" not in response.text


def test_legacy_totp_field_is_rejected_without_echo(fixture, monkeypatch):
    _, client = fixture
    monkeypatch.setattr(ubuntu_ops.ops, "invoke", lambda *_: pytest.fail("invalid request reached helper"))
    response = client.post(f"{BASE}/updater/apply", json={**APPLY, "totp_code": "123456"})
    assert response.status_code == 422
    assert "123456" not in response.text


@pytest.mark.parametrize(("path", "mode"), [
    ("/updater", "latest"), ("/updater", True), ("/updater", []), ("/updater", None), ("/backup", "auto"),
])
def test_update_mode_is_only_allowed_for_updater_and_only_supported_values(fixture, monkeypatch, path, mode):
    _, client = fixture
    monkeypatch.setattr(ubuntu_ops.ops, "invoke", lambda *_: pytest.fail("invalid mode reached helper"))
    response = client.put(BASE + path, json=SCHEDULE | {"mode": mode})
    assert response.status_code == 422


def test_external_token_without_internal_session_cannot_enable_auto_update(fixture, monkeypatch):
    from api.dependencies import admin_auth
    app, client = fixture
    del app.dependency_overrides[require_admin]
    app.dependency_overrides[get_access_control_connection_factory] = lambda: lambda: None
    monkeypatch.setattr(admin_auth, "get_admin_session", lambda *a, **kw: None)
    monkeypatch.setattr(ubuntu_ops.ops, "invoke", lambda *_: pytest.fail("external token reached helper"))
    response = client.put(BASE + "/updater", json=SCHEDULE | {"mode": "auto"},
                          headers={"Authorization": "Bearer synthetic-external-token"})
    assert response.status_code == 401
