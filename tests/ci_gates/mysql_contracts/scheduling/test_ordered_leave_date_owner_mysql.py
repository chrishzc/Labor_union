"""Native readback of ordered leave guard and restored date-adjustment receipts."""

from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import json
import runpy
from uuid import uuid4
from types import SimpleNamespace

import pymysql
import pytest

from domains.orders.service_day_quota import ServiceDayQuota
from domains.scheduling.assignment_plan import AssignmentPlanFacts, EffectiveAssignmentFact
from domains.scheduling.leave_substitution import (
    LeaveResolutionType, LeaveSubstitutionBatchIntent, LeaveSubstitutionFacts,
    LeaveSubstitutionItem, OfficialScheduleFact, build_leave_substitution_candidate,
)
from infrastructure.mysql.leave_financial_floor_fees import load_initial_ordered_leave_financial_basis
from shared_kernel.money import MoneyNTD
from domains.scheduling.service_date_adjustment import ServiceDateAdjustment, ServiceDay
from infrastructure.mysql.service_date_adjustment_repository import (
    _load_formal_receipts, _write_formal, ordered_leave_transition_requires_restore,
)


_disposable = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                "accounting/test_historical_detail_payroll_mysql.py"))
disposable_database = _disposable["disposable_database"]


@pytest.mark.parametrize("reverse", (False, True))
def test_ordered_leave_source_guard_reads_real_dates_restore_and_receipts(disposable_database, reverse):
    """44 contractual days, existing 8h split, then exact restore; no finance writes."""
    case = "SYNTH-LEAVE-" + uuid4().hex[:12]
    start = date(2027, 5, 3)
    days = tuple(start + timedelta(days=i) for i in range(44))
    quotas = (ServiceDayQuota(24, Decimal(13)), ServiceDayQuota(20, Decimal(8)))
    if reverse:
        quotas = tuple(reversed(quotas))
    first_hours = quotas[0].daily_hours
    split_day = days[0] if reverse else days[24]
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type) "
                           "VALUES(%s,'Synthetic leave','補助市民','連續服務')", (case,))
            client = cursor.lastrowid
            cursor.execute(
                "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
                "service_days,service_hours_per_day,floor_fee,service_start_time,service_end_time,service_end_day_offset) "
                "VALUES(%s,%s,'服務中',1,%s,%s,44,%s,4400,'08:00:00',%s,0)",
                (case, client, start, days[-1], first_hours, "21:00:00" if first_hours == 13 else "16:00:00"),
            )
            cursor.execute("INSERT INTO staff(name,status) VALUES ('Synthetic leave caregiver','active')")
            staff = cursor.lastrowid
            cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,"
                           "resulting_aggregate_version,status,effective_marker,created_by,change_reason) "
                           "VALUES(%s,1,1,'effective',1,'synthetic','fixture')", (case,))
            generation = cursor.lastrowid
            cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id) VALUES(%s,1,1,%s)",
                           (case, generation))
            cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,candidate_key,staff_id,"
                           "assignment_sequence,assigned_start_date,assigned_end_date,floor_fee_allocated,status) "
                           "VALUES(%s,%s,%s,%s,1,%s,%s,0,'planned')",
                           (case, generation, case + ':1', staff, start, days[-1]))
            assignment = cursor.lastrowid
            cursor.executemany("INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,"
                               "work_date,is_work_day,is_double_pay,effective_marker) VALUES(%s,%s,%s,%s,%s,1,0,1)",
                               [(case, staff, assignment, generation, day) for day in days])
            def schedule_facts():
                cursor.execute("SELECT id,work_date,service_hours_override FROM staff_schedule "
                               "WHERE generation_id=%s AND effective_marker=1 AND is_work_day=1 ORDER BY work_date",
                               (generation,))
                return tuple(OfficialScheduleFact(row["id"], assignment, staff, row["work_date"],
                                                  service_hours_override=row["service_hours_override"])
                             for row in cursor.fetchall())
            def blocked():
                return ordered_leave_transition_requires_restore(
                    cursor, case, generation, 44, first_hours, quotas, schedule_facts(), lock=False)
            assert not blocked()
            original = [{"service_date": split_day.isoformat(), "staff_id": staff, "hours_override": None}]
            inserted = [{**original[0], "hours_override": 4},
                        {**original[0], "service_date": (days[-1] + timedelta(days=1)).isoformat(), "hours_override": 4}]
            def receipt(version, removed, added, reverse_receipt=None):
                cursor.execute("INSERT INTO service_date_adjustment_receipts(case_no,idempotency_key,"
                               "command_fingerprint,actor_id,reverse_receipt_id,result_snapshot) VALUES(%s,%s,%s,%s,%s,%s)",
                               (case, case + ":" + str(version), "f" * 64, "synthetic", reverse_receipt,
                                json.dumps({"scheduling_version": version, "confirmed_version": 1,
                                            "removed": removed, "inserted": added})))
                return cursor.lastrowid
            baseline_days = (ServiceDay(split_day, staff, None),)
            split_days = (ServiceDay(split_day, staff, 4), ServiceDay(days[-1] + timedelta(days=1), staff, 4))
            _write_formal(cursor, case, generation, ServiceDateAdjustment(baseline_days, split_days, (), Decimal(8)),
                          restore=False)
            split_id = receipt(2, original, inserted)
            assert len(schedule_facts()) == 45
            assert blocked()  # old restore-only path still refuses unknown financial ownership
            order = SimpleNamespace(case_no=case, terms=SimpleNamespace(
                service_day_quotas=quotas, service_days=44, service_hours_per_day=first_hours,
                floor_fee=MoneyNTD(4400), agreed_service_hours=Decimal(472),
            ))
            current = schedule_facts()
            slices, floor_fees = load_initial_ordered_leave_financial_basis(
                cursor, order, generation, current, lock=False,
            )
            assert floor_fees == ((f"assignment:{assignment}", MoneyNTD(4400)),)
            original_slices = tuple(row for row in slices if row.source_date == split_day)
            assert [(row.offset, row.hours, row.payee_staff_id) for row in original_slices] == [
                (Decimal(0), Decimal(4), staff), (Decimal(4), Decimal(4), staff),
            ]
            assert sum(row.hours for row in slices) == Decimal(472)
            # The preexisting reversed fixture deliberately moves an 8-hour
            # first-plan slice after the 13-hour segment. That source proof
            # is valid history, but an owner-changing candidate must not
            # reinterpret it as a new chronological billing plan.
            if not reverse:
                all_dates = tuple(row.work_date for row in current)
                cursor.execute("INSERT INTO staff(name,status) VALUES ('Synthetic substitute','active')")
                substitute = cursor.lastrowid
                facts = LeaveSubstitutionFacts(
                    AssignmentPlanFacts(case, 1, 2, 1, 1, 1, 44, first_hours, True,
                        (EffectiveAssignmentFact(assignment, staff, 1, all_dates[0], all_dates[-1], all_dates),),
                        service_day_quotas=quotas),
                    current, False, financial_service_slices=slices,
                )
                last = current[-1]
                candidate = build_leave_substitution_candidate(facts, LeaveSubstitutionBatchIntent(
                    assignment, (LeaveSubstitutionItem(last.schedule_id, last.work_date,
                        LeaveResolutionType.SUBSTITUTE, substitute),),
                ))
                payee = next(row for row in candidate.financial_service_slices if row.effective_date == last.work_date)
                assert payee.source_date == split_day and payee.offset == Decimal(4)
                assert payee.payee_staff_id == substitute and payee.hours == Decimal(4)
                assert sum(row.actual_hours for row in candidate.scheduling.assignments) == Decimal(472)
            _write_formal(cursor, case, generation, ServiceDateAdjustment(split_days, baseline_days, (), Decimal(8)),
                          restore=True)
            receipt(3, inserted, original, split_id)
            assert len(schedule_facts()) == 44
            assert not blocked()
            assert len(_load_formal_receipts(cursor, case, None, "")) == 2
            cursor.execute("SELECT COUNT(*) AS n FROM payroll_case_accounts WHERE case_no=%s", (case,))
            assert cursor.fetchone()["n"] == 0
        connection.rollback()
