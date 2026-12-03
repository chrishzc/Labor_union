from collections.abc import Iterable
from datetime import date, time
from types import TracebackType

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymysql.err import OperationalError

from api.dependencies.admin_auth import require_system_admin
from api.dependencies.order_auto_completion import (
    OrderAutoCompletionApplication,
    get_order_auto_completion_application,
)
from api.exception_handlers import CorrelationBoundaryMiddleware, install_typed_error_handlers
from api.routes.order_auto_completion import _mysql_http_error, _typed_http_error, router
from api.schemas.errors import GlobalTypedErrorResponseView
from infrastructure.mysql.order_auto_completion_repository import MySqlOrderAutoCompletionRepository
from shared_kernel.errors import ErrorCategory, FieldError, TypedError
from shared_kernel.identities import CorrelationId, ExpectedVersion
from shared_kernel.ports import UnitOfWork
from subsystems.orders.auto_completion_workflow import AutoCompleteOrderService


class _ReadCursor:
    def __init__(self, rows: Iterable[object]) -> None:
        self._rows = iter(rows)

    def __enter__(self) -> "_ReadCursor":
        return self

    def __exit__(
        self, _type: type[BaseException] | None, _error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        pass

    def execute(self, statement: str, parameters: tuple[object, ...]) -> None:
        assert statement.lstrip().startswith("SELECT")
        assert parameters[0] == "COMPLETION-QUERY"

    def fetchone(self) -> object:
        return next(self._rows)

    def fetchall(self) -> object:
        return next(self._rows)


class _ReadConnection:
    def __init__(self, rows: Iterable[object]) -> None:
        self._cursor = _ReadCursor(rows)

    def cursor(self) -> _ReadCursor:
        return self._cursor


def _reject_write_uow() -> UnitOfWork:
    raise AssertionError("GET service completion opened a write unit of work")


def _get_status(rows: Iterable[object]) -> httpx.Response:
    application = OrderAutoCompletionApplication(
        AutoCompleteOrderService(
            MySqlOrderAutoCompletionRepository(_ReadConnection(rows)), _reject_write_uow
        )
    )
    app = FastAPI()
    install_typed_error_handlers(app)
    app.add_middleware(CorrelationBoundaryMiddleware)
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: None
    app.dependency_overrides[get_order_auto_completion_application] = lambda: application
    with TestClient(app) as client:
        return client.get(
            "/api/v1/orders/COMPLETION-QUERY/service-completion",
            headers={"X-Correlation-ID": "completion-query-test"},
        )


def _command_order() -> dict[str, object]:
    return {
        "case_no": "COMPLETION-QUERY",
        "status": "訂單成立",
        "lifecycle_version": 5,
        "service_days": 20,
        "cancel_reason": None,
        "actual_start_date": date(2026, 11, 20),
        "actual_end_date": date(2026, 12, 16),
        "service_start_time": time(9),
        "service_end_time": time(13),
        "service_end_day_offset": 0,
    }


def test_completion_query_waits_for_formal_schedule_even_with_prefilled_dates() -> None:
    command_order = _command_order()
    order = {**command_order, "service_hours_per_day": 4}
    response = _get_status((
        {"lifecycle_version": 5}, command_order, [], None, None, order, [], None, None
    ))
    assert response.status_code == 200
    assert response.json()["data"] == {
        "case_no": "COMPLETION-QUERY",
        "current_status": "訂單成立",
        "state": "awaiting_schedule",
        "completion_instant": None,
        "blockers": ["auto_complete.effective_generation_missing"],
        "completion_date_sync_available": False,
        "current_actual_end_date": "2026-12-16",
        "formal_last_service_date": None,
        "expected_order_version": 5,
        "completion_date_sync_fingerprint": None,
        "background_job_failed": False,
    }


def test_completion_query_preserves_invalid_authoritative_facts_at_http_boundary() -> None:
    order = _command_order()
    order["service_end_time"] = None
    response = _get_status(({"lifecycle_version": 5}, order))
    assert response.status_code == 409
    error = GlobalTypedErrorResponseView.model_validate(response.json()).detail.error
    assert error.category == "domain_blocked"
    assert error.code == "auto_completion_authoritative_facts_invalid"
    assert error.domain_blockers == ["auto_complete.authoritative_facts_invalid"]
    assert "partially populated" not in response.text
    assert error.correlation_id == response.headers["X-Correlation-ID"] == "completion-query-test"


@pytest.mark.parametrize(
    "rows, status, category, code",
    [
        ((None,), 404, "not_found", "order_not_found"),
        (
            # The first version read can precede a concurrent lifecycle update.
            ({"lifecycle_version": 4}, _command_order(), [], None, None),
            409, "conflict", "order_version_conflict",
        ),
    ],
)
def test_completion_query_preserves_missing_order_and_read_conflict(
    rows: tuple[object, ...], status: int, category: str, code: str,
) -> None:
    response = _get_status(rows)
    assert response.status_code == status
    error = GlobalTypedErrorResponseView.model_validate(response.json()).detail.error
    assert (error.category, error.code, error.domain_blockers) == (category, code, [])


def test_auto_completion_mysql_contention_is_retryable_unavailable():
    response = _mysql_http_error(
        OperationalError(1213, "deadlock"),
        CorrelationId("g05-api-contention"),
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"


def test_auto_completion_conflict_maps_to_http_conflict():
    response = _typed_http_error(
        TypedError(
            ErrorCategory.CONFLICT,
            "order_version_conflict",
            "stale",
            CorrelationId("g05-api-conflict"),
            field_errors=(FieldError("expected_order_version", "stale", "重新讀取版本"),),
            current_version=ExpectedVersion(0),
        )
    )
    assert response.status_code == 409
    assert response.detail["error"]["current_version"] == 0
    assert response.detail["error"]["field_errors"] == [
        {"field": "expected_order_version", "code": "stale", "message": "重新讀取版本"},
    ]
