import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import matches


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("POST", "send-info-1", None),
        ("POST", "send-info-2", None),
        ("PUT", "reply", {"accepted": True}),
        ("POST", "send-resume", None),
    ],
)
def test_removed_matching_writers_return_404_without_authentication(
    method, suffix, body, monkeypatch,
):
    path = f"/api/v1/matches/1/{suffix}"
    monkeypatch.setitem(app.dependency_overrides, matches.require_system_admin, lambda: object())
    client = TestClient(app)  # No lifespan, database, or provider.
    assert client.request(method, path, json=body).status_code == 404

    def unexpected_authentication():
        pytest.fail("The removed route must not resolve an admin session")

    monkeypatch.setitem(app.dependency_overrides, matches.require_system_admin, unexpected_authentication)
    assert client.request(method, path, json=body).status_code == 404


@pytest.mark.parametrize(
    ("method", "operation"),
    [("POST", "information"), ("PUT", "willingness")],
)
def test_formal_matching_segment_operations_are_mounted_and_require_authentication(method, operation):
    template = f"/api/v1/orders/{{case_no}}/matching-plans/{{plan_id}}/segments/{{segment_id}}/{operation}"
    assert method.lower() in app.openapi()["paths"][template]
    path = f"/api/v1/orders/CASE-001/matching-plans/1/segments/1/{operation}"
    assert TestClient(app).request(method, path).status_code == 401
