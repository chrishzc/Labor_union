"""FastAPI lifespan must never hide independently supervised workers."""

from __future__ import annotations

import inspect
import logging
from contextlib import nullcontext

import pytest
from fastapi.testclient import TestClient

from api import main


@pytest.mark.parametrize(
    ("failures", "nas_calls"),
    [
        ((), ["connect", "initialize", "close"]),
        (("connect",), ["connect"]),
        (("initialize",), ["connect", "initialize", "close"]),
        (("close",), ["connect", "initialize", "close"]),
        (("initialize", "close"), ["connect", "initialize", "close"]),
    ],
    ids=["healthy", "connect", "initialize", "close", "initialize-and-close"],
)
def test_api_lifespan_keeps_health_live_and_reports_nas_startup_phase(
    monkeypatch, caplog, failures, nas_calls,
) -> None:
    from api.dependencies import knowledge_retrieval, registration_runtime
    from infrastructure.mysql import mysql_adapter, nas_mutations

    calls: list[str] = []

    def stage(phase):
        calls.append(phase)
        if phase in failures:
            raise OSError("synthetic startup exception detail")

    class Connection:
        def close(self):
            stage("close")

    connection = Connection()

    def connect():
        stage("connect")
        return connection

    def initialize(open_connection):
        assert open_connection is connection
        stage("initialize")

    monkeypatch.setattr(mysql_adapter, "get_connection", connect)
    monkeypatch.setattr(nas_mutations, "ensure_nas_procedures", initialize)
    monkeypatch.setattr(mysql_adapter, "close_connection_pools", lambda: calls.append("pools_closed"))
    monkeypatch.setattr(registration_runtime, "registration_maintenance_runtime", nullcontext)
    monkeypatch.setattr(knowledge_retrieval, "ensure_builtin_knowledge_catalog", lambda: calls.append("knowledge_seed"))
    monkeypatch.setattr(main, "ensure_development_line_configuration", lambda: calls.append("line_seed"))
    monkeypatch.setattr(main, "line_webhook_runtime_mode", lambda: calls.append("validated"))

    caplog.set_level(logging.WARNING, logger="uvicorn.error")
    with TestClient(main.app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["data"] == {"status": "healthy", "service": "Labor Union API"}
        calls.append("running")

    assert calls == [*nas_calls, "knowledge_seed", "line_seed", "validated", "running", "pools_closed"]
    records = [
        record.getMessage() for record in caplog.records
        if record.name == "uvicorn.error" and record.levelno >= logging.WARNING
    ]
    assert records == [f"NAS procedure startup failed phase={phase} error_type=OSError" for phase in failures]


def test_api_main_has_no_embedded_worker_startup() -> None:
    source = inspect.getsource(main)

    assert "start_architecture_outbox_worker" not in source
    assert "start_security_audit_retention_worker" not in source


@pytest.mark.parametrize("environment", ["production", "development"])
def test_startup_backfills_five_baseline_line_configs_in_all_environments(monkeypatch, environment) -> None:
    from api.dependencies.admin_auth import ensure_development_line_configuration
    from domains.line.configuration import LineConfigurationKind
    from subsystems.line import configuration_application

    captured: dict[str, object] = {}

    class StubApplication:
        def __init__(self, _unit_of_work_factory) -> None:
            pass

        def bootstrap_missing(self, definitions, actor, *, reason, correlation_id) -> dict[object, int]:
            captured["definitions"] = definitions
            captured["actor"] = actor
            captured["reason"] = reason
            captured["correlation_id"] = correlation_id
            return {}

    monkeypatch.setenv("APP_ENV", environment)
    monkeypatch.setattr(configuration_application, "LineConfigurationApplication", StubApplication)

    ensure_development_line_configuration()

    assert set(captured["definitions"]) == {
        LineConfigurationKind.MESSAGE_TEMPLATES,
        LineConfigurationKind.MESSAGE_SCHEDULES,
        LineConfigurationKind.RICH_MENUS,
        LineConfigurationKind.LIFF,
        LineConfigurationKind.NOTIFICATION_RULES,
    }


@pytest.mark.parametrize("environment", ["production", "development"])
def test_startup_syncs_repo_rich_menu_in_all_environments(monkeypatch, environment) -> None:
    from api.dependencies.admin_auth import ensure_development_line_configuration
    from domains.line.configuration import LineConfigurationKind
    from subsystems.line import configuration_application

    captured: dict[str, object] = {}

    class StubApplication:
        def __init__(self, _unit_of_work_factory) -> None:
            pass

        def bootstrap_missing(self, definitions, actor, *, reason, correlation_id) -> dict[object, int]:
            captured["bootstrapped"] = set(definitions)
            return {}

        def sync_rich_menu_from_definition(self, definition, actor, *, reason, correlation_id):
            captured["synced_definition"] = definition
            captured["sync_actor"] = actor
            captured["sync_reason"] = reason
            captured["sync_correlation_id"] = correlation_id
            return None

    monkeypatch.setenv("APP_ENV", environment)
    monkeypatch.setattr(configuration_application, "LineConfigurationApplication", StubApplication)

    ensure_development_line_configuration()

    assert LineConfigurationKind.RICH_MENUS in captured["bootstrapped"]
    customer_menu = next(
        menu for menu in captured["synced_definition"]["menus"] if menu["id"] == "customer_menu"
    )
    assert [button["label"] for button in customer_menu["buttons"]] == ["案件資訊", "常見問題"]
