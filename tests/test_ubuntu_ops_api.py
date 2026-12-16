from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import get_access_control_connection_factory, require_admin
from api.exception_handlers.typed_errors import install_typed_error_handlers
from api.routes import ubuntu_ops
from subsystems.access.authentication_session import AdminPrincipal

ROOT = AdminPrincipal(1, "root", "Root", "system_admin", is_root=True)
BASE = "/api/v1/system/ubuntu-ops"
APPLY = {"target_version": "v2.0.0", "expected_current_version": "v1.0.0", "totp_code": "123456"}


@pytest.fixture
def fixture(monkeypatch):
    app = FastAPI()
    install_typed_error_handlers(app)
    app.include_router(ubuntu_ops.router)
    app.dependency_overrides[require_admin] = lambda: ROOT
    app.dependency_overrides[get_access_control_connection_factory] = lambda: lambda: None
    monkeypatch.setattr(ubuntu_ops.ops, "available", lambda: True)
    return app, TestClient(app)


def test_nonroot_apply_is_rejected_before_totp(fixture, monkeypatch):
    app, client = fixture
    app.dependency_overrides[require_admin] = lambda: replace(ROOT, is_root=False)
    monkeypatch.setattr(ubuntu_ops, "consume_root_totp", lambda *_: pytest.fail("unexpected step-up"))
    assert client.post(f"{BASE}/updater/apply", json=APPLY).status_code == 403


def test_apply_returns_202_and_never_sends_totp(fixture, monkeypatch):
    _, client = fixture
    monkeypatch.setattr(ubuntu_ops, "consume_root_totp", lambda *_: "succeeded")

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
    monkeypatch.setattr(ubuntu_ops, "consume_root_totp", lambda *_: "succeeded")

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


def test_malformed_update_body_does_not_echo_totp(fixture):
    _, client = fixture
    response = client.post(f"{BASE}/updater/apply", json={**APPLY, "totp_code": "not-a-secret"})
    assert response.status_code == 422
    assert "not-a-secret" not in response.text
