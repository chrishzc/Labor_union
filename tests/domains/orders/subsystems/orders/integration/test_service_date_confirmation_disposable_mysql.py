"""Native MySQL contracts for Orders-owned service-date confirmation."""

from __future__ import annotations

from argparse import Namespace
from datetime import date
import hashlib
import os

import pymysql
import pytest

from scripts.bootstrap_disposable_mysql_schema import bootstrap


DATABASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")
pytestmark = pytest.mark.skipif(
    not DATABASE,
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)


def _arguments(database: str) -> Namespace:
    return Namespace(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        database=database,
        confirm_database=database,
    )


def _connect(database: str):
    return pymysql.connect(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        database=database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def _seed_order(connection, case_no: str, status: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clients(case_no,name,identity_status,city,address,service_time,service_type) "
            "VALUES (%s,%s,'一般市民','新竹市','東區','09:00-17:00','連續服務')",
            (case_no, f"{case_no} client"),
        )
        client_id = int(cursor.lastrowid)
        cursor.execute(
            "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
            "service_days,service_hours_per_day,requires_cooking,floor_fee,service_start_time,service_end_time,"
            "service_end_day_offset,staff_payment_due_date,actual_start_date) "
            "VALUES (%s,%s,%s,1,'2026-09-03','2026-09-04',2,8,0,0,'09:00:00','17:00:00',0,"
            "'2026-09-18',NULL)",
            (case_no, client_id, status),
        )
        cursor.execute(
            "INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter) "
            "VALUES (%s,0,0)",
            (case_no,),
        )
    connection.commit()


def _seed_confirmed_dates(connection, case_no: str) -> None:
    digest = hashlib.sha256(f"{case_no}:dates".encode()).hexdigest()
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
            "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id,reason) "
            "VALUES (%s,1,1,0,2,%s,1,'fixture','historical fixture')",
            (case_no, digest),
        )
        version_id = int(cursor.lastrowid)
        cursor.executemany(
            "INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) "
            "VALUES (%s,%s,%s)",
            [
                (version_id, 1, date(2026, 9, 3)),
                (version_id, 2, date(2026, 9, 4)),
            ],
        )
    connection.commit()


def _workflow(connection):
    from infrastructure.mysql.matching_schedule_confirmation_repository import (
        MySqlMatchingScheduleConfirmationRepository,
    )
    from infrastructure.mysql.service_date_confirmation_repository import (
        MySqlServiceDateConfirmationRepository,
    )
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.orders.service_date_confirmation_workflow import (
        ServiceDateConfirmationWorkflow,
    )

    return ServiceDateConfirmationWorkflow(
        MySqlServiceDateConfirmationRepository(connection),
        lambda: MySqlUnitOfWork(connection),
        MySqlMatchingScheduleConfirmationRepository(connection),
    )


def _read_rows(cursor, sql: str, case_no: str) -> tuple[tuple[object, ...], ...]:
    cursor.execute(sql, (case_no,))
    return tuple(tuple(row.values()) for row in cursor.fetchall())


def _owner_snapshot(connection, case_no: str) -> dict[str, tuple[tuple[object, ...], ...]]:
    with connection.cursor() as cursor:
        return {
            "order": _read_rows(
                cursor,
                "SELECT status,lifecycle_version,actual_start_date FROM orders WHERE case_no=%s",
                case_no,
            ),
            "aggregate": _read_rows(
                cursor,
                "SELECT aggregate_version,generation_counter,effective_generation_id "
                "FROM scheduling_aggregates WHERE case_no=%s",
                case_no,
            ),
            "versions": _read_rows(
                cursor,
                "SELECT version,order_version,scheduling_version,service_day_count,is_current,"
                "confirmed_by_actor_id,reason FROM confirmed_service_date_versions "
                "WHERE case_no=%s ORDER BY version",
                case_no,
            ),
            "days": _read_rows(
                cursor,
                "SELECT version.version,day.ordinal,day.service_date "
                "FROM confirmed_service_date_versions version "
                "JOIN confirmed_service_date_days day ON day.confirmed_version_id=version.id "
                "WHERE version.case_no=%s ORDER BY version.version,day.ordinal",
                case_no,
            ),
            "receipts": _read_rows(
                cursor,
                "SELECT version.version,receipt.idempotency_key,receipt.actor_id "
                "FROM confirmed_service_date_receipts receipt "
                "JOIN confirmed_service_date_versions version ON version.id=receipt.confirmed_version_id "
                "WHERE version.case_no=%s ORDER BY receipt.id",
                case_no,
            ),
            "generations": _read_rows(
                cursor,
                "SELECT generation_number,status,effective_marker FROM scheduling_generations "
                "WHERE case_no=%s ORDER BY generation_number",
                case_no,
            ),
            "assignments": _read_rows(
                cursor,
                "SELECT assignment_sequence,status,generation_id FROM case_staff_assignments "
                "WHERE case_no=%s ORDER BY id",
                case_no,
            ),
            "schedule": _read_rows(
                cursor,
                "SELECT schedule.work_date,schedule.is_work_day,schedule.effective_marker "
                "FROM staff_schedule schedule JOIN case_staff_assignments assignment "
                "ON assignment.id=schedule.assignment_id WHERE assignment.case_no=%s "
                "ORDER BY schedule.id",
                case_no,
            ),
            "restart_receipts": _read_rows(
                cursor,
                "SELECT command_family,idempotency_key,resulting_generation_id "
                "FROM scheduling_command_receipts WHERE case_no=%s "
                "AND command_family='orders_historical_precision_restart' ORDER BY id",
                case_no,
            ),
        }


def test_normal_order_confirmation_persists_once_and_replays_exactly() -> None:
    database = f"{DATABASE}_normal_dates"
    bootstrap(_arguments(database))
    connection = _connect(database)
    case_no = "NORMAL-DATES-001"
    try:
        _seed_order(connection, case_no, "訂單成立")
        workflow = _workflow(connection)
        dates = (date(2026, 9, 3), date(2026, 9, 4))

        before = _owner_snapshot(connection, case_no)
        facts = workflow.query(case_no)
        preview = workflow.preview(case_no, dates)
        assert _owner_snapshot(connection, case_no) == before
        assert facts.current_version is None
        assert facts.current_dates == ()
        assert facts.suggested_dates == ()
        assert facts.selectable_dates[:2] == dates

        arguments = dict(
            expected_order_version=facts.order_version,
            expected_scheduling_version=facts.scheduling_version,
            preview_fingerprint=preview.candidate.fingerprint.value,
            actor="issue-318-test",
            reason="normal order service dates",
            idempotency_key=f"{case_no}-dates",
        )
        receipt = workflow.apply(case_no, dates, **arguments)
        after_apply = _owner_snapshot(connection, case_no)
        replay = workflow.apply(case_no, dates, **arguments)

        assert replay == receipt
        assert _owner_snapshot(connection, case_no) == after_apply
        assert receipt.confirmed_version == 1
        assert receipt.service_dates == dates
        assert after_apply["order"] == (("訂單成立", 1, None),)
        assert after_apply["aggregate"] == ((0, 0, None),)
        assert after_apply["versions"] == (
            (1, 1, 0, 2, 1, "issue-318-test", "normal order service dates"),
        )
        assert after_apply["days"] == (
            (1, 1, date(2026, 9, 3)),
            (1, 2, date(2026, 9, 4)),
        )
        assert after_apply["receipts"] == ((1, f"{case_no}-dates", "issue-318-test"),)
        assert after_apply["generations"] == ()
        assert after_apply["assignments"] == ()
        assert after_apply["schedule"] == ()
        current = workflow.query(case_no)
        assert current.current_version == 1
        assert current.current_dates == dates
    finally:
        connection.close()


def test_unrestarted_historical_query_refresh_is_zero_write() -> None:
    database = f"{DATABASE}_historical_read"
    bootstrap(_arguments(database))
    connection = _connect(database)
    case_no = "HISTORY-READ-001"
    try:
        _seed_order(connection, case_no, "歷史訂單－未服務")
        _seed_confirmed_dates(connection, case_no)
        workflow = _workflow(connection)
        before = _owner_snapshot(connection, case_no)

        first = workflow.query(case_no)
        refreshed = workflow.query(case_no)

        assert first == refreshed
        assert first.current_version == 1
        assert first.current_dates == (date(2026, 9, 3), date(2026, 9, 4))
        assert first.restart_generation_number is None
        assert first.restart_assignments == ()
        assert _owner_snapshot(connection, case_no) == before
        assert before["order"] == (("歷史訂單－未服務", 1, None),)
        assert before["generations"] == ()
        assert before["assignments"] == ()
        assert before["schedule"] == ()
        assert before["restart_receipts"] == ()
    finally:
        connection.close()


def test_negotiation_confirmation_syncs_order_start_and_end_without_bumping_version() -> None:
    database = f"{DATABASE}_negotiation_sync"
    bootstrap(_arguments(database))
    connection = _connect(database)
    case_no = "115000215"
    try:
        _seed_order(connection, case_no, "洽談中")
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET start_date='2026-12-30', end_date='2027-01-15', service_days=10 WHERE case_no=%s",
                (case_no,),
            )
        connection.commit()
        workflow = _workflow(connection)
        facts = workflow.query(case_no)
        dates = (
            date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 2), date(2027, 1, 3), date(2027, 1, 4),
            date(2027, 1, 5), date(2027, 1, 6), date(2027, 1, 7), date(2027, 1, 8), date(2027, 1, 9),
        )
        preview = workflow.preview(case_no, dates)
        receipt = workflow.apply(
            case_no, dates,
            expected_order_version=facts.order_version,
            expected_scheduling_version=facts.scheduling_version,
            preview_fingerprint=preview.candidate.fingerprint.value,
            actor="admin",
            reason="shorten negotiation period",
            idempotency_key="115000215-sync",
        )
        assert receipt.order_version == facts.order_version
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT start_date, end_date, lifecycle_version FROM orders WHERE case_no=%s",
                (case_no,),
            )
            order_row = cursor.fetchone()
        assert order_row["start_date"] == date(2026, 12, 30)
        assert order_row["end_date"] == date(2027, 1, 9)
        assert int(order_row["lifecycle_version"]) == facts.order_version
    finally:
        connection.close()


@pytest.mark.parametrize("suffix,rest_weekday,holiday_selection,first_week_days,holiday_worked", [
    ("sun_rest", 6, ["2027-05-01"], 0, False),
    ("sun_work", 6, [], 1, True),
    ("sat_rest", 5, ["2027-05-01"], 1, False),
])
def test_candidate_holiday_selection_survives_save_and_fresh_readback(
    monkeypatch, suffix, rest_weekday, holiday_selection, first_week_days, holiday_worked,
):
    """Use actual calculator, owner HTTP writer, disposable SQL and LINE readback."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.dependencies.admin_auth import (
        require_line_matching_override, require_line_matching_reader, require_system_admin,
    )
    from api.dependencies.service_date_confirmation import get_service_date_confirmation_workflow
    from api.routes.candidate_contact_pool import router as candidate_router
    from api.routes.order_schedule_calculation import router as calculate_router
    from api.routes.service_date_confirmation import router as service_dates_router
    from infrastructure.mysql import mysql_adapter
    from subsystems.access.authentication_session import AdminPrincipal
    from subsystems.scheduling import candidate_contact_pool_workflow

    database = f"{DATABASE}_hol_{suffix}"
    bootstrap(_arguments(database))
    case_no = f"HOLIDAY-{suffix}"
    connection = _connect(database)
    try:
        _seed_order(connection, case_no, "洽談中")
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET start_date='2027-05-01', end_date='2027-05-20', service_days=14 WHERE case_no=%s",
                (case_no,),
            )
            cursor.execute(
                "INSERT INTO holidays(holiday_date,holiday_name) VALUES ('2027-05-01','測試勞動節') "
                "ON DUPLICATE KEY UPDATE holiday_name=VALUES(holiday_name)",
            )
        connection.commit()
        before = _owner_snapshot(connection, case_no)
    finally:
        connection.close()

    # Each request uses a separate disposable database connection. Nothing
    # in the application uses the deployment's default connection or LINE send path.
    monkeypatch.setattr(mysql_adapter, "get_connection", lambda: _connect(database))
    monkeypatch.setattr(candidate_contact_pool_workflow, "get_connection", lambda: _connect(database))

    def isolated_workflow():
        current = _connect(database)
        try:
            yield _workflow(current)
        finally:
            current.close()

    app = FastAPI()
    for router in (calculate_router, service_dates_router, candidate_router):
        app.include_router(router)
    for dependency in (require_line_matching_override, require_line_matching_reader, require_system_admin):
        app.dependency_overrides[dependency] = lambda: AdminPrincipal(1, "holiday-test", "Holiday Test", "system_admin")
    app.dependency_overrides[get_service_date_confirmation_workflow] = isolated_workflow
    client = TestClient(app)
    base = f"/api/v1/orders/{case_no}"
    dates_path = f"{base}/service-dates"
    weekly_path = f"{base}/candidate-contact-pool/weekly-service/preview"
    info_path = f"{base}/candidate-contact-pool/information/preview?info_type=3"

    query = client.get(dates_path)
    assert query.status_code == 200, query.text
    facts = query.json()["data"]
    assert facts["current_dates"] == []
    calculate = client.post("/api/v1/orders/calculate-schedule", json={
        "case_no": case_no, "actual_start_date": "2027-05-01", "target_service_days": 14,
        "service_mode": "人工排休", "custom_rest_weekdays": [rest_weekday],
        "custom_holiday_rest_dates": holiday_selection,
    })
    assert calculate.status_code == 200, calculate.text
    result = calculate.json()["data"]
    assert result["national_holidays_found"][0]["is_worked"] is holiday_worked
    dates = [day["date"] for day in result["day_by_day"] if day["is_work_day"]]
    assert len(dates) == 14
    assert ("2027-05-01" in dates) is holiday_worked
    preview = client.post(f"{dates_path}/preview", json={"service_dates": dates})
    assert preview.status_code == 200, preview.text
    draft = client.post(weekly_path, json={"service_dates": dates})
    assert draft.status_code == 200, draft.text
    draft_weekly = draft.json()["data"]
    assert draft_weekly["rows"][0]["week_start_date"] == "2027-04-26"
    assert draft_weekly["rows"][0]["weekly_work_days"] == first_week_days
    assert draft_weekly["rows"][0]["special_leave_text"] == "2027-05-01 測試勞動節"

    body = {
        "service_dates": dates,
        "expected_order_version": facts["order_version"],
        "expected_scheduling_version": facts["scheduling_version"],
        "preview_fingerprint": preview.json()["data"]["preview_fingerprint"],
        "reason": "保存每週服務時間說明的預計日期",
    }
    rejected = client.post(f"{dates_path}/apply", json={**body, "preview_fingerprint": "0" * 64}, headers={
        "X-Correlation-ID": f"{case_no}-reject", "Idempotency-Key": f"{case_no}-reject",
    })
    assert rejected.status_code == 409, rejected.text
    reopened = _connect(database)
    try:
        assert _owner_snapshot(reopened, case_no) == before
    finally:
        reopened.close()

    headers = {"X-Correlation-ID": f"{case_no}-save", "Idempotency-Key": f"{case_no}-save"}
    applied = client.post(f"{dates_path}/apply", json=body, headers=headers)
    assert applied.status_code == 200, applied.text
    receipt = applied.json()["data"]
    assert receipt["service_dates"] == dates
    assert receipt["confirmed_version"] == 1
    replay = client.post(f"{dates_path}/apply", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json()["data"] == receipt

    # Reload from the committed owner tables rather than the component's draft.
    reopened = _connect(database)
    try:
        snapshot = _owner_snapshot(reopened, case_no)
        assert len(snapshot["versions"]) == len(snapshot["receipts"]) == 1
        assert tuple(row[2].isoformat() for row in snapshot["days"]) == tuple(dates)
        assert snapshot["assignments"] == snapshot["schedule"] == ()
        with reopened.cursor() as cursor:
            cursor.execute("SELECT start_date,end_date FROM orders WHERE case_no=%s", (case_no,))
            order = cursor.fetchone()
        # Preserve #615: the negotiating order follows the min/max actual
        # work dates, even when the chosen holiday is a day off.
        assert order["start_date"].isoformat() == dates[0]
        assert order["end_date"].isoformat() == dates[-1]
    finally:
        reopened.close()
    observed = client.get(dates_path)
    assert observed.status_code == 200, observed.text
    assert observed.json()["data"]["current_dates"] == dates
    assert observed.json()["data"]["current_version"] == receipt["confirmed_version"]
    if holiday_worked:
        assert "2027-05-01" in observed.json()["data"]["selectable_dates"]

    confirmed = client.get(weekly_path)
    assert confirmed.status_code == 200, confirmed.text
    weekly = confirmed.json()["data"]
    assert weekly["date_basis"] == "confirmed"
    if holiday_worked:
        assert weekly["rows"] == draft_weekly["rows"]
        assert weekly["rows"][0]["week_start_date"] == "2027-04-26"
        assert weekly["rows"][0]["weekly_work_days"] == 1
    # A holiday explicitly selected as rest is not saved as a work date.
    # Its pre-save interval start is not persisted as a separate fact; the
    # committed weekly report therefore follows the existing #615 bounds.
    assert sum(row["weekly_work_days"] for row in weekly["rows"]) == 14
    assert sum(row["weekly_hours"] for row in weekly["rows"]) == 112

    # This is the actual candidate information / LINE document projection;
    # do not send a LINE message.
    information = client.get(info_path)
    assert information.status_code == 200, information.text
    info = information.json()["data"]
    assert info["start_date"] == dates[0]
    assert info["send_allowed"]
    if holiday_worked:
        assert "2027-05-01 測試勞動節" in info["line_sections"][0]["rows"][0][1]


def _seed_unsigned_matching_plan(connection, case_no, *, accepted=False, extended=False,
                                 start=date(2026,9,3), work_dates=None):
    """Anonymous predecessor with genuine stored acceptance when applicable."""
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO staff(name,status) VALUES ('合成驗收月嫂','active')")
        staff_id = cursor.lastrowid
        work_dates = work_dates or (date(2026,9,3),date(2026,9,4))
        end = date(2026,9,6) if extended else work_dates[-1]
        cursor.execute(
            "INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by) "
            "VALUES (%s,1,%s,1,%s,%s,'fixture')",
            (case_no,"accepted" if accepted else "proposed",start,end),
        )
        plan_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
            "VALUES (%s,1,%s,%s,%s)", (plan_id,staff_id,start,end),
        )
        segment_id = cursor.lastrowid
        if accepted:
            cursor.execute(
                "INSERT INTO matching_response_events(plan_id,segment_id,response_type,response_value,response_source,"
                "actor_id,idempotency_key,payload_fingerprint,occurred_at_utc) "
                "VALUES (%s,NULL,'customer_decision','accepted','admin','fixture',%s,%s,UTC_TIMESTAMP(6))",
                (plan_id,f"{case_no}:acceptance","1"*64),
            )
            cursor.execute("INSERT INTO caregiver_availability_locks(plan_id,status,is_active,created_by) "
                           "VALUES (%s,'active',1,'fixture')", (plan_id,))
            lock_id = cursor.lastrowid
            cursor.executemany("INSERT INTO caregiver_availability_lock_days(lock_id,segment_id,staff_id,lock_date,active_marker) "
                               "VALUES (%s,%s,%s,%s,1)", [(lock_id,segment_id,staff_id,day) for day in work_dates])
    connection.commit()
    return int(plan_id), int(segment_id), int(staff_id)


@pytest.mark.parametrize("writer", ["terms","intake","confirmation","profile"])
def test_unsigned_matching_plan_sync_four_real_writers_and_contract_target_readback(writer):
    from dataclasses import replace
    from datetime import datetime, timezone
    from shared_kernel.clock import FixedBusinessClock
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
    from infrastructure.mysql.order_intake_terms_bootstrap_repository import MySqlOrderIntakeTermsBootstrapRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.orders.terms_workflow import OrderTermsWorkflow, OrderTermsApplyRequest
    from subsystems.orders.order_intake_terms_bootstrap import OrderIntakeTermsBootstrapApplication
    from subsystems.client_profile.application import ClientProfileApplication
    from subsystems.client_profile.mysql_unit_of_work import ClientProfileUnitOfWork
    from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
    from infrastructure.mysql.contract_full_preview_repository import _load_precontract_plan
    from infrastructure.mysql.contract_signing_document_query_repository import MySqlContractSigningDocumentQueryRepository
    from subsystems.contract_signing.staff_contract_application import _staff_segment, _require_external_staff_segment_applicable
    from infrastructure.mysql.precontract_matching_plan_sync import query_precontract_matching_plan

    database = f"{DATABASE}_pm_{writer}"
    bootstrap(_arguments(database))
    connection = _connect(database)
    case_no = "SYN-PM-" + writer
    try:
        _seed_order(connection, case_no, "洽談中")
        old_plan, old_segment, staff_id = _seed_unsigned_matching_plan(connection,case_no)
        if writer == "terms":
            repository = MySqlOrderTermsRepository(connection)
            query = repository.load_for_query(case_no)
            workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection),
                                          FixedBusinessClock(datetime(2026,9,1,tzinfo=timezone.utc)))
            proposed = replace(query.registry.order.terms, planned_start_date=date(2026,9,5))
            preview = workflow.preview(case_no,proposed)
            command = OrderTermsApplyRequest(
                case_no, proposed, ExpectedVersion(preview.order_version), ExpectedVersion(preview.scheduling_version),
                None,None,preview.fingerprint,IdempotencyKey(case_no),ActorContext("fixture"),"date change",
                CorrelationId(case_no),requires_formal_apply=preview.requires_formal_apply,
            )
            result = workflow.apply(command).matching_plan_sync
        elif writer == "intake":
            with connection.cursor() as cursor:
                cursor.execute("UPDATE orders SET service_start_time=NULL,service_end_time=NULL,service_end_day_offset=NULL WHERE case_no=%s",(case_no,))
            connection.commit()
            repository = MySqlOrderIntakeTermsBootstrapRepository(connection)
            app = OrderIntakeTermsBootstrapApplication(repository,lambda: MySqlUnitOfWork(connection),
                                                       lambda *args: pytest.fail("incomplete intake unexpectedly bootstrapped"))
            proposed = date(2026,9,5)
            preview = app.preview(case_no,proposed,3)
            result = app.apply(case_no,proposed,3,preview.lifecycle_version,preview.preview_fingerprint,
                               case_no,"fixture","date change").matching_plan_sync
        elif writer == "confirmation":
            workflow = _workflow(connection)
            facts = workflow.query(case_no)
            dates = (date(2026,9,5),date(2026,9,6))
            preview = workflow.preview(case_no,dates)
            kwargs = dict(expected_order_version=facts.order_version,expected_scheduling_version=facts.scheduling_version,
                          preview_fingerprint=preview.candidate.fingerprint.value,actor="fixture",reason="date change",
                          idempotency_key=case_no)
            receipt = workflow.apply(case_no,dates,**kwargs)
            assert workflow.apply(case_no,dates,**kwargs)==receipt
            result = receipt.matching_plan_sync
        else:
            # Existing calendar bounds no longer cover the second workday with Sunday off.
            with connection.cursor() as cursor:
                cursor.execute("UPDATE orders SET start_date='2026-09-05',end_date='2026-09-06' WHERE case_no=%s",(case_no,))
            connection.commit()
            app = ClientProfileApplication(lambda:ClientProfileUnitOfWork(connection))
            current = app.query_admin(case_no)
            changes = {"service_type":"休周日"}
            preview = app.preview_admin(case_no,changes,ExpectedVersion(current.version))
            receipt = app.apply_admin(case_no,changes,ExpectedVersion(current.version),ActorContext("fixture"),"rest change",
                                      preview.preview_fingerprint,IdempotencyKey(case_no),CorrelationId(case_no))
            from subsystems.scheduling.precontract_matching_plan_sync_contracts import MatchingPlanSyncResult
            snapshot = dict(receipt.matching_plan_synces[0])
            assert snapshot.pop("case_no") == case_no
            result = MatchingPlanSyncResult.from_snapshot(snapshot)
        assert result is not None and result.status=="synced"
        assert result.plan_version==2 and result.matching_segment_id!=old_segment
        status = MySqlContractSigningDocumentQueryRepository(connection).find_status(case_no)
        assert [(row.segment_id,row.staff_id) for row in status.staff_segments] == [(result.matching_segment_id,staff_id)]
        target = _staff_segment(connection,case_no,result.matching_segment_id)
        _require_external_staff_segment_applicable(target)
        assert target["is_active"] == 1
        projection = _load_precontract_plan(connection,case_no,MySqlContractContextRepository(connection).load_case_facts(case_no))
        assert len(projection["allocations"]) >= 2
        assert {int(row["id"]) for row,_ in projection["allocations"]}=={result.matching_segment_id}
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s",(old_plan,))
            assert cursor.fetchone()=={"status":"superseded","is_active":None}
            cursor.execute("SELECT assigned_start_date,assigned_end_date FROM caregiver_matching_plan_segments WHERE id=%s",(old_segment,))
            assert cursor.fetchone()=={"assigned_start_date":date(2026,9,3),"assigned_end_date":date(2026,9,4)}
            assert query_precontract_matching_plan(cursor,case_no).status=="unchanged"
    finally:
        connection.close()


@pytest.mark.parametrize("conflict,extended", [(False,False),(True,False),(False,True)])
def test_accepted_matching_date_confirmation_preserves_or_rebuilds_real_locks(conflict,extended):
    from infrastructure.mysql.precontract_matching_plan_sync import read_prior_matching_confirmation
    from infrastructure.mysql.contract_signing_document_query_repository import MySqlContractSigningDocumentQueryRepository

    database = f"{DATABASE}_ma_{int(conflict)}_{int(extended)}"
    bootstrap(_arguments(database))
    connection = _connect(database)
    case_no = "SYN-ACCEPTED-655"
    try:
        _seed_order(connection,case_no,"洽談中")
        old_plan, old_segment, staff_id = _seed_unsigned_matching_plan(connection,case_no,accepted=True,extended=extended)
        if conflict:
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO scheduling_staff_unavailability_blocks(staff_id,block_kind,start_date,end_date,reason,created_by) "
                               "VALUES (%s,'long_leave','2026-09-05','2026-09-05','synthetic conflict','fixture')",(staff_id,))
            connection.commit()
        workflow = _workflow(connection)
        facts = workflow.query(case_no)
        dates = (date(2026,9,5),date(2026,9,6))
        preview = workflow.preview(case_no,dates)
        kwargs = dict(expected_order_version=facts.order_version,expected_scheduling_version=facts.scheduling_version,
                      preview_fingerprint=preview.candidate.fingerprint.value,actor="fixture",reason="date change",idempotency_key=case_no)
        receipt = workflow.apply(case_no,dates,**kwargs)
        assert workflow.apply(case_no,dates,**kwargs)==receipt
        result = receipt.matching_plan_sync
        assert result.status==("conflict" if conflict else "synced")
        with connection.cursor() as cursor:
            cursor.execute("SELECT l.plan_id,d.segment_id,d.lock_date FROM caregiver_availability_lock_days d "
                           "JOIN caregiver_availability_locks l ON l.id=d.lock_id WHERE l.is_active=1 AND d.active_marker=1 ORDER BY d.lock_date")
            rows = cursor.fetchall()
            if conflict:
                assert [x["lock_date"] for x in rows]==[date(2026,9,3),date(2026,9,4)]
                assert {x["plan_id"] for x in rows}=={old_plan}
            else:
                assert [x["lock_date"] for x in rows]==list(dates)
                assert {x["segment_id"] for x in rows}=={result.matching_segment_id}
                assert {x["plan_id"] for x in rows}=={result.plan_id}
                assert read_prior_matching_confirmation(cursor,case_no,result.plan_id)["prior_customer_decision"]=="accepted"
                cursor.execute("SELECT COUNT(*) AS n FROM matching_response_events WHERE plan_id=%s",(result.plan_id,))
                assert cursor.fetchone()["n"]==0
        status = MySqlContractSigningDocumentQueryRepository(connection).find_status(case_no)
        assert status.staff_segments[0].segment_id == (old_segment if conflict else result.matching_segment_id)
    finally:
        connection.close()


@pytest.mark.parametrize("month_day,rest_day,explicit_alignment", [
    ("2027-05-29", "2027-06-09", True),
    ("2027-01-28", "2027-02-01", False),
])
def test_precontract_sync_real_confirmed_holiday_calendar_and_lineage(
    month_day, rest_day, explicit_alignment,
):
    from datetime import timedelta
    from domains.orders.actual_start import calculate_service_dates
    from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
    from infrastructure.mysql.contract_full_preview_repository import (
        FullContractPreviewError, _load_precontract_plan,
    )
    from infrastructure.mysql.precontract_matching_plan_sync import (
        query_precontract_matching_plan,
        read_prior_matching_confirmation,
        sync_precontract_matching_plan_on_order_dates_change,
    )

    database = f"{DATABASE}_mc_{int(explicit_alignment)}"
    bootstrap(_arguments(database))
    connection = _connect(database)
    case_no = "SYN-CALENDAR-ALIGN"
    start = date.fromisoformat(month_day)
    holiday = date.fromisoformat(rest_day)
    # Fixture dates are explicit Orders confirmation; do not reuse the new
    # resolver to derive expected values for its own acceptance test.
    confirmed_dates = tuple(
        day for i in range(40)
        if (day := start + timedelta(days=i)).weekday() != 6 and day != holiday
    )[:20]
    formula_dates = calculate_service_dates(start, 20, "休周日", ())
    assert confirmed_dates != formula_dates
    assert holiday in formula_dates and holiday not in confirmed_dates
    if explicit_alignment:
        assert (formula_dates[-1], confirmed_dates[-1]) == (
            date(2027,6,21), date(2027,6,22),
        )
    try:
        _seed_order(connection, case_no, "洽談中")
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE clients SET service_type='休周日' WHERE case_no=%s", (case_no,),
            )
            cursor.execute(
                "UPDATE orders SET start_date=%s,end_date=%s,service_days=20,custom_rest_dates=NULL "
                "WHERE case_no=%s", (start,formula_dates[-1],case_no),
            )
            cursor.execute(
                "INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
                "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id,reason) "
                "VALUES (%s,3,1,0,20,%s,1,'fixture','holiday confirmation')",
                (case_no, "2"*64),
            )
            confirmation_id = cursor.lastrowid
            cursor.executemany(
                "INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) "
                "VALUES (%s,%s,%s)",
                [(confirmation_id,i,day) for i,day in enumerate(confirmed_dates,1)],
            )
            cursor.execute("INSERT INTO staff(name,status) VALUES ('合成驗收月嫂','active')")
            staff_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by) "
                "VALUES (%s,1,'accepted',1,%s,%s,'fixture')",
                (case_no,start,formula_dates[-1]),
            )
            predecessor_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
                "VALUES (%s,1,%s,%s,%s)", (predecessor_id,staff_id,start,formula_dates[-1]),
            )
            segment_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO matching_response_events(plan_id,segment_id,response_type,response_value,response_source,"
                "actor_id,idempotency_key,payload_fingerprint,occurred_at_utc) "
                "VALUES (%s,NULL,'customer_decision','accepted','admin','fixture',%s,%s,UTC_TIMESTAMP(6))",
                (predecessor_id,f"{case_no}:accepted","3"*64),
            )
            cursor.execute(
                "INSERT INTO caregiver_availability_locks(plan_id,status,is_active,created_by) "
                "VALUES (%s,'active',1,'fixture')", (predecessor_id,),
            )
            old_lock = cursor.lastrowid
            cursor.executemany(
                "INSERT INTO caregiver_availability_lock_days(lock_id,segment_id,staff_id,lock_date,active_marker) "
                "VALUES (%s,%s,%s,%s,1)",
                [(old_lock,segment_id,staff_id,day) for day in formula_dates],
            )
            cursor.execute(
                "INSERT INTO matching_line_interactions(token_hash,plan_id,segment_id,action_scope,"
                "recipient_line_user_id,interaction_status,expires_at_utc) "
                "VALUES (%s,%s,NULL,'customer_decision','fixture-line-synthetic','active','2035-01-01')",
                ("4"*64,predecessor_id),
            )
        connection.commit()

        with connection.cursor() as cursor:
            stale = query_precontract_matching_plan(cursor,case_no)
        assert stale.status == "stale" and stale.can_align
        assert stale.expected_service_dates == tuple(map(str,confirmed_dates))
        with pytest.raises(FullContractPreviewError) as error:
            _load_precontract_plan(
                connection,case_no,MySqlContractContextRepository(connection).load_case_facts(case_no),
            )
        assert error.value.code == "contract_preview_service_dates_stale"

        guard = dict(expected_order_version=1,expected_plan_id=predecessor_id,expected_plan_version=1) if explicit_alignment else {}
        result = sync_precontract_matching_plan_on_order_dates_change(connection,case_no,actor="fixture",**guard)
        assert result.status == "synced" and result.plan_version == 2
        assert result.expected_service_dates == tuple(map(str,confirmed_dates))
        connection.commit()

        with connection.cursor() as cursor:
            cursor.execute("SELECT start_date,end_date FROM orders WHERE case_no=%s",(case_no,))
            assert cursor.fetchone() == {"start_date":confirmed_dates[0],"end_date":confirmed_dates[-1]}
            cursor.execute("SELECT status,is_active FROM caregiver_matching_plans WHERE id=%s",(predecessor_id,))
            assert cursor.fetchone() == {"status":"superseded","is_active":None}
            cursor.execute("SELECT interaction_status FROM matching_line_interactions WHERE plan_id=%s",(predecessor_id,))
            assert cursor.fetchone()["interaction_status"] == "revoked"
            cursor.execute(
                "SELECT assigned_start_date,assigned_end_date FROM caregiver_matching_plan_segments WHERE id=%s",
                (segment_id,),
            )
            assert cursor.fetchone() == {"assigned_start_date":start,"assigned_end_date":formula_dates[-1]}
            cursor.execute(
                "SELECT l.plan_id,d.segment_id,d.lock_date FROM caregiver_availability_lock_days d "
                "JOIN caregiver_availability_locks l ON l.id=d.lock_id "
                "WHERE l.is_active=1 AND d.active_marker=1 ORDER BY d.lock_date",
            )
            rows = cursor.fetchall()
            assert [row["lock_date"] for row in rows] == list(confirmed_dates)
            assert {row["plan_id"] for row in rows} == {result.plan_id}
            assert {row["segment_id"] for row in rows} == {result.matching_segment_id}
            cursor.execute(
                "SELECT service_date FROM confirmed_service_date_days WHERE confirmed_version_id=%s ORDER BY ordinal",
                (confirmation_id,),
            )
            assert tuple(row["service_date"] for row in cursor.fetchall()) == confirmed_dates
            assert read_prior_matching_confirmation(cursor,case_no,result.plan_id)["prior_customer_decision"] == "accepted"
            assert query_precontract_matching_plan(cursor,case_no).status == "unchanged"
        projected = _load_precontract_plan(
            connection,case_no,MySqlContractContextRepository(connection).load_case_facts(case_no),
        )
        assert projected["segments"][0]["assigned_end_date"] == confirmed_dates[-1]
        assert tuple(day for _,day in projected["allocations"]) == confirmed_dates
        replay = sync_precontract_matching_plan_on_order_dates_change(connection,case_no,actor="fixture")
        assert replay.status == "unchanged" and replay.plan_id == result.plan_id
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM caregiver_matching_plans WHERE case_no=%s",(case_no,))
            assert cursor.fetchone()["n"] == 2
    finally:
        connection.close()


@pytest.mark.parametrize("accepted,retain_old", [(False,False),(True,True),(True,False)])
def test_rest_mode_change_requires_explicit_confirmation_across_connections(accepted,retain_old):
    """Actual profile, Orders confirmation, matching and signing workflows."""
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
    from infrastructure.mysql.contract_full_preview_repository import (
        FullContractPreviewError, _load_precontract_plan,
    )
    from infrastructure.mysql.contract_signing_date_repository import MySqlContractSigningDateRepository
    from infrastructure.mysql.precontract_matching_plan_sync import (
        query_precontract_matching_plan, sync_precontract_matching_plan_on_order_dates_change,
    )
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.client_profile.application import ClientProfileApplication
    from subsystems.client_profile.mysql_unit_of_work import ClientProfileUnitOfWork
    from subsystems.contract_signing.signing_date_workflow import ContractSigningDateWorkflow
    from subsystems.contract_signing.external_signing_contracts import ExternalSigningTypedError

    database = f"{DATABASE}_mr_{int(accepted)}_{int(retain_old)}"
    bootstrap(_arguments(database))
    connection = _connect(database)
    case_no = "SYN-REST-RECONFIRM"
    old = (date(2026,9,5),date(2026,9,6))
    suggested = (date(2026,9,5),date(2026,9,7))
    chosen = old if retain_old else suggested
    def confirm(conn, dates, label):
        workflow = _workflow(conn)
        facts = workflow.query(case_no)
        preview = workflow.preview(case_no, dates)
        kwargs = dict(expected_order_version=facts.order_version,
                      expected_scheduling_version=facts.scheduling_version,
                      preview_fingerprint=preview.candidate.fingerprint.value,
                      actor="fixture",reason="explicit confirmation",idempotency_key=f"{case_no}:{label}")
        receipt = workflow.apply(case_no,dates,**kwargs)
        assert workflow.apply(case_no,dates,**kwargs) == receipt
        return receipt

    try:
        _seed_order(connection,case_no,"洽談中")
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET start_date=%s,end_date=%s WHERE case_no=%s",
                           (old[0],old[-1],case_no))
        connection.commit()
        initial = confirm(connection,old,"initial")
        original_plan,original_segment,_ = _seed_unsigned_matching_plan(
            connection,case_no,accepted=accepted,start=old[0],work_dates=old,
        )
        plan_before = _owner_snapshot(connection,case_no)
        app = ClientProfileApplication(lambda:ClientProfileUnitOfWork(connection))
        current = app.query_admin(case_no)
        changes = {"service_type":"休周日"}
        preview = app.preview_admin(case_no,changes,ExpectedVersion(current.version))
        receipt = app.apply_admin(case_no,changes,ExpectedVersion(current.version),ActorContext("fixture"),
                                  "rest change",preview.preview_fingerprint,
                                  IdempotencyKey(case_no),CorrelationId(case_no))
        pending = receipt.matching_plan_synces[0]
        assert pending["status"] == "manual_required" and pending["requires_date_reconfirmation"]
        assert tuple(pending["expected_service_dates"]) == tuple(map(str,suggested))
    finally:
        connection.close()

    # Verify the pending state is derived from committed history, not a transient
    # profile response, and that manual signing cannot bypass it.
    connection = _connect(database)
    try:
        assert _owner_snapshot(connection,case_no) == plan_before
        with connection.cursor() as cursor:
            pending = query_precontract_matching_plan(cursor,case_no)
            assert pending.status == "manual_required" and pending.requires_date_reconfirmation
            assert pending.plan_id == original_plan and pending.matching_segment_id == original_segment
        with pytest.raises(FullContractPreviewError) as error:
            _load_precontract_plan(connection,case_no,
                                   MySqlContractContextRepository(connection).load_case_facts(case_no))
        assert error.value.code == "contract_preview_service_dates_stale"
        signing = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(connection),
                                               lambda:MySqlUnitOfWork(connection))
        with pytest.raises(ExternalSigningTypedError) as error:
            signing.update(case_no,contract_signing_date=date(2026,9,1),sync_deposit_due_date=False,
                           actor=ActorContext("fixture"),correlation_id=CorrelationId(case_no))
        assert error.value.code == "contract_signing_matching_plan_stale"
        assert signing.query(case_no).contract_signing_date is None
        pending = sync_precontract_matching_plan_on_order_dates_change(connection,case_no,actor="fixture")
        assert pending.status == "manual_required" and pending.requires_date_reconfirmation
        connection.commit()
        confirmation = confirm(connection,chosen,"reconfirm")
        assert confirmation.confirmed_version == initial.confirmed_version+1
        result = confirmation.matching_plan_sync
        assert result.status == ("unchanged" if retain_old else "synced")
        assert not result.requires_date_reconfirmation
    finally:
        connection.close()

    connection = _connect(database)
    try:
        snapshot = _owner_snapshot(connection,case_no)
        assert [row[4] for row in snapshot["versions"]] == [None,1]
        assert tuple(row[2] for row in snapshot["days"]) == old+chosen
        with connection.cursor() as cursor:
            readback = query_precontract_matching_plan(cursor,case_no)
            assert readback.status == "unchanged" and not readback.requires_date_reconfirmation
            assert readback.expected_service_dates == tuple(map(str,chosen))
            cursor.execute("SELECT COUNT(*) AS n FROM caregiver_matching_plans WHERE case_no=%s",(case_no,))
            assert cursor.fetchone()["n"] == (1 if retain_old else 2)
            cursor.execute("SELECT assigned_start_date,assigned_end_date FROM caregiver_matching_plan_segments WHERE id=%s",
                           (original_segment,))
            assert cursor.fetchone() == {"assigned_start_date":old[0],"assigned_end_date":old[-1]}
            if accepted:
                cursor.execute(
                    "SELECT d.lock_date FROM caregiver_availability_lock_days d "
                    "JOIN caregiver_availability_locks l ON l.id=d.lock_id "
                    "WHERE l.plan_id=%s AND l.is_active=1 AND d.active_marker=1 ORDER BY d.lock_date",
                    (readback.plan_id,),
                )
                assert tuple(row["lock_date"] for row in cursor.fetchall()) == chosen
        projected = _load_precontract_plan(connection,case_no,
                                           MySqlContractContextRepository(connection).load_case_facts(case_no))
        assert tuple(day for _,day in projected["allocations"]) == chosen
    finally:
        connection.close()
