"""Incomplete persisted Orders terms must not break client registry detail reads."""

from datetime import date
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.order_terms import OrderTermsApplication
from api.routes import client_registry, order_terms
from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
from infrastructure.mysql.order_terms_read_model import load_registry_terms_facts
from subsystems.case_import.beclass_correction_workflow import BeClassBirthCountCorrectionMode


class _OrderCursor:
    def __init__(self, row):
        self.row = row
        self.current = None

    def execute(self, sql, parameters):
        assert sql.startswith("SELECT ")
        assert parameters == (self.row["case_no"],)
        if "FROM orders o " in sql:
            self.current = self.row
        elif "FROM scheduling_aggregates " in sql:
            self.current = None
        elif "FROM client_finance_accounts " in sql:
            self.current = self.row.get("finance_account")
        elif "FROM payroll_case_accounts " in sql:
            self.current = self.row.get("payroll_account")
        elif "FROM order_terms_change_events " in sql:
            self.current = self.row.get("historical_terms_accounting")
        else:
            raise AssertionError("registry must not read mutation impact facts")

    def fetchone(self):
        return self.current


@pytest.fixture
def order_row():
    return {
        "case_no": "TERMS-NULL-TEST",
        "lifecycle_version": 0,
        "start_date": date(2026, 10, 1),
        "actual_start_date": None,
        "status": "訂單成立",
        "service_days": 5,
        "service_hours_per_day": 8,
        "floor_fee": 0,
        "service_start_time": None,
        "service_end_time": None,
        "service_end_day_offset": None,
        "requires_cooking": False,
        "service_data_locked": False,
        "client_identity_status": "一般市民",
    }


@pytest.fixture
def registry_client(order_row):
    case_no = order_row["case_no"]
    detail = SimpleNamespace(
        case_no=case_no,
        import_field_issues=(),
        order_dates=None,
        service_type=None,
        identity_change_available=False,
        client=SimpleNamespace(client_id=1, version=0, values={"name": "測試客戶"}),
        beclass=SimpleNamespace(
            status="unbound", record_id=None, source_kind=None, version=None, values=None,
            birth_count_correction_mode=BeClassBirthCountCorrectionMode.STANDARD,
        ),
        order_information=SimpleNamespace(status="unbound", values=None, field_issues={}),
        finance=SimpleNamespace(status="not_ready", code="client_finance_bootstrap_required", values=None),
    )

    def load_for_registry(requested_case_no):
        return load_registry_terms_facts(_OrderCursor(order_row), requested_case_no)

    terms = OrderTermsApplication(
        connection=None,
        repository=SimpleNamespace(load_for_registry=load_for_registry),
        workflow=None,
    )
    app = FastAPI()
    app.include_router(client_registry.router)
    app.dependency_overrides[client_registry.require_registry_reader] = lambda: None
    def query_registry_detail(requested_case_no, *, include_refund_account):
        assert requested_case_no == case_no
        assert isinstance(include_refund_account, bool)
        return detail

    app.dependency_overrides[client_registry.get_client_registry_query_application] = (
        lambda: SimpleNamespace(query=query_registry_detail)
    )
    app.dependency_overrides[client_registry.get_order_terms_application] = lambda: terms
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize(
    "missing_field", ["start_date", "service_days", "service_hours_per_day", "floor_fee"],
)
def test_missing_required_terms_preserve_client_detail(registry_client, order_row, missing_field):
    order_row[missing_field] = None

    response = registry_client.get(f"/api/v1/admin/registries/clients/{order_row['case_no']}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["client"]["values"]["name"] == "測試客戶"
    assert payload["data"]["order_terms"] == {
        "status": "not_ready",
        "code": f"order_terms_{missing_field}_required",
        "data": None,
        "field_capabilities": {},
    }
    assert order_row[missing_field] is None


def test_complete_terms_preserve_zero_fee_false_cooking_and_empty_time(registry_client, order_row):
    response = registry_client.get(f"/api/v1/admin/registries/clients/{order_row['case_no']}")

    assert response.status_code == 200
    section = response.json()["data"]["order_terms"]
    assert section["status"] == "ready"
    assert section["code"] is None
    terms = section["data"]["terms"]
    assert terms["service_days"] == 5
    assert terms["floor_fee_ntd"] == 0
    assert terms["requires_cooking"] is False
    assert terms["service_time"] == {
        "start_time": None, "end_time": None, "end_day_offset": None,
    }


@pytest.mark.parametrize("locked", [False, True])
def test_historical_terms_remain_visible_without_daily_schedule(registry_client, order_row, locked):
    order_row.update(
        status="歷史訂單－服務完成", service_data_locked=locked,
        finance_account={"aggregate_version": 7}, payroll_account={"aggregate_version": 8},
    )
    response = registry_client.get(f"/api/v1/admin/registries/clients/{order_row['case_no']}")

    assert response.status_code == 200
    section = response.json()["data"]["order_terms"]
    assert section["status"] == "ready"
    assert section["data"]["terms"]["planned_start_date"] == "2026-10-01"
    assert section["data"]["client_finance_version"] == 7
    assert section["data"]["payroll_version"] == 8
    assert section["data"]["service_data_locked"] is locked
    assert section["data"]["historical_terms_correction_available"] is True
    assert all(field["editable"] for field in section["field_capabilities"].values())


class _QueryCursor(_OrderCursor):
    def execute(self, sql, parameters):
        assert sql.startswith("SELECT ")
        assert "FOR UPDATE" not in sql
        if "FROM orders o JOIN clients" in sql:
            assert "clients.service_type AS service_mode" in sql
            super().execute(sql, parameters)
        elif "FROM caregiver_matching_plans " in sql:
            self.current = None
        elif "FROM scheduling_aggregates " in sql and self.row.get("scheduled"):
            self.current = {
                "case_no": self.row["case_no"], "aggregate_version": 3,
                "generation_counter": 1, "effective_generation_id": 20,
            }
        elif "FROM scheduling_generations " in sql:
            assert parameters == (20, self.row["case_no"])
            self.current = {"id": 20, "generation_number": 1}
        elif "FROM case_staff_assignments " in sql:
            assert parameters == (20,)
            self.current = [{
                "id": 21, "staff_id": 9, "assignment_sequence": 1,
                "assigned_start_date": date(2026, 10, 1),
                "assigned_end_date": date(2026, 10, 5),
            }]
        elif "FROM staff_schedule " in sql:
            assert parameters == (20,)
            self.current = [{
                "assignment_id": 21, "work_date": date(2026, 10, day),
                "is_work_day": True,
            } for day in range(1, 6)]
        elif "FROM confirmed_service_date_versions " in sql:
            assert parameters == (self.row["case_no"],)
            self.current = {"id": 30, "version": 2}
        elif "FROM confirmed_service_date_days " in sql:
            assert parameters == (30,)
            self.current = [{"service_date": date(2026, 10, day)} for day in range(1, 6)]
        else:
            # Obligation, fee/policy and lifecycle impact reads are forbidden here.
            super().execute(sql, parameters)

    def fetchall(self):
        return self.current


@pytest.mark.parametrize("accounts,locked,scheduled,started,formal_start", [
    (False, False, False, False, None),
    (True, False, False, False, None),
    (True, True, False, False, None),
    (True, False, True, False, None),
    (True, False, True, True, date(2026, 10, 1)),
    (True, False, True, False, date(2099, 10, 1)),
    (True, False, True, False, date(2026, 10, 1)),
])
def test_terms_query_reads_saved_facts_without_mutation_eligibility(
    order_row, accounts, locked, scheduled, started, formal_start,
):
    order_row.update(service_data_locked=locked, scheduled=scheduled, actual_start_date=formal_start)
    if started:
        order_row.update(status="服務中", actual_start_date=date(2026, 10, 1))
    if accounts:
        order_row.update(
            finance_account={"aggregate_version": 7},
            payroll_account={"aggregate_version": 8},
        )
    cursor = _QueryCursor(order_row)
    application = OrderTermsApplication(
        connection=None,
        repository=MySqlOrderTermsRepository(SimpleNamespace(cursor=lambda: nullcontext(cursor))),
        workflow=None,
    )
    app = FastAPI()
    app.include_router(order_terms.router)
    app.dependency_overrides[order_terms.require_system_admin] = lambda: None
    app.dependency_overrides[order_terms.get_order_terms_application] = lambda: application

    with TestClient(app) as client:
        response = client.get(f"/api/v1/orders/{order_row['case_no']}/terms")

    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload["terms"]["service_days"] == 5
    assert payload["service_data_locked"] is locked
    assert payload["service_quantity_lock_reason"] == ("service_started" if started else None)
    assert payload["actual_start_date"] == (formal_start.isoformat() if formal_start else None)
    assert payload["service_mode"] is None
    assert payload["client_finance_version"] == (7 if accounts else None)
    assert payload["payroll_version"] == (8 if accounts else None)
    assert payload["confirmed_service_date_version"] == 2
    assert payload["confirmed_service_dates"] == [f"2026-10-{day:02d}" for day in range(1, 6)]
    assert payload["scheduling_generation"] == (1 if scheduled else 0)
    assert payload["assignments"] == ([{
        "assignment_id": 21, "staff_id": 9, "service_days": 5,
        "service_dates": [f"2026-10-{day:02d}" for day in range(1, 6)],
    }] if scheduled else [])


@pytest.mark.parametrize("stored, expected", [
    ("休周六", "休周六"), ("休周日", "休周日"), ("週休2日", "週休2日"), ("連續服務", "連續服務"),
    ("週休1日", "休周日"), ("週休一日", "休周日"), ("週休二日", "週休2日"), ("周休二日", "週休2日"),
    ("人工排休", None), (None, None),
])
def test_terms_query_returns_normalized_service_mode_as_read_only_field(order_row, stored, expected):
    order_row["service_mode"] = stored
    cursor = _QueryCursor(order_row)
    application = OrderTermsApplication(connection=None, repository=MySqlOrderTermsRepository(
        SimpleNamespace(cursor=lambda: nullcontext(cursor))), workflow=None)
    app = FastAPI()
    app.include_router(order_terms.router)
    app.dependency_overrides[order_terms.require_system_admin] = lambda: None
    app.dependency_overrides[order_terms.get_order_terms_application] = lambda: application
    with TestClient(app) as client:
        response = client.get(f"/api/v1/orders/{order_row['case_no']}/terms")
        schema = client.get("/openapi.json").json()["components"]["schemas"]
    assert response.status_code == 200, response.text
    assert response.json()["data"]["service_mode"] == expected
    assert "service_mode" not in response.json()["data"]["terms"]
    assert "service_mode" not in schema["OrderTermsInput"]["properties"]
    service_mode = schema["OrderTermsQueryView"]["properties"]["service_mode"]
    assert {mode for part in service_mode["anyOf"] for mode in part.get("enum", [])} == {
        "休周六", "休周日", "週休2日", "連續服務",
    }
    assert {"type": "null"} in service_mode["anyOf"]


@pytest.mark.parametrize("status,started", [
    ("訂單成立", False),
    ("服務中", True),
    ("訂單完成", True),
    ("成立後未服務", False),
])
def test_mutation_facts_use_lifecycle_for_started_schedule(order_row, status, started):
    from infrastructure.mysql.order_terms_read_model import _facts_from_rows

    year = 2026 if started else 2099
    order_row.update(status=status, actual_start_date=date(year, 10, 1), end_date=date(year, 10, 5))
    result = _facts_from_rows(
        order_row,
        {"aggregate_version": 3},
        {"generation_number": 1},
        ({"id": 21, "staff_id": 9, "assignment_sequence": 1,
          "assigned_start_date": date(year, 10, 1), "assigned_end_date": date(year, 10, 5)},),
        ({"assignment_id": 21, "work_date": date(year, 10, 1), "is_work_day": True},),
        None, None, None, None, (),
    )

    assert result.scheduling.segments
    assert result.scheduling.service_started is started


@pytest.mark.parametrize('override', [None, '', ' \t '])
@pytest.mark.parametrize('survey', [None, '單胞胎', '雙胞胎'])
def test_missing_birth_override_inherits_survey_without_inventing_formal_data(override, survey):
    from infrastructure.mysql.case_architecture_bootstrap_repository import _effective_multi_birth_count
    from infrastructure.mysql.pricing_configuration_repository import _twins_from_source

    row = {
        'effective_values_json': {'multi_birth_count': override},
        'survey_details': {'特殊計費:胎數': survey} if survey else {},
    }
    assert _effective_multi_birth_count(row) == survey
    assert _twins_from_source(row, ambiguous=False) is (survey == '雙胞胎')


@pytest.mark.parametrize('value', ['三胞胎', 2, ['雙胞胎']])
def test_a_nonempty_invalid_birth_override_is_not_treated_as_missing(value):
    from infrastructure.mysql.case_architecture_bootstrap_repository import _effective_multi_birth_count

    with pytest.raises(ValueError, match='beclass_multi_birth_count_invalid'):
        _effective_multi_birth_count({'effective_values_json': {'multi_birth_count': value}})


def test_adjusted_source_day_map_is_typed_read_only_on_terms_query(order_row):
    from dataclasses import replace
    from decimal import Decimal

    order_row.update(scheduled=True, status="服務中", actual_start_date=date(2026, 10, 1))
    cursor = _QueryCursor(order_row)
    repository = MySqlOrderTermsRepository(SimpleNamespace(cursor=lambda: nullcontext(cursor)))
    facts = replace(repository.load_for_query(order_row["case_no"]),
        adjusted_service_source_days_required=True,
        adjusted_service_source_days=({
            "source_date": date(2026, 10, 1), "source_day_hours": Decimal("8"),
            "physical_days": (
                {"service_date": date(2026, 10, 1), "assignment_id": 21, "staff_id": 9, "hours": Decimal("3.5")},
                {"service_date": date(2026, 10, 2), "assignment_id": 21, "staff_id": 9, "hours": Decimal("4.5")},
            ),
        },))
    app = FastAPI()
    app.include_router(order_terms.router)
    app.dependency_overrides[order_terms.require_system_admin] = lambda: None
    app.dependency_overrides[order_terms.get_order_terms_application] = lambda: SimpleNamespace(query=lambda _: facts)
    with TestClient(app) as client:
        response = client.get(f"/api/v1/orders/{order_row['case_no']}/terms")
        schema = client.get("/openapi.json").json()["components"]["schemas"]
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["adjusted_service_source_days_required"] is True
    assert data["adjusted_service_source_days"] == [{
        "source_date": "2026-10-01", "source_day_hours": 8,
        "physical_days": [
            {"service_date": "2026-10-01", "assignment_id": 21, "staff_id": 9, "hours": 3.5},
            {"service_date": "2026-10-02", "assignment_id": 21, "staff_id": 9, "hours": 4.5},
        ],
    }]
    assert "adjusted_service_source_days" not in data["terms"]
    assert "adjusted_service_source_days" not in schema["OrderTermsInput"]["properties"]
    assert "adjusted_service_source_days" in schema["OrderTermsQueryView"]["properties"]
