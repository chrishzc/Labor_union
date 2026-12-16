"""Write only the operational failure fields allowed in host diagnostics."""

from __future__ import annotations

import logging
import os
import re
from enum import StrEnum
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock
from time import gmtime
from uuid import UUID

FAILURE_LOG_ROOT = Path(__file__).resolve().parents[2] / "logs" / "runtime-failures"
FAILURE_LOG_NAME = "runtime-failures.log"
_SEGMENT_MAX_BYTES = 2 * 1024 * 1024
_BACKUP_COUNT = 4
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
FAILURE_LOG_FILE_LOCK = Lock()


class RuntimeFailureSource(StrEnum):
    API = "api"
    DURABLE_JOB = "durable-job"
    LINE_DELIVERY = "line-delivery"
    LINE_WEBHOOK = "line-webhook"


class RuntimeFailureLog:
    def __init__(self, path: Path, *, max_bytes: int, backup_count: int) -> None:
        if path.parent.resolve() != path.parent or any(
            candidate.is_symlink() or candidate.resolve() != candidate
            for candidate in (path, *(path.with_name(f"{path.name}.{index}") for index in range(1, backup_count + 1)))
        ):
            raise OSError("runtime failure log path leaves its owned root")
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handler = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backup_count, encoding="ascii", delay=True)
        formatter = logging.Formatter("%(asctime)sZ %(message)s", "%Y-%m-%dT%H:%M:%S")
        formatter.converter = gmtime
        self._handler.setFormatter(formatter)
        configured_release = os.getenv("APP_RELEASE_VERSION", "").strip()
        self._release = configured_release if _TOKEN.fullmatch(configured_release) else "unknown"

    def record(self, source: RuntimeFailureSource, error_code: str, job_id: int | str | UUID) -> None:
        identity = _job_identity(job_id)
        if identity is None:
            return
        code = error_code if _TOKEN.fullmatch(error_code) else "invalid_error_code"
        line = f"service={source.value} release={self._release} error_code={code} job_id={identity}"
        record = logging.LogRecord("labor_union.runtime.failure", logging.ERROR, "", 0, line, (), None)
        self._handler.handle(record)

    def close(self) -> None:
        self._handler.close()


def _job_identity(job_id: int | str | UUID) -> str | None:
    if isinstance(job_id, int) and not isinstance(job_id, bool):
        return str(job_id) if 0 < job_id < 2**64 else None
    try:
        return str(job_id if isinstance(job_id, UUID) else UUID(str(job_id)))
    except ValueError:
        return None


@lru_cache(maxsize=1)
def _failure_log() -> RuntimeFailureLog:
    configured_root = os.getenv("UNION_RUNTIME_FAILURE_LOG_DIR", "").strip()
    root = Path(configured_root) if configured_root else FAILURE_LOG_ROOT
    if not root.is_absolute():
        raise OSError("runtime failure log directory must be absolute")
    return RuntimeFailureLog(root / FAILURE_LOG_NAME, max_bytes=_SEGMENT_MAX_BYTES, backup_count=_BACKUP_COUNT)


def record_runtime_failure(source: RuntimeFailureSource, error_code: str, job_id: int | str | UUID) -> None:
    try:
        with FAILURE_LOG_FILE_LOCK:
            _failure_log().record(source, error_code, job_id)
    except OSError:
        logging.getLogger(__name__).error("Runtime failure log unavailable")


class _SuppressAsgiTraceback(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.exc_info and record.msg == "Exception in ASGI application\n")


def suppress_unsafe_asgi_logs() -> None:
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logger = logging.getLogger("uvicorn.error")
    if not any(isinstance(item, _SuppressAsgiTraceback) for item in logger.filters):
        logger.addFilter(_SuppressAsgiTraceback())
