import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.nas_apps import line_app
from api.routes import matches


CASE_PATH = "/api/v1/orders/CASE-001"
CASE_TEMPLATE = "/api/v1/orders/{case_no}"


def test_removed_single_staff_assignment_returns_404_without_authentication(monkeypatch):
    path = f"{CASE_PATH}/assign-staff"
    monkeypatch.setitem(app.dependency_overrides, matches.require_system_admin, lambda: object())
    client = TestClient(app)  # No lifespan, external services, or database.
    assert client.post(path, json={"staff_id": 1}).status_code == 404

    def unexpected_authentication():
        pytest.fail("The removed route must not resolve an admin session")

    monkeypatch.setitem(app.dependency_overrides, matches.require_system_admin, unexpected_authentication)
    assert client.post(path, json={"staff_id": 1}).status_code == 404


@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("GET", "/assignment-plan"),
        ("POST", "/assignment-plan/preview"),
        ("POST", "/assignment-plan/apply"),
    ],
)
def test_formal_assignment_plan_is_mounted_and_requires_authentication(method, suffix):
    assert method.lower() in app.openapi()["paths"][f"{CASE_TEMPLATE}{suffix}"]
    assert TestClient(app).request(method, f"{CASE_PATH}{suffix}").status_code == 401


@pytest.mark.parametrize(
    ("method", "path", "mounted_on_public_app"),
    [
        ("GET", "/api/v1/matching-confirmation-files/synthetic-token", False),
        ("GET", "/line-matching-resume", True),
        ("POST", "/api/v1/line/matching-resume/download", True),
    ],
)
def test_legacy_resume_routes_keep_their_410_compatibility(method, path, mounted_on_public_app):
    assert TestClient(app).request(method, path).status_code == 410
    if mounted_on_public_app:
        assert TestClient(line_app()).request(method, path).status_code == 410
