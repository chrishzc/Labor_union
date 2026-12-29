"""STAFF-PERF-02: formal work days retain whole-case ordered hour attribution."""
from datetime import date, timedelta
from decimal import Decimal

import pytest

from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload
from infrastructure.mysql.staff_performance_query_repository import MySqlStaffPerformanceQueryRepository


class _Cursor:
    """Actual pricing event and effective schedule inputs, not a fake quota result."""
    def __init__(self, reverse=False, override=False, segmented=True):
        start = date(2027, 5, 3)
        self.dates = tuple(start + timedelta(days=i) for i in range(44))
        entitlement = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
            HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
        self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
            HourlyRates(0, 350), HourlyRates(0, 320))
        plans = (ServicePricingPlan(24, Decimal(13), self_pay),
                 ServicePricingPlan(20, Decimal(8), entitlement))
        if reverse:
            plans = plans[::-1]
        self.payload = ordered_plans_payload(entitlement, plans)
        self.nominal = tuple(plan.daily_hours for plan in plans for _ in range(plan.service_days))
        self.scalar = self.nominal[0]
        self.expected = list(self.nominal if segmented else [self.scalar] * 44)
        override_index = self.nominal.index(8) if override else -1
        self.rows = []
        self.receipts = []
        for i, day in enumerate(self.dates):
            owner = 1 if i < 30 else 2
            actual_override = 4 if i == override_index else None
            if actual_override is not None:
                self.expected[i] = Decimal(actual_override)
            self.rows.append(dict(staff_id=owner, assignment_id=owner, work_date=day,
                case_no="SYNTH-PERF", generation_id=7, service_days=44,
                service_hours_per_day=self.scalar, order_status="訂單成立",
                pricing_override_event_id=5 if segmented else None, service_hours_override=actual_override,
                effective_hours=actual_override if actual_override is not None else self.scalar,
                effective_marker=1))
        self.reads = []
        self.result = ()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params):
        self.reads.append((" ".join(sql.split()), params))
        assert sql.lstrip().startswith("SELECT")
        if "SELECT DISTINCT a.staff_id" in sql:
            self.result = tuple(sorted((row for row in self.rows if row["effective_marker"] == 1
                and params[0] <= row["work_date"] <= params[1]), key=lambda row: row["work_date"]))
        elif "SELECT pricing_json FROM case_pricing_events" in sql:
            self.result = ({"pricing_json": self.payload},)
        elif "SELECT id,staff_id FROM case_staff_assignments" in sql:
            self.result = ({"id": 1, "staff_id": 1}, {"id": 2, "staff_id": 2})
        elif "FROM staff_schedule" in sql:
            self.result = tuple(row for row in self.rows
                if ("service_hours_override IS NULL" not in sql or row["service_hours_override"] is None)
                and ("effective_marker=1" not in sql or row["effective_marker"] == 1))
        elif "FROM service_date_adjustment_receipts" in sql:
            self.result = tuple(self.receipts)
        elif any(table in sql for table in ("scheduling_leave_substitution_receipts", "scheduling_command_receipts", "scheduling_rebuild_lineage", "confirmed_service_date_versions",
                "order_actual_start_apply_receipts")):
            self.result = ()
        else:
            raise AssertionError(sql)

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result[0] if self.result else None

    def cursor(self):
        return self


@pytest.mark.parametrize("reverse,override,segmented", [
    (False, False, True), (True, False, True), (False, True, True), (False, True, False),
])
def test_performance_reports_whole_case_ordered_hours(reverse, override, segmented):
    source = _Cursor(reverse, override, segmented)
    repo = MySqlStaffPerformanceQueryRepository(source)
    days = repo.list_service_days(source.dates[0], source.dates[-1])
    assert [day.hours for day in days] == source.expected
    assert sum(row.hours for row in days) == sum(source.expected)
    assert sum(row.hours for row in days if row.staff_id == 2) == sum(source.expected[30:])
    # A date query starting mid-case must not restart the quotas.
    subset = repo.list_service_days(source.dates[31], source.dates[32])
    assert [row.hours for row in subset] == source.expected[31:33]
    assert all("FOR UPDATE" not in sql for sql, _ in source.reads)
    assert len([sql for sql, _ in source.reads if "SELECT pricing_json" in sql]) == (2 if segmented else 0)


def test_performance_split_preserves_original_ordered_financial_day():
    source = _Cursor()
    original = source.rows[24]
    original["effective_marker"] = None
    targets = (source.dates[-1] + timedelta(days=1), source.dates[-1] + timedelta(days=2))
    source.rows.extend(dict(original, work_date=day, effective_marker=1,
                            service_hours_override=4, effective_hours=4) for day in targets)
    source.receipts = [{
        "id": 1, "reverse_receipt_id": None,
        "result_snapshot": {
            "scheduling_version": 2, "confirmed_version": None,
            "removed": [{"service_date": original["work_date"].isoformat(), "staff_id": 1,
                         "hours_override": None}],
            "inserted": [{"service_date": day.isoformat(), "staff_id": 1, "hours_override": 4}
                         for day in targets],
        },
    }]
    days = MySqlStaffPerformanceQueryRepository(source).list_service_days(source.dates[0], targets[-1])
    assert len(days) == 45
    assert sum(row.hours for row in days) == 472
    assert not any(row.work_date == original["work_date"] for row in days)
    assert [row.hours for row in days if row.work_date in targets] == [4, 4]


def test_performance_does_not_invent_scalar_hours_for_invalid_ordered_source(monkeypatch, caplog):
    source = _Cursor()
    def invalid(*args, **kwargs):
        raise ValueError("SYNTH_INVALID_ORDERED_SOURCE")
    monkeypatch.setattr("infrastructure.mysql.staff_performance_query_repository.load_ordered_effective_service_hours", invalid)
    days = MySqlStaffPerformanceQueryRepository(source).list_service_days(source.dates[0], source.dates[-1])
    assert len(days) == 44 and all(row.hours is None for row in days)
    assert "Staff performance ordered hours unavailable" in caplog.text
