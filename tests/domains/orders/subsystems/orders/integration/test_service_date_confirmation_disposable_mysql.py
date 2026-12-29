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


@pytest.mark.parametrize("month_day,rest_day,explicit_alignment,already_aligned", [
    ("2027-05-29", "2027-06-09", True, False),
    ("2027-01-28", "2027-02-01", False, False),
    ("2027-05-03", "2027-06-09", True, True),
])
def test_precontract_sync_real_confirmed_holiday_calendar_and_lineage(
    month_day, rest_day, explicit_alignment, already_aligned,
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

    database = f"{DATABASE}_mc_44" if already_aligned else f"{DATABASE}_mc_{int(explicit_alignment)}"
    bootstrap(_arguments(database))
    connection = _connect(database)
    case_no = "SYN-CALENDAR-ALIGN"
    start = date.fromisoformat(month_day)
    holiday = date.fromisoformat(rest_day)
    # Fixture dates are explicit Orders confirmation; do not reuse the new
    # resolver to derive expected values for its own acceptance test.
    service_days = 44 if already_aligned else 20
    confirmed_dates = tuple(
        day for i in range(70)
        if (day := start + timedelta(days=i)).weekday() != 6 and day != holiday
    )[:service_days]
    formula_dates = calculate_service_dates(start, service_days, "休周日", ())
    plan_dates = confirmed_dates if already_aligned else formula_dates
    assert confirmed_dates != formula_dates
    assert holiday in formula_dates and holiday not in confirmed_dates
    if already_aligned:
        assert confirmed_dates[-1] == date(2027,6,23)
    elif explicit_alignment:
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
                "UPDATE orders SET start_date=%s,end_date=%s,service_days=%s,custom_rest_dates=NULL "
                "WHERE case_no=%s", (start,plan_dates[-1],service_days,case_no),
            )
            cursor.execute(
                "INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
                "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id,reason) "
                "VALUES (%s,3,1,0,%s,%s,1,'fixture','holiday confirmation')",
                (case_no, service_days, "2"*64),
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
                (case_no,start,plan_dates[-1]),
            )
            predecessor_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
                "VALUES (%s,1,%s,%s,%s)", (predecessor_id,staff_id,start,plan_dates[-1]),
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
                [(old_lock,segment_id,staff_id,day) for day in plan_dates],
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
        if already_aligned:
            assert stale.status == "unchanged" and not stale.can_align
            assert stale.expected_service_dates == tuple(map(str,confirmed_dates))
            result = sync_precontract_matching_plan_on_order_dates_change(
                connection,case_no,actor="fixture",
                expected_order_version=1,expected_plan_id=predecessor_id,expected_plan_version=1,
            )
            assert result.status == "unchanged" and result.plan_id == predecessor_id
            connection.commit()
            projected = _load_precontract_plan(
                connection,case_no,MySqlContractContextRepository(connection).load_case_facts(case_no),
            )
            assert tuple(day for _,day in projected["allocations"]) == confirmed_dates
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) AS n FROM caregiver_matching_plans WHERE case_no=%s",(case_no,))
                assert cursor.fetchone()["n"] == 1
                cursor.execute("SELECT lock_date FROM caregiver_availability_lock_days "
                               "WHERE lock_id=%s AND active_marker=1 ORDER BY lock_date",(old_lock,))
                assert tuple(row["lock_date"] for row in cursor.fetchall()) == confirmed_dates
            return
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
    # profile response. Recording a date alone neither resolves nor locks it.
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
        recorded = signing.update(case_no,contract_signing_date=date(2026,9,1),sync_deposit_due_date=False,
                                  actor=ActorContext("fixture"),correlation_id=CorrelationId(case_no))
        assert recorded.state.contract_signing_date == date(2026,9,1)
        assert signing.query(case_no).contract_signing_date == date(2026,9,1)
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


def test_confirmed_service_dates_sync_only_open_unfrozen_due_dates_and_replay():
    """Actual confirmation writers, locks, finance events/outbox and reminders (P1-3)."""
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    database = f"{DATABASE}_date_due_sync"
    bootstrap(_arguments(database))
    conn = _connect(database)
    try:
        def seed_finance(case_no, frozen, has_second):
            with conn.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,4)", (case_no,),
                )
                second = date(2026,10,3) if has_second else None
                terms_key = f"{case_no}:override"
                cursor.execute(
                    "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
                    "deposit_due_date,first_payment_due_date,second_payment_due_date,expected_account_version,source_event_identity,"
                    "idempotency_key,actor,reason) VALUES(%s,'synthetic',300,1,'2026-09-06','2026-09-18',%s,3,%s,%s,"
                    "'fixture','synthetic dates')", (case_no, second, f"deposit-gate-override:{terms_key}", terms_key),
                )
                cursor.execute(
                    "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
                    "deposit_due_date,first_payment_due_date,second_payment_due_date,current_event_id) "
                    "VALUES(%s,'synthetic',300,1,'2026-09-06','2026-09-18',%s,%s)", (case_no, second, cursor.lastrowid),
                )
                stages = {"deposit": date(2026,9,6), "first": date(2026,9,18)}
                if second:
                    stages["second"] = second
                for stage, due in stages.items():
                    identity = f"{case_no}:{stage}"
                    cursor.execute(
                        "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
                        "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
                        "idempotency_key,actor,reason) VALUES(%s,%s,%s,'receivable_from_client','established',0,600,%s,"
                        "%s,3,%s,'fixture','synthetic principal')",
                        (identity, case_no, stage, due, identity, f"{identity}:seed"),
                    )
                    cursor.execute(
                        "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
                        "due_date,status,current_event_id,projection_version) VALUES(%s,%s,%s,'receivable_from_client',"
                        "600,%s,'open',%s,1)", (identity, case_no, stage, due, cursor.lastrowid),
                    )
                    cursor.execute(
                        "INSERT INTO line_delivery_tasks(recipient_type,recipient_identity,message_kind,payload_snapshot,"
                        "payload_fingerprint,scheduled_at_utc,source_aggregate_type,source_aggregate_identity,idempotency_key,"
                        "correlation_id,processing_status,completed_attempts) VALUES('user','synthetic','text',"
                        "'{\"type\":\"text\",\"text\":\"synthetic\"}',%s,'2026-09-02 01:00:00',"
                        "'client_payment_initial_reminder',%s,%s,'synthetic','pending',0)",
                        ("a"*64, identity, f"{identity}:reminder"),
                    )
                if frozen == "manual":
                    cursor.execute(
                        "INSERT INTO client_finance_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
                        "VALUES(%s,%s,'manual',600,600)", (f"{case_no}:first", case_no),
                    )
                elif frozen == "noncash":
                    cursor.execute(
                        "INSERT INTO client_finance_noncash_events(case_no,target_identity,target_kind,action,original_ntd,"
                        "amount_ntd,before_remaining_ntd,after_remaining_ntd,operation_key,command_digest,actor,reason,confirmed_on) "
                        "VALUES(%s,%s,'obligation','loss',600,100,600,500,%s,%s,'fixture','synthetic','2026-09-02')",
                        (case_no, f"{case_no}:first", f"{case_no}:noncash", "b"*64),
                    )
                elif frozen == "reversed":
                    cursor.execute(
                        "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
                        "reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,'receipt',100,'2026-09-01',"
                        "%s,%s,'fixture','synthetic')", (case_no, case_no, f"{case_no}:received"),
                    )
                    original = cursor.lastrowid
                    cursor.execute(
                        "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,"
                        "allocation_ordinal) VALUES(%s,%s,100,1)", (original, f"{case_no}:deposit"),
                    )
                    cursor.execute(
                        "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
                        "reconciliation_reference,idempotency_key,actor,reason,reversal_of_entry_id) VALUES"
                        "(%s,'reversal',100,'2026-09-02',%s,%s,'fixture','synthetic',%s)",
                        (case_no, case_no, f"{case_no}:reversed", original),
                    )
                    cursor.execute(
                        "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,"
                        "allocation_ordinal) VALUES(%s,%s,100,1)", (cursor.lastrowid, f"{case_no}:deposit"),
                    )
            conn.commit()
            return stages

        def finance_snapshot(case_no):
            with _connect(database) as reader, reader.cursor() as cursor:
                return {
                    "account": _read_rows(cursor, "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s", case_no),
                    "terms": _read_rows(cursor, "SELECT deposit_due_date,first_payment_due_date,second_payment_due_date,"
                                        "policy_version,client_hourly_rate_ntd,deposit_service_days FROM client_payment_terms WHERE case_no=%s", case_no),
                    "obligations": _read_rows(cursor, "SELECT obligation_type,due_date,amount_due_ntd,status,projection_version "
                                              "FROM client_obligations WHERE case_no=%s ORDER BY obligation_type", case_no),
                    "term_events": _read_rows(cursor, "SELECT expected_account_version,source_event_identity "
                                              "FROM client_payment_terms_events WHERE case_no=%s ORDER BY id", case_no),
                    "obligation_events": _read_rows(cursor, "SELECT obligation_type,before_amount_ntd,after_amount_ntd,"
                                                    "before_due_date,after_due_date,expected_account_version FROM client_obligation_events "
                                                    "WHERE case_no=%s ORDER BY id", case_no),
                    "outbox": _read_rows(cursor, "SELECT intent_type,intent_key FROM client_finance_outbox WHERE case_no=%s ORDER BY id", case_no),
                    "reminders": _read_rows(cursor, "SELECT source_aggregate_identity,processing_status,completed_attempts,error_code "
                                            "FROM line_delivery_tasks WHERE source_aggregate_identity IN "
                                            "(SELECT obligation_identity FROM client_obligations WHERE case_no=%s) ORDER BY id", case_no),
                }

        for handoff, has_second in (("none",True),("none",False),("manual",True),("noncash",True),("reversed",True)):
            case_no = f"SYN-DUE-{handoff}-{int(has_second)}"
            _seed_order(conn, case_no, "洽談中")
            old_stages = seed_finance(case_no, handoff, has_second)
            before = finance_snapshot(case_no)
            dates = (date(2026,9,5), date(2026,9,7))
            workflow = _workflow(conn)
            preview = workflow.preview(case_no, dates)
            kwargs = dict(expected_order_version=1, expected_scheduling_version=0,
                          preview_fingerprint=preview.candidate.fingerprint.value,
                          actor="fixture", reason="核對服務日期", idempotency_key=f"{case_no}:confirm")
            receipt = workflow.apply(case_no, dates, **kwargs)
            after = finance_snapshot(case_no)
            if handoff != "none":
                assert receipt.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
                assert after == before
            else:
                assert receipt.accounting_freeze_reminder is None
                assert after["account"] == ((5,),)
                expected = {"deposit": date(2026,9,5), "first": date(2026,9,5)}
                if has_second:
                    expected["second"] = date(2026,9,20)
                assert after["terms"] == ((expected["deposit"], expected["first"], expected.get("second"), "synthetic",300,1),)
                assert {row[0]: row[1:] for row in after["obligations"]} == {
                    stage: (due,600,"open",2) for stage, due in expected.items()
                }
                assert after["term_events"][-1][0] == 4
                assert after["term_events"][-1][1].startswith("service-date-due-sync:")
                new_events = after["obligation_events"][len(before["obligation_events"]):]
                assert {row[0]: row[1:] for row in new_events} == {
                    stage: (600,600,old_stages[stage],due,4) for stage, due in expected.items()
                }
                assert len(after["outbox"]) == 1
                assert all(row[1:] == ("cancelled",0,"superseded_by_payment_due_date") for row in after["reminders"])
            assert workflow.apply(case_no, dates, **kwargs) == receipt
            conn.commit()
            assert finance_snapshot(case_no) == after
            with conn.cursor() as cursor:
                cursor.execute("SELECT start_date,end_date FROM orders WHERE case_no=%s", (case_no,))
                assert tuple(cursor.fetchone().values()) == dates
            conn.commit()

        # Real Terms Apply with no amount/input changes must not be rejected
        # merely because accounts exist. It borrows the same date-only writer.
        from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
        from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
        from subsystems.orders.terms_workflow import OrderTermsWorkflow, OrderTermsApplyRequest
        from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
        from datetime import datetime, timezone
        class Clock:
            def now(self): return datetime(2026,9,1,tzinfo=timezone.utc)
        for frozen, amount_impact in (("none",False),("manual",False),("none",True)):
            case_no = f"SYN-TERMS-DUE-{frozen}-{int(amount_impact)}"
            _seed_order(conn, case_no, "洽談中")
            _seed_confirmed_dates(conn, case_no)
            seed_finance(case_no, frozen, True)
            before = finance_snapshot(case_no)
            repo = MySqlOrderTermsRepository(conn)
            terms = repo.load_order_terms(case_no).terms
            if amount_impact:
                from dataclasses import replace
                from shared_kernel.money import MoneyNTD
                terms = replace(terms, floor_fee=MoneyNTD(100))
            wf = OrderTermsWorkflow(repo, lambda: MySqlUnitOfWork(conn), Clock())
            selected = (date(2026,9,5), date(2026,9,7))
            preview = wf.preview(case_no, terms, replacement_service_dates=selected)
            if amount_impact:
                assert preview.client_finance_impact.payment_terms.first_payment_due_date == selected[0]
                assert preview.client_finance_impact.resulting_account_version == 5
            else:
                assert preview.client_finance_impact is None
            req = OrderTermsApplyRequest(case_no, terms, ExpectedVersion(preview.order_version),
                ExpectedVersion(preview.scheduling_version),
                ExpectedVersion(preview.client_finance_version) if preview.client_finance_version is not None else None,
                None, preview.fingerprint,
                IdempotencyKey(f"{case_no}:terms"), ActorContext("fixture"),
                "只改已確認服務日期", CorrelationId(f"{case_no}:terms"),
                requires_formal_apply=True, replacement_service_dates=selected)
            receipt = wf.apply(req)
            after = finance_snapshot(case_no)
            if frozen == "manual":
                assert receipt.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
                assert after == before
            else:
                assert receipt.client_finance_version == 5
                assert after["account"] == ((5,),)
                assert len(after["term_events"]) == len(before["term_events"])+1
                assert len(after["outbox"]) == 1
                if not amount_impact:
                    assert all(row[2:4] == (600,"open") for row in after["obligations"])
                else:
                    assert after["terms"][0][1] == selected[0]
                    assert not after["term_events"][-1][1].startswith("service-date-due-sync:")
            assert wf.apply(req) == receipt
            conn.commit()
            assert finance_snapshot(case_no) == after
    finally:
        conn.close()


def _seed_sync_deposit(cursor, case_no, deposit_due, *, projected):
    identity = f"{case_no}-deposit"
    cursor.execute(
        "INSERT INTO client_obligation_events (obligation_identity,case_no,obligation_type,direction,event_type,"
        "before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,source_event_identity,"
        "expected_account_version,idempotency_key,actor,reason) VALUES (%s,%s,'deposit',"
        "'receivable_from_client','established',0,2400,NULL,%s,%s,0,%s,'test','fixture')",
        (identity, case_no, deposit_due, f"{identity}-source", f"{identity}-idem"),
    )
    event_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_obligations (obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
        "due_date,status,current_event_id,projection_version) VALUES (%s,%s,'deposit',"
        "'receivable_from_client',0,%s,'settled',%s,1)",
        (identity, case_no, deposit_due, event_id),
    )
    cursor.execute(
        "INSERT INTO client_ledger_entries (case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
        "idempotency_key,actor,reason) VALUES (%s,'receipt',2400,%s,%s,%s,'test','fixture')",
        (case_no, date(2026, 9, 1), f"{identity}-receipt", f"{identity}-ledger-idem"),
    )
    ledger_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_ledger_obligation_allocations (ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
        "VALUES (%s,%s,2400,1)",
        (ledger_id, identity),
    )
    if not projected:
        return
    cursor.execute(
        "INSERT INTO client_deposit_settlement_projection (case_no,deposit_obligation_identity,settlement_state,"
        "contracted_amount_ntd,allocated_net_amount_ntd,settlement_identity,source_fingerprint,"
        "projection_version,latest_ledger_entry_id) VALUES (%s,%s,'settled',2400,2400,%s,%s,1,%s)",
        (case_no, identity, "b" * 64, "c" * 64, ledger_id),
    )


@pytest.mark.parametrize("projected", [False, True])
def test_same_caregiver_atomic_date_alignment_preserves_paid_deposit(projected, monkeypatch):
    """Actual MySQL ledger, immutable successor, same-staff reservation and standalone release."""
    import json
    from infrastructure.mysql.precontract_matching_plan_sync import (
        query_precontract_matching_plan, sync_precontract_matching_plan_on_order_dates_change,
    )
    from infrastructure.mysql.client_receipt_reconciliation_repository import MySqlClientReceiptReconciliationRepository
    from subsystems.scheduling import availability_lock_release_workflow as release

    database = f"{DATABASE}_paid_sync_{int(projected)}"
    bootstrap(_arguments(database))
    case_no = "SYN-PAID-SYNC"
    connection = _connect(database)

    def finance_snapshot(conn):
        with conn.cursor() as cursor:
            rows = []
            for table in ("client_finance_accounts", "client_obligation_events",
                          "client_obligations", "client_ledger_entries",
                          "client_ledger_obligation_allocations", "client_deposit_settlement_projection"):
                # Isolated database contains only this synthetic case.
                cursor.execute(f"SELECT * FROM {table}")
                rows.append(tuple(cursor.fetchall()))
            return tuple(rows)

    try:
        _seed_order(connection, case_no, "洽談中")
        _seed_confirmed_dates(connection, case_no)
        old_plan, _, staff = _seed_unsigned_matching_plan(
            connection, case_no, accepted=True, work_dates=(date(2026, 9, 3),),
        )
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET contract_signing_date='2026-09-01' WHERE case_no=%s", (case_no,))
            cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,1)", (case_no,))
            _seed_sync_deposit(cursor, case_no, date(2026, 9, 2), projected=projected)
            cursor.execute("SELECT id FROM caregiver_availability_locks WHERE plan_id=%s", (old_plan,))
            old_lock = cursor.fetchone()["id"]
        connection.commit()
        before = finance_snapshot(connection)
        with connection.cursor() as cursor:
            stale = query_precontract_matching_plan(cursor, case_no)
        assert stale.status == "stale" and stale.can_align and stale.reason_code == "dates_out_of_sync"
        result = sync_precontract_matching_plan_on_order_dates_change(
            connection, case_no, actor="fixture", expected_order_version=1,
            expected_plan_id=old_plan, expected_plan_version=1,
        )
        assert result.status == "synced" and result.plan_version == 2
        connection.commit()
    finally:
        connection.close()

    reader = _connect(database)
    try:
        assert finance_snapshot(reader) == before
        with reader.cursor() as cursor:
            cursor.execute("SELECT status,is_active FROM caregiver_availability_locks WHERE id=%s", (old_lock,))
            assert cursor.fetchone() == {"status": "released", "is_active": None}
            cursor.execute("SELECT payload FROM caregiver_availability_lock_events "
                           "WHERE lock_id=%s AND event_type='lock_released'", (old_lock,))
            payload = json.loads(cursor.fetchone()["payload"])
            assert payload["deposit_preserved_on_date_sync"] is True
            assert "finance_confirmation" not in payload
            cursor.execute("SELECT l.id,d.staff_id,d.lock_date FROM caregiver_availability_locks l "
                           "JOIN caregiver_availability_lock_days d ON d.lock_id=l.id "
                           "WHERE l.plan_id=%s AND l.is_active=1 AND d.active_marker=1 ORDER BY d.lock_date",
                           (result.plan_id,))
            new_locks = cursor.fetchall()
            assert [(row["staff_id"], row["lock_date"]) for row in new_locks] == [
                (staff, date(2026, 9, 3)), (staff, date(2026, 9, 4))]
            assert len({row["id"] for row in new_locks}) == 1
            new_lock = new_locks[0]["id"]
            assert query_precontract_matching_plan(cursor, case_no).status == "unchanged"
        reader.commit()
    finally:
        reader.close()

    monkeypatch.setattr(release, "get_connection", lambda: _connect(database))
    monkeypatch.setattr(release, "get_unreceived_deposit_confirmation",
        lambda conn, case: MySqlClientReceiptReconciliationRepository(conn).query_unreceived_deposit(case))
    if projected:
        blocked = release.preview_caregiver_availability_lock_release(case_no, result.plan_id, new_lock)
        assert not blocked["apply_allowed"] and blocked["blockers"] == ["deposit_not_zero"]
    else:
        with pytest.raises(ValueError, match="unreceived deposit not confirmed"):
            release.preview_caregiver_availability_lock_release(case_no, result.plan_id, new_lock)


@pytest.mark.parametrize(("blocked_status", "retry_actor"), [
    ("manual_required", "first-admin"),
    ("conflict", "other-admin"),
])
def test_matching_alignment_receipts_only_persist_after_synced(blocked_status, retry_actor):
    """Real endpoint application, independent transactions, claim/receipt readback."""
    import json
    from api.dependencies.order_terms import OrderTermsApplication

    database = f"{DATABASE}_align_{'manual' if blocked_status == 'manual_required' else 'conflict'}"
    bootstrap(_arguments(database))
    case = "SYN-ALIGN-RECEIPT"
    key = f"{case}:key"
    setup = _connect(database)
    try:
        _seed_order(setup, case, "洽談中")
        # An accepted predecessor only covers 9/3, while the order expects
        # both days. Manual scenario lacks confirmation; conflict scenario has
        # confirmed dates alongside a new 9/4 hard occupancy conflict.
        plan, _, staff = _seed_unsigned_matching_plan(
            setup, case, accepted=True, work_dates=(date(2026, 9, 3),),
        )
        if blocked_status == "conflict":
            _seed_confirmed_dates(setup, case)
            with setup.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO scheduling_staff_unavailability_blocks(staff_id,block_kind,start_date,end_date,reason,created_by) "
                    "VALUES (%s,'long_leave','2026-09-04','2026-09-04','synthetic conflict','fixture')", (staff,),
                )
                block = cursor.lastrowid
            setup.commit()
    finally:
        setup.close()

    expected = dict(expected_order_version=1, expected_plan_id=plan, expected_plan_version=1)

    def align(actor, operation_key=key, versions=expected):
        connection = _connect(database)
        try:
            return OrderTermsApplication(connection, repository=None, workflow=None).align_matching_plan(
                case, actor=actor, key=operation_key, **versions,
            )
        finally:
            connection.close()

    def readback(operation_key=key):
        connection = _connect(database)
        try:
            with connection.cursor() as cursor:
                result = []
                for table in ("application_command_claims", "admin_command_receipts"):
                    cursor.execute(f"SELECT * FROM {table} WHERE idempotency_key=%s", (operation_key,))
                    result.append(tuple(cursor.fetchall()))
                cursor.execute(
                    "SELECT id,version,status,is_active FROM caregiver_matching_plans WHERE case_no=%s ORDER BY id", (case,),
                )
                return (*result, tuple(cursor.fetchall()))
        finally:
            connection.close()

    before = readback()
    assert before[:2] == ((), ())
    result = align("first-admin")
    assert result["status"] == blocked_status
    assert readback() == before  # Includes the underlying claim, not only receipts.

    correction = _connect(database)
    try:
        if blocked_status == "manual_required":
            _seed_confirmed_dates(correction, case)
        else:
            with correction.cursor() as cursor:
                cursor.execute(
                    "UPDATE scheduling_staff_unavailability_blocks SET status='cancelled',cancelled_by='fixture',"
                    "cancelled_at=UTC_TIMESTAMP(6) WHERE id=%s", (block,),
                )
            correction.commit()
    finally:
        correction.close()

    result = align(retry_actor)
    assert result["status"] == "synced" and result["plan_version"] == 2
    after = readback()
    assert len(after[0]) == len(after[1]) == 1 and len(after[2]) == 2
    assert after[1][0]["actor"] == retry_actor
    assert after[2][0] == {"id": plan, "version": 1, "status": "superseded", "is_active": None}
    assert after[2][1] == {
        "id": result["plan_id"], "version": 2, "status": "accepted", "is_active": 1,
    }
    assert align(retry_actor) == json.loads(json.dumps(result))
    with pytest.raises(ValueError, match="matching_plan_sync_idempotency_conflict"):
        align("third-admin")
    assert readback() == after

    # Even a known-aligned fresh request reports unchanged but owns no receipt.
    no_change_key = f"{key}:unchanged"
    current = _connect(database)
    try:
        with current.cursor() as cursor:
            cursor.execute("SELECT lifecycle_version FROM orders WHERE case_no=%s", (case,))
            order_version = cursor.fetchone()["lifecycle_version"]
    finally:
        current.close()
    no_change = align(
        "third-admin", no_change_key,
        dict(expected_order_version=order_version, expected_plan_id=result["plan_id"], expected_plan_version=2),
    )
    assert no_change["status"] == "unchanged"
    assert readback(no_change_key)[:2] == ((), ())
    assert readback() == after
