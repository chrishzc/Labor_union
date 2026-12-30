"""Use the caller-owned native MySQL cursor with the bound pricing event."""
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from infrastructure.mysql.pricing_configuration_repository import _append_case_pricing_event, ordered_plans_payload
from subsystems.payroll.assignment_reconciliation import reconcile_assignment_payroll_with_cursor

disposable_database = runpy.run_path(str(Path(__file__).with_name("test_historical_detail_payroll_mysql.py")))[
    "disposable_database"
]


@pytest.mark.parametrize("handoff", [False, True])
def test_bound_ordered_plan_reconciliation_reads_native_rows_and_preserves_guard(disposable_database, handoff):
    """44 service days, 24×13 + 20×8 = 472; not 44×13."""
    case = "SYNTH-PAYROLL-" + uuid4().hex[:12]
    start = date(2027, 5, 3)
    dates = tuple(start + timedelta(days=2*i) for i in range(44))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                                HourlyRates(0, 350), HourlyRates(0, 320))
    subsidy = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                               HourlyRates(300, 350), HourlyRates(300, 320),
                               daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay), ServicePricingPlan(20, Decimal(8), subsidy))
    # A handoff inside the first plan proves that the day order is case-owned.
    segments = ((dates[:27], Decimal(336)), (dates[27:], Decimal(136))) if handoff else ((dates, Decimal(472)),)
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type) "
                           "VALUES(%s,'Synthetic payroll','補助市民','連續服務')", (case,))
            client = cursor.lastrowid
            cursor.execute(
                "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
                "service_days,service_hours_per_day,requires_cooking,floor_fee,service_start_time,"
                "service_end_time,service_end_day_offset) "
                "VALUES(%s,%s,'服務中',0,%s,%s,44,13,0,0,'08:00:00','21:00:00',0)",
                (case, client, start, dates[-1]),
            )
            _append_case_pricing_event(cursor, case, 0, ordered_plans_payload(subsidy, plans),
                                       "synthetic", "bound payroll quota", terms_order_version=0)
            cursor.execute(
                "INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                "status,effective_marker,created_by,change_reason) "
                "VALUES(%s,1,1,'effective',1,'synthetic','fixture')", (case,),
            )
            generation = cursor.lastrowid
            cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,"
                           "effective_generation_id) VALUES(%s,1,1,%s)", (case, generation))
            assignment_ids = []
            for index, (owned_dates, hours) in enumerate(segments, 1):
                cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic payroll caregiver','active')")
                staff = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO case_staff_assignments(case_no,generation_id,candidate_key,staff_id,"
                    "assignment_sequence,assigned_start_date,assigned_end_date,actual_hours,hourly_rate,"
                    "floor_fee_allocated,status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,320,0,'active')",
                    (case, generation, f"{case}:a{index}", staff, index, owned_dates[0], owned_dates[-1], hours),
                )
                assignment = cursor.lastrowid
                assignment_ids.append(assignment)
                cursor.executemany(
                    "INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,"
                    "is_work_day,is_double_pay,effective_marker,service_hours_override) "
                    "VALUES(%s,%s,%s,%s,%s,1,0,1,%s)",
                    [(case, staff, assignment, generation, day, 8 if day == dates[-1] else None)
                     for day in owned_dates],
                )
        connection.commit()
        with connection.cursor() as cursor:
            result = reconcile_assignment_payroll_with_cursor(cursor, case)
            assert result["can_create_staff_payments"] is True, result["errors"]
            assert result["target_hours"] == result["actual_hours_total"] == Decimal(472)
            assert result["actual_service_days_total"] == 44
            assert tuple(item["actual_hours"] for item in result["assignments"]) == tuple(
                hours for _, hours in segments)
            # Negative control: independently stored assignment hours cannot
            # redefine the agreed target or pass the assignment-owned check.
            cursor.execute("UPDATE case_staff_assignments SET actual_hours=actual_hours-1 WHERE id=%s",
                           (assignment_ids[-1],))
            rejected = reconcile_assignment_payroll_with_cursor(cursor, case)
            assert rejected["target_hours"] == Decimal(472)
            assert rejected["actual_hours_total"] == Decimal(471)
            assert not rejected["can_create_staff_payments"]
            assert {"actual_hours_mismatch", "case_actual_hours_mismatch"} <= {
                error["code"] for error in rejected["errors"]}
        connection.rollback()
        with connection.cursor() as cursor:
            readback = reconcile_assignment_payroll_with_cursor(cursor, case)
            assert readback == result
        connection.rollback()
