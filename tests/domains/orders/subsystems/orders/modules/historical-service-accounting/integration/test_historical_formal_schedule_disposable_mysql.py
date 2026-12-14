"""Verify the completed historical schedule and its accounting share a transaction."""

from dataclasses import replace
from datetime import date, timedelta
import os

import pymysql
import pytest

from domains.orders.historical_adoption import HistoricalOrderOutcome, HistoricalOrderSourceStatus
from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.assignment_plan_repository import MySqlAssignmentPlanRepository
from infrastructure.mysql.historical_assignment_writer import MySqlHistoricalAssignmentWriter
from infrastructure.mysql.historical_order_adoption_repository import MySqlHistoricalOrderAdoptionRepository
from infrastructure.mysql.historical_service_accounting_repository import MySqlHistoricalServiceAccountingRepository
from infrastructure.mysql.multi_caregiver_schedule_query_repository import MySqlMultiCaregiverScheduleQueryRepository
from infrastructure.mysql.mysql_adapter import _database_config_from_environment
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.fingerprints import fingerprint_payload
from subsystems.orders.historical_adoption_workflow import HistoricalOrderAdoptionRequest, HistoricalOrderAdoptionWorkflow
from subsystems.orders.historical_order_workbook import HistoricalCaregiverSource, HistoricalOrderWorkbookRow
from subsystems.orders.historical_service_accounting_workflow import (
    HistoricalAttributionIntent,
    HistoricalServiceAccountingWorkflow,
    HistoricalStaffServiceDates,
)
from tests.domains.orders.subsystems.orders.integration.historical_accounting_scenarios import (
    create_historical_scenario,
    scenario_database,
)


pytestmark = pytest.mark.skipif(
    not os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE", "").startswith("lu_test_"),
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)


def _read(cursor, statement, case_no):
    cursor.execute(statement, (case_no,))
    return tuple(cursor.fetchall())


def _snapshot(connection, case_no):
    with connection.cursor() as cursor:
        return (
            _read(cursor, "SELECT resulting_scheduling_version AS version, resulting_generation_id AS generation_id "
                  "FROM scheduling_command_receipts WHERE case_no=%s ORDER BY resulting_scheduling_version", case_no),
            _read(cursor, "SELECT resulting_day_revision AS revision, total_actual_service_days AS service_days "
                  "FROM historical_service_day_events WHERE case_no=%s ORDER BY resulting_day_revision", case_no),
            _read(cursor, "SELECT id, assignment_id, staff_id, work_date, is_double_pay "
                  "FROM staff_schedule WHERE case_no=%s AND effective_marker=1 ORDER BY work_date", case_no),
            _read(cursor, "SELECT assignment_id, staff_id, amount_due_ntd FROM staff_obligations "
                  "WHERE case_no=%s AND obligation_kind='service_pay' AND status='open' ORDER BY staff_id", case_no),
            _read(cursor, "SELECT outbox.id FROM scheduling_rebuild_notification_outbox outbox "
                  "JOIN scheduling_rebuild_events event ON event.id=outbox.rebuild_event_id "
                  "WHERE event.case_no=%s", case_no),
        )


def _reimport_historical_scenario(connection, case_no, *, changed_source=False):
    original_start = date(2025, 1, 2)
    source_start = original_start + timedelta(days=2) if changed_source else original_start
    end = date(2025, 1, 31)
    source = {"case": case_no, "synthetic": True}
    if changed_source:
        source["start"] = source_start.isoformat()
    row = HistoricalOrderWorkbookRow(
        2, f"{case_no}-historical-source", fingerprint_payload(source).value, case_no, "合成歷史客戶",
        HistoricalOrderSourceStatus.DEPOSIT_PAID, source_start, end,
        (HistoricalCaregiverSource(1, f"合成歷史月嫂 {case_no}", source_start, end, True, ()),), (),
    )
    adoption = HistoricalOrderAdoptionWorkflow(
        MySqlHistoricalOrderAdoptionRepository(connection), lambda: MySqlUnitOfWork(connection),
        MySqlHistoricalAssignmentWriter(connection),
    )
    preview = adoption.preview(row)
    assert preview.date_patch == ()
    receipt = adoption.apply(HistoricalOrderAdoptionRequest(
        row, preview.fingerprint, f"historical-order-row:start-correction-reimport:{changed_source}",
        "synthetic", "重匯原工作簿", "historical-start-correction-reimport", workbook_import=True,
    ))
    return preview, receipt


def test_completed_historical_attribution_persists_formal_schedule_and_accounting_together(monkeypatch):
    with scenario_database() as connection:
        case = create_historical_scenario(connection, "115990016", paid=0)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name,status) VALUES ('合成接續月嫂','active')")
            second_staff = int(cursor.lastrowid)
        connection.commit()

        workflow = HistoricalServiceAccountingWorkflow(
            MySqlHistoricalServiceAccountingRepository(connection),
            lambda: MySqlUnitOfWork(connection),
        )
        dates = tuple(date(2025, 1, 2) + timedelta(days=offset) for offset in range(30))
        selected = (
            HistoricalStaffServiceDates(case.staff_id, dates[::2]),
            HistoricalStaffServiceDates(second_staff, dates[1::2]),
        )
        intent = HistoricalAttributionIntent(
            case.case_no, ((case.staff_id, 15), (second_staff, 15)),
            "逐日服務簽到紀錄", service_dates_by_staff=selected,
        )
        command = dict(
            actor=ActorContext("synthetic"), reason="確認正式歷史服務日期",
            key=IdempotencyKey("historical-schedule:confirm"), correlation=CorrelationId("historical-schedule"),
        )
        before = _snapshot(connection, case.case_no)
        assert before[0:3] == ((), (), ())
        assert before[3] == ({"assignment_id": case.assignment_id, "staff_id": case.staff_id,
                              "amount_due_ntd": 72000},)

        initially = workflow.query(case.case_no)
        range_start = dates[0] - timedelta(days=1)
        manual = HistoricalAttributionIntent(case.case_no, (), "核對首次服務紀錄", order_actual_start_date=range_start)
        manual_preview = workflow.preview_attribution(manual)
        assert manual_preview.order_actual_start_date_change.before == initially.order_actual_start_date
        assert workflow.query(case.case_no) == initially
        manual_command = command | {"key": IdempotencyKey("historical-schedule:manual-start")}
        manual_receipt = workflow.apply_attribution(manual, manual_preview.fingerprint, **manual_command)
        assert manual_receipt.order_actual_start_date == range_start
        assert workflow.apply_attribution(manual, manual_preview.fingerprint, **manual_command).replayed
        manually_corrected = workflow.query(case.case_no)
        assert manually_corrected == replace(
            initially, lifecycle_version=initially.lifecycle_version + 1,
            order_actual_start_date=range_start, formal_schedule=replace(initially.formal_schedule, start_date=range_start),
        )
        assert _snapshot(connection, case.case_no) == before
        _, original_reimport = _reimport_historical_scenario(connection, case.case_no)
        assert original_reimport.outcome is HistoricalOrderOutcome.ADOPTED and original_reimport.unchanged
        assert workflow.query(case.case_no) == manually_corrected

        preview = workflow.preview_attribution(intent)
        assert preview.order_actual_start_date_change.payload() == {"before": range_start.isoformat(), "after": dates[0].isoformat()}
        assert {item.staff_id: tuple(item.service_dates) for item in preview.formal_schedule.assignments} == {
            item.staff_id: item.service_dates for item in selected
        }
        assert preview.comparison.payroll.total_payable.amount == 72000
        assert _snapshot(connection, case.case_no) == before

        duplicate = replace(intent, service_dates_by_staff=(selected[0], replace(selected[1], service_dates=dates[::2])))
        with pytest.raises(ValueError, match="^historical_formal_schedule_duplicate_date$"):
            workflow.preview_attribution(duplicate)
        switched = replace(intent, service_dates_by_staff=(
            replace(selected[0], service_dates=dates[1::2]), replace(selected[1], service_dates=dates[::2]),
        ))
        with pytest.raises(ValueError, match="^historical_attribution_preview_stale$"):
            workflow.apply_attribution(switched, preview.fingerprint, **command)
        assert _snapshot(connection, case.case_no) == before

        # Fail after schedule, payroll and the historical receipt have staged
        # their real writes under the same outer transaction.
        persist_attribution = MySqlHistoricalServiceAccountingRepository.persist

        def fail_after_payroll_write(repository, *args, **kwargs):
            persist_attribution(repository, *args, **kwargs)
            staged = _snapshot(connection, case.case_no)
            assert len(staged[0]) == len(staged[1]) == 1
            assert len(staged[2]) == 30
            assert [row["amount_due_ntd"] for row in staged[3]] == [36000, 36000]
            raise RuntimeError("synthetic failure after all historical schedule writes")

        with monkeypatch.context() as patch:
            patch.setattr(MySqlHistoricalServiceAccountingRepository, "persist", fail_after_payroll_write)
            with pytest.raises(RuntimeError, match="^synthetic failure after all historical schedule writes$"):
                workflow.apply_attribution(intent, preview.fingerprint, **command)
        with pymysql.connect(**(_database_config_from_environment() | {
            "database": connection.db.decode(), "cursorclass": pymysql.cursors.DictCursor, "autocommit": True,
        })) as observer:
            assert _snapshot(observer, case.case_no) == before

        receipt = workflow.apply_attribution(intent, preview.fingerprint, **command)
        assert receipt.resulting_historical_day_revision == 1
        assert receipt.staff_obligation_amount_ntd == 72000
        assert workflow.apply_attribution(intent, preview.fingerprint, **command).replayed

        saved = workflow.query(case.case_no)
        assert saved.lifecycle_status is OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED
        assert saved.order_actual_start_date == dates[0]
        assert saved.completed_on == initially.completed_on
        assert saved.formal_schedule.period == (dates[0], dates[-1])
        assert saved.formal_schedule.current_dates == selected
        changed_import, changed_receipt = _reimport_historical_scenario(connection, case.case_no, changed_source=True)
        assert changed_import.issue_codes == ("historical_order_corrected_start_date_conflict",)
        assert changed_receipt.outcome is HistoricalOrderOutcome.REVIEW_REQUIRED
        assert changed_receipt.review_identity is not None
        assert workflow.query(case.case_no) == saved
        legacy_ids = {item.staff_id: item.assignment_identity for item in saved.assignments}
        assert legacy_ids[case.staff_id] == f"assignment:{case.assignment_id}"
        plan = MySqlAssignmentPlanRepository(connection).load_for_query(case.case_no).assignment_plan
        formal_ids = {item.staff_id: item.assignment_id for item in plan.effective_assignments}
        assert len(plan.effective_assignments) == 2
        assert {item.staff_id: item.official_service_dates for item in plan.effective_assignments} == {
            item.staff_id: item.service_dates for item in selected
        }
        assert all(f"assignment:{assignment_id}" != legacy_ids[staff_id] for staff_id, assignment_id in formal_ids.items())
        schedule_query = MySqlMultiCaregiverScheduleQueryRepository(connection)
        assert {item.id for item in schedule_query.list_case_assignments(case.case_no)} == set(formal_ids.values())
        assert [item.id for item in schedule_query.list_staff_assignments(case.staff_id)] == [formal_ids[case.staff_id]]
        assert schedule_query.get_assignment_schedule(case.assignment_id).assignment.id == case.assignment_id

        schedules, revisions, days, payables, notifications = _snapshot(connection, case.case_no)
        assert len(schedules) == 1
        assert revisions == ({"revision": 1, "service_days": 30},)
        assert len(days) == 30 and all(not row["is_double_pay"] for row in days)
        assert len(payables) == 2
        assert {row["staff_id"]: (row["assignment_id"], row["amount_due_ntd"]) for row in payables} == {
            case.staff_id: (case.assignment_id, 36000),
            second_staff: (formal_ids[second_staff], 36000),
        }
        assert notifications == ()
        with connection.cursor() as cursor:
            cursor.execute("SELECT new_assignment_id,old_assignment_identity FROM scheduling_rebuild_lineage "
                           "WHERE new_generation_id=%s", (schedules[0]["generation_id"],))
            assert {(row["new_assignment_id"], row["old_assignment_identity"]) for row in cursor.fetchall()} == {
                (assignment_id, legacy_ids[staff_id]) for staff_id, assignment_id in formal_ids.items()
            }

        switched = replace(switched, service_dates_by_staff=(switched.service_dates_by_staff[0], replace(
            switched.service_dates_by_staff[1], service_dates=(range_start, *dates[2::2]),
        )))
        updated = workflow.preview_attribution(switched)
        assert updated.order_actual_start_date_change.payload() == {"before": dates[0].isoformat(), "after": range_start.isoformat()}
        workflow.apply_attribution(switched, updated.fingerprint, **(command | {
            "key": IdempotencyKey("historical-schedule:adjust"),
        }))
        adjusted = workflow.query(case.case_no)
        assert adjusted.formal_schedule.current_dates == switched.service_dates_by_staff
        assert adjusted.order_actual_start_date == range_start
        assert adjusted.completed_on == initially.completed_on
        replacements, _, current_days, current_payables, notification_rows = _snapshot(connection, case.case_no)
        assert len(replacements) == 2
        assert {row["assignment_id"] for row in current_days}.isdisjoint(formal_ids.values())
        assert current_payables == payables
        assert notification_rows == ()
        with connection.cursor() as cursor:
            cursor.execute("SELECT status, effective_marker FROM scheduling_generations WHERE id=%s",
                           (schedules[0]["generation_id"],))
            assert cursor.fetchone() == {"status": "cancelled", "effective_marker": None}


@pytest.mark.parametrize("overlap", [True, False], ids=["overlap", "adjacent"])
def test_completed_historical_schedules_recheck_cross_case_occupancy_on_apply(overlap):
    with scenario_database() as connection:
        first = create_historical_scenario(connection, "115990017", paid=0)
        second = create_historical_scenario(connection, "115990018", paid=0)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name,status) VALUES ('合成共用月嫂','active')")
            shared_staff_id = int(cursor.lastrowid)
            if not overlap:
                cursor.execute(
                    "UPDATE orders SET service_start_time='17:00:00',service_end_time='01:00:00',"
                    "service_end_day_offset=1 WHERE case_no=%s",
                    (second.case_no,),
                )
        connection.commit()

        dates = tuple(date(2025, 1, 2) + timedelta(days=offset) for offset in range(30))
        first_intent, second_intent = (
            HistoricalAttributionIntent(
                case.case_no,
                ((case.staff_id, 15), (shared_staff_id, 15)),
                "逐日服務簽到紀錄",
                service_dates_by_staff=(
                    HistoricalStaffServiceDates(case.staff_id, dates[::2]),
                    HistoricalStaffServiceDates(shared_staff_id, dates[1::2]),
                ),
            )
            for case in (first, second)
        )
        first_workflow = HistoricalServiceAccountingWorkflow(
            MySqlHistoricalServiceAccountingRepository(connection),
            lambda: MySqlUnitOfWork(connection),
        )
        config = _database_config_from_environment() | {
            "database": connection.db.decode(), "cursorclass": pymysql.cursors.DictCursor,
        }
        with pymysql.connect(**(config | {"autocommit": False})) as second_connection:
            second_workflow = HistoricalServiceAccountingWorkflow(
                MySqlHistoricalServiceAccountingRepository(second_connection),
                lambda: MySqlUnitOfWork(second_connection),
            )
            second_preview = second_workflow.preview_attribution(second_intent)
            second_connection.rollback()

            first_preview = first_workflow.preview_attribution(first_intent)
            first_workflow.apply_attribution(
                first_intent, first_preview.fingerprint,
                actor=ActorContext("synthetic"), reason="確認正式歷史服務日期",
                key=IdempotencyKey("historical-schedule:first"), correlation=CorrelationId("historical-schedule:first"),
            )
            with pymysql.connect(**(config | {"autocommit": True})) as observer:
                first_saved = _snapshot(observer, first.case_no)
                second_before = _snapshot(observer, second.case_no)
                assert len(first_saved[2]) == 30
                assert second_before[0:3] == ((), (), ())

                second_command = dict(
                    actor=ActorContext("synthetic"), reason="確認正式歷史服務日期",
                    key=IdempotencyKey("historical-schedule:second"),
                    correlation=CorrelationId("historical-schedule:second"),
                )
                if overlap:
                    conflict = "^historical_formal_schedule_occupancy_conflict$"
                    with pytest.raises(ValueError, match=conflict):
                        second_workflow.apply_attribution(second_intent, second_preview.fingerprint, **second_command)
                    with pytest.raises(ValueError, match=conflict):
                        second_workflow.preview_attribution(second_intent)
                    assert _snapshot(observer, second.case_no) == second_before
                else:
                    receipt = second_workflow.apply_attribution(second_intent, second_preview.fingerprint, **second_command)
                    assert receipt.resulting_historical_day_revision == 1
                    assert len(_snapshot(observer, second.case_no)[2]) == 30
                assert _snapshot(observer, first.case_no) == first_saved
                if not overlap:
                    _assert_adjacent_correction_can_resume_after_source_contention(
                        connection, second_connection, observer, first_workflow, first_intent,
                        second.case_no, first_saved,
                    )


def _assert_adjacent_correction_can_resume_after_source_contention(
        connection, second_connection, observer, first_workflow, first_intent, second_case_no, first_saved):
    before = _snapshot(observer, second_case_no)
    revised_intent = replace(first_intent, evidence="補充逐日服務紀錄")
    preview = first_workflow.preview_attribution(revised_intent)
    command = dict(
        actor=ActorContext("synthetic"), reason="更正正式歷史服務日期",
        key=IdempotencyKey("historical-schedule:first-correction"),
        correlation=CorrelationId("historical-schedule:first-correction"),
    )
    with connection.cursor() as cursor:
        cursor.execute("SET SESSION innodb_lock_wait_timeout = 1")
    # This is the second Apply's first lock, before it waits for the shared staff mutex.
    MySqlHistoricalServiceAccountingRepository(second_connection).lock_attribution_order(second_case_no)
    try:
        with pytest.raises(ValueError, match="^historical_attribution_preview_stale$"):
            first_workflow.apply_attribution(revised_intent, preview.fingerprint, **command)
        assert _snapshot(observer, first_intent.case_no) == first_saved
        assert _snapshot(observer, second_case_no) == before
    finally:
        second_connection.rollback()
    refreshed = first_workflow.preview_attribution(revised_intent)
    receipt = first_workflow.apply_attribution(revised_intent, refreshed.fingerprint, **command)
    assert receipt.resulting_historical_day_revision == 2
    assert len(_snapshot(observer, first_intent.case_no)[2]) == 30
    assert _snapshot(observer, second_case_no) == before
