"""Verify the removed staff service-day photo routes are no longer mounted."""

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.nas_apps import line_app


@pytest.mark.parametrize(
    "suffix",
    ("/service-day-media/settings", "/service-day-media", "/service-day-logs/51/photos/23/download"),
)
def test_service_day_media_endpoints_are_removed(suffix: str) -> None:
    path = f"/api/v1/line/staff-self-service{suffix}"
    for application in (app, line_app()):
        response = TestClient(application).post(path, json={"line_id_token": "synthetic-token"})
        assert response.status_code == 404
