from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.middleware.performance import ApiPerformanceMiddleware
from shared_kernel.performance_snapshot import InMemoryApiPerformanceRecorder


def test_timing_headers_are_ephemeral_and_do_not_write_slow_request_output(capsys):
    application = FastAPI()
    application.add_middleware(ApiPerformanceMiddleware)

    @application.get("/summary")
    def query_summary():
        return {"status": "ok"}

    response = TestClient(application).get("/summary")

    assert response.status_code == 200
    assert response.headers["server-timing"].startswith("application;dur=")
    assert float(response.headers["x-response-time-ms"]) >= 0
    assert capsys.readouterr().out == ""


def test_mutating_response_remains_non_cacheable():
    application = FastAPI()
    application.add_middleware(ApiPerformanceMiddleware)

    @application.post("/apply")
    def apply_change():
        return {"status": "accepted"}

    response = TestClient(application).post("/apply")

    assert response.headers["cache-control"] == "no-store"


def test_normal_rejected_and_unhandled_requests_share_the_process_memory_recorder(monkeypatch):
    recorder = InMemoryApiPerformanceRecorder()
    monkeypatch.setattr("api.middleware.performance.api_performance_snapshot", recorder)
    application = FastAPI()
    application.add_middleware(ApiPerformanceMiddleware)

    @application.get("/ok")
    def successful():
        return {"status": "ok"}

    @application.get("/broken")
    def unhandled_failure():
        raise RuntimeError("fixture")

    client = TestClient(application, raise_server_exceptions=False)
    assert [client.get(path).status_code for path in ("/ok", "/missing", "/broken")] == [200, 404, 500]
    snapshot = recorder.snapshot()
    assert snapshot.request_count == 3
    assert snapshot.recent_error_count == 2
    assert snapshot.maximum_response_time_ms is not None
    fresh_snapshot = InMemoryApiPerformanceRecorder().snapshot()
    assert fresh_snapshot.request_count == fresh_snapshot.recent_error_count == 0
