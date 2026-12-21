from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import require_admin
from api.routes.order_terms import router
from subsystems.access.authentication_session import AdminPrincipal


PATH = "/api/v1/orders/shift-templates"
AFTERNOON = {"name": "下午班", "start_time": "13:00", "end_time": "17:00", "end_day_offset": 0}


def test_shared_template_crud_keeps_role_and_version_boundaries(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("CONTROLLED_FILE_STORAGE_ROOT", str(tmp_path))
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.get(PATH).status_code == 401
        principal = AdminPrincipal(2, "worker", "承辦", "line_agent")
        app.dependency_overrides[require_admin] = lambda: principal
        assert client.get(PATH).json()["data"] == {
            "can_manage": False, "version": 0, "templates": [],
        }
        assert client.put(PATH, json={"expected_version": 0, "templates": [AFTERNOON]}).status_code == 403
        assert not list(tmp_path.iterdir())

        principal = AdminPrincipal(3, "manager", "管理員", "system_admin")
        created = client.put(PATH, json={"expected_version": 0, "templates": [AFTERNOON]})
        assert created.status_code == 200, created.text
        assert created.json()["data"] == {"version": 1, "templates": [AFTERNOON], "can_manage": True}
        assert client.put(PATH, json={"expected_version": 0, "templates": []}).status_code == 409

        invalid = {**AFTERNOON, "start_time": "18:00"}
        assert client.put(PATH, json={"expected_version": 1, "templates": [invalid]}).status_code == 422
        assert client.put(PATH, json={"expected_version": 1, "templates": [AFTERNOON, AFTERNOON]}).status_code == 422

        overnight = {"name": "晚班", "start_time": "22:00", "end_time": "02:00", "end_day_offset": 1}
        edited = client.put(PATH, json={"expected_version": 1, "templates": [overnight]})
        assert edited.json()["data"]["templates"] == [overnight]

        principal = AdminPrincipal(4, "staff2", "第二位承辦", "line_viewer")
        assert client.get(PATH).json()["data"] == {
            "can_manage": False, "version": 2, "templates": [overnight],
        }

        principal = AdminPrincipal(3, "manager", "管理員", "system_admin")
        deleted = client.put(PATH, json={"expected_version": 2, "templates": []})
        assert deleted.json()["data"] == {"version": 3, "templates": [], "can_manage": True}


def test_corrupt_settings_never_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("CONTROLLED_FILE_STORAGE_ROOT", str(tmp_path))
    path = tmp_path / ".shared-shift-templates.json"
    path.write_text('{"version":1,"templates":[{"name":"broken"}]}', encoding="utf-8")
    original = path.read_bytes()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(3, "manager", "管理員", "system_admin")
    with TestClient(app) as client:
        assert client.get(PATH).status_code == 503
        assert client.put(PATH, json={"expected_version": 1, "templates": [AFTERNOON]}).status_code == 503
    assert path.read_bytes() == original
