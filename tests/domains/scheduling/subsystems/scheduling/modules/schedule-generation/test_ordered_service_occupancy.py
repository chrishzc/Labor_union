"""Service-date quota occupancy uses whole generation and preserves actual overrides."""
from datetime import date, time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from domains.orders.service_day_quota import ServiceDayQuota
from domains.orders.terms import ServiceTimeTerms
from domains.scheduling.assignment_plan import (
    AssignmentPlanFacts, AssignmentPlanIntent, AssignmentPlanSegmentIntent,
    StaffOccupancyFact, build_assignment_plan_candidate, collect_shift_conflicts,
)
from infrastructure.mysql import pricing_configuration_repository as pricing
from infrastructure.mysql import service_date_adjustment_repository as adjustments
from infrastructure.mysql.scheduling_occupancy_facts import resolve_effective_occupancy_row_times, occupancy_service_time
from infrastructure.mysql.scheduling_replacement_writer import _assignment_schedule_rows

DAYS = (date(2027,5,26), date(2027,5,27))
START = ServiceTimeTerms(time(8),time(8),1)
EVENING = ServiceTimeTerms(time(18),time(20),0)


def quotas(hours):
    return tuple(ServiceDayQuota(1, Decimal(h)) for h in hours)


@pytest.mark.parametrize("hours,blocked_index", [((24,8),0),((8,24),1)])
def test_candidate_two_caregivers_uses_whole_case_quotas(hours, blocked_index):
    facts = AssignmentPlanFacts("SYN", 1, 1, 0, 0, 0, 2, hours[0], False,
                                service_time=START, service_day_quotas=quotas(hours))
    intent = AssignmentPlanIntent(tuple(
        AssignmentPlanSegmentIntent(staff, day, day, (day,))
        for staff, day in zip((1,2),DAYS)
    ))
    assignments = build_assignment_plan_candidate(facts,intent).scheduling.assignments
    assert [item.actual_hours for item in assignments] == list(hours)
    assert all(row[-1] is None for item in assignments for row in _assignment_schedule_rows("SYN", 1,item,9))
    conflicts = collect_shift_conflicts("SYN",START,assignments,tuple(
        StaffOccupancyFact(staff, day,"OTHER",EVENING) for staff,day in zip((1,2),DAYS)
    ),service_day_quotas=quotas(hours))
    assert [item.date for item in conflicts] == [DAYS[blocked_index]]


@pytest.mark.parametrize("hours,blocked", [((24,8),False),((8,24),True)])
def test_stored_later_staff_shift_uses_whole_generation_not_filtered_rows(monkeypatch,hours,blocked):
    financial = tuple(dict(assignment_id=i,work_date=d,service_hours_override=None)
                      for i,d in zip((1,2),DAYS))
    effective = tuple(dict(row,staff_id=i) for row,i in zip(financial,(1,2)))
    class Cursor:
        def execute(self,sql,params):
            self.sql=sql
        def fetchall(self):
            if "case_staff_assignments" in self.sql:
                return [{"id":1,"staff_id":1},{"id":2,"staff_id":2}]
            if "staff_schedule" in self.sql:
                return effective
            raise AssertionError(self.sql)
        def fetchone(self):
            assert "confirmed_service_date_versions" in self.sql
            return None
    monkeypatch.setattr(adjustments,"load_payroll_service_dates",lambda *a,**kw: financial)
    monkeypatch.setattr(adjustments,"_load_formal_receipts",lambda *a,**kw: ())
    monkeypatch.setattr(pricing,"load_case_ordered_service_plans",lambda *a,**kw: tuple(SimpleNamespace(quota=q) for q in quotas(hours)))
    monkeypatch.setattr(pricing,"find_service_shortening_pricing_basis",lambda *a,**kw: None)
    row=dict(case_no="OTHER",generation_id=9,source_confirmed=1,pricing_override_event_id=5,
             service_days=2,service_hours_per_day=hours[0],order_status="active",
             occupancy_date=DAYS[1],staff_id=2,service_start_time=time(8),
             service_end_time=time(8),service_end_day_offset=1)
    result=resolve_effective_occupancy_row_times(Cursor(),(row,),lock=False)
    assert occupancy_service_time(result[0]) == START.for_daily_hours(hours[1])
    fact=StaffOccupancyFact(2,DAYS[1],"OTHER",occupancy_service_time(result[0]))
    facts=AssignmentPlanFacts("SYN",1,1,0,0,0,1,2,False,service_time=EVENING)
    candidate=build_assignment_plan_candidate(facts,AssignmentPlanIntent((
        AssignmentPlanSegmentIntent(2,DAYS[1],DAYS[1],(DAYS[1],)),))).scheduling
    assert bool(collect_shift_conflicts("SYN",EVENING,candidate.assignments,(fact,))) == blocked


@pytest.mark.parametrize("hours", ((24, 8), (8, 24)))
def test_waiting_lock_projection_uses_complete_confirmed_dates_and_half_open_cross_case_overlap(monkeypatch, hours):
    from datetime import timedelta
    from domains.scheduling.assignment_plan import service_shift_may_overlap
    from infrastructure.mysql.scheduling_occupancy_facts import load_wanted_service_times, resolve_waiting_lock_row_times

    # National holiday or skipped off days do not split quotas: only the
    # already confirmed service dates consume them.
    days = (date(2027, 1, 1), date(2027, 1, 4))
    row = dict(case_no="OTHER", pricing_override_event_id=5, lock_id=7,
               service_start_time=time(8), service_end_time=time(8), service_end_day_offset=1,
               occupancy_date=days[1], staff_id=2)
    class Cursor:
        def execute(self, sql, params):
            self.sql = sql
        def fetchone(self):
            assert "FROM orders WHERE case_no=" in self.sql
            return row
        def fetchall(self):
            assert "FROM caregiver_availability_lock_days" in self.sql
            return [{"lock_date": d} for d in days]
    monkeypatch.setattr(pricing, "load_case_ordered_service_plans", lambda *a, **kw: tuple(
        SimpleNamespace(quota=q) for q in quotas(hours)
    ))
    cursor = Cursor()
    wanted = load_wanted_service_times(cursor, "OTHER", days, lock=True)
    assert [wanted[day] for day in days] == [START.for_daily_hours(hour) for hour in hours]
    # Only the later caregiver row was selected, but allocation consumes all
    # persisted lock days. The preceding 24h plan must not be attributed to B.
    held, = resolve_waiting_lock_row_times(cursor, (row,), lock=True)
    assert occupancy_service_time(held) == START.for_daily_hours(hours[1])
    evening = StaffOccupancyFact(2, days[1], "THIRD", EVENING)
    assert service_shift_may_overlap(days[1], wanted[days[1]], evening) == (hours[1] == 24)
    held_fact = StaffOccupancyFact(2, days[1], "OTHER", occupancy_service_time(held))
    assert service_shift_may_overlap(days[1], EVENING, held_fact) == (hours[1] == 24)
    next_morning = ServiceTimeTerms(time(6), time(7), 0)
    assert service_shift_may_overlap(days[1] + timedelta(days=1), next_morning, held_fact) == (hours[1] == 24)
    # A pre-existing explicit 4/8 override must not be converted into a
    # nominal picker shift; when its exact interval is unknown it stays
    # conservative, even with a disjoint nominal time.
    coordinated = StaffOccupancyFact(2, days[1], "OTHER", None, service_hours_override=4)
    assert service_shift_may_overlap(days[1], wanted[days[1]], coordinated)


def test_waiting_lock_legacy_and_stale_dated_rows_remain_conservative(monkeypatch):
    from infrastructure.mysql.scheduling_occupancy_facts import load_wanted_service_times, resolve_waiting_lock_row_times
    legacy = dict(case_no="OTHER", lock_id=7, occupancy_date=DAYS[1], staff_id=2,
                  service_start_time=time(8), service_end_time=time(16), service_end_day_offset=0,
                  pricing_override_event_id=None)
    class Cursor:
        def __init__(self, row):
            self.row = row
        def execute(self, sql, params):
            self.sql=sql
        def fetchone(self):
            return self.row
        def fetchall(self):
            return [{"lock_date": DAYS[1]}]  # partial/stale: not all two quota days
    cursor=Cursor(legacy)
    assert load_wanted_service_times(cursor, "OTHER", DAYS, lock=False) == dict.fromkeys(DAYS, START.for_daily_hours(8))
    assert resolve_waiting_lock_row_times(cursor, (legacy,), lock=False) == (legacy,)
    monkeypatch.setattr(pricing, "load_case_ordered_service_plans", lambda *a, **kw: tuple(
        SimpleNamespace(quota=q) for q in quotas((24, 8))
    ))
    segmented=dict(legacy, pricing_override_event_id=5)
    incomplete=Cursor(segmented)
    with pytest.raises(ValueError, match="pricing_service_plan_days_mismatch"):
        load_wanted_service_times(incomplete, "OTHER", (DAYS[1],), lock=False)
    held,=resolve_waiting_lock_row_times(incomplete,(segmented,),lock=False)
    assert held["resolved_service_time_conservative"] is True
    assert occupancy_service_time(held) == START
