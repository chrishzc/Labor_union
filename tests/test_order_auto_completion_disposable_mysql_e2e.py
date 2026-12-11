"""G05 isolated MySQL proof for real leave/apply completion concurrency."""

from __future__ import annotations

from argparse import Namespace
from datetime import date, datetime
import os
from typing import TYPE_CHECKING

import pytest

from scripts.bootstrap_disposable_mysql_schema import bootstrap

if TYPE_CHECKING:
    from domains.scheduling.leave_substitution import LeaveSubstitutionBatchIntent
    from subsystems.scheduling.leave_substitution_workflow import (
        LeaveSubstitutionApplyRequest,
        LeaveSubstitutionPreview,
        LeaveSubstitutionReceipt,
    )


DATABASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")
pytestmark = pytest.mark.skipif(
    not DATABASE,
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)

_CASE_NO = "G05-CASE"


def _arguments():
    return Namespace(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        database=DATABASE,
        confirm_database=DATABASE,
    )


def test_auto_completion_first_rejects_the_real_stale_leave_apply_without_writes():
    bootstrap(_arguments())
    _seed_case()
    leave_intent = _leave_intent()
    leave_preview = _leave_preview(leave_intent)
    before_auto = _snapshot()

    receipt = _auto_apply(expected_version=0, key="g05-auto-first", evaluation_at="2026-08-04T17:00:00+08:00")
    after_auto = _snapshot()

    assert receipt.order_version == 1
    _assert_auto_delta(
        before_auto, after_auto, status="訂單完成", actual_end="2026-08-04",
        new_payroll_obligations=1,
    )

    from subsystems.scheduling.leave_substitution_workflow import (
        LeaveSubstitutionWorkflowError,
    )

    with pytest.raises(LeaveSubstitutionWorkflowError) as error:
        _leave_apply(leave_intent, leave_preview, key="g05-stale-leave")
    assert error.value.error.code == "stale_version"
    assert _snapshot() == after_auto


def test_real_leave_apply_stales_old_completion_then_recomputed_completion_succeeds():
    bootstrap(_arguments())
    _seed_case()
    leave_intent = _leave_intent()
    leave_preview = _leave_preview(leave_intent)
    before_leave = _snapshot()

    leave_receipt = _leave_apply(leave_intent, leave_preview, key="g05-leave-first")
    after_leave = _snapshot()

    assert leave_receipt.order_version == 1
    _assert_leave_delta(before_leave, after_leave)

    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.order_auto_completion_job_repository import MySqlDueOrderAutoCompletionRepository
    from subsystems.orders.auto_completion_workflow import AutoCompletionWorkflowError

    connection = get_connection()
    try:
        reader = MySqlDueOrderAutoCompletionRepository(connection)
        old_cutoff = datetime.fromisoformat("2026-08-04T17:00:00+08:00")
        new_cutoff = datetime.fromisoformat("2026-08-05T17:00:00+08:00")
        assert _CASE_NO not in {item.case_no for item in reader.find_due_orders(old_cutoff, None, 20)}
        due = next(item for item in reader.find_due_orders(new_cutoff, None, 20) if item.case_no == _CASE_NO)
        assert (due.lifecycle_version, due.completion_instant, due.completion_kind) == (1, new_cutoff, "normal")
    finally:
        connection.close()

    with pytest.raises(AutoCompletionWorkflowError) as stale_error:
        _auto_apply(expected_version=0, key="g05-stale-completion", evaluation_at="2026-08-04T17:00:00+08:00")
    assert stale_error.value.error.code == "order_version_conflict"
    assert _snapshot() == after_leave

    with pytest.raises(AutoCompletionWorkflowError) as early_error:
        _auto_apply(expected_version=1, key="g05-recomputed-too-early", evaluation_at="2026-08-04T17:00:00+08:00")
    assert early_error.value.error.code == "auto_completion_time_not_reached"
    assert _snapshot() == after_leave

    receipt = _auto_apply(expected_version=1, key="g05-recomputed-completion", evaluation_at="2026-08-05T17:00:00+08:00")
    after_completion = _snapshot()

    assert receipt.order_version == 2
    _assert_auto_delta(after_leave, after_completion, status="訂單完成", actual_end="2026-08-05")


def test_frozen_leave_updates_schedule_and_replays_without_accounting_writes(monkeypatch):
    from infrastructure.mysql.mysql_adapter import get_connection

    bootstrap(_arguments())
    _seed_case()
    first = _leave_intent()
    _leave_apply(first, _leave_preview(first), key="g05-normal-before-freeze")
    _verify_leave_receipt_upgrade_preserves_rows()

    # Freeze via the production owner command used by the manual amount API;
    # the ordinary first leave has already established an open receivable.
    _correct_open_client_receivable()

    intent = _leave_intent(day=5, replacement_day=6)
    preview = _leave_preview(intent)
    before = _snapshot()
    accounting_before = _frozen_accounting_rows()
    assert preview.client_finance_impact.resulting_version == before["client_version"]
    assert preview.payroll_impact.resulting_version == before["payroll_version"]

    key = "g05-frozen"
    receipt = _leave_apply(intent, preview, key=key)
    assert receipt.client_finance_version == preview.client_finance_version
    assert receipt.payroll_version == preview.payroll_version
    assert receipt.order_version == preview.order_version + 1
    assert receipt.scheduling_version == preview.scheduling_version + 1
    after = _snapshot()
    assert after["order"] == ("服務中", preview.order_version + 1, "2026-08-06")
    assert _frozen_accounting_rows() == accounting_before
    for key_without_write in ("client_events", "client_outbox", "staff_events", "payroll_outbox"):
        assert after[key_without_write] == before[key_without_write]
    assert after["leave_receipts"] == before["leave_receipts"] + 1
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT expected_order_version,resulting_order_version,"
            "expected_scheduling_version,resulting_scheduling_version,"
            "expected_client_finance_version,resulting_client_finance_version,"
            "expected_payroll_version,resulting_payroll_version "
            "FROM scheduling_leave_substitution_receipts WHERE batch_key=%s",
            (key,),
        )
        (versions,) = cursor.fetchall()
        assert tuple(versions.values()) == (
            preview.order_version, receipt.order_version,
            preview.scheduling_version, receipt.scheduling_version,
            preview.client_finance_version, receipt.client_finance_version,
            preview.payroll_version, receipt.payroll_version,
        )
        cursor.execute(
            "SELECT work_date FROM staff_schedule WHERE case_no=%s AND effective_marker=1 AND is_work_day=1",
            (_CASE_NO,),
        )
        assert cursor.fetchall() == [{"work_date": date(2026, 8, 6)}]
    assert _leave_apply(intent, preview, key=key) == receipt
    assert _snapshot() == after
    assert _frozen_accounting_rows() == accounting_before

    _apply_agreed_service_start_defer(monkeypatch, receipt)
    assert _snapshot()["order"] == ("服務中", receipt.order_version + 1, "2026-08-07")
    assert _frozen_accounting_rows() == accounting_before

    from domains.scheduling.leave_substitution import (
        LeaveResolutionType, LeaveSubstitutionBatchIntent, LeaveSubstitutionItem,
    )

    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute("INSERT INTO staff(name,status) VALUES ('G05 Substitute','active')")
        substitute_staff_id = int(cursor.lastrowid)
        connection.commit()
    assignment_id, schedule_id = _official_schedule_identity()
    substitute = LeaveSubstitutionBatchIntent(assignment_id, (
        LeaveSubstitutionItem(schedule_id, date(2026, 8, 7), LeaveResolutionType.SUBSTITUTE,
                              substitute_staff_id),
    ))
    substitution = _leave_apply(substitute, _leave_preview(substitute), key="g05-real-substitute")
    assert _frozen_accounting_rows() == accounting_before

    def assert_substitute_without_rate(expected_day):
        with get_connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT d.staff_id,d.work_date,r.assignment_id AS rate_assignment "
                "FROM staff_schedule d LEFT JOIN assignment_payroll_rate_snapshots r ON r.assignment_id=d.assignment_id "
                "WHERE d.case_no=%s AND d.effective_marker=1 AND d.is_work_day=1",
                (_CASE_NO,),
            )
            assert cursor.fetchall() == [{
                "staff_id": substitute_staff_id, "work_date": expected_day, "rate_assignment": None,
            }]

    assert_substitute_without_rate(date(2026, 8, 7))
    before_defer = _snapshot()
    _apply_agreed_service_start_defer(
        monkeypatch, substitution, before_day=7, after_day=10, key="g05-defer-real-substitute",
    )
    assert _snapshot()["order"] == ("服務中", substitution.order_version + 1, "2026-08-10")
    assert _snapshot()["leave_receipts"] == before_defer["leave_receipts"] + 1
    assert_substitute_without_rate(date(2026, 8, 10))
    assert _frozen_accounting_rows() == accounting_before


def _correct_open_client_receivable():
    from api.routes.accounting_differences import get_client_application
    from contextlib import closing
    from subsystems.client_finance.difference_resolution import ClientDifferenceCommand

    with closing(get_client_application()) as applications:
        application = next(applications)
        before = application.query(_CASE_NO)
        item = next(
            item for item in before.items
            if item.direction == "receivable_from_client" and item.remaining_ntd > 1
        )
        updated = application.apply(ClientDifferenceCommand(
            _CASE_NO, item.identity, "manual_amount", item.effective_ntd - 1,
            "承辦核對後手動更正應收", before.version, "g05-manual-client", "g05-e2e",
        ))
        changed = next(candidate for candidate in updated.items if candidate.identity == item.identity)
        assert updated.version == before.version + 1
        assert (changed.mode, changed.effective_ntd, changed.remaining_ntd) == (
            "manual", item.effective_ntd - 1, item.remaining_ntd - 1,
        )


def _apply_agreed_service_start_defer(monkeypatch, receipt, *, before_day=6, after_day=7, key="g05-agreed-defer"):
    from unittest.mock import Mock
    from api.dependencies import leave_substitution as leave_dependencies
    from api.dependencies.service_start import build_service_start_application
    from domains.scheduling.leave_result import LeaveDateChange, LeaveResultSubmission
    from infrastructure.mysql import leave_result_repository, service_start_arrangement
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
    from subsystems.scheduling import leave_substitution_workflow

    clock = FixedBusinessClock(datetime(2026, 8, 4, 9, tzinfo=TAIPEI_TIME_ZONE))
    for module in (
        leave_dependencies, leave_result_repository, leave_substitution_workflow, service_start_arrangement,
    ):
        monkeypatch.setattr(module, "SystemBusinessClock", lambda: clock)
    charge_reconciliation = Mock(wraps=service_start_arrangement.synchronize_client_charges)
    monkeypatch.setattr(service_start_arrangement, "synchronize_client_charges", charge_reconciliation)

    with get_connection() as connection:
        application = build_service_start_application(connection)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT staff_id FROM staff_schedule WHERE case_no=%s AND effective_marker=1 AND is_work_day=1",
                (_CASE_NO,),
            )
            staff_id = int(cursor.fetchone()["staff_id"])
        (subject,) = application.leave_cases(staff_id)
        submission = LeaveResultSubmission(
            _CASE_NO, staff_id, subject.assignment_id, "defer",
            (LeaveDateChange(date(2026, 8, before_day), date(2026, 8, after_day)),),
            receipt.order_version, receipt.scheduling_version, key,
        )
        # This is the real application entry after the group handler has
        # verified that both parties consent to postponement.
        with MySqlUnitOfWork(connection) as unit:
            result = application.submit_leave_in_current_unit_of_work(submission, enqueue_group_schedule=False)
            assert result.status == "applied"
            assert result.result["assignments"][0]["service_dates"] == [date(2026, 8, after_day).isoformat()]
            unit.commit()
    charge_reconciliation.assert_not_called()


def _verify_leave_receipt_upgrade_preserves_rows():
    from pathlib import Path
    from infrastructure.mysql.mysql_adapter import get_connection
    from scripts.migrate_preserved_database_additive_schema import _normalize_check_contract, split_sql
    from shared_kernel.migration_release import load_migration_release_manifest

    root = Path(__file__).resolve().parents[1]
    check = "chk_scheduling_leave_receipt_versions"
    table = "scheduling_leave_substitution_receipts"
    artifact = "1094_leave_substitution_receipt_versions.sql"
    predecessor = (root / "db/schema_parts/120_leave_substitution_workflow.sql").read_text(encoding="utf-8")
    old_clause = predecessor.split(f"CONSTRAINT {check}", 1)[1].split(",\n    CONSTRAINT", 1)[0].strip()
    manifest = load_migration_release_manifest(
        root / "db/migration_releases/labor_union_2026_12_11_leave_substitution_receipt_versions_v1.json",
        root,
    )
    expected = manifest.owned_object_descriptors(root)[artifact]["checks"][(table, check)]
    (upgrade,) = split_sql((root / "db/schema_parts" / artifact).read_text(encoding="utf-8"))

    def current_clause(cursor):
        cursor.execute(
            "SELECT c.CHECK_CLAUSE AS clause FROM information_schema.CHECK_CONSTRAINTS c "
            "JOIN information_schema.TABLE_CONSTRAINTS t USING (CONSTRAINT_SCHEMA, CONSTRAINT_NAME) "
            "WHERE t.CONSTRAINT_SCHEMA=DATABASE() AND t.TABLE_NAME=%s "
            "AND t.CONSTRAINT_NAME=%s AND t.CONSTRAINT_TYPE='CHECK' AND t.ENFORCED='YES'",
            (table, check),
        )
        return _normalize_check_contract(cursor.fetchone()["clause"])

    with get_connection() as connection, connection.cursor() as cursor:
        assert current_clause(cursor) == expected
        cursor.execute(f"SELECT * FROM {table} ORDER BY batch_key")
        before = cursor.fetchall()
        assert len(before) == 1
        cursor.execute(f"ALTER TABLE {table} DROP CHECK {check}, ADD CONSTRAINT {check} {old_clause}")
        assert current_clause(cursor) != expected
        cursor.execute(upgrade)
        assert current_clause(cursor) == expected
        cursor.execute(f"SELECT * FROM {table} ORDER BY batch_key")
        assert cursor.fetchall() == before


def _frozen_accounting_rows():
    from infrastructure.mysql.mysql_adapter import get_connection

    result = {}
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT staff_payment_due_date FROM orders WHERE case_no=%s", (_CASE_NO,))
        result["stored_staff_payment_due_date"] = cursor.fetchone()["staff_payment_due_date"]
        for table, key in (
            ("client_finance_accounts", "case_no"),
            ("payroll_case_accounts", "case_no"),
            ("client_payment_terms", "case_no"),
            ("client_finance_amount_controls", "obligation_identity"),
            ("client_obligations", "obligation_identity"),
            ("staff_obligations", "obligation_identity"),
        ):
            cursor.execute(f"SELECT * FROM {table} WHERE case_no=%s ORDER BY {key}", (_CASE_NO,))
            result[table] = cursor.fetchall()
    return result


def test_unrestarted_historical_order_is_not_discovered_until_normal_service():
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.order_auto_completion_job_repository import MySqlDueOrderAutoCompletionRepository

    bootstrap(_arguments())
    _seed_case()
    connection = get_connection()
    try:
        reader = MySqlDueOrderAutoCompletionRepository(connection)
        evaluation_at = datetime.fromisoformat("2026-08-06T12:00:00+08:00")
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET status=%s WHERE case_no=%s", ("歷史訂單－服務中", _CASE_NO))
        connection.commit()
        assert _CASE_NO not in {order.case_no for order in reader.find_due_orders(evaluation_at, None, 20)}
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET status=%s WHERE case_no=%s", ("服務中", _CASE_NO))
        connection.commit()
        due = {order.case_no: order for order in reader.find_due_orders(evaluation_at, None, 20)}
        assert due[_CASE_NO].completion_kind == "normal"
    finally:
        connection.close()


def _auto_apply(*, expected_version, key, evaluation_at):
    workflow, connection = _auto_workflow()
    try:
        return workflow.apply(_auto_request(expected_version, key, evaluation_at))
    finally:
        connection.close()


def _auto_workflow():
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.order_auto_completion_repository import (
        MySqlOrderAutoCompletionRepository,
    )
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.orders.auto_completion_workflow import AutoCompleteOrderService

    connection = get_connection()
    return (
        AutoCompleteOrderService(
            MySqlOrderAutoCompletionRepository(connection),
            lambda: MySqlUnitOfWork(connection),
        ),
        connection,
    )


def _auto_request(expected_version, key, evaluation_at):
    from shared_kernel.identities import (
        ActorContext,
        CorrelationId,
        ExpectedVersion,
        IdempotencyKey,
    )
    from subsystems.orders.auto_completion_workflow import AutoCompletionApplyRequest

    return AutoCompletionApplyRequest(
        _CASE_NO,
        ExpectedVersion(expected_version),
        datetime.fromisoformat(evaluation_at),
        IdempotencyKey(key),
        ActorContext("g05-e2e"),
        "service completion clock reached",
        CorrelationId(key),
    )


def _leave_preview(intent: LeaveSubstitutionBatchIntent) -> LeaveSubstitutionPreview:
    from shared_kernel.identities import CorrelationId
    from subsystems.scheduling.leave_substitution_workflow import (
        LeaveSubstitutionPreviewRequest,
    )

    workflow, connection = _leave_workflow()
    try:
        preview = workflow.preview(
            LeaveSubstitutionPreviewRequest(_CASE_NO, intent, CorrelationId("g05-leave-preview"))
        )
        assert preview.apply_readiness.status == "ready", preview.apply_readiness.blockers
        return preview
    finally:
        connection.close()


def _leave_apply(
    intent: LeaveSubstitutionBatchIntent, preview: LeaveSubstitutionPreview, *, key: str,
) -> LeaveSubstitutionReceipt:
    workflow, connection = _leave_workflow()
    try:
        return workflow.apply(_leave_apply_request(intent, preview, key))
    finally:
        connection.close()


def _leave_workflow():
    from infrastructure.mysql.leave_substitution_impact_ports import (
        MySqlClientFinanceLeaveImpactPort,
        MySqlOrdersLeaveImpactPort,
        MySqlPayrollLeaveImpactPort,
    )
    from infrastructure.mysql.leave_substitution_repository import (
        MySqlLeaveSubstitutionRepository,
    )
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
    from subsystems.scheduling.leave_substitution_workflow import (
        LeaveSubstitutionWorkflow,
    )
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery

    connection = get_connection()
    clock = FixedBusinessClock(datetime(2026, 8, 4, 9, tzinfo=TAIPEI_TIME_ZONE))
    return (
        LeaveSubstitutionWorkflow(
            MySqlLeaveSubstitutionRepository(connection),
            MySqlClientFinanceLeaveImpactPort(connection),
            MySqlPayrollLeaveImpactPort(connection),
            MySqlOrdersLeaveImpactPort(connection, clock),
            MySqlSchedulingHolidayQuery(connection),
            lambda: MySqlUnitOfWork(connection),
            clock=clock,
        ),
        connection,
    )


def _leave_apply_request(
    intent: LeaveSubstitutionBatchIntent, preview: LeaveSubstitutionPreview, key: str,
) -> LeaveSubstitutionApplyRequest:
    from shared_kernel.identities import (
        ActorContext,
        CorrelationId,
        ExpectedVersion,
        IdempotencyKey,
    )
    from subsystems.scheduling.leave_substitution_workflow import (
        LeaveSubstitutionApplyRequest,
    )

    return LeaveSubstitutionApplyRequest(
        _CASE_NO,
        intent,
        ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version),
        ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version),
        preview.fingerprint,
        IdempotencyKey(key),
        ActorContext("g05-e2e"),
        "defer one official service day",
        CorrelationId(key),
    )


def _leave_intent(*, day: int = 4, replacement_day: int = 5) -> LeaveSubstitutionBatchIntent:
    from domains.scheduling.leave_substitution import (
        LeaveResolutionType,
        LeaveSubstitutionBatchIntent,
        LeaveSubstitutionItem,
    )

    assignment_id, schedule_id = _official_schedule_identity()
    return LeaveSubstitutionBatchIntent(
        assignment_id,
        (
            LeaveSubstitutionItem(
                schedule_id,
                date(2026, 8, day),
                LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS,
                replacement_work_date=date(2026, 8, replacement_day),
            ),
        ),
    )


def _official_schedule_identity():
    from infrastructure.mysql.mysql_adapter import get_connection

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT assignment_id,id FROM staff_schedule "
                "WHERE case_no=%s AND is_work_day=1 AND effective_marker=1 ORDER BY id LIMIT 1",
                (_CASE_NO,),
            )
            row = cursor.fetchone()
    finally:
        connection.close()
    assert row is not None
    return int(row["assignment_id"]), int(row["id"])


def _seed_case() -> None:
    from infrastructure.mysql.mysql_adapter import DB_CONFIG, get_connection
    from infrastructure.mysql.nas_mutations import PROCEDURES

    assert DATABASE is not None and DATABASE.startswith("lu_test_")
    assert DB_CONFIG["host"] in ("127.0.0.1", "localhost")
    assert DB_CONFIG["database"] == DATABASE
    assert DB_CONFIG["port"] == _arguments().port
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            routine = "lu_nas_cancel_occupancy_v1"
            cursor.execute(
                "SELECT routine_name FROM information_schema.routines "
                "WHERE routine_schema=DATABASE() AND routine_type='PROCEDURE' AND routine_name=%s",
                (routine,),
            )
            if cursor.fetchone() is None:
                parameters, body, _ = PROCEDURES[routine]
                cursor.execute(f"CREATE PROCEDURE {routine} ({parameters}) SQL SECURITY INVOKER BEGIN {body} END")
            cursor.execute(
                "INSERT INTO clients(case_no,name,identity_status,service_type) "
                "VALUES (%s,'G05 Client','一般市民','連續服務')",
                (_CASE_NO,),
            )
            client_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff(name,status) VALUES ('G05 Staff','active')")
            staff_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO orders "
                "(case_no,client_id,status,lifecycle_version,start_date,service_days,"
                "service_hours_per_day,floor_fee,service_start_time,service_end_time,"
                "service_end_day_offset,actual_start_date,actual_end_date,staff_payment_due_date) "
                "VALUES (%s,%s,'服務中',0,'2026-08-01',1,8,0,'09:00:00','17:00:00',0,'2026-08-04','2026-08-04','2026-08-15')",
                (_CASE_NO, client_id),
            )
            cursor.execute(
                "INSERT INTO scheduling_generations "
                "(case_no,generation_number,resulting_aggregate_version,status,effective_marker,created_by,change_reason) "
                "VALUES (%s,1,1,'effective',1,'g05-e2e','fixture')",
                (_CASE_NO,),
            )
            generation_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO scheduling_aggregates "
                "(case_no,aggregate_version,generation_counter,effective_generation_id) "
                "VALUES (%s,1,1,%s)",
                (_CASE_NO, generation_id),
            )
            cursor.execute(
                "INSERT INTO case_staff_assignments "
                "(case_no,generation_id,candidate_key,staff_id,assignment_sequence,"
                "assigned_start_date,assigned_end_date,floor_fee_allocated,status) "
                "VALUES (%s,%s,'G05-CASE:g1:a1',%s,1,'2026-08-04','2026-08-04',0,'planned')",
                (_CASE_NO, generation_id, staff_id),
            )
            assignment_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO staff_schedule "
                "(case_no,staff_id,assignment_id,generation_id,work_date,is_work_day,is_double_pay,effective_marker) "
                "VALUES (%s,%s,%s,%s,'2026-08-04',1,0,1)",
                (_CASE_NO, staff_id, assignment_id, generation_id),
            )
            _insert_client_finance_root(cursor)
            _insert_payroll_root(cursor, assignment_id)
        connection.commit()
    finally:
        connection.close()


def _insert_client_finance_root(cursor):
    cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES (%s,0)", (_CASE_NO,))
    cursor.execute(
        "INSERT INTO client_payment_terms_events "
        "(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,expected_account_version,source_event_identity,idempotency_key,actor,reason) "
        "VALUES (%s,'g05-policy',100,0,'2026-08-15','2026-08-20',NULL,0,'g05-terms-root','g05-terms-root','g05-e2e','fixture')",
        (_CASE_NO,),
    )
    event_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_payment_terms "
        "(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,current_event_id) "
        "VALUES (%s,'g05-policy',100,0,'2026-08-15','2026-08-20',NULL,%s)",
        (_CASE_NO, event_id),
    )


def _insert_payroll_root(cursor, assignment_id):
    from domains.payroll.calculation import PayrollPolicyKind, standard_hourly_rate

    policy = PayrollPolicyKind.CITIZEN
    hourly_rate = standard_hourly_rate(policy).amount
    cursor.execute("INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES (%s,0)", (_CASE_NO,))
    cursor.execute(
        "INSERT INTO payroll_rate_policies "
        "(policy_version,policy_kind,hourly_rate_ntd,effective_from) "
        "VALUES ('g05-policy',%s,%s,'2026-01-01')",
        (policy.value, hourly_rate),
    )
    cursor.execute(
        "INSERT INTO assignment_payroll_rate_snapshots "
        "(assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) "
        "VALUES (%s,'g05-policy',%s,%s,'一般市民')",
        (assignment_id, policy.value, hourly_rate),
    )


def _snapshot():
    from infrastructure.mysql.mysql_adapter import get_connection

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            return {
                "claims": _count(cursor, "application_command_claims", "aggregate_identity=%s", (_CASE_NO,)),
                "auto_receipts": _count(cursor, "order_auto_completion_apply_receipts", "case_no=%s", (_CASE_NO,)),
                "lifecycle_events": _count(cursor, "order_lifecycle_state_events", "case_no=%s", (_CASE_NO,)),
                "orders_outbox": _count(cursor, "orders_domain_outbox", "case_no=%s", (_CASE_NO,)),
                "service_data_locks": _count(cursor, "order_service_data_locks", "case_no=%s", (_CASE_NO,)),
                "generations": _count(cursor, "scheduling_generations", "case_no=%s", (_CASE_NO,)),
                "rebuild_events": _count(cursor, "scheduling_rebuild_events", "case_no=%s", (_CASE_NO,)),
                "scheduling_receipts": _count(cursor, "scheduling_command_receipts", "case_no=%s", (_CASE_NO,)),
                "assignments": _count(cursor, "case_staff_assignments", "case_no=%s", (_CASE_NO,)),
                "schedules": _count(cursor, "staff_schedule", "case_no=%s", (_CASE_NO,)),
                "leave_batches": _count(cursor, "scheduling_leave_substitution_batches", "case_no=%s", (_CASE_NO,)),
                "leave_outcomes": _count(
                    cursor,
                    "scheduling_leave_substitution_outcomes",
                    "batch_key LIKE %s",
                    ("g05-%",),
                ),
                "leave_receipts": _count(cursor, "scheduling_leave_substitution_receipts", "case_no=%s", (_CASE_NO,)),
                "leave_occupancy": _count(
                    cursor,
                    "scheduling_leave_occupancy_days",
                    "batch_key LIKE %s",
                    ("g05-%",),
                ),
                "client_events": _count(cursor, "client_obligation_events", "case_no=%s", (_CASE_NO,)),
                "client_obligations": _count(cursor, "client_obligations", "case_no=%s", (_CASE_NO,)),
                "client_outbox": _count(cursor, "client_finance_outbox", "case_no=%s", (_CASE_NO,)),
                "staff_events": _count(cursor, "staff_obligation_events", "case_no=%s", (_CASE_NO,)),
                "staff_obligations": _count(cursor, "staff_obligations", "case_no=%s", (_CASE_NO,)),
                "payroll_outbox": _count(cursor, "payroll_outbox", "case_no=%s", (_CASE_NO,)),
                "client_version": _aggregate_version(cursor, "client_finance_accounts"),
                "payroll_version": _aggregate_version(cursor, "payroll_case_accounts"),
                "order": _order_state(cursor),
            }
    finally:
        connection.close()


def _count(cursor, table, where, values):
    cursor.execute(f"SELECT COUNT(*) AS count FROM {table} WHERE {where}", values)
    return int(cursor.fetchone()["count"])


def _aggregate_version(cursor, table):
    cursor.execute(f"SELECT aggregate_version FROM {table} WHERE case_no=%s", (_CASE_NO,))
    return int(cursor.fetchone()["aggregate_version"])


def _order_state(cursor):
    cursor.execute("SELECT status,lifecycle_version,actual_end_date FROM orders WHERE case_no=%s", (_CASE_NO,))
    row = cursor.fetchone()
    return str(row["status"]), int(row["lifecycle_version"]), row["actual_end_date"].isoformat()


def _assert_auto_delta(
    before, after, *, status: str, actual_end: str, new_payroll_obligations: int = 0,
) -> None:
    expected = dict(before)
    expected["claims"] += 1
    expected["auto_receipts"] += 1
    expected["lifecycle_events"] += 1
    expected["orders_outbox"] += 1
    expected["service_data_locks"] += 1
    expected["staff_events"] += new_payroll_obligations
    expected["staff_obligations"] += new_payroll_obligations
    expected["payroll_outbox"] += new_payroll_obligations
    expected["payroll_version"] += new_payroll_obligations
    expected["order"] = (status, before["order"][1] + 1, actual_end)
    assert after == expected


def _assert_leave_delta(before, after):
    expected = dict(before)
    for key in (
        "claims",
        "lifecycle_events",
        "orders_outbox",
        "generations",
        "rebuild_events",
        "scheduling_receipts",
        "assignments",
        "schedules",
        "leave_batches",
        "leave_outcomes",
        "leave_receipts",
        "leave_occupancy",
        "client_events",
        "client_obligations",
        "client_outbox",
        "staff_events",
        "staff_obligations",
        "payroll_outbox",
    ):
        expected[key] += 1
    expected["client_version"] += 1
    expected["payroll_version"] += 1
    expected["order"] = ("服務中", before["order"][1] + 1, "2026-08-05")
    assert after == expected
