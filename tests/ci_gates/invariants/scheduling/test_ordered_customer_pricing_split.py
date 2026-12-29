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
        if ("FROM scheduling_leave_substitution_receipts r" in sql
                or "AND s.command_family='orders_terms_rebuild'" in sql):
            # Historical fixture has no canonical financial-slice outcome.
            # The legacy adjustment reader still validates its own receipts.
            self.result = ()
        elif "SELECT receipt.id,receipt.lifecycle_status,receipt.scheduling_version" in sql:
            self.result = (self.shortening,) if self.shortening else ()
        elif "JOIN scheduling_leave_substitution_batches leave_batch" in sql:
            assert "leave_batch.command_fingerprint=receipt.command_fingerprint" in sql
            assert "leave_batch.preview_fingerprint=receipt.preview_fingerprint" in sql
            assert "leave_batch.item_count=(SELECT COUNT(*)" in sql
            assert "outcome.item_index>=leave_batch.item_count" in sql
            self.result = ({"case_no": "SYNTH-PERF", "resulting_scheduling_version": self.leave_version},) \
                if self.leave_version is not None else ()
        elif "SELECT case_no FROM case_staff_assignments" in sql:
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
@pytest.mark.parametrize("mode", ["split", "reverse_split", "holiday", "excluded_holiday", "invalid", "ordinary_override", "ordinary", "shortened", "unproven_shortened", "restored_leave", "restored_leave_holiday", "unverified_leave", "verified_leave", "malformed_verified_leave"])
def test_ordered_pricing_uses_original_44_days_after_formal_split(monkeypatch, entry, reverse_plan, mode):
    source = _CustomerPricingCursor(reverse=reverse_plan)
    source.connection = source
    source.leave_version = 4 if mode in ("restored_leave", "restored_leave_holiday") else None
    if mode in ("shortened", "unproven_shortened"):
        source.rows = source.rows[:30]
        source.dates = source.dates[:30]
    source.shortening = dict(id=17, lifecycle_status="服務中", scheduling_version=1, before_days=44,
                             after_days=30) if mode == "shortened" else None
    original = source.rows[source.nominal.index(8)]
    targets = (source.dates[-1] + timedelta(days=1), source.dates[-1] + timedelta(days=2))
    if mode in ("split", "reverse_split", "holiday", "excluded_holiday", "invalid", "shortened", "unproven_shortened",
                "restored_leave", "restored_leave_holiday", "unverified_leave", "verified_leave"):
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
        if mode in ("reverse_split", "restored_leave", "restored_leave_holiday", "unverified_leave"):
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
            if mode in ("restored_leave", "restored_leave_holiday", "unverified_leave"):
                # A verified later canonical leave establishes a new current
                # financial schedule. The earlier split/reverse receipts have
                # not been deleted: they must not replay against the new owner.
                source.rows = [row for row in source.rows if row["effective_marker"] == 1 and row is not original]
                source.rows.append(dict(original, work_date=targets[0], staff_id=2, assignment_id=2))
                source.rows.sort(key=lambda row: row["work_date"])
                source.dates = tuple(row["work_date"] for row in source.rows)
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
    order = dict(case_no=case_no, status="服務中" if mode in ("shortened", "unproven_shortened") else "訂單成立",
                 service_days=len(source.dates),
                 service_hours_per_day=source.scalar, floor_fee=0, ordered_service_plans=plans,
                 scheduling_case_no=case_no, effective_generation_id=7, valid_generation_id=7,
                 holiday_excluded=mode == "excluded_holiday",
                 shortening_receipt_id=17 if source.shortening else None)
    if source.shortening:
        order.update(source.shortening)
    facts = ClientFinanceTermsSourceFacts(case_no, 1,
        ClientPaymentTerms(5, MoneyNTD(350), source.dates[0], source.dates[0], source.dates[10]),
        (), (), identity_status="補助市民", pricing=entitlement, ordered_pricing_plans=plans)
    if mode in ("verified_leave", "malformed_verified_leave"):
        # The canonical SQL reader is exercised separately against persisted
        # receipts; here each caller consumes the same typed verified ledger.
        from domains.orders.financial_service_slices import FinancialServiceSlice
        from infrastructure.mysql import terms_financial_slices
        parts = []
        for row, hours in zip(source.rows[:len(source.dates)], source.nominal, strict=True):
            day = row["work_date"]
            owner = int(row["staff_id"])
            if row is original and mode == "verified_leave":
                for offset, target in zip((0, 4), targets, strict=True):
                    staff = owner if offset == 0 else 3
                    parts.append(FinancialServiceSlice(
                        f"assignment:{owner}", day, hours, Decimal(offset), Decimal(4),
                        target, staff, f"assignment:{staff}", staff, offset == 0, owner))
                source.rows[-1]["staff_id"] = 3
                source.rows[-1]["assignment_id"] = 3
            else:
                parts.append(FinancialServiceSlice(
                    f"assignment:{owner}", day, hours, Decimal(0), hours,
                    day, owner, f"assignment:{owner}", owner, False, owner))
        def verified(cursor, case, generation, *, lock):
            assert case == case_no and generation == 7 and not lock
            if mode == "malformed_verified_leave":
                raise ValueError("leave_financial_slice_lineage_invalid")
            return tuple(parts)
        monkeypatch.setattr(terms_financial_slices, "load_current_financial_slices", verified)
    monkeypatch.setattr(repository, "select_scheduling_aggregate", lambda *a, **kw: object())
    monkeypatch.setattr(repository, "_select_generation", lambda *a, **kw: {"id": 7})
    monkeypatch.setattr(repository, "_select_schedules", lambda *a, **kw: tuple(
        row for row in source.rows if row["effective_marker"] == 1))
    monkeypatch.setattr(repository, "_select_assignments", lambda *a, **kw: (
        {"id": 1, "staff_id": 1}, {"id": 2, "staff_id": 2}))
    monkeypatch.setattr(repository, "_load_client_finance", lambda *a, **kw: facts)
    monkeypatch.setattr(repository, "is_holiday_pricing_excluded", lambda *a, **kw: mode == "excluded_holiday")
    from subsystems.scheduling.holiday_calendar_query import HolidayCalendarFacts, HolidayFact
    holidays = (HolidayFact(targets[0], "SYNTH-HOLIDAY", True),) if mode in ("holiday", "excluded_holiday", "restored_leave_holiday", "verified_leave") else ()
    monkeypatch.setattr("infrastructure.mysql.scheduling_holiday_query.MySqlSchedulingHolidayQuery.query",
                        lambda *a, **kw: HolidayCalendarFacts("synthetic", "v1", holidays))

    def project():
        if entry == "contract":
            return repository.load_contract_client_finance_facts(source, order, lock=False)
        if entry == "calculable":
            return repository.load_calculable_client_finance_facts(source, order, lock=False)[0]
        batch = repository.load_case_list_service_facts(source, {case_no: order})
        if mode in ("verified_leave", "malformed_verified_leave"):
            if mode == "verified_leave":
                assert batch[case_no].financial_slices is not None
            else:
                assert batch[case_no].financial_slice_error is not None
            assert not any("FROM service_date_adjustment_receipts" in sql and "UNION ALL" in sql
                           for sql, _ in source.reads)
        else:
            assert any("FROM service_date_adjustment_receipts" in sql and "UNION ALL" in sql
                       for sql, _ in source.reads)
        days = repository.client_pricing_charge_days_from_batch(order, batch[case_no], allow_planned=False)
        return repository._calculable_client_finance_facts(order, days, facts, False)[0]

    if mode == "malformed_verified_leave":
        with pytest.raises(ValueError, match="leave_financial_slice_lineage_invalid"):
            project()
        return
    if mode == "unproven_shortened":
        with pytest.raises(ValueError):
            project()
        return
    if mode in ("invalid", "unverified_leave"):
        from infrastructure.mysql.service_date_adjustment_repository import HolidayServiceAttributionError
        with pytest.raises(HolidayServiceAttributionError):
            project()
        return

    projection = project()
    # Deliberately evaluate the typed monetary candidate first so an invalid
    # 45-day interpretation reproduces the real pricing failure, not just a
    # mismatched displayed total.
    candidate = build_client_finance_terms_candidate(projection, "SYNTH-SPLIT")
    expected_hours = sum(source.nominal[:len(source.dates)])
    assert projection.total_charge_hours == expected_hours - (4 if mode == "ordinary_override" else 0)
    assert projection.confirmed_plan_shortening == (mode == "shortened")
    assert tuple(row.service_date for row in projection.charge_days) == source.dates
    assert sum(stage.amount.amount for stage in candidate.stage_plans) > 0
    if mode in ("holiday", "verified_leave") and entry != "contract":
        day = next(row for row in projection.charge_days if row.service_date == original["work_date"])
        assert day.holiday_hours == 4 and day.holiday_hour_segments == ((Decimal(0), Decimal(4)),)
    elif mode == "restored_leave_holiday" and entry != "contract":
        day = next(row for row in projection.charge_days if row.service_date == targets[0])
        assert day.holiday_hours == source.nominal[-1]
    else:
        assert not any(row.holiday_hours for row in projection.charge_days)
    if mode != "ordinary_override" and (mode not in ("holiday", "restored_leave_holiday", "verified_leave") or entry == "contract"):
        baseline = repository._calculable_client_finance_facts(order,
            tuple(ClientChargeDay(day, False) for day in source.dates), facts, False)[0]
        assert candidate.stage_plans == build_client_finance_terms_candidate(baseline, "SYNTH-SPLIT").stage_plans


def test_adjusted_terms_query_map_uses_physical_owner_not_retained_payee(monkeypatch):
    from datetime import date
    from domains.orders.financial_service_slices import FinancialServiceSlice
    day = date(2027, 6, 30)
    next_day = day + timedelta(days=1)
    slices = tuple(FinancialServiceSlice("assignment:1", day, Decimal(8), Decimal(offset),
        Decimal(4), physical, staff, "assignment:1", 1, False, 1)
        for offset, physical, staff in ((0, day, 1), (4, next_day, 2)))
    order = {"case_no": "SYNTH", "service_days": 1, "ordered_service_plans": ("bound-plan",),
             "actual_start_date": day, "status": "服務中", "service_mode": "連續服務"}
    generation = {"id": 7}
    assignments = ({"id": 10, "staff_id": 1}, {"id": 20, "staff_id": 2})
    schedules = tuple({"id": index, "assignment_id": assignment_id, "work_date": physical,
        "is_work_day": 1, "service_hours_override": 4}
        for index, assignment_id, physical in ((1, 10, day), (2, 20, next_day)))
    monkeypatch.setattr(repository, "_ordered_current_financial_slices", lambda *a: slices)
    result, required = repository._adjusted_source_day_query(None, order, generation, assignments, schedules)
    assert required
    assert result == ({"source_date": day, "source_day_hours": Decimal(8), "physical_days": (
        {"service_date": day, "assignment_id": 10, "staff_id": 1, "hours": Decimal(4)},
        {"service_date": next_day, "assignment_id": 20, "staff_id": 2, "hours": Decimal(4)},
    )},)
    # Verify the GET read-model actually exposes both fields, not merely a
    # standalone grouping utility that the HTTP query never invokes.
    monkeypatch.setattr(repository, "select_order", lambda *a, **k: order)
    monkeypatch.setattr(repository, "select_scheduling_aggregate", lambda *a, **k: {})
    monkeypatch.setattr(repository, "_select_generation", lambda *a, **k: generation)
    monkeypatch.setattr(repository, "_select_assignments", lambda *a, **k: assignments)
    monkeypatch.setattr(repository, "_select_schedules", lambda *a, **k: schedules)
    monkeypatch.setattr(repository, "_segments", lambda *a, **k: ())
    monkeypatch.setattr(repository, "_select_confirmed_service_dates", lambda *a, **k: (1, (day, next_day)))
    monkeypatch.setattr(repository, "_registry_terms_facts", lambda *a, **k: object())
    monkeypatch.setattr(repository, "_ordered_plan_options", lambda *a, **k: ())
    query = repository.load_terms_query_facts(None, "SYNTH")
    assert query.adjusted_service_source_days == result
    assert query.adjusted_service_source_days_required is True
    # Legacy/unknown projection cannot be guessed from physical workdays.
    monkeypatch.setattr(repository, "_ordered_current_financial_slices", lambda *a: None)
    monkeypatch.setattr(repository, "_order_facts", lambda *a: object())
    monkeypatch.setattr(repository, "_initial_ordered_adjustment_slices", lambda *a, **k: None)
    assert repository._adjusted_source_day_query(None, order, generation, assignments, schedules) == (None, True)
    def invalid(*_a):
        raise ValueError("leave_financial_slice_lineage_invalid")
    monkeypatch.setattr(repository, "_ordered_current_financial_slices", invalid)
    assert repository._adjusted_source_day_query(None, order, generation, assignments, schedules) == (None, True)
