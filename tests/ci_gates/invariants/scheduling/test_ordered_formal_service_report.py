"""Exercise both production read adapters against the same complete schedule."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

import pytest

from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload
from infrastructure.mysql.weekly_operations_report_query_adapter import MySqlWeeklyOperationsReportQueryAdapter
from infrastructure.mysql.multi_caregiver_schedule_query_repository import MySqlMultiCaregiverScheduleQueryRepository
from subsystems.scheduling.multi_caregiver_schedule_query import MultiCaregiverScheduleQueryApplication
from api.routes.multi_caregiver_schedule_read import _assignment_schedule_view


def synthetic_days():
    day = date(2027, 5, 3)
    dates = []
    while len(dates) < 44:
        if day.weekday() < 5 and day != date(2027, 6, 9):
            dates.append(day)
        day += timedelta(days=1)
    return tuple(dates)


def synthetic_plans(reverse=False):
    social = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                              HourlyRates(300, 350), HourlyRates(300, 320),
                              daily_subsidy_hours=Decimal(8))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                                HourlyRates(0, 350), HourlyRates(0, 320))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay),
             ServicePricingPlan(20, Decimal(8), social))
    return social, plans[::-1] if reverse else plans


class _Fixture:
    """SQL-shaped rows only; real plan parsing, quota and attribution code runs."""
    def __init__(self, reverse=False, override=False, segmented=True):
        self.dates = synthetic_days()
        entitlement, plans = synthetic_plans(reverse)
        self.payload = ordered_plans_payload(entitlement, plans)
        self.segmented = segmented
        self.case_no = "SYNTH-FORMAL"
        self.nominal = [plan.daily_hours for plan in plans for _ in range(plan.service_days)]
        self.first_hours = self.nominal[0]
        self.expected = list(self.nominal if segmented else [self.first_hours] * 44)
        self.overrides = {}
        if override:
            pos = self.nominal.index(Decimal(8))
            self.expected[pos] = Decimal(4)
            self.overrides[pos] = 4
        self.days = []
        self.assignments = []
        for staff, (start, end) in enumerate(((0, 30), (30, 44)), start=1):
            hours = sum(self.expected[start:end], Decimal(0))
            self.assignments.append(dict(id=staff, case_no=self.case_no, staff_id=staff, status="planned",
                assigned_start_date=self.dates[start], assigned_end_date=self.dates[end-1],
                planned_hours=hours, actual_hours=(end-start)*self.first_hours if segmented else hours,
                service_hours_per_day=self.first_hours,
                service_days=44, order_status="訂單成立", staff_name=f"Synthetic staff {staff}",
                client_name="Synthetic client", actual_service_days=end-start, rest_days=0,
                substitute_service_days=0, deferred_leave_days=0, leave_resolution_days=0,
                pricing_override_event_id=5 if segmented else None, effective_generation_id=7))
            for idx in range(start, end):
                self.days.append(dict(id=idx+1, assignment_id=staff, case_no=self.case_no,
                    staff_id=staff, work_date=self.dates[idx], service_hours_override=self.overrides.get(idx),
                    is_work_day=1, is_double_pay=0, notes=None, effective_marker=1))
        self.executed = []
        self.receipts = []
        self.current = ()

    def cursor(self): return self
    def __enter__(self): return self
    def __exit__(self, *_): return False

    def execute(self, sql, params=None):
        self.executed.append(sql)
        assert sql.lstrip().startswith("SELECT")
        if "MIN(a.id) AS assignment_id" in sql:
            groups = defaultdict(list)
            for row in self.days:
                day = row["work_date"]
                if row["effective_marker"] == 1 and params[0] <= day <= params[1]:
                    groups[row["staff_id"], day-timedelta(days=day.weekday())].append(row)
            self.current = []
            for (staff, week), group in groups.items():
                actual = [row["work_date"] for row in group]
                # Old SQL uses order scalar plus explicit override.
                scalar = [row["service_hours_override"] or self.first_hours for row in group]
                self.current.append(dict(assignment_id=staff, case_no=self.case_no, client_name="Synthetic",
                    staff_name=f"Synthetic {staff}", staff_union_no=None, service_start_date=min(actual),
                    service_end_date=max(actual), service_hours_per_day=scalar[0] if len(set(scalar))==1 else None,
                    weekly_work_days=len(group), weekly_hours=sum(scalar), week_start_date=week,
                    week_end_date=week+timedelta(days=6), order_status="訂單成立", assignment_status="planned",
                    weekly_rest_days=[5,6], case_last_service_date=self.dates[-1],
                    pricing_override_event_id=5 if self.segmented else None, generation_id=7, service_days=44,
                    order_daily_hours=self.first_hours, work_dates=",".join(map(str,actual))))
        elif "DATE(UTC_TIMESTAMP()" in sql:
            self.current = [dict(current_date=date(2027, 1, 1))]
        elif "FROM case_staff_assignments a" in sql:
            self.current = [row for row in self.assignments if row["id"] == params[0]] if "WHERE a.id" in sql else self.assignments
        elif "FROM case_staff_assignments WHERE" in sql:
            self.current = self.assignments
        elif "FROM case_pricing_events" in sql:
            self.current = [dict(pricing_json=self.payload)]
        elif "FROM staff_schedule" in sql:
            if "WHERE assignment_id" in sql:
                self.current = sorted((row for row in self.days if row["assignment_id"] == params[0]),
                                      key=lambda row: row["work_date"])
            elif "service_hours_override IS NULL" in sql:
                self.current = [dict(assignment_id=row["assignment_id"],work_date=row["work_date"])
                                for row in self.days if row["service_hours_override"] is None]
            elif "ORDER BY assignment_id,work_date" in sql:
                self.current = self.days
            else:
                self.current = sorted((row for row in self.days if row["effective_marker"] == 1),
                                      key=lambda row: row["work_date"])
        elif "service_date_adjustment_receipts" in sql:
            self.current = self.receipts
        elif any(table in sql for table in ("scheduling_leave_substitution_receipts", "scheduling_command_receipts", "actual_hours_adjustments", "staff_payments",
                 "scheduling_rebuild_lineage", "confirmed_service_date_versions",
                 "order_actual_start_apply_receipts", "service_date_adjustment_receipts")):
            self.current = []
        else:
            raise AssertionError(sql)

    def fetchall(self): return self.current
    def fetchone(self): return self.current[0] if self.current else None


@pytest.mark.parametrize("reverse,override,segmented", [
    (False,False,True), (True,False,True), (False,True,True), (False,True,False),
])
def test_weekly_and_caregiver_project_full_case_not_first_plan(reverse, override, segmented):
    connection = _Fixture(reverse, override, segmented)
    start, end = connection.dates[0], connection.dates[-1]
    weekly = MySqlWeeklyOperationsReportQueryAdapter(connection)
    rows = weekly.list_service_facts(start, end)
    assert sum(row.weekly_hours for row in rows) == sum(connection.expected)
    if segmented and not override:
        assert sum(row.weekly_hours for row in rows) == 472
    for row in rows:
        group = [value for idx,value in enumerate(connection.expected)
                 if row.week_start_date <= connection.dates[idx] <= row.week_end_date
                 and connection.days[idx]["staff_id"] == row.assignment_id]
        assert row.weekly_hours == sum(group)
        assert row.service_hours_per_day == (group[0] if len(set(group)) == 1 else None)

    # Narrow date range cannot reset the quota to the first plan.
    later = weekly.list_service_facts(connection.dates[35], connection.dates[36])
    assert sum(row.weekly_hours for row in later) == sum(connection.expected[35:37])


@pytest.mark.parametrize("reverse,override,segmented", [
    (False,False,True), (True,False,True), (False,True,True), (False,True,False),
])
def test_assignment_projection_full_case_not_first_plan(reverse, override, segmented):
    connection = _Fixture(reverse, override, segmented)
    repository = MySqlMultiCaregiverScheduleQueryRepository(connection)
    for assignment_id, expected in ((1,connection.expected[:30]),(2,connection.expected[30:])):
        result = repository.get_assignment_schedule(assignment_id)
        assert result.assignment.actual_hours == sum(expected)
        assert [row.service_hours for row in result.schedule_days] == expected
        view = _assignment_schedule_view(result)
        assert [row.service_hours for row in view.schedule_days] == expected
        if segmented:
            assert result.assignment.service_hours_per_day == (expected[0] if len(set(expected)) == 1 else None)
    summary = MultiCaregiverScheduleQueryApplication(repository).list_case_assignments(connection.case_no)
    if segmented:
        assert summary.summary.target_service_hours == 472
        assert [row.required_service_days for row in summary.assignments] == [30,14]
        assert summary.summary.actual_hours == sum(connection.expected)
    else:
        assert summary.summary.target_service_hours == 44 * connection.first_hours
        assert summary.assignments[0].service_hours_per_day == connection.first_hours


def test_receipt_split_crosses_quota_boundary_without_recounting_retired_day():
    connection = _Fixture()
    original = connection.days[24]
    assert connection.nominal[24] == 8
    original["effective_marker"] = None
    # One 8h source in the second plan becomes two explicit 4h targets on
    # either side of the quota boundary, one in an earlier reporting week.
    new_dates = (date(2027, 5, 29), date(2027, 6, 5))
    assert not set(new_dates).intersection(connection.dates)
    for idx, day in enumerate(new_dates, 100):
        connection.days.append(dict(original, id=idx, work_date=day,
                                    service_hours_override=4, effective_marker=1))
    connection.receipts = [{
        "id": 1, "reverse_receipt_id": None,
        "result_snapshot": {
            "scheduling_version": 2, "confirmed_version": None,
            "removed": [{"service_date": original["work_date"].isoformat(), "staff_id": 1, "hours_override": None}],
            "inserted": [{"service_date": day.isoformat(), "staff_id": 1, "hours_override": 4} for day in new_dates],
        },
    }]
    rows = MySqlWeeklyOperationsReportQueryAdapter(connection).list_service_facts(
        connection.dates[0], connection.dates[-1])
    assert sum(row.weekly_work_days for row in rows) == 45
    assert sum(row.weekly_hours for row in rows) == 472
    repository = MySqlMultiCaregiverScheduleQueryRepository(connection)
    result = repository.get_assignment_schedule(1)
    projected = {row.work_date: row.service_hours for row in result.schedule_days}
    assert original["work_date"] not in projected
    assert [projected[day] for day in new_dates] == [4, 4]
    query = MultiCaregiverScheduleQueryApplication(repository).list_case_assignments(connection.case_no)
    assert query.summary.target_service_hours == query.summary.actual_hours == 472
    assert query.summary.actual_service_days == 45
    assert query.summary.required_service_days == 44
