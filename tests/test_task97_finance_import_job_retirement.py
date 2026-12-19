"""Verify removed duplicate job status and preserved bounded readbacks."""

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import finance_import


def test_removed_finance_import_job_status_returns_404_without_authentication(monkeypatch):
    path = "/api/v1/finance-import/jobs/job-17"
    monkeypatch.setitem(app.dependency_overrides, finance_import.require_admin, lambda: object())
    client = TestClient(app)  # Do not start lifespan or external services.
    assert client.get(path).status_code == 404

    def unexpected_authentication():
        pytest.fail("A removed route must not resolve an admin session")

    monkeypatch.setitem(app.dependency_overrides, finance_import.require_admin, unexpected_authentication)
    assert client.get(path).status_code == 404


@pytest.mark.parametrize(
    ("template", "path"),
    [
        ("/api/v1/jobs/{job_id}/observation", "/api/v1/jobs/job-17/observation"),
        (
            "/api/v1/finance-import/jobs/{job_id}/batch-outcome",
            "/api/v1/finance-import/jobs/job-17/batch-outcome",
        ),
        (
            "/api/v1/finance-import/jobs/{job_id}/correction-outcome",
            "/api/v1/finance-import/jobs/job-17/correction-outcome",
        ),
    ],
)
def test_job_readback_routes_remain_mounted_and_authenticated(template, path):
    assert "get" in app.openapi()["paths"][template]
    assert TestClient(app).get(path).status_code == 401
