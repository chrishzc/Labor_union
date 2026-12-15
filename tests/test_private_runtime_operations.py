"""
File: test_private_runtime_operations.py
Description: 驗證 API-only runtime 的認證、傳輸與 Worker 無資料庫憑證契約。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies import internal_service_auth
from api.dependencies import private_operations as private_operation_dependencies
from api.dependencies import line_worker_operation
from api.dependencies.line_worker_operation import _heartbeat_from_caller
from api.schemas.base import BaseResponse
from api.schemas.private_operations import WorkerRuntimeIdentity
from api.schemas.runtime_health import PrivateRuntimeCheckView
from api.routes import private_operations
from infrastructure.http.private_operations_client import (
    PrivateOperationError,
    PrivateOperationsClient,
    discard_database_credentials,
)
import infrastructure.http.private_operations_client as private_operations_client
from infrastructure.runtime.monitor_state import InMemoryRuntimeMonitor
from subsystems.line.runtime_contracts import LineRuntimeMode, LineWorkerHeartbeat
from subsystems.line.runtime_monitoring import RuntimeHealthObservation, RuntimeHealthStatus
from subsystems.line.runtime_alert_application import (
    RuntimeHeartbeatApplication,
    RuntimeMonitoringApplication,
)
import subsystems.line.runtime_monitoring_application as runtime_monitoring_application


LOCAL_KEY = "local-test-key-that-is-longer-than-thirty-two-characters"
LOCAL_HEADERS = {
    "X-Internal-Service-Key": LOCAL_KEY,
    "X-Internal-Service-Name": "durable-job-worker",
}


def _runtime_identity(service_name: str = "durable-job-worker") -> dict[str, object]:
    return {
        "service_name": service_name,
        "instance_id": f"{service_name}:instance-1",
        "process_id": 321,
        "hostname": "worker-host",
        "started_at": datetime(2026, 8, 14, tzinfo=timezone.utc).isoformat(),
        "release_version": "test-release",
    }


def _client() -> TestClient:
    application = FastAPI()
    application.include_router(private_operations.router)
    return TestClient(application)


def test_private_endpoint_rejects_missing_key(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)

    response = _client().post("/internal/v1/runtime/check", json={})

    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "internal_service_authentication_failed"


def test_private_endpoint_accepts_local_service_key(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)

    response = _client().post(
        "/internal/v1/runtime/check",
        json={},
        headers={
            "X-Internal-Service-Key": LOCAL_KEY,
            "X-Internal-Service-Name": "test-worker",
        },
    )

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "ready", "service": "test-worker"}

    response_models = {
        route.path: route.response_model
        for route in private_operations.router.routes
        if getattr(route, "response_model", None) is not None
    }
    assert response_models["/internal/v1/runtime/check"] == BaseResponse[
        PrivateRuntimeCheckView
    ]


@pytest.mark.parametrize("environment", ["production", "development", None])
def test_private_endpoint_accepts_local_shared_key_across_environments(monkeypatch, environment) -> None:
    if environment is None:
        monkeypatch.delenv("APP_ENV", raising=False)
    else:
        monkeypatch.setenv("APP_ENV", environment)
    monkeypatch.delenv("INTERNAL_SERVICE_AUTH_MODE", raising=False)
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)

    response = _client().post(
        "/internal/v1/runtime/check",
        json={},
        headers={
            "X-Internal-Service-Key": LOCAL_KEY,
            "X-Internal-Service-Name": "test-worker",
        },
    )

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "ready", "service": "test-worker"}


@pytest.mark.parametrize("mode", ["nas_service_token", "google_oidc", "unsupported"])
def test_retired_or_unsupported_auth_mode_fails_closed(monkeypatch, mode) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("INTERNAL_SERVICE_AUTH_MODE", mode)
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)

    response = _client().post(
        "/internal/v1/runtime/check",
        json={},
        headers={"X-Internal-Service-Key": LOCAL_KEY},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "internal_service_authentication_unavailable"


@pytest.mark.parametrize("shared_key", ["", "too-short"])
def test_missing_or_short_shared_key_fails_closed(monkeypatch, shared_key) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("INTERNAL_SERVICE_AUTH_MODE", raising=False)
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", shared_key)

    response = _client().post(
        "/internal/v1/runtime/check",
        json={},
        headers={"X-Internal-Service-Key": shared_key or "x" * 32},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "internal_service_authentication_unavailable"


def test_durable_endpoint_delegates_one_complete_cycle(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)
    captured = {}

    def fake_cycle(worker_id, lease_seconds, retry_delay_seconds, runtime_identity, *, check_only):
        captured.update(
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            retry_delay_seconds=retry_delay_seconds,
            runtime_identity=runtime_identity,
            check_only=check_only,
        )
        return 1

    monkeypatch.setattr(private_operations, "run_durable_job_cycle", fake_cycle)
    response = _client().post(
        "/internal/v1/runtime/durable-jobs/run-once",
        json={
            "worker_id": "worker-1",
            "lease_seconds": 60,
            "retry_delay_seconds": 15,
            "runtime_identity": _runtime_identity(),
        },
        headers=LOCAL_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["data"]["processed"] == 1
    runtime = captured.pop("runtime_identity")
    assert captured == {
        "worker_id": "worker-1",
        "lease_seconds": 60,
        "retry_delay_seconds": 15,
        "check_only": False,
    }
    assert runtime.service_name == "durable-job-worker"
    assert runtime.process_id == 321
    assert runtime.hostname == "worker-host"


def test_completed_payroll_backfill_page_requires_durable_worker_and_dispatches_only_requested_page(monkeypatch) -> None:
    from subsystems.payroll.completed_backfill_jobs import CompletedBackfillJob, CompletedBackfillPage

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)
    sweep_id = UUID(int=467)
    calls = []

    def enqueue(sweep, *, after_case_no, through_case_no, page_size):
        calls.append((sweep, after_case_no, through_case_no, page_size))
        return CompletedBackfillPage(sweep, (CompletedBackfillJob("CASE-002", "job-2", False),), "CASE-002")

    monkeypatch.setattr(private_operations, "enqueue_completed_payroll_backfill_page", enqueue)
    client = _client()
    path = "/internal/v1/runtime/durable-jobs/completed-payroll-backfill-page"
    body = {
        "runtime_identity": _runtime_identity(), "sweep_id": str(sweep_id),
        "after_case_no": "CASE-001", "through_case_no": "CASE-030", "page_size": 1,
    }
    assert client.post(path, json=body, headers={**LOCAL_HEADERS, "X-Internal-Service-Name": "line-worker"}).status_code == 403
    assert client.post(path, json={**body, "runtime_identity": _runtime_identity("line-worker")}, headers=LOCAL_HEADERS).status_code == 403
    assert client.post(path, json={**body, "page_size": 101}, headers=LOCAL_HEADERS).status_code == 422
    assert not calls

    response = client.post(path, json=body, headers=LOCAL_HEADERS)
    assert response.status_code == 200
    assert calls == [(sweep_id, "CASE-001", "CASE-030", 1)]
    assert response.json()["data"] == {
        "sweep_id": str(sweep_id),
        "jobs": [{"case_no": "CASE-002", "job_id": "job-2", "replayed": False}],
        "next_after_case_no": "CASE-002",
    }


def test_durable_worker_cli_enqueues_one_backfill_page_without_running_cycle(monkeypatch, capsys) -> None:
    import json
    import sys

    from scripts import run_durable_job_worker

    sweep_id = str(UUID(int=467))
    path = "scripts/run_durable_job_worker.py"
    monkeypatch.setattr(sys, "argv", [
        path, "--completed-payroll-backfill-sweep", sweep_id,
        "--backfill-after-case-no", "CASE-001", "--backfill-through-case-no", "CASE-005",
        "--backfill-page-size", "2",
    ])
    events = []
    monkeypatch.setattr(run_durable_job_worker, "discard_database_credentials", lambda: events.append("discard"))

    class Client:
        def __init__(self, service_name):
            assert events == ["discard"]
            assert service_name == "durable-job-worker"

        def enqueue_completed_payroll_backfill(self, payload):
            assert payload.pop("runtime_identity")["service_name"] == "durable-job-worker"
            assert payload == {
                "sweep_id": sweep_id, "after_case_no": "CASE-001", "through_case_no": "CASE-005", "page_size": 2,
            }
            events.append("enqueue")
            return {"sweep_id": sweep_id, "jobs": [], "next_after_case_no": None}

    monkeypatch.setattr(run_durable_job_worker, "PrivateOperationsClient", Client)
    assert run_durable_job_worker.main() == 0
    assert events == ["discard", "enqueue"]
    assert json.loads(capsys.readouterr().out)["sweep_id"] == sweep_id


def test_durable_composition_delegates_heartbeat_to_typed_application_after_worker(monkeypatch) -> None:
    calls = []
    connection = SimpleNamespace(
        close=lambda: calls.append("close"),
    )

    class Repository:
        def __init__(self, active_connection):
            assert active_connection is connection

        def assert_durable_queue_schema(self):
            calls.append("schema")

    class Worker:
        def __init__(self, repository, transaction, _handlers, worker_id, lease_seconds, retry_delay, *, failure_log):
            assert callable(failure_log)
            assert isinstance(repository, Repository)
            assert transaction is connection
            assert (worker_id, lease_seconds, retry_delay) == ("worker-1", 60, 15)

        def recover_and_run_once(self):
            calls.append("worker-terminal-committed")
            return True

    class HeartbeatApplication:
        def record(self, runtime_identity, processed):
            calls.append(
                (
                    "heartbeat-application",
                    runtime_identity.service_name,
                    runtime_identity.process_id,
                    processed,
                )
            )

    identity = WorkerRuntimeIdentity.model_validate(_runtime_identity())
    monkeypatch.setattr(private_operation_dependencies, "get_connection", lambda: connection)
    monkeypatch.setattr(private_operation_dependencies, "BackgroundJobRepository", Repository)
    monkeypatch.setattr(private_operation_dependencies, "DurableJobWorker", Worker)
    monkeypatch.setattr(private_operation_dependencies, "default_job_handlers", lambda: {})
    # Keep the ordering test independent of the service-arrangement,
    # due-order discovery and storage configuration on this host.
    monkeypatch.setattr(private_operation_dependencies, "build_service_arrangement_automation",
        lambda _: SimpleNamespace(dispatch_pending=lambda: None))
    monkeypatch.setattr("subsystems.orders.service_start_lifecycle.ServiceStartLifecycleWorkflow",
        lambda *_: SimpleNamespace(advance_due=lambda _: None))
    monkeypatch.setattr(private_operation_dependencies, "MySqlDueOrderAutoCompletionRepository", lambda _: object())
    monkeypatch.setattr(private_operation_dependencies, "DurableJobCommandApplication", lambda *_: object())
    monkeypatch.setattr(private_operation_dependencies, "AutoCompletionJobDispatcher",
        lambda *_: SimpleNamespace(dispatch_due_orders=lambda _: calls.append("dispatch-due-orders")))

    def finalize_files(worker_id: str) -> int:
        assert worker_id == "worker-1"
        calls.append("file-finalizer-finished")
        return 0

    monkeypatch.setattr(private_operation_dependencies, "_finalize_new_nas_files", finalize_files)
    monkeypatch.setattr(
        private_operation_dependencies,
        "get_runtime_heartbeat_application",
        lambda: HeartbeatApplication(),
    )

    assert private_operation_dependencies.run_durable_job_cycle(
        "worker-1", 60, 15, identity, check_only=False
    ) == 1
    assert calls == [
        "schema",
        "dispatch-due-orders",
        "worker-terminal-committed",
        "file-finalizer-finished",
        ("heartbeat-application", "durable-job-worker", 321, 1),
        "close",
    ]


def test_runtime_heartbeat_only_lives_until_api_restart() -> None:
    memory = InMemoryRuntimeMonitor()
    application = RuntimeHeartbeatApplication(memory)
    application.record(WorkerRuntimeIdentity.model_validate(_runtime_identity()), 1)

    assert memory.latest_service_heartbeat("durable-job-worker") is not None
    assert InMemoryRuntimeMonitor().latest_service_heartbeat("durable-job-worker") is None


def test_endpoint_rejects_authenticated_service_for_another_operation(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)

    response = _client().post(
        "/internal/v1/runtime/durable-jobs/run-once",
        json={"worker_id": "worker-1", "runtime_identity": _runtime_identity("line-worker")},
        headers={
            "X-Internal-Service-Key": LOCAL_KEY,
            "X-Internal-Service-Name": "line-worker",
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "internal_service_operation_forbidden"


def test_incident_endpoint_delegates_one_complete_cycle(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)
    monkeypatch.setattr(private_operations, "run_incident_maintenance_cycle", lambda identity: 3)

    response = _client().post(
        "/internal/v1/runtime/incident-maintenance/run-once",
        json={
            "worker_id": "incident-1",
            "runtime_identity": _runtime_identity("incident-worker"),
        },
        headers={
            "X-Internal-Service-Key": LOCAL_KEY,
            "X-Internal-Service-Name": "incident-worker",
        },
    )

    assert response.status_code == 200
    assert response.json()["data"] == {
        "processed": 3,
        "operation": "incident_maintenance",
    }


def test_private_readiness_reports_critical_dependency_without_details(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)
    monkeypatch.setattr(
        private_operations,
        "inspect_runtime_readiness",
        lambda: (
            SimpleNamespace(
                check_name="database",
                status=SimpleNamespace(value="critical"),
                message="database unavailable",
            ),
        ),
    )

    response = _client().post(
        "/internal/v1/runtime/readiness",
        json={},
        headers=LOCAL_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["data"] == {
        "ready": False,
        "checks": [
            {
                "check_name": "database",
                "status": "critical",
                "message": "database unavailable",
            }
        ],
    }


def test_worker_and_monitor_entrypoints_do_not_import_mysql() -> None:
    project_root = Path(__file__).resolve().parents[1]
    entrypoints = (
        "scripts/run_durable_job_worker.py",
        "scripts/run_line_worker.py",
        "scripts/run_knowledge_worker.py",
        "scripts/run_incident_worker.py",
        "scripts/run_service_monitor.py",
    )
    for relative_path in entrypoints:
        source = (project_root / relative_path).read_text(encoding="utf-8")
        assert "infrastructure.mysql" not in source
        assert "get_connection" not in source


def test_private_client_never_places_key_in_url(monkeypatch) -> None:
    captured = {}

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"data": {"status": "ready"}}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs["headers"]
        return Response()

    monkeypatch.setattr("infrastructure.http.private_operations_client.requests.post", fake_post)
    client = PrivateOperationsClient(
        "test-worker",
        base_url="http://private-api",
        shared_key=LOCAL_KEY,
    )

    client.check()

    assert LOCAL_KEY not in captured["url"]
    assert captured["headers"]["X-Internal-Service-Key"] == LOCAL_KEY


def test_private_client_decodes_closed_react_admin_artifact_health(monkeypatch) -> None:
    digest = "a" * 64
    captured = {}

    def fake_get(url, **kwargs):
        captured.update(url=url, headers=kwargs["headers"])
        return _Response(200, {"data": {
            "active_selector": "current", "artifact_version": "react-admin-v1",
            "artifact_digest": digest, "manifest_digest": "b" * 64,
            "api_compatibility_revision": "api-v1", "root_marker_checked": True,
            "checked_asset_digest": "c" * 64, "healthy": True,
        }})

    monkeypatch.setattr("infrastructure.http.private_operations_client.requests.get", fake_get)
    client = PrivateOperationsClient("runtime-monitor", base_url="http://private-api", shared_key=LOCAL_KEY)

    attestation = client.react_admin_artifact_health()

    assert attestation.active_selector == "current"
    assert captured["url"].endswith("/internal/v1/runtime/react-admin/artifact-health")
    assert captured["headers"]["X-Internal-Service-Key"] == LOCAL_KEY


def test_private_client_loads_local_credential_without_overriding_process_values(
    monkeypatch, tmp_path
) -> None:
    environment_file = tmp_path / ".env"
    environment_file.write_text(
        "INTERNAL_SERVICE_SHARED_KEY=local-file-key-that-is-longer-than-thirty-two-characters\n"
        "DB_HOST=must-not-enter-worker.example\n"
        "DB_PASSWORD=must-not-enter-worker\n"
        "MYSQL_USER=must-not-enter-worker\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("INTERNAL_SERVICE_SHARED_KEY", raising=False)
    monkeypatch.delenv("DB_HOST", raising=False)
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    monkeypatch.delenv("MYSQL_USER", raising=False)
    monkeypatch.setattr(private_operations_client, "LOCAL_ENVIRONMENT_PATH", environment_file)

    loaded_client = PrivateOperationsClient("incident-worker")

    assert loaded_client._shared_key == "local-file-key-that-is-longer-than-thirty-two-characters"
    assert "DB_HOST" not in os.environ
    assert "DB_PASSWORD" not in os.environ
    assert "MYSQL_USER" not in os.environ
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)
    configured_client = PrivateOperationsClient("incident-worker")

    assert configured_client._shared_key == LOCAL_KEY


def test_private_client_honors_typed_non_retryable_503(monkeypatch) -> None:
    calls = []

    class Response:
        status_code = 503

        @staticmethod
        def json():
            return {"detail": {"code": "auth_unavailable", "retryable": False}}

    monkeypatch.setattr(
        "infrastructure.http.private_operations_client.requests.post",
        lambda *args, **kwargs: calls.append(args) or Response(),
    )
    client = PrivateOperationsClient(
        "durable-job-worker",
        base_url="http://private-api",
        shared_key=LOCAL_KEY,
        max_attempts=3,
        sleep=lambda _: None,
    )

    with pytest.raises(PrivateOperationError) as raised:
        client.check()

    assert raised.value.retryable is False
    assert len(calls) == 1


def test_private_client_retries_transient_failure_within_budget(monkeypatch) -> None:
    responses = [_Response(503, {"detail": {"retryable": True}}), _Response(200, {"data": {}})]
    delays = []
    monkeypatch.setattr(
        "infrastructure.http.private_operations_client.requests.post",
        lambda *args, **kwargs: responses.pop(0),
    )
    client = PrivateOperationsClient(
        "durable-job-worker",
        base_url="http://private-api",
        shared_key=LOCAL_KEY,
        max_attempts=2,
        sleep=delays.append,
        random_fraction=lambda: 0.5,
    )

    client.check()

    assert delays == [0.25]


def test_private_client_rejects_retired_nas_service_token_mode(monkeypatch) -> None:
    monkeypatch.setattr(
        "infrastructure.http.private_operations_client.requests.post",
        lambda *args, **kwargs: pytest.fail("must fail before request"),
    )
    client = PrivateOperationsClient(
        "durable-job-worker",
        base_url="https://private-api.example",
        shared_key=LOCAL_KEY,
        auth_mode="nas_service_token",
    )

    with pytest.raises(PrivateOperationError) as error:
        client.check()

    assert error.value.retryable is False
    assert error.value.code == "internal_service_authentication_unavailable"


class _Response:
    def __init__(self, status_code: int, body: dict[str, object]) -> None:
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


def test_worker_process_discards_inherited_database_credentials(monkeypatch) -> None:
    monkeypatch.setenv("DB_HOST", "private-db.example")
    monkeypatch.setenv("DB_PASSWORD", "must-not-remain-in-worker")
    monkeypatch.setenv("MYSQL_USER", "database-user")

    discard_database_credentials()

    assert "DB_HOST" not in os.environ
    assert "DB_PASSWORD" not in os.environ
    assert "MYSQL_USER" not in os.environ


def test_monitor_does_not_probe_api_internal_redis_or_storage() -> None:
    project_root = Path(__file__).resolve().parents[1]
    monitor_source = (project_root / "scripts/run_service_monitor.py").read_text(encoding="utf-8")
    api_source = (project_root / "api/dependencies/private_operations.py").read_text(encoding="utf-8")
    application_source = (
        project_root / "subsystems/line/runtime_monitoring_application.py"
    ).read_text(encoding="utf-8")

    assert "REDIS_URL" not in monitor_source
    assert "MEDIA_STORAGE_ROOT" not in monitor_source
    assert "REDIS_URL" not in api_source
    assert "MEDIA_STORAGE_ROOT" not in api_source
    assert "REDIS_URL" in application_source
    assert "MEDIA_STORAGE_ROOT" in application_source


def test_private_worker_and_monitor_use_api_process_memory_without_db_writes(monkeypatch) -> None:
    from subsystems.line.worker_runtime import CanonicalLineWorkerRuntime

    memory = InMemoryRuntimeMonitor()
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("INTERNAL_SERVICE_SHARED_KEY", LOCAL_KEY)
    monkeypatch.delenv("KNOWLEDGE_RETRIEVAL_RUNTIME_ENABLED", raising=False)
    monkeypatch.setattr(line_worker_operation, "runtime_monitor_state", memory)
    monkeypatch.setattr(line_worker_operation, "validate_line_worker_runtime",
                        lambda _: SimpleNamespace(worker_mode=LineRuntimeMode.CANONICAL))
    monkeypatch.setattr(line_worker_operation, "record_runtime_heartbeat", RuntimeHeartbeatApplication(memory).record)
    monkeypatch.setattr(
        line_worker_operation, "_canonical_runtime",
        lambda worker_id, identity: CanonicalLineWorkerRuntime(
            SimpleNamespace(run_once=lambda: 0), SimpleNamespace(run_once=lambda: 0),
            SimpleNamespace(wait=lambda _: None), lambda: None,
            lambda heartbeat: line_worker_operation._write_heartbeat(_heartbeat_from_caller(heartbeat, identity)),
            worker_id,
        ),
    )

    class ReadOnlyUnit:
        def __enter__(self):
            return self

        def __exit__(self, *_details):
            return False

        def commit(self):
            pytest.fail("monitoring cannot write a database transaction")

    def dependency_check(name):
        def build(now):
            return RuntimeHealthObservation(name, name, RuntimeHealthStatus.HEALTHY, name, {}, now)
        return build

    monkeypatch.setattr(runtime_monitoring_application, "_database_readiness_observation", lambda _, now: dependency_check("database")(now))
    monkeypatch.setattr(runtime_monitoring_application, "_redis_observation", dependency_check("redis"))
    monkeypatch.setattr(runtime_monitoring_application, "_media_storage_observation", dependency_check("media_storage"))
    runtime_reader = SimpleNamespace(latest_heartbeat=memory.latest_line_heartbeat, queue_counts=dict)
    monitor = RuntimeMonitoringApplication(ReadOnlyUnit, lambda _: runtime_reader, lambda _: object(), memory)
    monkeypatch.setattr(private_operation_dependencies, "_runtime_monitoring_application", lambda: monitor)
    client = _client()
    try:
        worker_result = client.post("/internal/v1/runtime/line/run-once", json={
            "worker_id": "synthetic-worker", "runtime_identity": _runtime_identity("line-worker"),
        }, headers={**LOCAL_HEADERS, "X-Internal-Service-Name": "line-worker"})
        monitor_result = client.post("/internal/v1/runtime/monitor/record-cycle", json={
            "runtime_identity": _runtime_identity("runtime-monitor"), "observations": [],
        }, headers={**LOCAL_HEADERS, "X-Internal-Service-Name": "runtime-monitor"})
    finally:
        client.close()

    assert worker_result.status_code == 200
    assert monitor_result.status_code == 200
    assert monitor_result.json()["data"]["observations_recorded"] == 7
    assert next(row for row in memory.list_status() if row.check_name == "line_worker").status == "healthy"
    assert memory.latest_service_heartbeat("runtime-monitor") is not None
    restarted_memory = InMemoryRuntimeMonitor()
    assert restarted_memory.latest_line_heartbeat() is None
    assert restarted_memory.list_status() == restarted_memory.list_events(10) == ()


def test_api_media_readiness_does_not_create_missing_storage(monkeypatch, tmp_path) -> None:
    missing_storage = tmp_path / "missing-media"
    monkeypatch.setenv("MEDIA_STORAGE_ROOT", str(missing_storage))

    observation = runtime_monitoring_application._media_storage_observation(
        datetime.now(timezone.utc)
    )

    assert observation.status.value == "critical"
    assert not missing_storage.exists()


def test_line_heartbeat_uses_authenticated_caller_process_identity() -> None:
    observed_at = datetime(2026, 8, 14, tzinfo=timezone.utc)
    api_process_heartbeat = LineWorkerHeartbeat(
        "line-worker:instance-1",
        999,
        "api-host",
        LineRuntimeMode.CANONICAL,
        "{}",
        observed_at,
        last_cycle_at=observed_at,
    )
    caller = WorkerRuntimeIdentity.model_validate(_runtime_identity("line-worker"))

    heartbeat = _heartbeat_from_caller(api_process_heartbeat, caller)

    assert heartbeat.process_id == 321
    assert heartbeat.host_name == "worker-host"
    assert heartbeat.worker_identity == "line-worker:instance-1"


@pytest.mark.parametrize(
    "module_name,prefix",
    (
        ("scripts.run_durable_job_worker", "DURABLE WORKER"),
        ("scripts.run_line_worker", "LINE WORKER"),
        ("scripts.run_knowledge_worker", "KNOWLEDGE WORKER"),
        ("scripts.run_incident_worker", "INCIDENT WORKER"),
        ("scripts.run_service_monitor", "MONITOR"),
    ),
)
def test_worker_once_returns_failure_for_retryable_error(monkeypatch, module_name, prefix) -> None:
    module = __import__(module_name, fromlist=["main"])
    monkeypatch.setattr(module, "_arguments" if hasattr(module, "_arguments") else "_parse_arguments", lambda: _OnceArguments())
    monkeypatch.setattr(module, "PrivateOperationsClient", _RetryableFailureClient)

    assert module.main() == 1


class _OnceArguments:
    once = True
    check = False
    completed_payroll_backfill_sweep = None
    worker_id = "worker-1"
    poll_seconds = 0
    lease_seconds = 60
    retry_delay_seconds = 15


class _RetryableFailureClient:
    def __init__(self, service_name: str) -> None:
        self.service_name = service_name

    def run_durable_cycle(self, payload):
        raise PrivateOperationError("temporary", retryable=True)

    def run_line_cycle(self, payload):
        raise PrivateOperationError("temporary", retryable=True)

    def run_knowledge_cycle(self, payload):
        raise PrivateOperationError("temporary", retryable=True)

    def run_incident_maintenance_cycle(self, payload):
        raise PrivateOperationError("temporary", retryable=True)

    def record_monitor_cycle(self, payload):
        raise PrivateOperationError("temporary", retryable=True)
