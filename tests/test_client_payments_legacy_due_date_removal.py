import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import client_payments


def test_removed_due_date_backfill_returns_404_without_authentication(monkeypatch):
    path = "/api/v1/client-payments/due-dates/backfill"
    monkeypatch.setitem(app.dependency_overrides, client_payments.require_system_admin, lambda: object())
    client = TestClient(app)  # No app lifespan or database.
    assert client.post(path, params={"case_no": "SYNTHETIC-001"}).status_code == 404

    def unexpected_authentication():
        pytest.fail("A removed endpoint must not resolve an admin session")

    monkeypatch.setitem(app.dependency_overrides, client_payments.require_system_admin, unexpected_authentication)
    assert client.post(path).status_code == 404
