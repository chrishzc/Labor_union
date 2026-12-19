"""Issue #337 real HTTP/Application/MySQL acceptance for empty service time."""

from argparse import Namespace
from datetime import date, datetime, time, timedelta
import os
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pymysql

from api.dependencies.admin_auth import require_admin, require_system_admin
from api.dependencies.admin_auth import require_persisted_admin
from api.dependencies.order_intake_terms_bootstrap import get_order_intake_terms_bootstrap_application
from api.dependencies.order_terms import OrderTermsApplication, get_order_terms_application
from api.routes.order_intake_terms_bootstrap import router as intake_terms_router
from api.routes.order_schedule_calculation import router as schedule_calculation_router
from api.routes.order_terms import router
from domains.bootstrap.case_architecture import CaseArchitectureBootstrapIntent, ClientPaymentTermsRootFacts
from domains.case_import.case_import import (
    CaseImportIntent,
    ClientImportAttribute,
    ImportedOrderRootFacts,
)
from domains.scheduling.assignment_plan import StaffOccupancyFact
from infrastructure.mysql.case_import_repository import CaseImportMySqlUnitOfWork, MySqlCaseImportRepository
from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.mysql_adapter import DB_CONFIG
from infrastructure.mysql.nas_mutations import ensure_nas_procedures
from infrastructure.mysql.order_intake_terms_bootstrap_repository import MySqlOrderIntakeTermsBootstrapRepository
from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.case_import.case_import_workflow import ApplyCaseImport, CaseImportWorkflow
from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService
from subsystems.orders.terms_workflow import OrderTermsWorkflow
from subsystems.orders.order_intake_terms_bootstrap import OrderIntakeTermsBootstrapApplication


_DATABASE = f"lu_test_issue337_terms_{os.getpid()}"
_CASE_NO = "ISSUE-337-MYSQL"


def _arguments() -> Namespace:
    assert DB_CONFIG["host"] in {"127.0.0.1", "localhost"}
    return Namespace(
        host=DB_CONFIG["host"],
        port=DB_CONFIG["port"],
        user=DB_CONFIG["user"],
        password=DB_CONFIG["password"],
        database=_DATABASE,
        confirm_database=_DATABASE,
    )


def _connect():
    return pymysql.connect(
        host=DB_CONFIG["host"],
        port=DB_CONFIG["port"],
        user=DB_CONFIG["user"],
        password=DB_CONFIG["password"],
        database=_DATABASE,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def _drop_database() -> None:
    assert _DATABASE.startswith("lu_test_issue337_terms_")
    connection = pymysql.connect(
        host=DB_CONFIG["host"],
        port=DB_CONFIG["port"],
        user=DB_CONFIG["user"],
        password=DB_CONFIG["password"],
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{_DATABASE}`")
    finally:
        connection.close()


def _intent(service_days: int = 5, *, case_no: str = _CASE_NO) -> CaseImportIntent:
    start_date = date(2026, 10, 1)
    payment_terms = ClientPaymentTermsRootFacts(
        "issue337-client-policy-v1",
        MoneyNTD(400),
        5,
        date(2026, 9, 20),
        start_date,
    )
    attributes = tuple(sorted(
        (
            ClientImportAttribute("case_no", case_no),
            ClientImportAttribute("created_at", datetime(2026, 9, 1, 9, 0)),
            ClientImportAttribute("identity_status", "一般市民"),
            ClientImportAttribute("name", "Issue 337 合成客戶"),
            ClientImportAttribute("service_time", "09:00-17:00"),
        ),
        key=lambda attribute: attribute.name,
    ))
    order = ImportedOrderRootFacts(
        case_no,
        service_days,
        8,
        start_date,
        start_date + timedelta(days=service_days - 1),
        time(9),
        time(17),
        0,
        False,
    )
    return CaseImportIntent(
        case_no,
        attributes,
        order,
        CaseArchitectureBootstrapIntent(
            case_no,
            payment_terms,
            "issue337-approved-rates-v1",
        ),
    )


def _seed(
    connection, service_days: int = 5, *, empty_service_time: bool = True, case_no: str = _CASE_NO,
) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO payroll_rate_policies "
            "(policy_version,policy_kind,hourly_rate_ntd,effective_from) "
            "SELECT 'issue337-approved-rates-v1','citizen',300,'2026-01-01' "
            "WHERE NOT EXISTS (SELECT 1 FROM payroll_rate_policies "
            "WHERE policy_version='issue337-approved-rates-v1')"
        )
    connection.commit()
    intent = _intent(service_days, case_no=case_no)
    workflow = CaseImportWorkflow(
        MySqlCaseImportRepository(connection),
        lambda: CaseImportMySqlUnitOfWork(connection),
    )
    preview = workflow.preview(intent, CorrelationId("issue337-import-preview"))
    workflow.apply(ApplyCaseImport(
        intent,
        ExpectedVersion(0),
        preview.fingerprint,
        IdempotencyKey("issue337-import" if case_no == _CASE_NO else f"issue337-import:{case_no}"),
        ActorContext("issue337-acceptance"),
        "create isolated acceptance roots",
        CorrelationId("issue337-import"),
    ))
    if not empty_service_time:
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE orders SET service_start_time=NULL,service_end_time=NULL,"
            "service_end_day_offset=NULL WHERE case_no=%s",
            (case_no,),
        )
        assert cursor.rowcount == 1
    connection.commit()


def _seed_effective_assignment(
    connection, service_days: int = 5, *, case_no: str = _CASE_NO,
) -> int:
    service_dates = tuple(date(2026, 10, 1) + timedelta(days=day) for day in range(service_days))
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO staff(name,status) VALUES (%s,'active')",
            ("Issue 338 合成月嫂",),
        )
        staff_id = int(cursor.lastrowid)
        cursor.execute(
            "INSERT INTO scheduling_generations "
            "(case_no,generation_number,resulting_aggregate_version,status,effective_marker,"
            "created_by,change_reason) VALUES (%s,1,1,'effective',1,%s,%s)",
            (case_no, "issue338-acceptance", "initial effective assignment"),
        )
        generation_id = int(cursor.lastrowid)
        cursor.execute(
            "UPDATE scheduling_aggregates SET aggregate_version=1,generation_counter=1,"
            "effective_generation_id=%s WHERE case_no=%s",
            (generation_id, case_no),
        )
        assert cursor.rowcount == 1
        cursor.execute(
            "INSERT INTO case_staff_assignments "
            "(case_no,generation_id,candidate_key,staff_id,assignment_sequence,"
            "assigned_start_date,assigned_end_date,floor_fee_allocated,status) "
            "VALUES (%s,%s,%s,%s,1,%s,%s,0,'planned')",
            (
                case_no,
                generation_id,
                f"{case_no}:g1:a1",
                staff_id,
                service_dates[0],
                service_dates[-1],
            ),
        )
        assignment_id = int(cursor.lastrowid)
        for service_date in service_dates:
            cursor.execute(
                "INSERT INTO staff_schedule "
                "(case_no,staff_id,assignment_id,generation_id,work_date,is_work_day,"
                "is_double_pay,effective_marker) VALUES (%s,%s,%s,%s,%s,1,0,1)",
                (case_no, staff_id, assignment_id, generation_id, service_date),
            )
            cursor.execute(
                "INSERT INTO scheduling_effective_occupancy "
                "(staff_id,occupancy_date,generation_id,assignment_id,occupancy_type) "
                "VALUES (%s,%s,%s,%s,'assignment_interval')",
                (staff_id, service_date, generation_id, assignment_id),
            )
        for day in range(1, 8):
            buffer_date = service_dates[-1] + timedelta(days=day)
            cursor.execute(
                "INSERT INTO scheduling_buffer_days "
                "(generation_id,assignment_id,staff_id,buffer_date,status,active_marker) "
                "VALUES (%s,%s,%s,%s,'active',1)",
                (generation_id, assignment_id, staff_id, buffer_date),
            )
            cursor.execute(
                "INSERT INTO scheduling_effective_occupancy "
                "(staff_id,occupancy_date,generation_id,assignment_id,occupancy_type) "
                "VALUES (%s,%s,%s,%s,'buffer')",
                (staff_id, buffer_date, generation_id, assignment_id),
            )
        cursor.execute(
            "INSERT INTO assignment_payroll_rate_snapshots "
            "(assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) "
            "VALUES (%s,'issue337-approved-rates-v1','citizen',300,'fixture')",
            (assignment_id,),
        )
    connection.commit()
    return assignment_id


def _scheduling_snapshot(connection):
    connection.commit()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT aggregate_version,generation_counter,effective_generation_id "
            "FROM scheduling_aggregates WHERE case_no=%s",
            (_CASE_NO,),
        )
        aggregate = dict(cursor.fetchone())
        counts = {}
        for name, statement in {
            "generations": "SELECT COUNT(*) AS total FROM scheduling_generations WHERE case_no=%s",
            "assignments": "SELECT COUNT(*) AS total FROM case_staff_assignments WHERE case_no=%s",
            "schedules": "SELECT COUNT(*) AS total FROM staff_schedule WHERE case_no=%s AND effective_marker=1",
            "buffers": (
                "SELECT COUNT(*) AS total FROM scheduling_buffer_days buffer "
                "JOIN case_staff_assignments assignment ON assignment.id=buffer.assignment_id "
                "WHERE assignment.case_no=%s AND buffer.active_marker=1"
            ),
            "occupancy": (
                "SELECT COUNT(*) AS total FROM scheduling_effective_occupancy occupancy "
                "JOIN scheduling_generations generation ON generation.id=occupancy.generation_id "
                "WHERE generation.case_no=%s"
            ),
            "rebuild_events": "SELECT COUNT(*) AS total FROM scheduling_rebuild_events WHERE case_no=%s",
            "scheduling_receipts": "SELECT COUNT(*) AS total FROM scheduling_command_receipts WHERE case_no=%s",
            "notification_invalidations": (
                "SELECT COUNT(*) AS total FROM scheduling_rebuild_notification_outbox outbox "
                "JOIN scheduling_rebuild_events event ON event.id=outbox.rebuild_event_id "
                "WHERE event.case_no=%s"
            ),
        }.items():
            cursor.execute(statement, (_CASE_NO,))
            counts[name] = int(cursor.fetchone()["total"])
        cursor.execute(
            "SELECT id,generation_id,candidate_key,staff_id,assignment_sequence,"
            "assigned_start_date,assigned_end_date,status FROM case_staff_assignments "
            "WHERE case_no=%s ORDER BY id",
            (_CASE_NO,),
        )
        assignments = tuple(dict(row) for row in cursor.fetchall())
    return aggregate, counts, assignments


def _seed_without_downstream_roots(connection) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clients(case_no,name,identity_status) VALUES (%s,%s,%s)",
            (_CASE_NO, "Issue 337 無下游 roots", "一般市民"),
        )
        client_id = int(cursor.lastrowid)
        cursor.execute(
            "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
            "service_days,service_hours_per_day,requires_cooking,floor_fee,service_start_time,"
            "service_end_time,service_end_day_offset) "
            "VALUES (%s,%s,'洽談中',3,'2026-10-01','2026-10-05',5,8,0,0,NULL,NULL,NULL)",
            (_CASE_NO, client_id),
        )
    connection.commit()


def _snapshot(connection):
    connection.commit()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT start_date,end_date,service_days,service_hours_per_day,requires_cooking,"
            "floor_fee,service_start_time,service_end_time,service_end_day_offset,lifecycle_version "
            "FROM orders WHERE case_no=%s",
            (_CASE_NO,),
        )
        order = dict(cursor.fetchone())
        counts = {}
        for name, statement in {
            "terms_events": "SELECT COUNT(*) AS total FROM order_terms_change_events WHERE case_no=%s",
            "terms_receipts": "SELECT COUNT(*) AS total FROM order_terms_apply_receipts WHERE case_no=%s",
            "lifecycle_events": "SELECT COUNT(*) AS total FROM order_lifecycle_state_events WHERE case_no=%s",
            "payment_terms_events": "SELECT COUNT(*) AS total FROM client_payment_terms_events WHERE case_no=%s",
            "client_obligations": "SELECT COUNT(*) AS total FROM client_obligations WHERE case_no=%s",
            "staff_obligations": "SELECT COUNT(*) AS total FROM staff_obligations WHERE case_no=%s",
            "command_claims": (
                "SELECT COUNT(*) AS total FROM application_command_claims "
                "WHERE command_family='orders_terms' AND aggregate_identity=%s"
            ),
        }.items():
            cursor.execute(statement, (_CASE_NO,))
            counts[name] = int(cursor.fetchone()["total"])
    return order, counts


def _client_finance_snapshot(connection):
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM client_payment_terms WHERE case_no=%s", (_CASE_NO,))
        payment_terms = cursor.fetchone()
        cursor.execute(
            "SELECT * FROM client_obligations WHERE case_no=%s ORDER BY obligation_identity",
            (_CASE_NO,),
        )
        return payment_terms, cursor.fetchall()


def _client(connection) -> TestClient:
    repository = MySqlOrderTermsRepository(connection)
    application = OrderTermsApplication(
        connection,
        repository,
        OrderTermsWorkflow(
            repository,
            lambda: MySqlUnitOfWork(connection),
            FixedBusinessClock(datetime(2026, 9, 22, 12, tzinfo=TAIPEI_TIME_ZONE)),
        ),
    )
    app = FastAPI()
    app.include_router(router)
    app.include_router(intake_terms_router)
    app.include_router(schedule_calculation_router)
    app.dependency_overrides[require_system_admin] = lambda: SimpleNamespace(username="issue337-admin")
    app.dependency_overrides[require_persisted_admin] = lambda: SimpleNamespace(username="issue337-admin")
    app.dependency_overrides[get_order_terms_application] = lambda: application
    from infrastructure.mysql.order_intake_architecture_initializer import MySqlOrderIntakeArchitectureInitializer
    intake_repository = MySqlOrderIntakeTermsBootstrapRepository(connection)
    app.dependency_overrides[get_order_intake_terms_bootstrap_application] = lambda: OrderIntakeTermsBootstrapApplication(
        intake_repository,
        lambda: MySqlUnitOfWork(connection),
        MySqlOrderIntakeArchitectureInitializer(connection).ensure,
    )
    return TestClient(app)


def _data(response, expected_status=200):
    assert response.status_code == expected_status, response.text
    return response.json()["data"]


def _preview(client, terms, **replacement):
    return _data(client.post(
        f"/api/v1/orders/{_CASE_NO}/terms/preview",
        json={"proposed_terms": terms, **replacement},
        headers={"X-Correlation-ID": "issue337-preview"},
    ))


def _apply(client, query, preview, terms, key, *, reason="Issue 337 disposable acceptance", **replacement):
    requires_formal_apply = preview["requires_formal_apply"]
    return client.post(
        f"/api/v1/orders/{_CASE_NO}/terms/apply",
        json={
            "proposed_terms": terms,
            **replacement,
            "expected_order_version": query["order_version"],
            "expected_scheduling_version": query["scheduling_version"],
            # Query also exposes roots outside this Preview's actual read set.
            "expected_client_finance_version": preview["client_finance_version"],
            "expected_payroll_version": preview["payroll_version"],
            "preview_fingerprint": preview["preview_fingerprint"],
            "requires_formal_apply": requires_formal_apply,
            **(
                {"reason": reason}
                if requires_formal_apply and reason is not None
                else {}
            ),
        },
        headers={
            "X-Correlation-ID": key,
            **({"Idempotency-Key": key} if requires_formal_apply else {}),
        },
    )


def test_empty_service_time_round_trips_through_http_application_and_mysql():
    bootstrap(_arguments())
    connection = _connect()
    try:
        _seed(connection)
        client = _client(connection)
        query = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))
        assert query["terms"]["service_time"] == {
            "start_time": None,
            "end_time": None,
            "end_day_offset": None,
        }
        before = _snapshot(connection)

        changed = {**query["terms"], "planned_start_date": "2026-10-02"}
        preview = _preview(client, changed)
        # Orders spec §3.2: moving an existing payment deadline is formal even
        # before assignments exist; complete intake has already formed the
        # deposit obligation and an empty service time must survive.
        assert preview["requires_formal_apply"] is True
        assert preview["client_finance_impact"]["payment_terms"]["first_payment_due_date"] == "2026-10-02"
        actions = preview["client_finance_impact"]["actions"]
        assert [(item["payment_stage"], item["action"]) for item in actions] == [
            ("deposit", "unchanged"), ("first", "unchanged"), ("second", "unchanged"),
        ]
        assert all(item["before_amount"] == item["after_amount"] for item in actions)
        assert preview["payroll_impact"] is None
        assert _snapshot(connection) == before
        receipt = _data(_apply(client, query, preview, changed, "issue337-empty-apply"))
        readback = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))
        after, permanent_counts = _snapshot(connection)

        assert receipt["order_version"] == query["order_version"] + 1
        assert receipt["client_finance_version"] == query["client_finance_version"] + 1
        assert readback["client_finance_version"] == receipt["client_finance_version"]
        assert receipt["scheduling_version"] == query["scheduling_version"]
        assert receipt["scheduling_generation"] == query["scheduling_generation"]
        assert readback["terms"] == changed
        assert after["service_start_time"] is None
        assert after["service_end_time"] is None
        assert after["service_end_day_offset"] is None
        assert after["service_days"] == before[0]["service_days"]
        assert after["service_hours_per_day"] == before[0]["service_hours_per_day"]
        assert after["requires_cooking"] == before[0]["requires_cooking"]
        assert after["floor_fee"] == before[0]["floor_fee"]
        assert permanent_counts == {
            **before[1],
            **{
                name: before[1][name] + 1
                for name in (
                    "terms_events", "terms_receipts", "lifecycle_events",
                    "command_claims", "payment_terms_events",
                )
            },
        }
        assert permanent_counts["client_obligations"] == before[1]["client_obligations"] == 1
        assert permanent_counts["staff_obligations"] == 0
        with connection.cursor() as cursor:
            cursor.execute("SELECT obligation_type FROM client_obligations WHERE case_no=%s", (_CASE_NO,))
            assert {row["obligation_type"] for row in cursor.fetchall()} == {"deposit"}
            cursor.execute(
                "SELECT terms.policy_version,terms.client_hourly_rate_ntd,"
                "terms.deposit_service_days,terms.deposit_due_date,"
                "terms.first_payment_due_date,terms.second_payment_due_date,"
                "event.first_payment_due_date AS event_first_payment_due_date,event.reason "
                "FROM client_payment_terms terms "
                "JOIN client_payment_terms_events event ON event.id=terms.current_event_id "
                "WHERE terms.case_no=%s",
                (_CASE_NO,),
            )
            assert dict(cursor.fetchone()) == {
                "policy_version": "issue337-client-policy-v1",
                "client_hourly_rate_ntd": 400,
                "deposit_service_days": 5,
                "deposit_due_date": date(2026, 9, 20),
                "first_payment_due_date": date(2026, 10, 2),
                "second_payment_due_date": None,
                "event_first_payment_due_date": date(2026, 10, 2),
                "reason": "Issue 337 disposable acceptance",
            }
    finally:
        connection.close()
        _drop_database()


def test_service_time_change_with_existing_client_obligations_round_trips() -> None:
    bootstrap(_arguments())
    connection = _connect()
    try:
        _seed(connection)
        client = _client(connection)
        readback = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))
        assert readback["terms"]["service_time"] == {
            "start_time": None,
            "end_time": None,
            "end_day_offset": None,
        }
        assert readback["terms"]["service_hours_per_day"] == 8
        before = _snapshot(connection)
        finance_before = _client_finance_snapshot(connection)
        payment_terms, obligations = finance_before
        assert payment_terms is not None
        assert any(row["obligation_type"] == "deposit" for row in obligations)

        partial = {
            **readback["terms"],
            "service_time": {
                "start_time": "09:00:00",
                "end_time": None,
                "end_day_offset": 0,
            },
        }
        response = client.post(
            f"/api/v1/orders/{_CASE_NO}/terms/preview",
            json={"proposed_terms": partial},
            headers={"X-Correlation-ID": "issue337-partial"},
        )
        assert response.status_code == 422, response.text
        assert _snapshot(connection) == before
        assert _client_finance_snapshot(connection) == finance_before

        for end_time in ("17:30:00", "17:00:00"):
            clock_change = {
                **readback["terms"],
                "service_time": {
                    "start_time": "09:00:00",
                    "end_time": end_time,
                    "end_day_offset": 0,
                },
            }
            before_preview = _snapshot(connection)
            clock_preview = _preview(client, clock_change)
            assert clock_preview["requires_formal_apply"] is False
            assert clock_preview["client_finance_impact"] is None
            assert clock_preview["payroll_impact"] is None
            assert _snapshot(connection) == before_preview
            assert _client_finance_snapshot(connection) == finance_before

            clock_receipt = _data(_apply(
                client, readback, clock_preview, clock_change, f"issue337-clock-{end_time[:5]}",
            ))
            assert clock_receipt["order_version"] == readback["order_version"] + 1
            expected_readback = {
                **readback,
                "order_version": clock_receipt["order_version"],
                "terms": clock_change,
            }
            readback = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))
            assert readback == expected_readback
            assert readback["terms"]["service_hours_per_day"] == 8
            assert _snapshot(connection)[1] == before[1]
            assert _client_finance_snapshot(connection) == finance_before
    finally:
        connection.close()
        _drop_database()


def test_empty_service_time_survives_date_change_without_downstream_roots():
    bootstrap(_arguments())
    connection = _connect()
    try:
        _seed_without_downstream_roots(connection)
        client = _client(connection)
        preview = _data(client.post(
            f"/api/v1/orders/{_CASE_NO}/intake-terms-bootstrap/preview",
            json={"proposed_start_date": "2026-10-02", "proposed_service_days": 5},
        ))
        assert preview["apply_allowed"] is True
        assert preview["changed_fields"] == ["start_date"]

        receipt = _data(client.post(
            f"/api/v1/orders/{_CASE_NO}/intake-terms-bootstrap/apply",
            json={
                "proposed_start_date": "2026-10-02",
                "proposed_service_days": 5,
                "expected_lifecycle_version": preview["lifecycle_version"],
                "preview_fingerprint": preview["preview_fingerprint"],
                "reason": "Issue 337 no-root acceptance",
            },
            headers={
                "Idempotency-Key": "issue337-no-root-apply",
                "X-Correlation-ID": "issue337-no-root-apply",
            },
        ))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT start_date,service_days,service_hours_per_day,requires_cooking,floor_fee,"
                "service_start_time,service_end_time,service_end_day_offset,lifecycle_version "
                "FROM orders WHERE case_no=%s",
                (_CASE_NO,),
            )
            order = dict(cursor.fetchone())
            counts = {}
            for name, table in {
                "scheduling": "scheduling_aggregates",
                "finance": "client_finance_accounts",
                "payroll": "payroll_case_accounts",
            }.items():
                cursor.execute(f"SELECT COUNT(*) AS total FROM {table} WHERE case_no=%s", (_CASE_NO,))
                counts[name] = int(cursor.fetchone()["total"])

        assert receipt["lifecycle_version"] == 4
        assert order == {
            "start_date": date(2026, 10, 2),
            "service_days": 5,
            "service_hours_per_day": 8.0,
            "requires_cooking": False,
            "floor_fee": 0,
            "service_start_time": None,
            "service_end_time": None,
            "service_end_day_offset": None,
            "lifecycle_version": 4,
        }
        assert counts == {"scheduling": 0, "finance": 0, "payroll": 0}
    finally:
        connection.close()
        _drop_database()


def test_general_terms_date_change_round_trips_without_downstream_roots():
    """Issue #336: the general Terms path must not bootstrap Finance or Payroll."""

    bootstrap(_arguments())
    connection = _connect()
    try:
        _seed_without_downstream_roots(connection)
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO scheduling_aggregates(case_no) VALUES (%s)",
                (_CASE_NO,),
            )
        connection.commit()
        client = _client(connection)
        query = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))
        assert query["client_finance_version"] is None
        assert query["payroll_version"] is None

        changed = {**query["terms"], "planned_start_date": "2026-10-02"}
        preview = _preview(client, changed)
        assert preview["client_finance_version"] is None
        assert preview["payroll_version"] is None
        assert preview["client_finance_impact"] is None
        assert preview["payroll_impact"] is None

        receipt = _data(_apply(
            client,
            query,
            preview,
            changed,
            "issue336-general-terms-no-roots",
        ))
        readback = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))

        assert receipt["client_finance_version"] is None
        assert receipt["payroll_version"] is None
        assert readback["terms"]["planned_start_date"] == "2026-10-02"
        assert readback["client_finance_version"] is None
        assert readback["payroll_version"] is None
        complete = {**readback["terms"], "service_time": {
            "start_time": "21:00:00", "end_time": "05:00:00", "end_day_offset": 1,
        }}
        complete_preview = _preview(client, complete)
        assert complete_preview["requires_formal_apply"] is False
        _data(_apply(client, readback, complete_preview, complete, "issue337-complete-no-roots"))
        complete_readback = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))
        assert complete_readback["terms"]["service_time"] == complete["service_time"]
        assert complete_readback["client_finance_version"] is None
        assert complete_readback["payroll_version"] is None
        with connection.cursor() as cursor:
            for table in ("client_finance_accounts", "payroll_case_accounts"):
                cursor.execute(
                    f"SELECT COUNT(*) AS total FROM {table} WHERE case_no=%s",
                    (_CASE_NO,),
                )
                assert int(cursor.fetchone()["total"]) == 0
    finally:
        connection.close()
        _drop_database()


def test_assigned_service_days_change_from_15_to_10_and_round_trip(monkeypatch):
    bootstrap(_arguments())
    connection = _connect()
    try:
        ensure_nas_procedures(connection)
        monkeypatch.setattr(mysql_adapter, "get_connection", _connect)
        _seed(connection, service_days=15, empty_service_time=False)
        assignment_id = _seed_effective_assignment(connection, service_days=15)
        endpoint = f"/api/v1/orders/{_CASE_NO}/terms"
        with _client(connection) as client:
            before = _data(client.get(endpoint))
            assert before["terms"]["service_days"] == 15
            assert before["terms"]["service_time"]["start_time"] == "09:00:00"
            assert before["assignments"][0]["service_days"] == 15
            schedule = _data(client.post("/api/v1/orders/calculate-schedule", json={
                "case_no": _CASE_NO,
                "actual_start_date": before["terms"]["planned_start_date"],
                "target_service_days": 10,
                "service_mode": "連續服務",
            }))
            dates = [day["date"] for day in schedule["day_by_day"] if day["is_work_day"]]
            assert len(dates) == 10
            terms = {**before["terms"], "service_days": 10}
            replacement = {
                "replacement_service_dates": dates,
                "replacement_allocations": [{"assignment_id": assignment_id, "service_days": 10}],
            }
            preview = _preview(client, terms, **replacement)
            assert preview["requires_formal_apply"] is True
            assert _data(client.get(endpoint)) == before
            receipt = _data(_apply(client, before, preview, terms, "terms-days-15-to-10", **replacement))
        with _connect() as read_connection, _client(read_connection) as reader:
            after = _data(reader.get(endpoint))
        assert receipt["order_version"] == after["order_version"] == before["order_version"] + 1
        assert receipt["scheduling_version"] == after["scheduling_version"] == before["scheduling_version"] + 1
        assert receipt["cancelled_assignment_ids"] == [assignment_id]
        assert after["terms"]["service_days"] == 10
        assert after["confirmed_service_dates"] == dates
        assert len(after["assignments"]) == 1
        assert after["assignments"][0]["staff_id"] == before["assignments"][0]["staff_id"]
        assert after["assignments"][0]["service_days"] == 10
    finally:
        connection.close()
        _drop_database()


def test_assigned_hours_change_keeps_effective_scheduling_and_real_assignment_identity():
    """Issue #338: a Finance/Payroll impact does not imply Scheduling replacement."""

    bootstrap(_arguments())
    connection = _connect()
    try:
        _seed(connection)
        assignment_id = _seed_effective_assignment(connection)
        client = _client(connection)
        query = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))
        before = _scheduling_snapshot(connection)

        changed = {**query["terms"], "service_hours_per_day": 4.5}
        preview = _preview(client, changed)
        assert preview["requires_formal_apply"] is True
        receipt = _data(_apply(
            client,
            query,
            preview,
            changed,
            "issue338-hours-no-scheduling-replacement",
        ))
        readback = _data(client.get(f"/api/v1/orders/{_CASE_NO}/terms"))
        after = _scheduling_snapshot(connection)

        assert after == before
        assert receipt["scheduling_version"] == query["scheduling_version"]
        assert receipt["scheduling_generation"] == query["scheduling_generation"]
        assert receipt["cancelled_assignment_ids"] == []
        assert receipt["created_assignment_keys"] == []
        assert readback["terms"]["service_hours_per_day"] == 4.5
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT scheduling_command_receipt_id FROM order_terms_apply_receipts "
                "WHERE idempotency_key=%s",
                ("issue338-hours-no-scheduling-replacement",),
            )
            assert cursor.fetchone()["scheduling_command_receipt_id"] is None
            cursor.execute(
                "SELECT assignment_id FROM staff_obligations "
                "WHERE case_no=%s ORDER BY obligation_identity DESC LIMIT 1",
                (_CASE_NO,),
            )
            assert cursor.fetchone()["assignment_id"] == assignment_id
    finally:
        connection.close()
        _drop_database()


def test_started_service_change_relocks_and_rebuilds_from_actual_start(monkeypatch):
    bootstrap(_arguments())
    connection = _connect()
    try:
        ensure_nas_procedures(connection)
        _seed(connection, service_days=30, empty_service_time=False)
        assignment_id = _seed_effective_assignment(connection, service_days=30)
        endpoint = f"/api/v1/orders/{_CASE_NO}/terms"
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET start_date='2026-09-30' WHERE case_no=%s",
                (_CASE_NO,),
            )
        connection.commit()
        with _client(connection) as client:
            initial = _data(client.get(endpoint))
            initial_terms = {**initial["terms"], "service_hours_per_day": 4}
            _data(_apply(client, initial, _preview(client, initial_terms), initial_terms, "initial-120-hours"))
        with connection.cursor() as cursor:
            cursor.execute("SELECT obligation_identity FROM client_obligations WHERE case_no=%s AND status='open' AND obligation_type='deposit'", (_CASE_NO,))
            deposit = cursor.fetchone()["obligation_identity"]
            cursor.execute("SELECT obligation_identity,amount_due_ntd FROM staff_obligations WHERE case_no=%s AND assignment_id=%s", (_CASE_NO, assignment_id))
            original_payroll = cursor.fetchone()
            payroll = original_payroll["obligation_identity"]
            assert original_payroll["amount_due_ntd"] == 36_000
        supplement = CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection))
        for direction, obligation in (("client_receipt", deposit), ("staff_salary", payroll)):
            with MySqlUnitOfWork(connection) as unit:
                supplement.execute(_CASE_NO, "sinopac", direction, obligation, 1000, "2026-10-02",
                                   "合成原收付款", f"started-terms-{direction}", "test", settlement_mode="partial")
                unit.commit()
        tables = ("client_ledger_entries", "client_ledger_obligation_allocations",
                  "staff_payout_events", "staff_payout_obligation_links")
        with connection.cursor() as cursor:
            cash_before = {}
            for table in tables:
                cursor.execute(f"SELECT * FROM {table} ORDER BY id")
                cash_before[table] = cursor.fetchall()
                assert cash_before[table]
            cursor.execute(
                "UPDATE orders SET status='服務中',actual_start_date='2026-10-01',"
                "service_end_time='13:00:00' WHERE case_no=%s", (_CASE_NO,),
            )
        connection.commit()
        dates = [(date(2026, 10, 1) + timedelta(days=day)).isoformat() for day in range(25)]
        replacement = {
            "replacement_service_dates": dates,
            "replacement_allocations": [
                {"assignment_id": assignment_id, "service_days": 25, "service_dates": dates},
            ],
        }
        with _client(connection) as client:
            before = _data(client.get(endpoint))
            assert before["service_quantity_lock_reason"] == "service_started"
            assert before["actual_start_date"] == dates[0]
            assert before["terms"]["service_days"] * before["terms"]["service_hours_per_day"] == 120
            terms = {**before["terms"], "service_days": 25, "service_hours_per_day": 8,
                     "service_time": {"start_time": "08:30:00", "end_time": "17:00:00", "end_day_offset": 0}}
            blocked = client.post(f"{endpoint}/preview", json={"proposed_terms": terms, **replacement})
            assert blocked.status_code == 409
            assert blocked.json()["detail"]["error"]["code"] == "service_started_replacement_blocked"
            replacement["allow_started_service_change"] = True
            invalid_allocation = {**replacement, "replacement_allocations": [
                {"assignment_id": assignment_id, "service_days": 25, "service_dates": [dates[0]] * 25},
            ]}
            invalid = client.post(f"{endpoint}/preview", json={"proposed_terms": terms, **invalid_allocation})
            assert invalid.status_code == 422
            assert invalid.json()["detail"]["error"]["code"] == "replacement_assignment_dates_invalid"
            admin_override = client.app.dependency_overrides.pop(require_system_admin)
            client.app.dependency_overrides[require_admin] = lambda: SimpleNamespace(effective_capabilities=lambda: ())
            forbidden = client.post(f"{endpoint}/preview", json={"proposed_terms": terms, **replacement})
            assert forbidden.status_code == 403
            client.app.dependency_overrides[require_system_admin] = admin_override
            client.app.dependency_overrides.pop(require_admin)
            preview = _preview(client, terms, **replacement)
            assert _data(client.get(endpoint)) == before
            assert preview["scheduling"]["assignments"][0]["actual_hours"] == 200
            assert preview["scheduling"]["assignments"][0]["service_dates"] == dates
            assert sum(stage["amount"]["amount"] for stage in preview["client_finance_impact"]["stage_plans"]) == 80_000
            assert preview["payroll_impact"]["payroll"]["total_payable"]["amount"] == 60_000
            adjustment, = preview["payroll_impact"]["actions"]
            assert adjustment["amount"]["amount"] == 24_000
            assert adjustment["source_obligation_identity"] == payroll
            settlement, = preview["payroll_impact"]["frozen_settlements"]
            assert settlement["previous_entitlement"]["amount"] == 36_000
            assert settlement["revised_entitlement"]["amount"] == 60_000
            assert settlement["paid_net_amount"]["amount"] == 1_000
            assert settlement["recovery_increase"]["amount"] == 0
            stale = _apply(client, {**before, "order_version": before["order_version"] + 1}, preview,
                           terms, "started-terms-stale", **replacement)
            assert stale.status_code == 409
            assert _data(client.get(endpoint)) == before
            from infrastructure.mysql import scheduling_replacement_writer
            occupied = StaffOccupancyFact(
                before["assignments"][0]["staff_id"], date.fromisoformat(dates[0]), "OTHER-TEST-CASE", all_day=True,
            )
            with monkeypatch.context() as patch:
                patch.setattr(scheduling_replacement_writer, "load_occupancy_snapshot",
                              lambda *_args, **_kwargs: ((occupied,), ()))
                conflict = _apply(client, before, preview, terms, "started-terms-occupied", **replacement)
            assert conflict.status_code == 409
            assert conflict.json()["detail"]["error"]["code"] == "staff_occupancy_conflict"
            assert _data(client.get(endpoint)) == before
            receipt = _data(_apply(client, before, preview, terms, "started-terms-change", reason=None, **replacement))
        with _connect() as read_connection, _client(read_connection) as reader:
            after = _data(reader.get(endpoint))
            with read_connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) AS days FROM staff_schedule WHERE assignment_id=%s AND effective_marker IS NULL", (assignment_id,))
                assert cursor.fetchone()["days"] == 30
                for table in tables:
                    cursor.execute(f"SELECT * FROM {table} ORDER BY id")
                    assert cursor.fetchall() == cash_before[table]
                cursor.execute("SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity=%s", (payroll,))
                assert cursor.fetchone()["amount_due_ntd"] == 36_000
            staff_items, _ = query_case_staff_accounting(read_connection, _CASE_NO)
            payables = [item for item in staff_items if item.direction == "payable" and item.summary_included]
            assert sum(item.expected_ntd for item in payables) == 60_000
            assert sum(item.actual_ntd for item in payables) == 1_000
            assert sum(item.remaining_ntd for item in payables) == 59_000
        assert after["service_quantity_lock_reason"] == "service_started"
        assert after["actual_start_date"] == before["actual_start_date"]
        assert after["terms"] == terms
        assert after["confirmed_service_dates"] == dates
        assert after["assignments"][0]["service_dates"] == dates
        assert receipt["official_service_hours"] == 200
        assert receipt["cancelled_assignment_ids"] == [assignment_id]
        assert receipt["lifecycle_status"] == "服務中"
    finally:
        connection.close()
        _drop_database()


def test_terms_changed_persists_assignment_rate_snapshot_for_payroll_and_pricing_query(monkeypatch):
    """Ensure terms_changed replacement writes assignment_payroll_rate_snapshots even without prior staff_obligations."""
    from api.dependencies import accounting_pricing as pricing_dependencies
    from api.routes.accounting_pricing import router as accounting_pricing_router
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow

    bootstrap(_arguments())
    connection = _connect()
    try:
        ensure_nas_procedures(connection)
        monkeypatch.setattr(mysql_adapter, "get_connection", _connect)
        _seed(connection, service_days=15, empty_service_time=False)
        old_assignment_id = _seed_effective_assignment(connection, service_days=15)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET status='訂單成立' WHERE case_no=%s", (_CASE_NO,))
            cursor.execute("DELETE FROM staff_obligations WHERE case_no=%s", (_CASE_NO,))
            # A formal terms preview requires an initialized payroll aggregate,
            # even when no payable has been created for the assignment.
            cursor.execute("SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s", (_CASE_NO,))
            assert cursor.fetchone() is not None
            cursor.execute("SELECT COUNT(*) AS total FROM staff_obligations WHERE case_no=%s", (_CASE_NO,))
            assert int(cursor.fetchone()["total"]) == 0
            cursor.execute(
                "INSERT IGNORE INTO case_payroll_rate_policy_snapshots "
                "(case_no,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) "
                "VALUES (%s,'issue121-policy-v1','citizen',300,'case-policy')",
                (_CASE_NO,),
            )
        connection.commit()

        endpoint = f"/api/v1/orders/{_CASE_NO}/terms"
        with _client(connection) as client:
            before = _data(client.get(endpoint))
            schedule = _data(client.post("/api/v1/orders/calculate-schedule", json={
                "case_no": _CASE_NO,
                "actual_start_date": before["terms"]["planned_start_date"],
                "target_service_days": 10,
                "service_mode": "連續服務",
            }))
            dates = [day["date"] for day in schedule["day_by_day"] if day["is_work_day"]]
            terms = {**before["terms"], "service_days": 10}
            replacement = {
                "replacement_service_dates": dates,
                "replacement_allocations": [{"assignment_id": old_assignment_id, "service_days": 10}],
            }
            preview = _preview(client, terms, **replacement)
            receipt = _data(_apply(client, before, preview, terms, "terms-rate-snapshot-121", **replacement))
            assert receipt["cancelled_assignment_ids"] == [old_assignment_id]

        with _connect() as verify_conn:
            with verify_conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM case_staff_assignments "
                    "WHERE case_no=%s AND status NOT IN ('cancelled','replaced') ORDER BY id DESC LIMIT 1",
                    (_CASE_NO,),
                )
                new_assignment_id = int(cursor.fetchone()["id"])
                assert new_assignment_id != old_assignment_id
                cursor.execute(
                    "SELECT assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status "
                    "FROM assignment_payroll_rate_snapshots WHERE assignment_id=%s",
                    (new_assignment_id,),
                )
                snapshot = cursor.fetchone()
                assert snapshot is not None
                assert int(snapshot["hourly_rate_ntd"]) == 300
            PayrollRebuildWorkflow(MySqlPayrollRebuildRepository(verify_conn), None).synchronize_in_unit_of_work(
                _CASE_NO,
                actor=ActorContext("admin"),
                key=IdempotencyKey("rebuild-after-terms-121"),
                correlation_id=CorrelationId("rebuild-after-terms-121"),
            )
            verify_conn.commit()

            monkeypatch.setattr(pricing_dependencies, "get_connection", _connect)
            pricing_app = FastAPI()
            pricing_app.include_router(accounting_pricing_router)
            pricing_app.dependency_overrides[require_admin] = lambda: SimpleNamespace(actor_id="admin", role="root")
            pricing_app.dependency_overrides[require_system_admin] = lambda: SimpleNamespace(actor_id="admin", role="root")
            with TestClient(pricing_app) as pricing_client:
                resp = pricing_client.get(f"/api/v1/accounting-pricing/cases/{_CASE_NO}")
                assert resp.status_code == 200, resp.text
    finally:
        connection.close()
        _drop_database()
