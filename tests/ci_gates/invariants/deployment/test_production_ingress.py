import subprocess
import sys

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.routes import admin_auth


@pytest.mark.parametrize(("environment", "expected"), [("production", 404), ("development", 200)])
def test_management_api_documentation_routes(monkeypatch, environment, expected):
    monkeypatch.setenv("APP_ENV", environment)
    result = subprocess.run(
        [
            sys.executable, "-c",
            """
import sys
from unittest.mock import patch
from fastapi.testclient import TestClient
from api.nas_apps import management_app

# Artifact validation is tested separately; don't start database services here.
with patch("infrastructure.runtime.react_admin_artifact.load_react_admin_runtime_from_environment", return_value=None):
    client = TestClient(management_app())
    for path in ("/docs", "/redoc", "/openapi.json"):
        response = client.get(path)
        assert response.status_code == int(sys.argv[1]), (path, response.status_code)
""",
            str(expected),
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("peer", "enabled", "headers", "expected"),
    [
        ("127.0.0.1", True, ["192.0.2.9"], "192.0.2.9"),
        ("::1", True, ["2001:0db8:0:0::9"], "2001:db8::9"),
        ("127.0.0.1", False, ["192.0.2.9"], "127.0.0.1"),
        ("192.0.2.11", True, ["192.0.2.9"], "192.0.2.11"),
        ("127.0.0.1", True, ["invalid"], "127.0.0.1"),
        ("127.0.0.1", True, ["192.0.2.9", "192.0.2.11"], "127.0.0.1"),
        ("127.0.0.1", True, [], "127.0.0.1"),
    ],
)
def test_login_rate_limiter_receives_validated_source(monkeypatch, peer, enabled, headers, expected):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("UNION_TRUST_CLOUDFLARED_CLIENT_IP", "1" if enabled else "0")
    sources = []

    def rate_limited(*_args, source_identifier, **_kwargs):
        sources.append(source_identifier)
        raise HTTPException(status_code=429)

    monkeypatch.setattr(admin_auth, "issue_password_login_challenge", rate_limited)
    app = FastAPI()
    app.include_router(admin_auth.router)
    app.dependency_overrides[admin_auth.get_access_control_connection_factory] = lambda: None
    client = TestClient(app, client=(peer, 12345))
    response = client.post(
        "/api/v1/admin/auth/login/challenges",
        json={"username": "example", "password": "example-password"},
        headers=[("CF-Connecting-IP", value) for value in headers],
    )
    assert response.status_code == 429
    assert sources == [expected]
