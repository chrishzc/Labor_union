"""File: test_staff_service_day_log_api.py
Description: 驗證月嫂寶寶日誌 API 已從應用程式移除。"""

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.nas_apps import line_app


@pytest.mark.parametrize("suffix", ("", "/preview", "/apply", "/options", "/51/query"))
def test_service_day_log_endpoints_are_removed(suffix: str) -> None:
    path = f"/api/v1/line/staff-self-service/service-day-logs{suffix}"
    for application in (app, line_app()):
        response = TestClient(application).post(path, json={"line_id_token": "synthetic-token"})
        assert response.status_code == 404
