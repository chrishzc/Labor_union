from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from subsystems.orders.detail_query import (
    OrderDetailContractError,
    OrderDetailNotFoundError,
    OrderDetailQueryService,
)


def _row() -> dict[str, object]:
    return {
        "case_no": "CASE-1", "client_id": 1, "staff_id": None,
        "client_name": "Client", "staff_name": None, "order_status": "服務中",
        "identity_status": "一般市民", "cancel_reason": None, "line_group_id": None,
        "contract_identity": None, "actual_start_date": None, "actual_end_date": None,
        "deposit_date": date(2026, 1, 1), "start_date": date(2026, 1, 5),
        "end_date": date(2026, 1, 24), "service_days": 20,
        "service_hours_per_day": 8, "deposit_service_days": None,
        "floor_fee": Decimal("1200"), "custom_rest_dates": "[\"2026-01-10\"]",
    }


def _service(row: object) -> OrderDetailQueryService:
    return OrderDetailQueryService(
        SimpleNamespace(fetch_by_case_no=lambda _case_no: row)
    )


def test_query_returns_only_declared_complete_detail_fields() -> None:
    detail = _service(_row()).query("CASE-1")

    assert detail.case_no == "CASE-1"
    assert detail.floor_fee == 1200
    assert detail.start_date == date(2026, 1, 5)


def test_query_rejects_undeclared_repository_field() -> None:
    row = _row()
    row["unexpected"] = "not allowed"

    with pytest.raises(OrderDetailContractError, match="fields"):
        _service(row).query("CASE-1")


def test_query_rejects_noncanonical_date_type() -> None:
    row = _row()
    row["start_date"] = "2026-01-05"

    with pytest.raises(OrderDetailContractError, match="start_date"):
        _service(row).query("CASE-1")


def test_query_reports_missing_selected_case() -> None:
    with pytest.raises(OrderDetailNotFoundError):
        _service(None).query("CASE-1")


def test_query_preserves_legacy_order_with_unknown_identity_status() -> None:
    row = _row()
    row["identity_status"] = None

    detail = _service(row).query("CASE-1")

    assert detail.identity_status is None


def test_query_rejects_blank_case_number_before_repository_call() -> None:
    with pytest.raises(ValueError):
        _service(_row()).query(" ")


def test_order_detail_projects_only_ordered_service_volume_not_finance_rates() -> None:
    from api.schemas.order_detail import OrderDetailView
    from domains.orders.service_day_quota import ServiceDayQuota

    row = _row() | {"service_days": 44, "service_hours_per_day": 13,
                   "service_day_quotas": (ServiceDayQuota(24, Decimal(13)), ServiceDayQuota(20, Decimal(8)))}
    result = _service(row).query("CASE-1")
    response = OrderDetailView.model_validate(result, from_attributes=True).model_dump(mode="json")
    assert response["service_day_quotas"] == [
        {"service_days": 24, "daily_hours": "13"},
        {"service_days": 20, "daily_hours": "8"},
    ]


def test_legacy_order_detail_omits_optional_service_quotas() -> None:
    from api.schemas.order_detail import OrderDetailView

    response = OrderDetailView.model_validate(_service(_row()).query("CASE-1"), from_attributes=True).model_dump(mode="json")
    assert "service_day_quotas" not in response


@pytest.mark.parametrize("quotas", [None, ((24, 13), (20, 8)), ((20, 8), (24, 13))])
def test_selected_order_get_returns_legacy_or_ordered_volume_contract(quotas) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.dependencies.order_detail import OrderDetailApplication
    from api.routes import orders
    from domains.orders.service_day_quota import ServiceDayQuota

    row = _row()
    if quotas:
        row.update(service_days=44, service_hours_per_day=quotas[0][1],
                   service_day_quotas=tuple(ServiceDayQuota(days, Decimal(hours)) for days, hours in quotas))
    app = FastAPI()
    app.include_router(orders.router)
    app.dependency_overrides[orders.require_system_admin] = lambda: object()
    app.dependency_overrides[orders.get_order_detail_application] = lambda: OrderDetailApplication(_service(row))
    with TestClient(app) as client:
        response = client.get("/api/v1/orders/CASE-1")
    assert response.status_code == 200
    body = response.json()["data"]
    if quotas:
        assert body["service_day_quotas"] == [
            {"service_days": days, "daily_hours": str(hours)} for days, hours in quotas
        ]
    else:
        assert "service_day_quotas" not in body
