from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.exception_handlers import CorrelationBoundaryMiddleware, install_typed_error_handlers
from infrastructure.runtime import failure_log
from infrastructure.runtime.failure_log import RuntimeFailureLog, RuntimeFailureSource


def test_host_log_rotates_within_capacity_and_only_keeps_safe_failure_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_RELEASE_VERSION", "test-release")
    base = tmp_path / "runtime-failures.log"
    log = RuntimeFailureLog(base, max_bytes=320, backup_count=2)
    try:
        log.record(RuntimeFailureSource.LINE_WEBHOOK, "first_error", 1)
        for row_id in range(2, 20):
            log.record(RuntimeFailureSource.LINE_DELIVERY, "line_provider_exception", row_id)
        log.record(RuntimeFailureSource.LINE_WEBHOOK, "https://example.invalid/file?token=do-not-save", 20)
        log.record(RuntimeFailureSource.DURABLE_JOB, "safe_code", "https://example.invalid/do-not-save")
    finally:
        log.close()

    files = sorted(tmp_path.iterdir())
    assert [file.name for file in files] == [base.name, f"{base.name}.1", f"{base.name}.2"]
    assert all(file.stat().st_size <= 320 for file in files)
    combined = "\n".join(file.read_text(encoding="ascii") for file in files)
    assert "service=line-delivery release=test-release error_code=line_provider_exception job_id=19" in combined
    assert "error_code=invalid_error_code job_id=20" in combined
    assert "first_error" not in combined
    assert "example.invalid" not in combined and "do-not-save" not in combined


def test_unhandled_request_logs_generated_identity_and_code_without_request_or_exception(tmp_path: Path, monkeypatch):
    base = tmp_path / "runtime-failures.log"
    log = RuntimeFailureLog(base, max_bytes=2048, backup_count=1)
    monkeypatch.setattr("api.exception_handlers.typed_errors.record_runtime_failure", log.record)
    application = FastAPI()
    application.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(application)

    @application.post("/api/v1/example")
    def fail():
        raise RuntimeError("provider body with private-token")

    try:
        response = TestClient(application, raise_server_exceptions=False).post(
            "/api/v1/example?token=private-link-token", content="synthetic-webhook-body",
        )
    finally:
        log.close()

    assert response.status_code == 500
    text = base.read_text(encoding="ascii")
    assert "error_code=internal_error" in text
    assert f"job_id={response.headers['x-correlation-id']}" in text.replace("-", "")
    assert "private-token" not in text and "synthetic-webhook-body" not in text and "private-link-token" not in text


def test_runtime_log_uses_configured_directory_and_keeps_default(tmp_path, monkeypatch):
    monkeypatch.setattr(failure_log, "FAILURE_LOG_ROOT", tmp_path / "legacy")
    configured = tmp_path / "native"
    for override, expected in ((str(configured), configured), ("", tmp_path / "legacy")):
        monkeypatch.setenv("UNION_RUNTIME_FAILURE_LOG_DIR", override)
        failure_log._failure_log.cache_clear()
        try:
            failure_log.record_runtime_failure(RuntimeFailureSource.API, "io_error", 1)
            assert "error_code=io_error" in (expected / failure_log.FAILURE_LOG_NAME).read_text(encoding="ascii")
        finally:
            failure_log._failure_log().close()
            failure_log._failure_log.cache_clear()
