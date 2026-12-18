"""
File: test_assignment_plan_durable_mysql_e2e.py
Description: 以 disposable MySQL 驗證 Assignment Plan Bridge replay、crash recovery 與單次 Domain Apply。
"""

from __future__ import annotations

from argparse import Namespace
from datetime import date, timedelta
import json
import os

import pytest

from scripts.bootstrap_disposable_mysql_schema import bootstrap


DATABASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")
pytestmark = pytest.mark.skipif(
    not DATABASE,
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)


def _arguments() -> Namespace:
    return Namespace(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        database=DATABASE,
        confirm_database=DATABASE,
    )


def _seed_waiting_lock_case(
    connection,
    *,
    case_no: str = "AP-DURABLE-1",
    staff_id: int | None = None,
    service_dates: tuple[date, date] = (date(2026, 8, 1), date(2026, 8, 2)),
    service_time: tuple[str, str, int] = ("09:00:00", "17:00:00", 0),
    original_only: bool = False,
) -> int:
    """Keep this explicit because the proof starts from canonical domain facts."""
    first_day, last_day = service_dates
    deposit_due = first_day - timedelta(days=12)
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clients (case_no,name,identity_status) VALUES (%s,%s,%s)",
            (case_no, "Durable Client", "\u4e00\u822c\u5e02\u6c11"),
        )
        client_id = cursor.lastrowid
        if staff_id is None:
            cursor.execute(
                "INSERT INTO staff (name,status) VALUES (%s,'active')", ("Durable Staff",)
            )
            staff_id = int(cursor.lastrowid)
        cursor.execute(
            "INSERT INTO orders (case_no,client_id,status,lifecycle_version,start_date,"
            "end_date,service_days,service_hours_per_day,floor_fee,service_start_time,"
            "service_end_time,service_end_day_offset,staff_payment_due_date) "
            "VALUES (%s,%s,%s,0,%s,%s,2,8,0,%s,%s,%s,%s)",
            (case_no, client_id, "\u6d3d\u8ac7\u4e2d", first_day, last_day,
             *service_time, last_day + timedelta(days=13)),
        )
        cursor.execute(
            "INSERT INTO client_finance_accounts (case_no,aggregate_version) VALUES (%s,0)",
            (case_no,),
        )
        cursor.execute(
            "INSERT INTO client_payment_terms_events (case_no,policy_version,client_hourly_rate_ntd,"
            "deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,"
            "expected_account_version,source_event_identity,idempotency_key,actor,reason) "
            "VALUES (%s,'terms-v1',300,1,%s,%s,%s,0,%s,%s,'test','fixture')",
            (case_no, deposit_due, first_day, last_day,
             f"{case_no}-terms-source", f"{case_no}-terms-idem"),
        )
        terms_event_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO client_payment_terms (case_no,policy_version,client_hourly_rate_ntd,"
            "deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,"
            "current_event_id) VALUES (%s,'terms-v1',300,1,%s,%s,%s,%s)",
            (case_no, deposit_due, first_day, last_day, terms_event_id),
        )
        _seed_payroll_and_contract(cursor, case_no, terms_event_id, completed=not original_only)
        if original_only:
            cursor.execute("UPDATE clients SET service_type='連續服務' WHERE case_no=%s", (case_no,))
            cursor.execute(
                "INSERT INTO caregiver_matching_plans (case_no,version,status,is_active,start_date,end_date,created_by) "
                "VALUES (%s,1,'proposed',1,%s,%s,'test')", (case_no, *service_dates),
            )
            plan_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO caregiver_matching_plan_segments (plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
                "VALUES (%s,1,%s,%s,%s)", (plan_id, staff_id, *service_dates),
            )
        else:
            _seed_waiting_lock(cursor, case_no, staff_id, service_dates)
        _seed_settled_deposit(cursor, case_no, deposit_due)
    connection.commit()
    return staff_id


def _seed_payroll_and_contract(cursor, case_no, terms_event_id, *, completed: bool = True) -> None:
    cursor.execute(
        "INSERT INTO case_architecture_bootstrap_events (case_no,order_version,"
        "client_payment_terms_event_id,client_policy_version,client_hourly_rate_ntd,"
        "payroll_policy_version,payroll_policy_kind,payroll_hourly_rate_ntd,"
        "source_identity_status,candidate_fingerprint,idempotency_key,actor,reason,correlation_id) "
        "VALUES (%s,0,%s,'terms-v1',300,'approved-rates-v1','citizen',300,%s,%s,%s,"
        "'test','fixture',%s)",
        (case_no, terms_event_id, "\u4e00\u822c\u5e02\u6c11", "a" * 64,
         f"{case_no}-bootstrap", f"{case_no}-corr"),
    )
    bootstrap_event_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO case_payroll_rate_policy_snapshots (case_no,policy_version,policy_kind,"
        "hourly_rate_ntd,source_identity_status,source_event_id) VALUES (%s,'approved-rates-v1',"
        "'citizen',300,%s,%s)",
        (case_no, "\u4e00\u822c\u5e02\u6c11", bootstrap_event_id),
    )
    cursor.execute("INSERT INTO payroll_case_accounts (case_no,aggregate_version) VALUES (%s,0)", (case_no,))
    cursor.execute(
        "INSERT INTO scheduling_aggregates (case_no,aggregate_version,generation_counter) VALUES (%s,0,0)",
        (case_no,),
    )
    if completed:
        cursor.execute(
            "INSERT INTO order_contract_flow_events (case_no,contract_identity,event_type,actor,reason,idempotency_key) "
            "VALUES (%s,%s,'contract_completed','test','fixture',%s)",
            (case_no, f"{case_no}-contract", f"{case_no}-contract-idem"),
        )


def _seed_waiting_lock(cursor, case_no, staff_id, service_dates) -> None:
    cursor.execute(
        "INSERT INTO caregiver_matching_plans (case_no,version,status,is_active,start_date,end_date,created_by) "
        "VALUES (%s,1,'proposed',1,%s,%s,'test')",
        (case_no, *service_dates),
    )
    plan_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO caregiver_matching_plan_segments (plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
        "VALUES (%s,1,%s,%s,%s)",
        (plan_id, staff_id, *service_dates),
    )
    segment_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO precontract_service_commitments "
        "(case_no,matching_plan_id,commitment_key,plan_snapshot_sha256,created_by) "
        "VALUES (%s,%s,%s,%s,'test')",
        (case_no, plan_id, f"{case_no}-commitment", "c" * 64),
    )
    commitment_id = cursor.lastrowid
    for service_date in service_dates:
        cursor.execute(
            "INSERT INTO precontract_service_commitment_days "
            "(commitment_id,matching_segment_id,staff_id,service_date) VALUES (%s,%s,%s,%s)",
            (commitment_id, segment_id, staff_id, service_date),
        )
    cursor.execute(
        "INSERT INTO caregiver_availability_locks (plan_id,status,is_active,created_by) VALUES (%s,'active',1,'test')",
        (plan_id,),
    )
    lock_id = cursor.lastrowid
    for lock_date in service_dates:
        cursor.execute(
            "INSERT INTO caregiver_availability_lock_days (lock_id,segment_id,staff_id,lock_date,active_marker) "
            "VALUES (%s,%s,%s,%s,1)",
            (lock_id, segment_id, staff_id, lock_date),
        )
    cursor.execute(
        "INSERT INTO confirmed_service_date_versions "
        "(case_no,version,order_version,scheduling_version,service_day_count,"
        "service_date_fingerprint,is_current,confirmed_by_actor_id,reason) "
        "VALUES (%s,1,0,0,2,%s,1,'test','durable fixture')",
        (case_no, "d" * 64),
    )
    confirmed_version_id = cursor.lastrowid
    for ordinal, service_date in enumerate(service_dates, start=1):
        cursor.execute(
            "INSERT INTO confirmed_service_date_days "
            "(confirmed_version_id,ordinal,service_date) VALUES (%s,%s,%s)",
            (confirmed_version_id, ordinal, service_date),
        )
    # Seed the accepted execution facts at the assignment boundary. Running the
    # service-start workflow here would also apply the assignment under test.
    execution_dates = json.dumps([{
        "staff_id": staff_id,
        "start_date": service_dates[0].isoformat(),
        "dates": [service_date.isoformat() for service_date in service_dates],
    }])
    cursor.execute(
        "INSERT INTO scheduling_service_start_requests "
        "(case_no,staff_id,plan_id,segment_id,decision,requested_start_date,source_order_version,"
        "status,execution_dates,confirmed_version_id,submit_key,submit_fingerprint) "
        "VALUES (%s,%s,%s,%s,'accepted',%s,0,'awaiting_peers',%s,%s,%s,%s)",
        (case_no, staff_id, plan_id, segment_id, service_dates[0], execution_dates,
         confirmed_version_id, f"{case_no}-service-start", "f" * 64),
    )
    cursor.execute(
        "INSERT INTO matching_schedule_snapshots "
        "(case_no,plan_id,confirmed_version_id,snapshot_fingerprint,status,current_marker,"
        "created_by_actor_id) VALUES (%s,%s,%s,%s,'sent',1,'test')",
        (case_no, plan_id, confirmed_version_id, "e" * 64),
    )
    snapshot_id = cursor.lastrowid
    for audience_type, recipient_key, recipient_segment in (
        ("customer", "customer", None),
        ("caregiver", f"caregiver:{segment_id}", segment_id),
    ):
        cursor.execute(
            "INSERT INTO matching_schedule_recipient_snapshots "
            "(parent_snapshot_id,audience_type,recipient_key,segment_id,payload_snapshot,"
            "payload_fingerprint,delivery_status) VALUES (%s,%s,%s,%s,'{}',%s,'sent')",
            (snapshot_id, audience_type, recipient_key, recipient_segment, "f" * 64),
        )
        recipient_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO matching_schedule_confirmation_events "
            "(recipient_snapshot_id,confirmation_value,source,actor_id,reason,idempotency_key) "
            "VALUES (%s,'manually_confirmed','admin','test','durable fixture',%s)",
            (recipient_id, f"{case_no}-{recipient_key}-confirmed"),
        )


def _seed_settled_deposit(cursor, case_no, deposit_due) -> None:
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
        (case_no, deposit_due - timedelta(days=1), f"{identity}-receipt", f"{identity}-ledger-idem"),
    )
    ledger_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_ledger_obligation_allocations (ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
        "VALUES (%s,%s,2400,1)",
        (ledger_id, identity),
    )
    cursor.execute(
        "INSERT INTO client_deposit_settlement_projection (case_no,deposit_obligation_identity,settlement_state,"
        "contracted_amount_ntd,allocated_net_amount_ntd,settlement_identity,source_fingerprint,"
        "projection_version,latest_ledger_entry_id) VALUES (%s,%s,'settled',2400,2400,%s,%s,1,%s)",
        (case_no, identity, "b" * 64, "c" * 64, ledger_id),
    )


def test_assignment_plan_durable_job_crash_recovery_and_duplicate_apply():
    bootstrap(_arguments())
    from api.dependencies.assignment_plan import build_assignment_plan_application
    from api.routes.assignment_plan import (
        AssignmentPlanApplyBody,
        AssignmentPlanSegmentInput,
        apply_assignment_plan,
    )
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.mysql_adapter import get_connection
    from shared_kernel.identities import CorrelationId
    from subsystems.access.authentication_session import AdminPrincipal
    from api.dependencies.durable_job_handlers import default_job_handlers
    from subsystems.jobs.durable_job_worker import DurableJobWorker
    from subsystems.jobs.command_application import DurableJobCommandApplication
    from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanPreviewRequest

    connection = get_connection()
    try:
        staff_id = _seed_waiting_lock_case(connection)
        body = AssignmentPlanApplyBody(
            segments=(AssignmentPlanSegmentInput(
                staff_id=staff_id,
                assigned_start_date=date(2026, 8, 1),
                assigned_end_date=date(2026, 8, 2),
                official_service_dates=(date(2026, 8, 1), date(2026, 8, 2)),
            ),),
            expected_order_version=0,
            expected_scheduling_version=0,
            expected_client_finance_version=0,
            expected_payroll_version=0,
            preview_fingerprint="0" * 64,
            reason="durable worker e2e",
        )
        preview = build_assignment_plan_application(connection).preview(
            AssignmentPlanPreviewRequest("AP-DURABLE-1", body.to_intent(), CorrelationId("preview"))
        )
        body = body.model_copy(update={"preview_fingerprint": preview.fingerprint.value})
        repository = BackgroundJobRepository(connection)
        job_application = DurableJobCommandApplication(repository, connection)
        apply_kwargs = {
            "body": body, "case_no": "AP-DURABLE-1", "idempotency_key": "durable-apply",
            "correlation_id": "durable-apply", "principal": AdminPrincipal(1, "durable-test", "Durable Test", "system_admin"),
            "job_application": job_application,
        }
        apply_assignment_plan(**apply_kwargs)
        response = apply_assignment_plan(**apply_kwargs)
        job_id = response.data.job_id
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS count FROM background_jobs")
            assert cursor.fetchone() == {"count": 1}
        connection.begin()
        assert repository.claim_next_canonical_command("crashed-worker", 60) is not None
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute("UPDATE background_jobs SET lease_expires_at=DATE_SUB(CURRENT_TIMESTAMP(6), INTERVAL 1 SECOND) WHERE job_id=%s", (job_id,))
        connection.commit()
    finally:
        connection.close()

    worker_connection = get_connection()
    try:
        worker = DurableJobWorker(BackgroundJobRepository(worker_connection), worker_connection, default_job_handlers(), "durable-test-worker", retry_delay_seconds=0)
        assert worker.recover_and_run_once() is True
        assert worker.recover_and_run_once() is False
        stored = BackgroundJobRepository(worker_connection).get_job(job_id)
        assert stored is not None
        assert stored.status == "succeeded", stored.error_payload
        assert stored.attempt_count == 2
        assert stored.result_reference == "assignment_plan:AP-DURABLE-1"
        with worker_connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS count FROM assignment_plan_apply_receipts")
            assert cursor.fetchone() == {"count": 1}
    finally:
        worker_connection.close()


@pytest.fixture
def automatic_first_database(monkeypatch):
    from infrastructure.mysql import mysql_adapter
    from tests.domains.orders.subsystems.orders.integration.historical_accounting_scenarios import scenario_database

    with scenario_database() as connection:
        database = connection.db.decode()
        monkeypatch.setitem(mysql_adapter.DB_CONFIG, "database", database)
        monkeypatch.setenv("DB_DATABASE", database)
        try:
            yield
        finally:
            mysql_adapter.close_connection_pools()


def _accept_original_matching_plan(connection, case_no: str) -> None:
    # Supply the accepted plan as a fixture fact without adding a manual gate.
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE caregiver_matching_plans SET status='accepted' WHERE case_no=%s "
            "AND is_active=1 AND status='proposed'",
            (case_no,),
        )
        assert cursor.rowcount == 1
    connection.commit()


def test_automatic_first_schedule_uses_original_paid_case_without_manual_gates(automatic_first_database):
    from api.dependencies.service_arrangement_automation import build_service_arrangement_automation
    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.mysql_adapter import get_connection
    from subsystems.jobs.durable_job_worker import DurableJobWorker

    connection = get_connection()
    case_no = "AP-AUTO-FIRST-1"
    try:
        staff_id = _seed_waiting_lock_case(
            connection, case_no=case_no, original_only=True,
            service_dates=(date(2030, 1, 1), date(2030, 1, 2)),
        )
        automation = build_service_arrangement_automation(connection)
        assert all(case != case_no for case, _ in automation.source.pending("", 100))
        assert automation.dispatch_pending() == 0
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS count FROM background_jobs")
            assert cursor.fetchone() == {"count": 0}
        _accept_original_matching_plan(connection, case_no)

        pending = automation.source.pending("", 100)
        plan_id = next(plan for case, plan in pending if case == case_no)
        assert automation.dispatch_pending() == 1
        queued = automation.query(case_no, plan_id)
        assert queued.state == "queued", queued
        assert automation.dispatch_case(case_no, queued.plan_id).job_id == queued.job_id

        worker = DurableJobWorker(
            BackgroundJobRepository(connection), connection, default_job_handlers(), "automatic-first-test",
        )
        assert worker.recover_and_run_once() is True
        job = BackgroundJobRepository(connection).get_job(queued.job_id)
        assert job.status == "succeeded", job.error_payload
        assert automation.query(case_no, queued.plan_id).state == "effective"
        assert automation.dispatch_pending() == 0
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT status,actual_start_date,staff_payment_due_date FROM orders WHERE case_no=%s",
                (case_no,),
            )
            assert cursor.fetchone() == {
                "status": "訂單成立",
                "actual_start_date": date(2030, 1, 1),
                "staff_payment_due_date": date(2030, 2, 15),
            }
            cursor.execute(
                "SELECT a.staff_id,s.work_date FROM staff_schedule s JOIN case_staff_assignments a "
                "ON a.id=s.assignment_id WHERE a.case_no=%s AND s.effective_marker=1 AND s.is_work_day=1 "
                "ORDER BY s.work_date", (case_no,),
            )
            assert cursor.fetchall() == [
                {"staff_id": staff_id, "work_date": date(2030, 1, 1)},
                {"staff_id": staff_id, "work_date": date(2030, 1, 2)},
            ]
            for table in ("order_contract_flow_events", "confirmed_service_date_versions",
                          "precontract_service_commitments", "scheduling_service_start_requests"):
                cursor.execute(f"SELECT COUNT(*) AS count FROM {table} WHERE case_no=%s", (case_no,))
                assert cursor.fetchone() == {"count": 0}, table
            cursor.execute("SELECT COUNT(*) AS count FROM assignment_plan_apply_receipts WHERE case_no=%s", (case_no,))
            assert cursor.fetchone() == {"count": 1}
    finally:
        connection.close()


def test_automatic_first_schedule_retries_mysql_lock_timeout(automatic_first_database, monkeypatch):
    from api.dependencies.durable_job_handlers import default_job_handlers
    from api.dependencies.service_arrangement_automation import build_service_arrangement_automation
    from infrastructure.mysql import mysql_adapter
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from subsystems.jobs.durable_job_worker import DurableJobWorker

    case_no = "AP-AUTO-LOCK-1"
    days = (date(2030, 1, 1), date(2030, 1, 2))
    with mysql_adapter.get_connection() as connection, mysql_adapter.get_connection() as locker:
        staff_id = _seed_waiting_lock_case(connection, case_no=case_no, original_only=True, service_dates=days)
        _accept_original_matching_plan(connection, case_no)
        automation = build_service_arrangement_automation(connection)
        assert automation.dispatch_pending() == 1
        pending = automation.source.pending("", 100)
        plan_id = next(plan for case, plan in pending if case == case_no)
        queued = automation.query(case_no, plan_id)
        assert queued.state == "queued"
        assert queued.job_id is not None
        jobs = BackgroundJobRepository(connection)
        worker = DurableJobWorker(
            jobs, connection, default_job_handlers(), "automatic-first-lock-test", retry_delay_seconds=0,
        )

        get_connection = mysql_adapter.get_connection

        def writer_with_short_lock_wait():
            writer = get_connection()
            with writer.cursor() as cursor:
                cursor.execute("SET SESSION innodb_lock_wait_timeout = 1")
            return writer

        with locker.cursor() as cursor:
            cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
            assert cursor.fetchone()["case_no"] == case_no
        try:
            with monkeypatch.context() as patch:
                patch.setattr(mysql_adapter, "get_connection", writer_with_short_lock_wait)
                assert worker.recover_and_run_once() is True
            retry = jobs.get_job(queued.job_id)
            assert retry.status == "queued"
            assert retry.attempt_count == 1
            assert retry.error_payload is not None
            assert retry.error_payload["error"]["code"] == "assignment_plan_transaction_temporarily_unavailable"
            with connection.cursor() as cursor:
                cursor.execute("SELECT actual_start_date FROM orders WHERE case_no=%s", (case_no,))
                assert cursor.fetchone()["actual_start_date"] is None
                cursor.execute("SELECT COUNT(*) AS count FROM staff_schedule WHERE case_no=%s", (case_no,))
                assert cursor.fetchone()["count"] == 0
                cursor.execute("SELECT COUNT(*) AS count FROM assignment_plan_apply_receipts WHERE case_no=%s", (case_no,))
                assert cursor.fetchone()["count"] == 0
        finally:
            locker.rollback()

        assert worker.recover_and_run_once() is True
        succeeded = jobs.get_job(queued.job_id)
        assert succeeded.status == "succeeded", succeeded.error_payload
        assert succeeded.attempt_count == 2
        assert automation.query(case_no, plan_id).state == "effective"
        assert automation.dispatch_pending() == 0
        assert worker.recover_and_run_once() is False
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT a.staff_id, s.work_date FROM staff_schedule s JOIN case_staff_assignments a "
                "ON a.id=s.assignment_id WHERE a.case_no=%s AND s.effective_marker=1 AND s.is_work_day=1 "
                "ORDER BY s.work_date", (case_no,),
            )
            assert cursor.fetchall() == [{"staff_id": staff_id, "work_date": day} for day in days]
            cursor.execute("SELECT COUNT(*) AS count FROM assignment_plan_apply_receipts WHERE case_no=%s", (case_no,))
            assert cursor.fetchone()["count"] == 1


def test_assignment_plan_rechecks_a_completed_historical_shift_before_apply():
    import pymysql

    from api.dependencies.assignment_plan import build_assignment_plan_application
    from domains.scheduling.assignment_plan import AssignmentPlanIntent, AssignmentPlanSegmentIntent
    from infrastructure.mysql.historical_service_accounting_repository import MySqlHistoricalServiceAccountingRepository
    from infrastructure.mysql.mysql_adapter import _database_config_from_environment
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.errors import ErrorCategory
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.orders.historical_service_accounting_workflow import (
        HistoricalAttributionIntent, HistoricalServiceAccountingWorkflow, HistoricalStaffServiceDates,
    )
    from subsystems.scheduling.assignment_plan_workflow import (
        AssignmentPlanApplyRequest, AssignmentPlanPreviewRequest, AssignmentPlanWorkflowError,
    )
    from tests.domains.orders.subsystems.orders.integration.historical_accounting_scenarios import (
        create_historical_scenario, scenario_database,
    )

    overlap_case, adjacent_case = "AP-OVERLAP", "AP-ADJACENT"
    dates = (date(2025, 1, 2), date(2025, 1, 3))
    adjacent_dates = (date(2025, 1, 4), date(2025, 1, 5))
    with scenario_database() as historical_connection:
        historical = create_historical_scenario(historical_connection, "115990020", paid=0)
        staff_id = _seed_waiting_lock_case(historical_connection, case_no=overlap_case, service_dates=dates)
        _seed_waiting_lock_case(
            historical_connection, case_no=adjacent_case, staff_id=staff_id,
            service_dates=adjacent_dates, service_time=("17:00:00", "01:00:00", 1),
        )
        intents = {
            case_no: AssignmentPlanIntent((AssignmentPlanSegmentIntent(staff_id, days[0], days[1], days),))
            for case_no, days in ((overlap_case, dates), (adjacent_case, adjacent_dates))
        }
        correlation = CorrelationId("assignment-historical-shift")
        config = _database_config_from_environment() | {
            "database": historical_connection.db.decode(), "cursorclass": pymysql.cursors.DictCursor,
        }
        with (
            pymysql.connect(**(config | {"autocommit": False})) as ordinary_connection,
            pymysql.connect(**(config | {"autocommit": True})) as observer,
        ):
            application = build_assignment_plan_application(ordinary_connection)

            def preview(case_no):
                return application.preview(AssignmentPlanPreviewRequest(case_no, intents[case_no], correlation))

            def submit(case_no, candidate):
                return application.apply(AssignmentPlanApplyRequest(
                    case_no, intents[case_no], ExpectedVersion(candidate.order_version),
                    ExpectedVersion(candidate.scheduling_version), ExpectedVersion(candidate.client_finance_version),
                    ExpectedVersion(candidate.payroll_version), candidate.fingerprint,
                    IdempotencyKey(f"{case_no.lower()}-submit"), ActorContext("test"), "正式排班", correlation,
                ))

            overlap_preview = preview(overlap_case)
            ordinary_connection.rollback()
            saved_dates = tuple(dates[0] + timedelta(days=offset) for offset in range(30))
            historical_intent = HistoricalAttributionIntent(
                historical.case_no, ((historical.staff_id, 15), (staff_id, 15)), "逐日服務簽到紀錄",
                service_dates_by_staff=(
                    HistoricalStaffServiceDates(historical.staff_id, saved_dates[::2]),
                    HistoricalStaffServiceDates(staff_id, saved_dates[1::2]),
                ),
            )
            historical_repository = MySqlHistoricalServiceAccountingRepository(historical_connection)
            historical_workflow = HistoricalServiceAccountingWorkflow(
                historical_repository, lambda: MySqlUnitOfWork(historical_connection),
            )
            historical_preview = historical_workflow.preview_attribution(historical_intent)
            historical_workflow.apply_attribution(
                historical_intent, historical_preview.fingerprint,
                actor=ActorContext("test"), reason="確認正式歷史服務日期",
                key=IdempotencyKey("historical-source"), correlation=correlation,
            )

            overlap_before = _assignment_plan_state(observer, overlap_case)
            assert overlap_before["schedules"] == overlap_before["receipts"] == 0
            with pytest.raises(AssignmentPlanWorkflowError) as saved_conflict:
                submit(overlap_case, overlap_preview)
            assert saved_conflict.value.error.code == "staff_occupancy_conflict"
            assert _assignment_plan_state(observer, overlap_case) == overlap_before
            with pytest.raises(AssignmentPlanWorkflowError) as preview_conflict:
                preview(overlap_case)
            assert preview_conflict.value.error.code == "staff_occupancy_conflict"
            ordinary_connection.rollback()

            adjacent_before = _assignment_plan_state(observer, adjacent_case)
            adjacent_preview = preview(adjacent_case)
            ordinary_connection.rollback()
            with ordinary_connection.cursor() as cursor:
                cursor.execute("SET SESSION innodb_lock_wait_timeout = 2")
            historical_repository.lock_attribution_order(historical.case_no)
            try:
                with pytest.raises(AssignmentPlanWorkflowError) as busy:
                    submit(adjacent_case, adjacent_preview)
                assert busy.value.error.category is ErrorCategory.CONFLICT
                assert busy.value.error.code == "stale_preview"
                assert _assignment_plan_state(observer, adjacent_case) == adjacent_before
            finally:
                historical_connection.rollback()

            submit(adjacent_case, preview(adjacent_case))
            saved = _assignment_plan_state(observer, adjacent_case)
            assert saved["schedules"] == 2
            assert saved["receipts"] == 1
            assert _assignment_plan_state(observer, overlap_case) == overlap_before


def _assignment_plan_state(connection, case_no):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.status,o.lifecycle_version,s.aggregate_version AS scheduling_version,"
            "s.effective_generation_id,p.aggregate_version AS payroll_version,"
            "f.aggregate_version AS client_finance_version,"
            "(SELECT COUNT(*) FROM staff_schedule d WHERE d.case_no=o.case_no) AS schedules,"
            "(SELECT COUNT(*) FROM scheduling_generations g WHERE g.case_no=o.case_no) AS generations,"
            "(SELECT COUNT(*) FROM assignment_plan_apply_receipts r WHERE r.case_no=o.case_no) AS receipts,"
            "(SELECT COUNT(*) FROM client_obligation_events e WHERE e.case_no=o.case_no) AS client_events,"
            "(SELECT COUNT(*) FROM staff_obligation_events e WHERE e.case_no=o.case_no) AS staff_events "
            "FROM orders o JOIN scheduling_aggregates s ON s.case_no=o.case_no "
            "JOIN payroll_case_accounts p ON p.case_no=o.case_no "
            "JOIN client_finance_accounts f ON f.case_no=o.case_no WHERE o.case_no=%s",
            (case_no,),
        )
        return cursor.fetchone()
