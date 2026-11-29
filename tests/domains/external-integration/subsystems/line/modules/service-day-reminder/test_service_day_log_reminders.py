"""Keep retired service-day reminders from reaching the LINE provider."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import require_customer_service_handler, require_line_order_group_reader
from api.routes import line_order_groups
from domains.line.identities import LineDeliveryTaskId
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.line.delivery_contracts import CancelLineDeliveryTaskCommand
from subsystems.line.service_day_log_reminders import SOURCE_TYPE, service_day_log_reminder_delivery_is_current


@pytest.mark.parametrize(
    ("source_type", "correlation"),
    (
        (SOURCE_TYPE, "service-day-log-reminder:8:2032-05-04:2032-05-07:3"),
        ("case_staff_assignment", "line-notification:scheduling-service-day-checkpoint-outbox:91"),
    ),
    ids=("manual", "automatic"),
)
def test_provider_gate_cancels_historical_service_day_reminders(source_type: str, correlation: str) -> None:
    task = SimpleNamespace(
        task_id=LineDeliveryTaskId(1),
        request=SimpleNamespace(source_aggregate_type=source_type, correlation_id=CorrelationId(correlation)),
    )
    unit = Mock()

    assert service_day_log_reminder_delivery_is_current(unit, task) is False
    unit.delivery_tasks.cancel.assert_called_once_with(
        CancelLineDeliveryTaskCommand(
            task.task_id,
            ActorContext("line-service-day-log-reminder"),
            IdempotencyKey("service-day-log-reminder-stale:1"),
            task.request.correlation_id,
        )
    )
    unit.commit.assert_called_once_with()


def test_provider_gate_leaves_other_line_tasks_available() -> None:
    task = SimpleNamespace(
        task_id=LineDeliveryTaskId(2),
        request=SimpleNamespace(
            source_aggregate_type="case_staff_assignment",
            correlation_id=CorrelationId("line-notification:some-other-notification:92"),
        ),
    )
    unit = Mock()

    assert service_day_log_reminder_delivery_is_current(unit, task) is True
    unit.delivery_tasks.cancel.assert_not_called()
    unit.commit.assert_not_called()


def test_retired_admin_reminder_routes_still_require_permission() -> None:
    app = FastAPI()
    app.include_router(line_order_groups.router)

    def denied():
        raise HTTPException(status_code=403, detail="forbidden")

    app.dependency_overrides[require_customer_service_handler] = denied
    app.dependency_overrides[require_line_order_group_reader] = denied
    client = TestClient(app)
    base = "/api/v1/line/order-groups/log-reminders"
    body = {
        "case_no": "CASE-1",
        "staff_id": 8,
        "missing_from": "2032-05-04",
        "missing_through": "2032-05-07",
        "idempotency_key": "click",
    }
    assert client.get(base).status_code == 403
    assert client.post(f"{base}/send", json=body).status_code == 403

    app.dependency_overrides[require_customer_service_handler] = lambda: object()
    app.dependency_overrides[require_line_order_group_reader] = lambda: object()
    for response in (client.get(base), client.post(f"{base}/send", json=body)):
        assert response.status_code == 410
        assert response.json()["detail"]["error"]["code"] == "service_day_log_reminder_retired"

    assert client.post(f"{base}/send", json={**body, "recipient": "synthetic-group"}).status_code == 422
