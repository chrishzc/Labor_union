import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import matches


def test_removed_case_resume_writer_returns_404_without_authentication(monkeypatch):
    path = "/api/v1/orders/CASE-001/send-resume"
    monkeypatch.setitem(app.dependency_overrides, matches.require_system_admin, lambda: object())
    client = TestClient(app)  # No lifespan, database, or provider.
    assert client.post(path).status_code == 404

    def unexpected_authentication():
        pytest.fail("The removed route must not resolve an admin session")

    monkeypatch.setitem(app.dependency_overrides, matches.require_system_admin, unexpected_authentication)
    assert client.post(path).status_code == 404


def test_matching_plan_resumes_is_mounted_and_requires_authentication():
    template = "/api/v1/orders/{case_no}/matching-plans/{plan_id}/resumes"
    assert "post" in app.openapi()["paths"][template]
    path = "/api/v1/orders/CASE-001/matching-plans/1/resumes"
    assert TestClient(app).post(path).status_code == 401
