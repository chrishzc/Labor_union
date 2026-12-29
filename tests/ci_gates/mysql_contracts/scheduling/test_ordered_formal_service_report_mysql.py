"""Spec 02 §3.4.2 / 34 §2: both read adapters project whole-case ordered service days."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
import runpy

import pymysql
import pytest

from infrastructure.mysql.multi_caregiver_schedule_query_repository import MySqlMultiCaregiverScheduleQueryRepository
from infrastructure.mysql.pricing_configuration_repository import _append_case_pricing_event, ordered_plans_payload
from infrastructure.mysql.weekly_operations_report_query_adapter import MySqlWeeklyOperationsReportQueryAdapter
from infrastructure.mysql.staff_performance_query_repository import MySqlStaffPerformanceQueryRepository
from subsystems.scheduling.multi_caregiver_schedule_query import MultiCaregiverScheduleQueryApplication

# Same isolated fresh-schema gate as the other real scheduling contracts.
_SHARED = runpy.run_path(str(Path(__file__).resolve().parents[1] / "accounting/test_historical_detail_payroll_mysql.py"))
disposable_database = _SHARED["disposable_database"]
_SCENARIOS = runpy.run_path(str(Path(__file__).resolve().parents[2] /
    "invariants/scheduling/test_ordered_formal_service_report.py"))
synthetic_days = _SCENARIOS["synthetic_days"]
synthetic_plans = _SCENARIOS["synthetic_plans"]


@pytest.mark.parametrize("reverse,override,segmented", [
    (False,False,True), (True,False,True), (False,True,True), (False,True,False),
])
def test_real_weekly_and_assignment_queries_project_ordered_formal_hours(disposable_database, reverse, override, segmented):
    case = "SYNTH-FORMAL-" + uuid4().hex[:12]
    days = synthetic_days()
    entitlement, plans = synthetic_plans(reverse)
    nominal = [plan.daily_hours for plan in plans for _ in range(plan.service_days)]
    scalar = nominal[0]
    expected = nominal.copy() if segmented else [scalar] * 44
    overrides = {}
    if override:
        index = nominal.index(Decimal(8))
        expected[index] = Decimal(4)
        overrides[index] = 4
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name,identity_status,city,address,service_time,service_type) "
                           "VALUES(%s,'Synthetic report client','補助市民','新竹市','東區','08:00-21:00','週休2日')", (case,))
            client_id = cursor.lastrowid
            cursor.execute("INSERT INTO orders(case_no,client_id,status,start_date,end_date,service_days,service_hours_per_day,"
                           "requires_cooking,floor_fee,service_start_time,service_end_time,service_end_day_offset) "
                           "VALUES(%s,%s,'訂單成立',%s,%s,44,%s,0,0,'08:00:00',%s,0)",
                           (case,client_id,days[0],days[-1],scalar,"21:00:00" if scalar == 13 else "16:00:00"))
            if segmented:
                cursor.execute("SELECT pricing_revision FROM orders WHERE case_no=%s", (case,))
                revision = cursor.fetchone()["pricing_revision"]
                _append_case_pricing_event(cursor,case,revision,ordered_plans_payload(entitlement,plans),
                                           "synthetic-report","ordered read contract")
            cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                           "status,effective_marker,created_by,change_reason) "
                           "VALUES(%s,1,1,'effective',1,'synthetic-report','formal read fixture')", (case,))
            generation = cursor.lastrowid
            cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id)"
                           " VALUES(%s,1,1,%s)", (case,generation))
            assignment_ids = []
            for ordinal, (start,end) in enumerate(((0,30),(30,44)),1):
                cursor.execute("INSERT INTO staff(name,status) VALUES(%s,'active')", (f"Synthetic caregiver {ordinal}",))
                staff = cursor.lastrowid
                # Simulate an old scalar-derived stored actual-hours projection;
                # the read query is expected to use formal dates, not rewrite it.
                actual = (end-start)*scalar if segmented else sum(expected[start:end])
                cursor.execute("INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,generation_id,"
                               "assigned_start_date,assigned_end_date,status,planned_hours,actual_hours) "
                               "VALUES(%s,%s,%s,%s,%s,%s,'planned',%s,%s)",
                               (case,staff,ordinal,generation,days[start],days[end-1],sum(expected[start:end]),actual))
                assignment = cursor.lastrowid
                assignment_ids.append(assignment)
                cursor.executemany("INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,"
                                   "is_work_day,effective_marker,service_hours_override) VALUES(%s,%s,%s,%s,%s,1,1,%s)",
                                   [(case,staff,assignment,generation,days[i],overrides.get(i)) for i in range(start,end)])
            cursor.execute("SELECT id,planned_hours,actual_hours FROM case_staff_assignments WHERE case_no=%s ORDER BY id", (case,))
            before = tuple(cursor.fetchall())

        weekly = MySqlWeeklyOperationsReportQueryAdapter(connection)
        rows = [row for row in weekly.list_service_facts(days[0],days[-1]) if row.case_no == case]
        assert sum(row.weekly_work_days for row in rows) == 44
        assert sum(row.weekly_hours for row in rows) == sum(expected)
        if segmented and not override:
            assert sum(row.weekly_hours for row in rows) == 472
        for row in rows:
            owner = assignment_ids.index(row.assignment_id)
            group = [hours for i,hours in enumerate(expected)
                     if row.week_start_date <= days[i] <= row.week_end_date and (i >= 30) == bool(owner)]
            assert row.weekly_hours == sum(group)
            assert row.service_hours_per_day == (group[0] if len(set(group)) == 1 else None)
        later = [row for row in weekly.list_service_facts(days[35],days[36]) if row.case_no == case]
        assert sum(row.weekly_hours for row in later) == sum(expected[35:37])

        performance = MySqlStaffPerformanceQueryRepository(connection)
        formal = [row for row in performance.list_service_days(days[0], days[-1]) if row.case_no == case]
        assert [(row.work_date, row.hours) for row in formal] == list(zip(days, expected, strict=True))
        assert [row.hours for row in performance.list_service_days(days[35], days[36])
                if row.case_no == case] == expected[35:37]

        repository = MySqlMultiCaregiverScheduleQueryRepository(connection)
        for assignment,hours in zip(assignment_ids,(expected[:30],expected[30:]),strict=True):
            fact = repository.get_assignment_schedule(assignment)
            assert [day.service_hours for day in fact.schedule_days] == hours
            assert fact.assignment.actual_hours == sum(hours)
        query = MultiCaregiverScheduleQueryApplication(repository).list_case_assignments(case)
        if segmented:
            assert query.summary.target_service_hours == 472
            assert query.summary.actual_hours == sum(expected)
            assert [row.required_service_days for row in query.assignments] == [30,14]
        else:
            assert query.summary.target_service_hours == scalar*44
        with connection.cursor() as cursor:
            cursor.execute("SELECT id,planned_hours,actual_hours FROM case_staff_assignments WHERE case_no=%s ORDER BY id", (case,))
            assert tuple(cursor.fetchall()) == before
        connection.rollback()
