"""Verify case-list degradation using a private, freshly bootstrapped MySQL schema."""

import os
import runpy
from collections.abc import Iterator
from datetime import date
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from api.dependencies.orders_stage_projection import (
    build_orders_stage_projection_application,
)
from infrastructure.mysql import pricing_configuration_repository
from infrastructure.mysql.case_list_accounting_repository import (
    query_case_list_accounting_batch,
)
from infrastructure.mysql.order_summary_query_repository import (
    MySqlOrderSummaryQueryRepository,
)
from subsystems.finance_import.case_list_query import (
    CaseListFilter,
    query_finance_case_list_page,
)
from subsystems.orders.summary_query import OrderSummaryQueryService

pytestmark = pytest.mark.skipif(os.getenv("CASE_LIST_ACCOUNTING_MYSQL") != "1", reason="requires isolated localhost MySQL")
_scenarios = runpy.run_path(
    str(Path(__file__).resolve().parents[4] / "orders/subsystems/orders/integration/historical_accounting_scenarios.py"),
)


@pytest.fixture(scope="module")
def database() -> Iterator[Any]:
    with _scenarios["scenario_database"]() as connection:
        yield connection


@pytest.mark.parametrize(("number", "fault"), [
    ("115980731", "coverage"),
    ("115980732", "marker"),
    ("115980733", "pricing"),
    ("115980734", "legacy_evidence"),
    ("115980735", "pricing_invalid"),
])
def test_case_list_keeps_case_when_accounting_needs_review(database, monkeypatch, caplog, number, fault):
    # The normal fixture includes real customer receipts and staff payouts.
    original = _scenarios["create_historical_scenario"](database, number, legacy_identity=True)
    initial_cash = _scenarios["cash_snapshot"](database, original)
    assert initial_cash["client_cash"] and initial_cash["staff_cash"]
    with database.cursor() as cursor:
        if fault == "coverage":
            key = f"subsidy-coverage:v1:{sha256(number.encode()).hexdigest()}:875:apply"
            cursor.execute(
                "INSERT INTO client_finance_apply_receipts "
                "(case_no,idempotency_key,command_fingerprint,preview_fingerprint,resulting_account_version,result_snapshot) "
                "VALUES(%s,%s,%s,%s,2,'{}')", (number, key, "1" * 64, "2" * 64),
            )
        elif fault == "marker":
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers"
                "(case_no,reason,actor,source_versions,operation_key,accounting_snapshot) "
                "VALUES(%s,'synthetic old marker','synthetic','{}',%s,'{}')",
                (number, number + "-marker"),
            )
        elif fault in {"pricing", "pricing_invalid"}:
            def missing_pricing(*_args, **_kwargs):
                if fault == "pricing_invalid":
                    raise ValueError("case_pricing_override_missing")
                raise LookupError("synthetic_case_list_pricing_error")

            monkeypatch.setattr(pricing_configuration_repository, "_historical_pricing_total", missing_pricing)
    database.commit()

    with database.cursor() as cursor:
        cursor.execute("START TRANSACTION READ ONLY")
    try:
        source = query_case_list_accounting_batch(database, {number: "歷史訂單－服務完成"})[number]
        assert source is not None
        accounting = source.accounting
        assert not accounting.historical_marked
        if fault != "legacy_evidence":
            assert not accounting.ongoing_completed
            assert accounting.accounting_pending_reasons
            assert number in caplog.text
            if fault in {"coverage", "pricing", "pricing_invalid"}:
                assert accounting.case_total_ntd is None
            if fault == "coverage":
                assert accounting.collection_progress is None
                assert accounting.accounting_pending_reasons == (
                    "case_list_client_balance_unavailable", "invalid_coverage_lineage",
                )
            elif fault == "marker":
                assert "case_list_marker_unreadable" in accounting.accounting_pending_reasons
            elif fault == "pricing":
                assert "case_list_pricing_unavailable" in accounting.accounting_pending_reasons
                assert "synthetic_case_list_pricing_error" not in accounting.accounting_pending_reasons
            elif fault == "pricing_invalid":
                assert "case_list_pricing_unavailable" in accounting.accounting_pending_reasons
                assert "case_pricing_override_missing" in accounting.accounting_pending_reasons
        else:
            assert accounting.collection_progress is not None
            assert accounting.case_total_ntd == 72000
        page = query_finance_case_list_page(
            OrderSummaryQueryService(MySqlOrderSummaryQueryRepository(database)).query,
            build_orders_stage_projection_application(database).query,
            partial(query_case_list_accounting_batch, database),
            CaseListFilter("ongoing", None, "all", date(2026, 12, 8)),
            query_text=number, after_case_no=None, page_size=20,
        )
        assert page.total_count == 1
        (entry,) = page.items
        assert entry.order.case_no == number
        assert entry.accounting == accounting
        assert entry.accounting_read_failed is (fault != "legacy_evidence")
        assert page.unresolved_accounting_count == int(fault != "legacy_evidence")
        assert _scenarios["cash_snapshot"](database, original) == initial_cash
    finally:
        database.rollback()


def test_first_ongoing_page_identifies_accounting_anomaly_on_second_page(database):
    first_case, failed_case = "115980741", "115980742"
    for number in (first_case, failed_case):
        _scenarios["create_historical_scenario"](database, number, legacy_identity=True)

    with database.cursor() as cursor:
        cursor.execute(
            "INSERT INTO finance_case_accounting_markers"
            "(case_no,reason,actor,source_versions,operation_key,accounting_snapshot) "
            "VALUES(%s,'synthetic old marker','synthetic','{}',%s,'{}')",
            (failed_case, failed_case + "-marker"),
        )
    database.commit()

    filters = CaseListFilter("ongoing", None, "all", date(2026, 12, 8))

    def read_page(after_case_no):
        return query_finance_case_list_page(
            OrderSummaryQueryService(MySqlOrderSummaryQueryRepository(database)).query,
            build_orders_stage_projection_application(database).query,
            partial(query_case_list_accounting_batch, database),
            filters, query_text="11598074", after_case_no=after_case_no, page_size=1,
        )

    with database.cursor() as cursor:
        cursor.execute("START TRANSACTION READ ONLY")
    try:
        first = read_page(None)
        assert first.total_count == 2
        assert first.next_cursor == first_case
        assert tuple(entry.order.case_no for entry in first.items) == (first_case,)
        assert not first.items[0].accounting_read_failed
        assert first.unresolved_accounting_count == 1
        assert first.unresolved_accounting_case_nos == (failed_case,)

        second = read_page(first.next_cursor)
        assert tuple(entry.order.case_no for entry in second.items) == (failed_case,)
        assert second.items[0].accounting_read_failed
        assert second.unresolved_accounting_case_nos == (failed_case,)
    finally:
        database.rollback()


@pytest.mark.parametrize("scheduled", [False, True], ids=["recommendation-only", "scheduled-with-partial-payroll"])
def test_finance_and_order_detail_include_all_related_caregivers(database, scheduled):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.dependencies.admin_auth import require_system_admin
    from api.dependencies.order_detail import OrderDetailApplication, get_order_detail_application
    from api.routes.orders import router
    from infrastructure.mysql.order_detail_query_repository import MySqlOrderDetailQueryRepository
    from subsystems.orders.detail_query import OrderDetailQueryService
    from subsystems.orders.stage_projection_query import OrderOperationalTimelinePage

    case_no = "115980753" if scheduled else "115980752"
    if scheduled:
        original = _scenarios["create_historical_scenario"](database, case_no, legacy_identity=True, paid=0)
        first_staff, first_assignment = original.staff_id, original.assignment_id
        first_name = f"合成歷史月嫂 {case_no}"
    else:
        first_name = "合成推薦月嫂甲"
        with database.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES (%s,'合成客戶','一般市民')", (case_no,))
            cursor.execute(
                "INSERT INTO orders(case_no,client_id,status,start_date,end_date,service_days,service_hours_per_day)"
                " VALUES (%s,%s,'洽談中','2027-01-01','2027-01-02',2,4)",
                (case_no, cursor.lastrowid),
            )
            cursor.execute("INSERT INTO staff(name) VALUES (%s)", (first_name,))
            first_staff = cursor.lastrowid
    second_name = "合成第二月嫂"
    first_union, second_union = f"T{case_no}A", f"T{case_no}B"
    with database.cursor() as cursor:
        cursor.execute("UPDATE staff SET union_no=%s WHERE id=%s", (first_union, first_staff))
        cursor.execute("INSERT INTO staff(name,union_no) VALUES (%s,%s)", (second_name, second_union))
        second_staff = cursor.lastrowid
        if scheduled:
            cursor.execute(
                "INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,status,"
                "effective_marker,created_by,change_reason) VALUES (%s,1,1,'effective',1,'test','fixture')",
                (case_no,),
            )
            generation = cursor.lastrowid
            cursor.execute(
                "UPDATE scheduling_aggregates SET effective_generation_id=%s,aggregate_version=1,generation_counter=1 WHERE case_no=%s",
                (generation, case_no),
            )
            cursor.execute("UPDATE case_staff_assignments SET generation_id=%s WHERE id=%s", (generation, first_assignment))
            cursor.execute(
                "INSERT INTO case_staff_assignments(case_no,generation_id,staff_id,assignment_sequence,assigned_start_date,"
                "assigned_end_date,status) VALUES (%s,%s,%s,2,'2025-01-31','2025-01-31','completed')",
                (case_no, generation, second_staff),
            )
            second_assignment = cursor.lastrowid
            cursor.execute("SELECT COUNT(*) AS count FROM staff_schedule WHERE case_no=%s", (case_no,))
            # The adopted historic fixture has no formal calendar; this test adds
            # only read-model facts. Do not manufacture a second payroll root.
            assert cursor.fetchone()["count"] == 0
            cursor.executemany(
                "INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date) VALUES (%s,%s,%s,%s,%s)",
                [(case_no, first_staff, first_assignment, generation, "2025-01-02"),
                 (case_no, second_staff, second_assignment, generation, "2025-01-31")],
            )
        else:
            cursor.execute(
                "INSERT INTO caregiver_matching_plans(case_no,status,is_active,start_date,end_date,created_by)"
                " VALUES (%s,'proposed',1,'2027-01-01','2027-01-02','test')",
                (case_no,),
            )
            plan = cursor.lastrowid
            cursor.executemany(
                "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,"
                "assigned_end_date) VALUES (%s,%s,%s,%s,%s)",
                [(plan, 1, first_staff, "2027-01-01", "2027-01-01"),
                 (plan, 2, second_staff, "2027-01-02", "2027-01-02")],
            )
        cursor.execute("SELECT staff_id FROM staff_obligations WHERE case_no=%s", (case_no,))
        assert [row["staff_id"] for row in cursor.fetchall()] == ([first_staff] if scheduled else [])
    database.commit()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: object()
    app.dependency_overrides[get_order_detail_application] = lambda: OrderDetailApplication(
        OrderDetailQueryService(MySqlOrderDetailQueryRepository(database)),
    )
    response = TestClient(app).get(f"/api/v1/orders/{case_no}")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["staff_name"] == f"{first_name}、{second_name}"
    expected_labels = [f"{first_union} {first_name}", f"{second_union} {second_name}"]
    assert response.json()["data"]["staff_display_label"] == "、".join(expected_labels)

    # All-cases membership doesn't need timeline facts. Keep all staff/display
    # facts on the real summary and accounting repository queries.
    for query_text in (case_no, second_union):
        page = query_finance_case_list_page(
            OrderSummaryQueryService(MySqlOrderSummaryQueryRepository(database, search_staff=True)).query,
            lambda _query: OrderOperationalTimelinePage((), {}, None, ""),
            partial(query_case_list_accounting_batch, database),
            CaseListFilter("all", None, "all", date(2027, 1, 1)),
            query_text=query_text, after_case_no=None, page_size=20,
        )
        (entry,) = page.items
        assert entry.order.case_no == case_no
        assert entry.order.staff_display_label == "、".join(expected_labels)


def test_historical_split_manual_payroll_closes_across_list_drawer_and_refresh(database):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.case_list_accounting_repository import query_case_list_accounting
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
    from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository
    from infrastructure.mysql.staff_case_settlement_repository import query_staff_case_settlement
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.finance_import.open_accounting_refresh import refresh_open_accounting
    from subsystems.finance_import.staff_case_settlement import staff_settlement_blockers

    case = "115980749"
    original = _scenarios["create_historical_scenario"](database, case, paid=60000, legacy_identity=True)
    with MySqlUnitOfWork(database) as unit:
        service = _scenarios["CaseManualSupplementService"](_scenarios["MySqlCaseManualSupplementRepository"](database))
        service.execute(case, "sinopac", "staff_salary", original.staff_obligation, 12000,
                        "2025-02-16", "合成歷史人工補登結清", case + "-final-payroll", "synthetic",
                        settlement_mode="exact")
        with database.cursor() as cursor:
            cursor.execute(
                "INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) "
                "VALUES(%s,1,'split','synthetic',%s)", (case, case + "-split"),
            )
            # The shared adoption fixture defaults to a verified zero subsidy,
            # and by design does not treat adoption as confirmed service volume.
            # Seed both independent historical facts without a government receipt
            # or a formal schedule. Neither fact changes the original cash rows.
            cursor.execute(
                "UPDATE government_subsidy_amount_controls SET effective_ntd=12000 WHERE case_no=%s",
                (case,),
            )
            cursor.execute(
                "INSERT INTO historical_service_day_events(event_identity,case_no,historical_adoption_receipt_id,"
                "expected_day_revision,resulting_day_revision,total_actual_service_days,total_actual_service_hours,"
                "historical_floor_fee_ntd,client_obligation_amount_ntd,staff_obligation_amount_ntd,preview_fingerprint,"
                "command_fingerprint,idempotency_key,actor_id,reason,correlation_id,result_snapshot) "
                "SELECT %s,case_no,id,0,1,30,240,0,72000,72000,%s,%s,%s,'synthetic',"
                "'合成歷史服務量證據',%s,'{}' FROM historical_order_adoption_receipts "
                "WHERE case_no=%s AND outcome='adopted'",
                (case + "-days", "a" * 64, "b" * 64, case + "-days", case + "-days", case),
            )
            assert cursor.rowcount == 1
            day_event = cursor.lastrowid
            cursor.execute(
                "INSERT INTO historical_service_day_items(event_id,assignment_id,staff_id,item_ordinal,"
                "actual_service_days,actual_service_hours,floor_fee_allocated_ntd,staff_obligation_amount_ntd,"
                "payroll_policy_version,payroll_policy_kind,hourly_rate_ntd) "
                "VALUES(%s,%s,%s,1,30,240,0,72000,'approved-rates-v1','citizen',300)",
                (day_event, original.assignment_id, original.staff_id),
            )
            cursor.execute(
                "INSERT INTO historical_service_day_projections(case_no,current_event_id,historical_adoption_receipt_id,"
                "day_revision,total_actual_service_days,total_actual_service_hours) "
                "SELECT case_no,id,historical_adoption_receipt_id,1,30,240 FROM historical_service_day_events WHERE id=%s",
                (day_event,),
            )
            cursor.execute("SELECT status FROM orders WHERE case_no=%s", (case,))
            status = cursor.fetchone()["status"]
        unit.commit()
    assert status.startswith("歷史訂單")
    before = _scenarios["cash_snapshot"](database, original)
    with database.cursor() as cursor:
        cursor.execute("START TRANSACTION READ ONLY")
    try:
        assert query_case_subsidy_amount(database, case).amount_ntd == 12000
        staff = query_staff_case_settlement(database, case)
        assert staff.roster_known and staff_settlement_blockers(staff) == (), staff
        single = query_case_list_accounting(database, case, status).accounting
        listed = query_case_list_accounting_batch(database, {case: status})[case].accounting
        drawer = build_accounting_workspace(database).query(case)
        assert (drawer.scheme, drawer.scheme_case_total_ntd, drawer.subsidy_ntd) == ("split", 72000, 12000)
        assert single.ongoing_completed is listed.ongoing_completed is drawer.ongoing_completed is True
        assert single.ongoing_blocking_reasons == listed.ongoing_blocking_reasons == drawer.ongoing_blocking_reasons == ()
        page = query_finance_case_list_page(
            OrderSummaryQueryService(MySqlOrderSummaryQueryRepository(database)).query,
            build_orders_stage_projection_application(database).query,
            partial(query_case_list_accounting_batch, database),
            CaseListFilter("ongoing", None, "all", date(2026, 12, 8)),
            query_text=case, after_case_no=None, page_size=20,
        )
        assert all(entry.order.case_no != case for entry in page.items)
    finally:
        database.rollback()

    class OneCaseRefresh(MySqlOpenAccountingRefreshRepository):
        def candidates(self, after, limit):
            return (case,) if not after else ()

    repository = OneCaseRefresh(database)
    report = refresh_open_accounting(repository, actor="synthetic")
    assert report.scanned_open_cases == 1 and report.updated_cases == report.failed_cases == 0
    assert report.blocked_settlement_cases == ()
    state, = repository.read_settlement_states((case,))
    assert state.ongoing_completed is True and state.ongoing_blocking_reasons == ()
    assert _scenarios["cash_snapshot"](database, original) == before
