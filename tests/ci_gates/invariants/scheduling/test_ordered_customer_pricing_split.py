"""Client finance reuses financial service day ownership after neutral date splitting."""
from datetime import timedelta
from decimal import Decimal

import pytest

from domains.client_finance.obligation_planning import (
    ClientChargeDay, ClientFinanceTermsSourceFacts, ClientPaymentTerms, build_client_finance_terms_candidate,
)
from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from infrastructure.mysql import order_terms_read_model as repository
from shared_kernel.money import MoneyNTD
from tests.ci_gates.invariants.scheduling.test_ordered_performance_hours import _Cursor


class _CustomerPricingCursor(_Cursor):
    def execute(self, sql, params):
        if "SELECT case_no FROM case_staff_assignments" in sql:
            self.result = ({"case_no": "SYNTH-PERF"},)
        elif "FROM scheduling_generations g" in sql and "JOIN staff_schedule s" in sql:
            self.result = tuple(self.rows)
        elif "SELECT id,case_no,generation_id,staff_id,status FROM case_staff_assignments" in sql:
            self.result = tuple(dict(id=staff, staff_id=staff, case_no="SYNTH-PERF",
                                     generation_id=7, status="active") for staff in (1, 2))
        elif "FROM service_date_adjustment_receipts" in sql and "UNION ALL" in sql:
            self.reads.append((" ".join(sql.split()), params))
            self.result = tuple({**receipt, "case_no": "SYNTH-PERF", "kind": "receipt"}
                                for receipt in self.receipts)
        else:
            super().execute(sql, params)


@pytest.mark.parametrize("entry", ["contract", "calculable", "batch"])
@pytest.mark.parametrize("reverse_plan", [False, True])
@pytest.mark.parametrize("mode", ["split", "reverse_split", "holiday", "excluded_holiday", "invalid", "ordinary_override", "ordinary"])
def test_ordered_pricing_uses_original_44_days_after_formal_split(monkeypatch, entry, reverse_plan, mode):
    source = _CustomerPricingCursor(reverse=reverse_plan)
    source.connection = source
    original = source.rows[source.nominal.index(8)]
    targets = (source.dates[-1] + timedelta(days=1), source.dates[-1] + timedelta(days=2))
    if mode in ("split", "reverse_split", "holiday", "excluded_holiday", "invalid"):
        original["effective_marker"] = None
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
        if mode == "invalid":
            source.receipts[0]["result_snapshot"]["inserted"][0]["staff_id"] = 2
        if mode == "reverse_split":
            for row in source.rows[-2:]:
                row["effective_marker"] = None
            original["effective_marker"] = 1
            source.receipts.append({
                "id": 2, "reverse_receipt_id": 1,
                "result_snapshot": {
                    "scheduling_version": 3, "confirmed_version": None,
                    "removed": source.receipts[0]["result_snapshot"]["inserted"],
                    "inserted": source.receipts[0]["result_snapshot"]["removed"],
                },
            })
    elif mode == "ordinary_override":
        original["service_hours_override"] = original["effective_hours"] = 4
    for row in source.rows:
        row["is_work_day"] = 1
    # Thin SQL-shaped fixture for read-only sources. Both actual customer
    # pricing fact loaders and typed money candidate remain production code.
    entitlement = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
        HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
        HourlyRates(0, 350), HourlyRates(0, 320))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay),
             ServicePricingPlan(20, Decimal(8), entitlement))
    if reverse_plan:
        plans = plans[::-1]
    case_no = "SYNTH-PERF"
    order = dict(case_no=case_no, status="訂單成立", service_days=44,
                 service_hours_per_day=source.scalar, floor_fee=0, ordered_service_plans=plans,
                 scheduling_case_no=case_no, effective_generation_id=7, valid_generation_id=7,
                 holiday_excluded=mode == "excluded_holiday")
    facts = ClientFinanceTermsSourceFacts(case_no, 1,
        ClientPaymentTerms(5, MoneyNTD(350), source.dates[0], source.dates[0], source.dates[10]),
        (), (), identity_status="補助市民", pricing=entitlement, ordered_pricing_plans=plans)
    monkeypatch.setattr(repository, "select_scheduling_aggregate", lambda *a, **kw: object())
    monkeypatch.setattr(repository, "_select_generation", lambda *a, **kw: {"id": 7})
    monkeypatch.setattr(repository, "_select_schedules", lambda *a, **kw: tuple(
        row for row in source.rows if row["effective_marker"] == 1))
    monkeypatch.setattr(repository, "_select_assignments", lambda *a, **kw: (
        {"id": 1, "staff_id": 1}, {"id": 2, "staff_id": 2}))
    monkeypatch.setattr(repository, "_load_client_finance", lambda *a, **kw: facts)
    monkeypatch.setattr(repository, "is_holiday_pricing_excluded", lambda *a, **kw: mode == "excluded_holiday")
    from subsystems.scheduling.holiday_calendar_query import HolidayCalendarFacts, HolidayFact
    holidays = (HolidayFact(targets[0], "SYNTH-HOLIDAY", True),) if mode in ("holiday", "excluded_holiday") else ()
    monkeypatch.setattr("infrastructure.mysql.scheduling_holiday_query.MySqlSchedulingHolidayQuery.query",
                        lambda *a, **kw: HolidayCalendarFacts("synthetic", "v1", holidays))

    def project():
        if entry == "contract":
            return repository.load_contract_client_finance_facts(source, order, lock=False)
        if entry == "calculable":
            return repository.load_calculable_client_finance_facts(source, order, lock=False)[0]
        batch = repository.load_case_list_service_facts(source, {case_no: order})
        assert any("FROM service_date_adjustment_receipts" in sql and "UNION ALL" in sql
                   for sql, _ in source.reads)
        days = repository.client_pricing_charge_days_from_batch(order, batch[case_no], allow_planned=False)
        return repository._materialize_contract_client_finance_facts(order, days, facts)

    if mode == "invalid":
        from infrastructure.mysql.service_date_adjustment_repository import HolidayServiceAttributionError
        with pytest.raises(HolidayServiceAttributionError):
            project()
        return

    projection = project()
    # Deliberately evaluate the typed monetary candidate first so an invalid
    # 45-day interpretation reproduces the real pricing failure, not just a
    # mismatched displayed total.
    candidate = build_client_finance_terms_candidate(projection, "SYNTH-SPLIT")
    assert projection.total_charge_hours == (468 if mode == "ordinary_override" else 472)
    assert tuple(row.service_date for row in projection.charge_days) == source.dates
    assert sum(stage.amount.amount for stage in candidate.stage_plans) > 0
    if mode == "holiday" and entry != "contract":
        day = next(row for row in projection.charge_days if row.service_date == original["work_date"])
        assert day.holiday_hours == 4 and day.holiday_hour_segments == ((Decimal(0), Decimal(4)),)
    else:
        assert not any(row.holiday_hours for row in projection.charge_days)
    if mode != "ordinary_override" and (mode != "holiday" or entry == "contract"):
        baseline = repository._materialize_contract_client_finance_facts(order,
            tuple(ClientChargeDay(day, False) for day in source.dates), facts)
        assert candidate.stage_plans == build_client_finance_terms_candidate(baseline, "SYNTH-SPLIT").stage_plans
