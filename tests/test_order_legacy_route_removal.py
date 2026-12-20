import pytest
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import require_system_admin
from api.main import app


RETIRED_ROUTES = [
    ("GET", "/api/v1/orders", "/api/v1/orders"),
    (
        "PUT",
        "/api/v1/orders/{case_no}/full-details",
        "/api/v1/orders/CASE-001/full-details",
    ),
    *[
        (method, f"/api/v1/orders/{{case_no}}/{suffix}", f"/api/v1/orders/CASE-001/{example}")
        for method, suffix, example in [
            ("PUT", "status", "status"),
            ("POST", "cancel", "cancel"),
            ("POST", "actual-start/reconfirm", "actual-start/reconfirm"),
            ("POST", "holds", "holds"),
            ("POST", "holds/{hold_key}/release", "holds/HOLD-001/release"),
            ("POST", "lifecycle-corrections", "lifecycle-corrections"),
            ("POST", "assignment-synchronization/preview", "assignment-synchronization/preview"),
            ("POST", "assignment-synchronization/apply", "assignment-synchronization/apply"),
        ]
    ],
]


@pytest.mark.parametrize(("method", "_path_template", "request_path"), RETIRED_ROUTES)
def test_retired_order_routes_are_not_mounted(method, _path_template, request_path, monkeypatch):
    # Do not start app lifespan: no database or runtime jobs are needed.
    monkeypatch.setitem(app.dependency_overrides, require_system_admin, lambda: object())
    body = {"status": "訂單取消"} if request_path.endswith("/status") else None
    response = TestClient(app).request(method, request_path, json=body)
    assert response.status_code == 404


@pytest.mark.parametrize(("method", "path_template", "_request_path"), RETIRED_ROUTES)
def test_retired_order_routes_are_not_in_openapi(method, path_template, _request_path):
    assert method.lower() not in app.openapi()["paths"].get(path_template, {})


@pytest.mark.parametrize(
    ("method", "path_template", "request_path", "body"),
    [
        ("GET", "/api/v1/orders/summaries", "/api/v1/orders/summaries", None),
        (
            "POST",
            "/api/v1/orders/{case_no}/client-name/preview",
            "/api/v1/orders/CASE-001/client-name/preview",
            {"client_name": "Example"},
        ),
        (
            "POST",
            "/api/v1/orders/{case_no}/client-name/apply",
            "/api/v1/orders/CASE-001/client-name/apply",
            {"client_name": "Example", "preview_fingerprint": "a" * 64},
        ),
    ],
)
def test_active_order_replacements_remain_mounted_and_require_authentication(
    method, path_template, request_path, body,
):
    response = TestClient(app).request(method, request_path, json=body)
    assert response.status_code == 401
    assert method.lower() in app.openapi()["paths"][path_template]
