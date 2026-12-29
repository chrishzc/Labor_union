"""Contracts for the verified LINE staff order view."""

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import line_staff_self_service
from api.schemas.line_staff_self_service import StaffOrderSearchRequest, StaffOrderView
from pydantic import ValidationError
from domains.line.identities import LineUserId
from infrastructure.mysql.customer_service_repository import MySqlCustomerServiceRepository


ROOT = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / "requirements.txt").is_file() and (parent / "subsystems").is_dir()
)


def test_staff_order_page_loads_assigned_orders_before_optional_filtering() -> None:
    source = (ROOT / "line" / "static" / "staff_order_search.html").read_text(
        encoding="utf-8"
    )

    assert 'async function loadOrders(keyword = "")' in source
    assert "await loadOrders();" in source
    assert "請先輸入案件編號或客戶姓名" not in source
    assert 'data-filter="open"' in source
    assert 'data-filter="closed"' in source
    assert 'aria-expanded", "false"' in source
    assert "detailsContainer.hidden = true;" in source
    assert "點擊查看訂單資訊" in source
    assert "buildOrderDetailsGrid(item)" in source


def test_staff_order_search_allows_unfiltered_assigned_order_query() -> None:
    request = StaffOrderSearchRequest(flow_id="flow-1")

    assert request.keyword == ""
    assert request.closure_filter == "all"


_ORDERS_PATH = "/api/v1/line/staff-self-service/orders"


class _MySqlQueryCursor(sqlite3.Cursor):
    def execute(self, sql: str, parameters: Sequence[object] = ()) -> sqlite3.Cursor:
        return super().execute(sql.replace("%s", "?"), parameters)


def _dict_row(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> dict[str, object]:
    assert cursor.description is not None
    return dict(zip((column[0] for column in cursor.description), row, strict=True))


@pytest.fixture()
def staff_order_fixture(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, sqlite3.Connection]]:
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as db:
        db.row_factory = _dict_row
        db.create_function("JSON_UNQUOTE", 1, lambda value: value)
        db.executescript("""
            CREATE TABLE clients (
                id INT PRIMARY KEY, name TEXT, phone TEXT, city TEXT, address TEXT,
                due_month TEXT, service_start_date TEXT, service_time TEXT, residence_type TEXT,
                delivery_type TEXT, service_type TEXT, notes TEXT
            );
            CREATE TABLE orders (
                case_no TEXT PRIMARY KEY, client_id INT, staff_id INT, status TEXT,
                start_date TEXT, end_date TEXT, service_days INT, service_hours_per_day REAL,
                actual_start_date TEXT, actual_end_date TEXT, pricing_override_event_id INT
            );
            CREATE TABLE case_pricing_events(id INT PRIMARY KEY, case_no TEXT, pricing_json TEXT);
            CREATE TABLE staff (id INT PRIMARY KEY, name TEXT);
            CREATE TABLE line_identity_role_bindings (
                subject_type TEXT, subject_reference TEXT, binding_status TEXT, line_user_id TEXT
            );
            CREATE TABLE case_staff_assignments (case_no TEXT, staff_id INT, status TEXT, generation_id INT);
            CREATE TABLE scheduling_aggregates (case_no TEXT PRIMARY KEY, effective_generation_id INT);
            CREATE TABLE caregiver_matching_plans (
                id INT PRIMARY KEY, case_no TEXT, is_active INT, status TEXT, UNIQUE (case_no, is_active)
            );
            CREATE TABLE caregiver_matching_plan_segments (
                id INT PRIMARY KEY, plan_id INT, staff_id INT, UNIQUE (plan_id, staff_id)
            );
            CREATE TABLE matching_response_events (
                id INT PRIMARY KEY, plan_id INT, segment_id INT, response_type TEXT, response_value TEXT, occurred_at_utc TEXT
            );
            CREATE TABLE beclass_records (id INT PRIMARY KEY, bound_case_no TEXT, survey_details TEXT);
            CREATE TABLE beclass_record_correction_states (beclass_record_id INT PRIMARY KEY, effective_values_json TEXT);
            INSERT INTO clients (id, name) VALUES
                (1,'非市民測試客戶'), (2,'另一位客戶'), (3,'已完工客戶'), (4,'市民測試客戶');
            INSERT INTO orders (case_no, client_id, staff_id, status, start_date, end_date, service_days, service_hours_per_day) VALUES
                ('A115101',1,NULL,'訂單成立','2026-08-01',NULL,20,4),
                ('A115102',2,37,'訂單成立','2026-08-02',NULL,12,4),
                ('115000003',3,37,'訂單完成','2026-07-01','2026-07-10',10,4),
                ('115000004',4,NULL,'訂單成立','2026-08-03',NULL,20,4);
            INSERT INTO staff VALUES (37,'月嫂甲'), (38,'月嫂乙');
            INSERT INTO line_identity_role_bindings VALUES
                ('staff','37','bound','U-fixture-own'), ('staff','38','bound','U-fixture-other');
            INSERT INTO case_staff_assignments VALUES
                ('115000003',37,'completed',1), ('115000003',37,'completed',2);
            INSERT INTO caregiver_matching_plans VALUES
                (1,'A115101',1,'accepted'), (2,'A115102',1,'accepted'), (3,'115000004',1,'proposed');
            INSERT INTO caregiver_matching_plan_segments VALUES (11,1,37), (21,2,38), (31,3,37);
            INSERT INTO matching_response_events VALUES
                (1,1,NULL,'customer_decision','accepted','2026-07-01'),
                (2,2,NULL,'customer_decision','accepted','2026-07-02'),
                (3,3,NULL,'customer_decision','accepted','2026-07-03');
        """)

        @contextmanager
        def cursor() -> Iterator[sqlite3.Cursor]:
            with closing(db.cursor(factory=_MySqlQueryCursor)) as query:
                yield query

        def read_only(action: int, *_: object) -> int:
            if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        @contextmanager
        def open_unit_of_work() -> Iterator[SimpleNamespace]:
            db.set_authorizer(read_only)
            try:
                yield SimpleNamespace(customer_service=MySqlCustomerServiceRepository(SimpleNamespace(cursor=cursor)))
            finally:
                db.set_authorizer(None)

        monkeypatch.setattr(line_staff_self_service, "open_line_unit_of_work", open_unit_of_work)
        monkeypatch.setattr(
            line_staff_self_service,
            "get_liff_token_verifier",
            lambda: SimpleNamespace(verify=lambda token: SimpleNamespace(line_user_id=LineUserId(token))),
        )
        app = FastAPI()
        app.include_router(line_staff_self_service.router)
        with TestClient(app) as client:
            yield client, db


def _visible_cases(
    client: TestClient,
    subject: str,
    keyword: str = "",
    closure_filter: str = "all",
) -> list[str]:
    response = client.post(
        _ORDERS_PATH,
        json={"line_id_token": subject, "keyword": keyword, "closure_filter": closure_filter},
    )
    assert response.status_code == 200, response.text
    return [item["case_no"] for item in response.json()["data"]["items"]]


def test_staff_order_api_lists_own_accepted_pre_first_schedule_and_completed_cases_without_duplicates(
    staff_order_fixture: tuple[TestClient, sqlite3.Connection],
) -> None:
    client, _ = staff_order_fixture
    assert _visible_cases(client, "U-fixture-own") == ["115000004", "A115101", "115000003"]
    assert _visible_cases(client, "U-fixture-own", closure_filter="open") == ["A115101", "115000004"]
    assert _visible_cases(client, "U-fixture-own", closure_filter="closed") == ["115000003"]
    assert _visible_cases(client, "U-fixture-own", "A115101") == ["A115101"]
    assert _visible_cases(client, "U-fixture-own", "非市民測試") == ["A115101"]
    assert _visible_cases(client, "U-fixture-own", "A115102") == []
    assert _visible_cases(client, "U-fixture-other") == ["A115102"]
    assert _visible_cases(client, "U-fixture-other", "A115101") == []
    assert client.post(_ORDERS_PATH, json={"line_id_token": "U-fixture-unbound"}).status_code == 403
    assert client.post(_ORDERS_PATH, json={"line_id_token": "U-fixture-own", "closure_filter": "invalid"}).status_code == 422


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE caregiver_matching_plans SET is_active=NULL WHERE id=1; "
        "INSERT INTO caregiver_matching_plans VALUES (4,'A115101',1,'proposed'); "
        "INSERT INTO caregiver_matching_plan_segments VALUES (41,4,37);",
        "INSERT INTO matching_response_events VALUES "
        "(4,1,NULL,'customer_decision','declined','2026-07-01');",
        "INSERT INTO caregiver_matching_plan_segments VALUES (12,1,38); "
        "INSERT INTO matching_response_events VALUES "
        "(4,1,12,'caregiver_willingness','unwilling','2026-07-01');",
        "INSERT INTO scheduling_aggregates VALUES ('A115101',4);",
        "INSERT INTO case_staff_assignments VALUES ('A115101',38,'planned',NULL);",
        "UPDATE orders SET status='洽談中' WHERE case_no='A115101';",
        "UPDATE orders SET status='訂單取消' WHERE case_no='A115101';",
    ],
    ids=["superseded", "declined", "withdrawn", "converted", "formal-staff", "pending", "cancelled"],
)
def test_staff_order_api_rejects_ineligible_pre_first_schedule_cases(
    staff_order_fixture: tuple[TestClient, sqlite3.Connection],
    change: str,
) -> None:
    client, db = staff_order_fixture
    db.executescript(change)
    assert _visible_cases(client, "U-fixture-own", "A115101") == []


@pytest.mark.parametrize("closure_filter", ["closed", "all"])
def test_staff_order_api_keeps_existing_date_and_case_sort(
    staff_order_fixture: tuple[TestClient, sqlite3.Connection], closure_filter: str
) -> None:
    client, db = staff_order_fixture
    db.executescript("""
        INSERT INTO orders (case_no, client_id, status, start_date, actual_start_date) VALUES
            ('SORT-C1', 1, '訂單完成', '2026-08-20', '2026-08-25'),
            ('SORT-C2', 1, '訂單完成', '2026-08-20', NULL),
            ('SORT-C3', 1, '訂單完成', '2026-08-20', NULL),
            ('SORT-C4', 1, '訂單完成', '2026-08-19', NULL);
        INSERT INTO case_staff_assignments (case_no, staff_id, status)
            SELECT case_no, 37, 'completed' FROM orders WHERE case_no LIKE 'SORT-C%';
    """)
    assert _visible_cases(client, "U-fixture-own", "SORT-C", closure_filter) == [
        "SORT-C1", "SORT-C3", "SORT-C2", "SORT-C4"
    ]


def test_staff_order_api_open_prioritizes_running_cases_then_dates_and_case_number(
    staff_order_fixture: tuple[TestClient, sqlite3.Connection],
) -> None:
    client, db = staff_order_fixture
    db.executescript("""
        INSERT INTO orders (case_no, client_id, status, start_date, actual_start_date) VALUES
            ('SORT-O6', 1, '訂單成立', NULL, NULL),
            ('SORT-O5', 1, '訂單成立', '2026-09-15', NULL),
            ('SORT-O7', 1, '訂單成立', NULL, '2026-09-20'),
            ('SORT-O4', 1, '訂單成立', '2026-10-01', '2026-09-01'),
            ('SORT-O3', 1, '服務中', '2026-08-12', NULL),
            ('SORT-O2', 1, '歷史訂單－服務中', '2026-08-05', NULL),
            ('SORT-O1', 1, '服務中', '2026-08-10', '2026-08-05'),
            ('SORT-CLOSED', 1, '訂單完成', '2026-08-01', NULL);
        INSERT INTO case_staff_assignments (case_no, staff_id, status)
            SELECT case_no, 37, 'planned' FROM orders WHERE case_no LIKE 'SORT-%';
    """)
    assert _visible_cases(client, "U-fixture-own", "SORT-", "open") == [
        "SORT-O1", "SORT-O2", "SORT-O3", "SORT-O4", "SORT-O5", "SORT-O7", "SORT-O6"
    ]

def test_staff_order_api_returns_ordered_agreed_volume_without_exposing_pricing(
    staff_order_fixture: tuple[TestClient, sqlite3.Connection],
) -> None:
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload

    client, db = staff_order_fixture
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), HourlyRates(0, 350), HourlyRates(0, 320))
    entitlement = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120), HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay), ServicePricingPlan(20, Decimal(8), entitlement))
    # Select only the case's bound event (not the newest unrelated event).
    db.executemany("INSERT INTO case_pricing_events VALUES (?, ?, ?)", [
        (1, "A115101", json.dumps(ordered_plans_payload(entitlement, plans))),
        (2, "A115101", "{}"),
        (3, "115000003", "{}"),  # legacy override event without ordered plans
    ])
    db.execute("UPDATE orders SET pricing_override_event_id=1,service_days=44,service_hours_per_day=13 WHERE case_no='A115101'")
    db.execute("UPDATE orders SET pricing_override_event_id=3 WHERE case_no='115000003'")
    response = client.post(_ORDERS_PATH, json={"line_id_token": "U-fixture-own"})
    assert response.status_code == 200, response.text
    rows = {row["case_no"]: row for row in response.json()["data"]["items"]}
    segmented = rows["A115101"]
    assert segmented["service_days"] == 44
    assert segmented["service_hours_per_day"] == 13  # backwards-compatible scalar
    assert segmented["service_plan_segments"] == [
        {"service_days": 24, "daily_hours": 13}, {"service_days": 20, "daily_hours": 8},
    ]
    assert segmented["total_service_hours"] == 472
    assert "pricing_override_event_id" not in segmented
    assert "pricing_json" not in segmented
    for case_no in ("115000003", "115000004"):
        assert rows[case_no].get("service_plan_segments") is None
        assert rows[case_no].get("total_service_hours") is None
    assert _visible_cases(client, "U-fixture-other", "A115101") == []


@pytest.mark.parametrize("incomplete_volume", [
    {"service_plan_segments": [{"service_days": 24, "daily_hours": 13}, {"service_days": 20, "daily_hours": 8}]},
    {"total_service_hours": 472},
    {"service_plan_segments": [{"service_days": 24, "daily_hours": 13}, {"service_days": 20, "daily_hours": 8}],
     "total_service_hours": 572},
])
def test_staff_order_schema_rejects_inconsistent_segment_volume(incomplete_volume):
    with pytest.raises(ValidationError, match="staff_order_service_plan_volume_inconsistent"):
        StaffOrderView.model_validate({"case_no": "SYNTH", "client_name": "Synthetic", **incomplete_volume})
