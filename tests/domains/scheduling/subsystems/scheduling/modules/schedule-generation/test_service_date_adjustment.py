from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, Mock
from types import SimpleNamespace

import pytest

from domains.scheduling.service_date_adjustment import (
    AdjustmentTarget,
    ServiceDay,
    plan_service_date_adjustment,
)
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.orders.terms import ServiceTimeTerms
from domains.scheduling.assignment_plan import StaffOccupancyFact
from infrastructure.mysql import service_date_adjustment_repository
from infrastructure.mysql.service_date_adjustment_repository import (
    MySqlServiceDateAdjustmentRepository,
    _active_pairs,
    _load_formal_receipts,
    _validate_formal_targets,
    load_first_schedule_dates,
)
from subsystems.scheduling.service_date_adjustment import (
    ServiceDateAdjustmentFacts,
    ServiceDateAdjustmentIntent,
    ServiceDateAdjustmentPair,
    ServiceDateAdjustmentWorkflow,
)


@pytest.mark.parametrize("same_day", [False, True])
def test_formal_date_adjustment_excludes_only_the_rows_it_replaces(monkeypatch, same_day):
    day = date(2027, 3, 20)
    terms = ServiceTimeTerms(time(8), time(12), 0)
    replaced = StaffOccupancyFact(7, day, "CASE-1", terms, generation_id=9, service_hours_override=4)
    retained = StaffOccupancyFact(
        7, day if same_day else day - timedelta(days=1), "CASE-1",
        terms if same_day else ServiceTimeTerms(time(20), time(9), 1), generation_id=9,
        service_hours_override=8 if same_day else None,
    )
    occupancy = [replaced]
    monkeypatch.setattr(service_date_adjustment_repository, "load_occupancy_snapshot",
                        lambda *_args, **_kwargs: (tuple(occupancy), ()))
    monkeypatch.setattr(service_date_adjustment_repository, "load_case_service_time",
                        lambda *_args, **_kwargs: terms)
    removed = (ServiceDay(day, 7, 4),)
    inserted = (ServiceDay(day, 7, None),)

    _validate_formal_targets(Mock(), "CASE-1", 9, removed, inserted, lock=False)

    occupancy.append(retained)
    with pytest.raises(ValueError, match="service_date_adjustment_staff_availability_conflict"):
        _validate_formal_targets(Mock(), "CASE-1", 9, removed, inserted, lock=True)


def test_merge_across_staff_and_months_and_restore_only_the_paired_days():
    first, second, target, unrelated = (
        date(2026, 11, 9),
        date(2026, 12, 12),
        date(2027, 1, 10),
        date(2027, 2, 8),
    )
    original = (ServiceDay(first, 3, None), ServiceDay(second, 7, None))
    merged = plan_service_date_adjustment(
        original, Decimal(4), (first, second), (AdjustmentTarget(target, 7),)
    )
    assert merged.removed == original
    assert merged.days == (ServiceDay(target, 7, 8),)
    assert merged.total_hours == Decimal(8)

    later_day = ServiceDay(unrelated, 11, 4)
    restored = plan_service_date_adjustment(
        (*merged.days, later_day), Decimal(4), (target,), (), reverse=merged
    )
    assert restored.days == (*original, later_day)
    assert restored.total_hours == Decimal(12)


def test_either_split_result_reverses_the_pair_and_restores_original_override():
    first, second, source = date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1)
    original = (ServiceDay(source, 3, 8),)
    split = plan_service_date_adjustment(
        original, Decimal(4), (source,), (AdjustmentTarget(first, 3), AdjustmentTarget(second, 7))
    )
    assert split.days == (ServiceDay(first, 3, 4), ServiceDay(second, 7, 4))
    for selected in (first, second):
        restored = plan_service_date_adjustment(
            split.days, Decimal(4), (selected,), (), reverse=split
        )
        assert restored.days == original


def test_merge_rejects_target_owned_by_an_unselected_day():
    first, second, occupied = date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)
    with pytest.raises(ValueError, match="service_date_adjustment_ownership_conflict"):
        plan_service_date_adjustment(
            (ServiceDay(first, 3, None), ServiceDay(second, 3, None), ServiceDay(occupied, 7, None)),
            Decimal(4),
            (first, second),
            (AdjustmentTarget(occupied, 3),),
        )


def test_restore_rejects_a_changed_peer():
    source, first, second = date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)
    split = plan_service_date_adjustment(
        (ServiceDay(source, 3, None),),
        Decimal(8),
        (source,),
        (AdjustmentTarget(first, 3), AdjustmentTarget(second, 7)),
    )
    with pytest.raises(ValueError, match="service_date_adjustment_stale_pair"):
        plan_service_date_adjustment(
            (ServiceDay(first, 3, 4), ServiceDay(second, 9, 4)),
            Decimal(8),
            (first,),
            (),
            reverse=split,
        )


def test_explicit_merge_accepts_one_split_day_and_an_independent_day():
    source, first, second, independent, target = (date(2026, 11, value) for value in range(1, 6))
    independent_day = ServiceDay(independent, 7, 4)
    split = plan_service_date_adjustment(
        (ServiceDay(source, 3, None), independent_day),
        Decimal(8),
        (source,),
        (AdjustmentTarget(first, 3), AdjustmentTarget(second, 7)),
    )
    repository = Mock()
    repository.load.return_value = ServiceDateAdjustmentFacts(
        "CASE-1", 3, 4, None, 12, Decimal(8),
        split.days,
        ((3, "甲"), (7, "乙")), (ServiceDateAdjustmentPair(42, split),), 2, (),
    )
    workflow = ServiceDateAdjustmentWorkflow(repository, Mock())

    preview = workflow.preview(
        "CASE-1", ServiceDateAdjustmentIntent((first, independent), (AdjustmentTarget(target, 7),)),
    )

    assert preview.change.removed == (ServiceDay(first, 3, 4), independent_day)
    assert preview.change.days == (ServiceDay(second, 7, 4), ServiceDay(target, 7, 8))
    assert preview.change.total_hours == Decimal(12)


@pytest.mark.parametrize("reversed_latest", [False, True])
def test_first_schedule_uses_original_basis_after_chained_planned_adjustments(reversed_latest):
    first, second, merged, split_first, split_second = (date(2026, 11, value) for value in range(1, 6))

    def row(day, staff, hours):
        return {"service_date": day, "staff_id": staff, "service_hours_override": hours}

    def receipt(receipt_id, version, removed, inserted, reverse_id=None):
        def snapshot_days(rows):
            return [{"service_date": item["service_date"].isoformat(), "staff_id": item["staff_id"],
                     "hours_override": item["service_hours_override"]} for item in rows]

        return {"id": receipt_id, "reverse_receipt_id": reverse_id, "result_snapshot": {
            "confirmed_version": version, "scheduling_version": 3,
            "removed": snapshot_days(removed), "inserted": snapshot_days(inserted),
        }}

    original = [row(first, 3, None), row(second, 7, None)]
    merged_days = [row(merged, 7, 8)]
    split_days = [row(split_first, 3, 4), row(split_second, 7, 4)]
    receipts = [receipt(21, 4, original, merged_days), receipt(22, 5, merged_days, split_days)]
    if reversed_latest:
        receipts.append(receipt(23, 6, split_days, merged_days, reverse_id=22))
    current = merged_days if reversed_latest else split_days
    cursor = Mock()
    cursor.fetchone.return_value = {"id": 12, "version": 6 if reversed_latest else 5, "scheduling_version": 3}
    cursor.fetchall.side_effect = [
        [{"staff_id": 3}, {"staff_id": 7}],
        current,
        receipts,
    ]

    basis, actual = load_first_schedule_dates(cursor, "CASE-1", lock=False)

    assert basis == (ServiceDay(first, 3, None), ServiceDay(second, 7, None))
    assert actual == tuple(ServiceDay(item["service_date"], item["staff_id"], item["service_hours_override"])
                           for item in current)


def test_formal_adjustment_pairs_exclude_retired_receipts_even_when_dates_match():
    def receipt(receipt_id, day, scheduling_version, confirmed_version):
        return {"id": receipt_id, "reverse_receipt_id": None, "result_snapshot": {
            "confirmed_version": confirmed_version, "scheduling_version": scheduling_version,
            "removed": [], "inserted": [{"service_date": day.isoformat(), "staff_id": 7, "hours_override": 8}],
        }}

    first, second, third = (date(2026, 11, value) for value in range(1, 4))
    retired_plan = receipt(1, first, 0, 2)
    retired_formal = receipt(2, second, 5, 3)
    current_formal = receipt(3, third, 7, 4)
    cursor = Mock()
    cursor.fetchone.return_value = {"resulting_scheduling_version": 6}
    cursor.fetchall.side_effect = [
        (retired_plan, retired_formal, current_formal),
        ({"version": 2, "scheduling_version": 0}, {"version": 3, "scheduling_version": 3},
         {"version": 4, "scheduling_version": 6}),
    ]
    receipts = _load_formal_receipts(cursor, "CASE-1", {"version": 4, "scheduling_version": 6}, "")
    days = tuple(ServiceDay(day, 7, 8) for day in (first, second, third))
    assert [pair.receipt_id for pair in _active_pairs(receipts, days)] == [3]


@pytest.mark.parametrize("status", [
    OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
    OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
])
def test_historical_formal_dates_can_be_read_but_not_merged(status, monkeypatch):
    first, second, target = (date(2025, 1, day) for day in (1, 2, 3))
    order = {
        "lifecycle_version": 3, "scheduling_version": 4, "effective_generation_id": 12,
        "service_hours_per_day": 4, "service_days": 2, "actual_start_date": first,
        "status": status.value,
    }
    cursor = Mock()
    cursor.fetchone.side_effect = [order, None, None] * 4
    cursor.fetchall.side_effect = [
        [{"staff_id": 3, "name": "甲"}, {"staff_id": 7, "name": "乙"}],
        [{"service_date": first, "staff_id": 3, "service_hours_override": None},
         {"service_date": second, "staff_id": 7, "service_hours_override": None}],
        [],
    ] * 4
    connection = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    repository = MySqlServiceDateAdjustmentRepository(connection)
    for name, method in {
        "replay": Mock(return_value=None), "lock_case_and_staff": Mock(),
        "validate_availability": Mock(), "save": Mock(),
    }.items():
        monkeypatch.setattr(repository, name, method)
    unit = MagicMock()
    workflow = ServiceDateAdjustmentWorkflow(repository, lambda: unit)

    facts = workflow.query("CASE-1")
    assert facts.days == (ServiceDay(first, 3, None), ServiceDay(second, 7, None))
    intent = ServiceDateAdjustmentIntent((first, second), (AdjustmentTarget(target, 7),))
    with pytest.raises(ValueError, match="^historical_service_date_adjustment_blocked$"):
        workflow.preview("CASE-1", intent)
    with pytest.raises(ValueError, match="^historical_service_date_adjustment_blocked$"):
        workflow.apply("CASE-1", intent, versions=facts.versions, preview_fingerprint="a" * 64,
                       key="blocked-historical-merge", actor="admin")

    repository.validate_availability.assert_not_called()
    repository.save.assert_not_called()
    unit.__enter__.return_value.commit.assert_not_called()


@pytest.mark.parametrize("restore", [False, True])
def test_formal_adjustment_and_restore_persist_the_service_dates_through_orders(restore, monkeypatch):
    from subsystems.scheduling.holiday_maintenance import HolidayCaseRepricingResult

    accounting_calls: list[tuple[str, str]] = []

    class UnchangedRepricing:
        def __init__(self, _connection: object) -> None:
            pass

        def prepare_case(self, case_no: str) -> None:
            accounting_calls.append(("prepare", case_no))

        def reprice_case(
            self, case_no: str, key: str, actor: str, *, preserve_payment_due_dates: bool,
        ) -> HolidayCaseRepricingResult:
            assert preserve_payment_due_dates is True
            accounting_calls.append(("reprice", case_no))
            return HolidayCaseRepricingResult(case_no, "unchanged", reason_code="pricing_amounts_unchanged")

    monkeypatch.setattr("infrastructure.mysql.holiday_repricing.MySqlHolidayRepricing", UnchangedRepricing)
    first, second, target = date(2026, 11, 1), date(2026, 11, 2), date(2026, 12, 3)
    original = (ServiceDay(first, 3, None), ServiceDay(second, 3, None))
    merged = plan_service_date_adjustment(original, Decimal(4), (first, second), (AdjustmentTarget(target, 3),))
    facts = ServiceDateAdjustmentFacts(
        "CASE-1", 3, 4, None, 12, Decimal(4), merged.days if restore else original,
        ((3, "Staff"),), (ServiceDateAdjustmentPair(41, merged),) if restore else (), 2, (),
    )
    intent = (ServiceDateAdjustmentIntent((target,), (), reverse_receipt_id=41) if restore
              else ServiceDateAdjustmentIntent((first, second), (AdjustmentTarget(target, 3),)))
    planning_repository = Mock()
    planning_repository.load.return_value = facts
    preview = ServiceDateAdjustmentWorkflow(planning_repository, Mock()).preview("CASE-1", intent)
    cursor = Mock(rowcount=1, lastrowid=42)
    cursor.fetchone.return_value = None
    connection = Mock()
    connection.cursor.return_value.__enter__ = Mock(return_value=cursor)
    connection.cursor.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("infrastructure.mysql.service_date_adjustment_repository._write_formal", Mock())

    receipt = MySqlServiceDateAdjustmentRepository(connection).save(
        preview, intent, key="adjust-end", fingerprint="a" * 64, actor="admin",
    )

    order_writes = [call.args for call in cursor.execute.call_args_list if call.args[0].startswith("UPDATE orders ")]
    assert len(order_writes) == 1
    sql, values = order_writes[0]
    assert values == (first if restore else target, second if restore else target, "CASE-1", 3)
    assert "actual_start_date=%s,actual_end_date=%s,lifecycle_version=lifecycle_version+1" in sql
    assert receipt.scheduling_version == 5
    assert accounting_calls == [("prepare", "CASE-1"), ("reprice", "CASE-1")]
    assert receipt.case_result == HolidayCaseRepricingResult(
        "CASE-1", "unchanged", reason_code="pricing_amounts_unchanged",
    )
    assert all(token not in sql for token in ("status=", "staff_payment_due_date="))


def test_planned_adjustment_preserves_unset_orders_projection(monkeypatch):
    first, second, target = date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)
    facts = ServiceDateAdjustmentFacts(
        "CASE-1", 3, 4, 2, None, Decimal(4), (ServiceDay(first, 3, None), ServiceDay(second, 3, None)),
        ((3, "Staff"),), (), 2, (), actual_start_date=None,
    )
    intent = ServiceDateAdjustmentIntent((first, second), (AdjustmentTarget(target, 3),))
    planning_repository = Mock()
    planning_repository.load.return_value = facts
    preview = ServiceDateAdjustmentWorkflow(planning_repository, Mock()).preview("CASE-1", intent)
    cursor = MagicMock(lastrowid=42)
    cursor.fetchone.return_value = {"version": 2}
    connection = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    invalidate = Mock()
    monkeypatch.setattr(
        "infrastructure.mysql.service_date_adjustment_repository."
        "MySqlMatchingScheduleConfirmationRepository.invalidate_current_snapshot", invalidate,
    )

    receipt = MySqlServiceDateAdjustmentRepository(connection).save(
        preview, intent, key="adjust-before-first-schedule", fingerprint="a" * 64, actor="admin",
    )

    assert receipt.confirmed_version == 3
    assert receipt.scheduling_version == 4
    invalidate.assert_called_once_with("CASE-1")
    assert not any("UPDATE orders SET" in call.args[0] for call in cursor.execute.call_args_list)
    insert_sql, day_rows = cursor.executemany.call_args.args
    assert "INSERT INTO confirmed_service_date_days" in insert_sql
    assert day_rows == [(42, 1, target, 3, 8)]


def test_first_assignment_orders_impact_uses_the_adjusted_bounds():
    from datetime import datetime, time
    from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts, ClientPaymentTerms
    from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from domains.scheduling.assignment_plan import AssignmentPlanFacts
    from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
    from infrastructure.mysql.assignment_plan_impact_ports import MySqlOrdersAssignmentImpactPort
    from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
    from shared_kernel.money import MoneyNTD
    from subsystems.payroll.terms_impact import PayrollTermsSourceFacts
    from subsystems.scheduling.assignment_plan_impacts import build_client_finance_assignment_impact
    from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanWorkflowFacts

    case_no = "CASE-1"
    original = (date(2026, 11, 1), date(2026, 11, 2))
    adjusted_date = date(2026, 12, 3)
    facts = AssignmentPlanWorkflowFacts(
        AssignmentPlanFacts(case_no, 1, 1, 1, 1, 1, 2, 4, False, explicit_service_start_result=True),
        OrderTerms(original[0], 2, 4, MoneyNTD(0), ServiceTimeTerms(time(9), time(13), 0)),
        ClientFinanceTermsSourceFacts(
            case_no, 1, ClientPaymentTerms(0, MoneyNTD(300), original[0], original[0], None), (), (),
        ),
        PayrollTermsSourceFacts(case_no, 1, (), (), adjusted_date),
        OrderLifecycleRootFacts(case_no, OrderLifecycleStatus.ESTABLISHED, True, original[0], True, False, False),
        first_schedule_adjusted_days=(ServiceDay(adjusted_date, 3, 8),),
    )
    scheduling = SchedulingGenerationCandidate(case_no, 2, 1, 2, (), (
        AssignmentCandidate("CASE-1:g2:a1", None, 3, 1, original[0], original[-1], original, 8),
    ), ())
    finance = build_client_finance_assignment_impact(facts, scheduling)
    clock = FixedBusinessClock(datetime(2026, 12, 4, 10, tzinfo=TAIPEI_TIME_ZONE))
    impact = MySqlOrdersAssignmentImpactPort(Mock(), clock).preview_assignment_plan(facts, scheduling, finance)

    assert impact.payload.actual_start_date == adjusted_date
    assert impact.payload.lifecycle.actual_end_date == adjusted_date
    assert impact.payload.lifecycle.completion_instant == datetime.combine(adjusted_date, time.max, TAIPEI_TIME_ZONE)
    assert finance.payload.stage_plans[1].due_date == adjusted_date


def test_scheduled_date_projection_rejects_stale_order_version():
    from infrastructure.mysql.order_lifecycle_impact_writer import persist_order_scheduled_date_projection

    with pytest.raises(RuntimeError, match="order_version_conflict"):
        persist_order_scheduled_date_projection(
            Mock(rowcount=0), case_no="CASE-1", previous_actual_start_date=date(2026, 12, 3),
            actual_start_date=date(2026, 12, 3), actual_end_date=date(2026, 12, 3),
            expected_order_version=3, adjustment_receipt_id=41, actor="admin",
        )


def _holiday_mapping_receipt(receipt_id, removed, inserted, reverse_id=None):
    from subsystems.scheduling.service_date_adjustment import service_day_payload
    return {"id": receipt_id, "reverse_receipt_id": reverse_id, "result_snapshot": {
        "removed": [service_day_payload(day) for day in removed],
        "inserted": [service_day_payload(day) for day in inserted],
        "scheduling_version": receipt_id + 1, "confirmed_version": None,
    }}


@pytest.mark.parametrize("enabled", [False, True])
def test_holiday_merge_prices_both_original_financial_owners(monkeypatch, enabled):
    from infrastructure.mysql import service_date_adjustment_repository as repository
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    from domains.client_finance.pricing_policy import (
        CasePricingTerms, HourlyRates, IdentityRule, calculate_holiday_premium,
    )
    first, second, target = date(2026, 11, 9), date(2026, 11, 12), date(2026, 11, 10)
    financial = (
        {"assignment_id": 101, "work_date": first, "financial_assignment_identity": "assignment:101"},
        {"assignment_id": 202, "work_date": second, "financial_assignment_identity": "assignment:202"},
    )
    assignments = ({"id": 101, "staff_id": 3}, {"id": 202, "staff_id": 7})
    receipt = _holiday_mapping_receipt(1,
        (ServiceDay(first, 3, None), ServiceDay(second, 7, None)), (ServiceDay(target, 3, 8),))
    monkeypatch.setattr(repository, "load_payroll_service_dates", lambda *args, **kwargs: financial)
    monkeypatch.setattr(repository, "_load_formal_receipts", lambda *args: (receipt,))
    monkeypatch.setattr(MySqlSchedulingHolidayQuery, "query", lambda *args, **kwargs: SimpleNamespace(
        holidays=(SimpleNamespace(holiday_date=target, is_double_pay_default=enabled),)))
    cursor = Mock()
    cursor.fetchall.return_value = ({"assignment_id": 101, "staff_id": 3, "work_date": target, "service_hours_override": 8},)
    cursor.fetchone.side_effect = [{"case_no": "cross-owner"}, None] * 2
    rows = repository.load_holiday_priced_service_dates(cursor, 9, assignments, 2, Decimal(4), lock=True)
    replay = repository.load_holiday_priced_service_dates(cursor, 9, assignments, 2, Decimal(4), lock=True)
    assert rows == replay
    assert [(row["assignment_id"], row["financial_assignment_identity"]) for row in rows] == [
        (101, "assignment:101"), (202, "assignment:202")]
    assert [row["holiday_hours"] for row in rows] == [Decimal(4 if enabled else 0)] * 2
    terms = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), HourlyRates(0, 350), HourlyRates(0, 320))
    days = tuple((Decimal(4), row["holiday_hour_segments"]) for row in rows)
    client_amount = 2800 + calculate_holiday_premium(terms, days)
    staff_amount = 2560 + calculate_holiday_premium(terms, days, payroll=True)
    assert (client_amount, staff_amount, client_amount - staff_amount) == (
        (5600, 5120, 480) if enabled else (2800, 2560, 240))


def test_holiday_mapping_exact_reverse_restores_each_original_source():
    from infrastructure.mysql.service_date_adjustment_repository import _holiday_priced_rows
    first, second, target = date(2026, 11, 9), date(2026, 11, 12), date(2026, 11, 10)
    originals = (ServiceDay(first, 3, None), ServiceDay(second, 7, None))
    merged = (ServiceDay(target, 3, 8),)
    rows = _holiday_priced_rows(
        ({"assignment_id": 101, "work_date": first}, {"assignment_id": 202, "work_date": second}),
        ({"assignment_id": 101, "staff_id": 3, "work_date": first, "service_hours_override": None},
         {"assignment_id": 202, "staff_id": 7, "work_date": second, "service_hours_override": None}),
        {101: 3, 202: 7},
        (_holiday_mapping_receipt(1, originals, merged), _holiday_mapping_receipt(2, merged, originals, 1)),
        Decimal(4), frozenset((target,)),
    )
    assert [row["holiday_hours"] for row in rows] == [0, 0]


def test_holiday_mapping_rejects_missing_per_source_split_instead_of_guessing():
    from infrastructure.mysql.service_date_adjustment_repository import _holiday_priced_rows, HolidayServiceAttributionError
    first, second, merged, left, right = (date(2026, 11, value) for value in range(1, 6))
    receipt = _holiday_mapping_receipt(1,
        (ServiceDay(first, 3, None), ServiceDay(second, 7, None)), (ServiceDay(merged, 3, 8),))
    split = _holiday_mapping_receipt(2, (ServiceDay(merged, 3, 8),),
        (ServiceDay(left, 3, 4), ServiceDay(right, 7, 4)))
    with pytest.raises(HolidayServiceAttributionError) as failure:
        _holiday_priced_rows(
            ({"assignment_id": 101, "work_date": first}, {"assignment_id": 202, "work_date": second}),
            ({"assignment_id": 101, "staff_id": 3, "work_date": left, "service_hours_override": 4},
             {"assignment_id": 202, "staff_id": 7, "work_date": right, "service_hours_override": 4}),
            {101: 3, 202: 7}, (receipt, split), Decimal(4), frozenset((left,)),
        )
    assert failure.value.code == "holiday_service_attribution_ambiguous"
    assert failure.value.missing_mapping == ("per_financial_source_to_target_hour_mapping",)


def test_holiday_financial_hours_respect_confirmed_daily_override():
    from infrastructure.mysql.service_date_adjustment_repository import _holiday_priced_rows
    day = date(2026, 11, 9)
    financial = ({"assignment_id": 101, "work_date": day, "service_hours_override": 4},)
    effective = ({"assignment_id": 101, "staff_id": 3, "work_date": day, "service_hours_override": 4},)
    rows = _holiday_priced_rows(financial, effective, {101: 3}, (), Decimal(8), frozenset((day,)))
    assert rows[0]["service_hours_override"] == 4
    assert rows[0]["holiday_hour_segments"] == ((Decimal(0), Decimal(4)),)


@pytest.mark.parametrize("reverse", [False, True])
def test_ordered_holiday_uses_financial_quota_hours_not_scalar_default(reverse):
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _holiday_priced_rows
    first, second = date(2027, 5, 26), date(2027, 5, 27)
    quotas = (ServiceDayQuota(1, 24), ServiceDayQuota(1, 8))
    if reverse:
        quotas = tuple(reversed(quotas))
    financial = ({"assignment_id": 101, "work_date": second}, {"assignment_id": 102, "work_date": first})
    effective = tuple(dict(row, staff_id=3, service_hours_override=None) for row in financial)
    rows = _holiday_priced_rows(financial, effective, {101:3,102:3}, (), Decimal(24),
        frozenset((second,)), service_day_quotas=quotas)
    assert rows[0]["holiday_hours"] == (24 if reverse else 8)
    assert rows[1]["holiday_hours"] == 0


def test_ordered_holiday_date_move_and_reverse_preserve_original_financial_tokens():
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _holiday_priced_rows
    first, second, moved = date(2027,5,26), date(2027,5,27), date(2027,5,28)
    quotas = (ServiceDayQuota(1,24), ServiceDayQuota(1,8))
    financial = ({"assignment_id":101,"work_date":first},{"assignment_id":101,"work_date":second})
    old = ServiceDay(second,3,None)
    new = ServiceDay(moved,3,None)
    receipts = (_holiday_mapping_receipt(1,(old,),(new,)),)
    current = (dict(financial[0],staff_id=3,service_hours_override=None),
               {"assignment_id":101,"work_date":moved,"staff_id":3,"service_hours_override":None})
    forward = _holiday_priced_rows(financial,current,{101:3},receipts,Decimal(24),frozenset((moved,)),
        service_day_quotas=quotas)
    assert forward[1]["holiday_hour_segments"] == ((Decimal(0),Decimal(8)),)
    reverse = receipts + (_holiday_mapping_receipt(2,(new,),(old,),reverse_id=1),)
    restored = _holiday_priced_rows(financial,tuple(dict(row,staff_id=3,service_hours_override=None) for row in financial),
        {101:3},reverse,Decimal(24),frozenset((second,)),service_day_quotas=quotas)
    assert restored[1]["holiday_hour_segments"] == ((Decimal(0),Decimal(8)),)


def test_ordered_holiday_merged_target_needs_explicit_conserved_hours_receipt():
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _holiday_priced_rows, HolidayServiceAttributionError
    first, second, target = date(2027,5,26), date(2027,5,27), date(2027,5,28)
    quotas = (ServiceDayQuota(1,4), ServiceDayQuota(1,4))
    financial = ({"assignment_id":101,"work_date":first}, {"assignment_id":101,"work_date":second})
    removed = (ServiceDay(first,3,None), ServiceDay(second,3,None))
    for override, error in ((None,"per_financial_source_to_target_hour_mapping"), (4,"receipt_conserved_service_hours")):
        receipt = _holiday_mapping_receipt(1,removed,(ServiceDay(target,3,override),))
        effective = ({"assignment_id":101,"work_date":target,"staff_id":3,"service_hours_override":override},)
        with pytest.raises(HolidayServiceAttributionError) as failure:
            _holiday_priced_rows(financial,effective,{101:3},(receipt,),Decimal(24),frozenset((target,)),
                service_day_quotas=quotas)
        assert failure.value.missing_mapping == (error,)
    receipt = _holiday_mapping_receipt(1,removed,(ServiceDay(target,3,8),))
    effective = ({"assignment_id":101,"work_date":target,"staff_id":3,"service_hours_override":8},)
    rows = _holiday_priced_rows(financial,effective,{101:3},(receipt,),Decimal(24),frozenset((target,)),
        service_day_quotas=quotas)
    assert tuple(row["holiday_hours"] for row in rows) == (Decimal(4),Decimal(4))


@pytest.mark.parametrize("hours,counts", [((13, 8), (24, 20)), ((8, 13), (20, 24))])
def test_ordered_step5_preserves_original_nominal_hours_through_split_and_reverse(hours, counts):
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _adjustment_nominal_hours
    from api.routes.service_date_confirmation import _adjustment_query_payload
    from dataclasses import replace

    quotas = tuple(ServiceDayQuota(count, value) for count, value in zip(counts, hours))
    days = tuple(ServiceDay(date(2027, 5, 1) + timedelta(days=i), 3, None) for i in range(44))
    baseline = _adjustment_nominal_hours(days, (), quotas)
    facts = ServiceDateAdjustmentFacts("SEGMENTED", 1, 2, 3, None, Decimal(hours[0]),
        days, ((3, "Synthetic"),), (), 44, (), service_day_quotas=quotas, nominal_hours_by_date=baseline)
    payload = _adjustment_query_payload(facts)
    assert payload["total_hours"] == 472
    assert [row["service_hours"] for row in payload["days"]] == [hours[0]] * counts[0] + [hours[1]] * counts[1]
    assert payload["nominal_daily_hours"] == tuple(Decimal(h) for h in [hours[0]] * counts[0] + [hours[1]] * counts[1])
    eight_hour = next(day for day in days if dict(baseline)[day.service_date] == 8)
    thirteen_hour = next(day for day in days if dict(baseline)[day.service_date] == 13)
    targets = (AdjustmentTarget(date(2027, 4, 28), 3), AdjustmentTarget(date(2027, 7, 1), 3))
    with pytest.raises(ValueError, match="invalid_hours_or_day_count"):
        plan_service_date_adjustment(days, Decimal(hours[0]), (thirteen_hour.service_date,), targets,
            nominal_hours_by_date=dict(baseline))
    split = plan_service_date_adjustment(days, Decimal(hours[0]), (eight_hour.service_date,), targets,
        nominal_hours_by_date=dict(baseline))
    assert split.total_hours == 472
    receipt = _holiday_mapping_receipt(1, split.removed, split.inserted)
    mapped = _adjustment_nominal_hours(split.days, (receipt,), quotas)
    split_payload = _adjustment_query_payload(replace(facts, days=split.days, nominal_hours_by_date=mapped))
    assert split_payload["total_hours"] == 472
    assert split_payload["days"][0]["service_hours"] == split_payload["days"][-1]["service_hours"] == 4
    assert next(row for row in split_payload["days"] if row["service_date"] == thirteen_hour.service_date.isoformat())["service_hours"] == 13
    reverse = plan_service_date_adjustment(split.days, Decimal(hours[0]), (targets[0].service_date,), (),
        reverse=split, nominal_hours_by_date=dict(mapped))
    assert reverse.days == days and reverse.total_hours == 472


def test_ordered_step5_honors_explicit_override_and_unambiguous_financial_split():
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _holiday_priced_rows
    first, second, third, fourth = (date(2027, 5, i) for i in range(1, 5))
    quotas = (ServiceDayQuota(1, 13), ServiceDayQuota(1, 8))
    first_day, second_day = ServiceDay(first, 3, None), ServiceDay(second, 3, None)
    split = (ServiceDay(third, 3, 4), ServiceDay(fourth, 3, 4))
    financial = ({"assignment_id": 101, "work_date": first}, {"assignment_id": 101, "work_date": second})
    effective = tuple({"assignment_id": 101, "staff_id": 3, "work_date": day.service_date,
                       "service_hours_override": day.hours_override} for day in (first_day, *split))
    receipt = _holiday_mapping_receipt(1, (second_day,), split)
    rows = _holiday_priced_rows(financial, effective, {101: 3}, (receipt,), Decimal(13),
        frozenset((third,)), service_day_quotas=quotas)
    assert rows[0]["holiday_hours"] == 0
    assert rows[1]["holiday_hours"] == 4
    assert rows[1]["holiday_hour_segments"] == ((Decimal(0), Decimal(4)),)
    reverse = _holiday_mapping_receipt(2, split, (second_day,), reverse_id=1)
    restored = tuple(dict(row, staff_id=3, service_hours_override=None) for row in financial)
    rows = _holiday_priced_rows(financial, restored, {101: 3}, (receipt, reverse), Decimal(13),
        frozenset((second,)), service_day_quotas=quotas)
    assert rows[1]["holiday_hours"] == 8


@pytest.mark.parametrize("ordered", (True, False))
def test_step5_query_uses_bound_pricing_event_not_case_daily_scalar(monkeypatch, ordered):
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql import pricing_configuration_repository as pricing
    from infrastructure.mysql.service_date_adjustment_repository import MySqlServiceDateAdjustmentRepository
    from api.routes.service_date_confirmation import _adjustment_query_payload

    start = date(2027, 5, 3)
    days = tuple(ServiceDay(start + timedelta(days=index), 3, None) for index in range(44))
    order = dict(case_no="SYNTH-STEP5", pricing_override_event_id=7 if ordered else None, lifecycle_version=1,
        service_hours_per_day=13, scheduling_version=0, effective_generation_id=None,
        service_days=44, start_date=start, actual_start_date=None, status="洽談中")
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.fetchone.side_effect = (order, {"id": 2, "version": 1, "scheduling_version": 0})
    monkeypatch.setattr(service_date_adjustment_repository, "_planned_staff",
        lambda *_args: (dict(staff_id=3, name="Synthetic", assigned_start_date=start, assigned_end_date=days[-1].service_date),))
    monkeypatch.setattr(service_date_adjustment_repository, "_planned_days", lambda *_args: days)
    monkeypatch.setattr(service_date_adjustment_repository, "_load_planned_receipts", lambda *_args: ())
    getter = Mock(return_value=tuple(SimpleNamespace(quota=quota) for quota in
        (ServiceDayQuota(24, 13), ServiceDayQuota(20, 8))) if ordered else ())
    monkeypatch.setattr(pricing, "load_case_ordered_service_plans", getter)

    facts = MySqlServiceDateAdjustmentRepository(SimpleNamespace(cursor=lambda: cursor)).load(order["case_no"])
    response = _adjustment_query_payload(facts)

    assert response["total_hours"] == (472 if ordered else 572)
    assert response["days"][23]["service_hours"] == 13
    assert response["days"][24]["service_hours"] == (8 if ordered else 13)
    assert ("nominal_daily_hours" in response) is ordered
    from api.schemas.service_date_confirmation import ServiceDateAdjustmentQueryView
    wire = ServiceDateAdjustmentQueryView.model_validate(response).model_dump(mode="json")
    assert ("nominal_daily_hours" in wire) is ordered
    if ordered:
        assert wire["nominal_daily_hours"] == [13] * 24 + [8] * 20
    getter.assert_called_once_with(cursor, order, lock=False)


@pytest.mark.parametrize("mode", ("complete", "active", "wrong_reverse", "no_leave"))
def test_leave_barrier_removes_only_exactly_restored_date_adjustments(mode):
    from unittest.mock import Mock

    first = {"service_date": "2027-01-01", "staff_id": 7, "hours_override": None}
    split = [{"service_date": "2027-01-01", "staff_id": 7, "hours_override": 4},
             {"service_date": "2027-01-03", "staff_id": 7, "hours_override": 4}]
    def receipt(identity, version, removed, inserted, reverse=None):
        return {"id": identity, "reverse_receipt_id": reverse, "result_snapshot": {
            "scheduling_version": version, "confirmed_version": 1,
            "removed": removed, "inserted": inserted}}
    old = receipt(1, 2, [first], split)
    reversed_old = receipt(2, 3, split,
                           [first] if mode != "wrong_reverse" else [{**first, "staff_id": 8}], 1)
    later = receipt(3, 5, [{**first, "staff_id": 8}],
                    [{**split[0], "staff_id": 8}, {**split[1], "staff_id": 8}])
    receipts = (old, reversed_old, later) if mode != "active" else (old, later)
    cursor = Mock()
    cursor.fetchone.side_effect = [None, {"resulting_scheduling_version": 4} if mode != "no_leave" else None]
    cursor.fetchall.side_effect = [receipts, ()]
    result = _load_formal_receipts(cursor, "CASE-1", None, "")
    assert result == ((later,) if mode == "complete" else receipts)
    assert cursor.fetchall.call_count == 2
    # Historical records remain intact; only the active replay basis changes.
    assert len(receipts) == (2 if mode == "active" else 3)


@pytest.mark.parametrize("operation", ("cross_merge", "cross_split"))
def test_fresh_ordered_step5_rejects_plan_boundary_changes(operation):
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _adjustment_nominal_hours

    dates = tuple(date(2027, 7, day) for day in (1, 3, 5, 7))
    daily_hours = 4 if operation == "cross_merge" else 8
    quotas = (ServiceDayQuota(2, daily_hours), ServiceDayQuota(2, daily_hours))
    days = tuple(ServiceDay(day, 3, None) for day in dates)
    facts = ServiceDateAdjustmentFacts("SYNTH-BOUNDARY", 1, 2, 3, None, Decimal(daily_hours),
        days, ((3, "Synthetic"),), (), 4, (), service_day_quotas=quotas,
        nominal_hours_by_date=_adjustment_nominal_hours(days, (), quotas))
    repository = Mock()
    repository.load.return_value = facts
    workflow = ServiceDateAdjustmentWorkflow(repository, Mock())
    if operation == "cross_merge":
        intent = ServiceDateAdjustmentIntent((dates[1], dates[2]), (AdjustmentTarget(dates[1], 3),))
        code = "service_date_adjustment_cross_plan_merge_not_allowed"
    else:
        intent = ServiceDateAdjustmentIntent((dates[1],),
            (AdjustmentTarget(dates[1], 3), AdjustmentTarget(date(2027, 7, 8), 3)))
        code = "service_date_adjustment_plan_boundary_shift_not_allowed"
    with pytest.raises(ValueError, match=code):
        workflow.preview(facts.case_no, intent)
    repository.validate_availability.assert_not_called()
    repository.save.assert_not_called()


def test_ordered_step5_same_plan_cross_staff_merge_and_restore_preserves_original_owners():
    from dataclasses import replace
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _adjustment_quota_maps

    dates = tuple(date(2027, 7, day) for day in (1, 3, 5, 7))
    quotas = (ServiceDayQuota(2, 4), ServiceDayQuota(2, 4))
    days = tuple(ServiceDay(day, staff, None) for day, staff in zip(dates, (3, 7, 7, 7), strict=True))
    nominal, indices = _adjustment_quota_maps(days, (), quotas)
    facts = ServiceDateAdjustmentFacts("SYNTH-BOUNDARY", 1, 2, 3, None, Decimal(4),
        days, ((3, "Synthetic A"), (7, "Synthetic B")), (), 4, (), service_day_quotas=quotas,
        nominal_hours_by_date=nominal, plan_indices_by_date=indices)
    repository = Mock()
    repository.load.return_value = facts
    workflow = ServiceDateAdjustmentWorkflow(repository, Mock())
    merged = workflow.preview(facts.case_no,
        ServiceDateAdjustmentIntent(dates[:2], (AdjustmentTarget(dates[0], 7),))).change
    assert merged.total_hours == 16
    assert merged.inserted == (ServiceDay(dates[0], 7, 8),)
    receipt = _holiday_mapping_receipt(1, merged.removed, merged.inserted)
    nominal, indices = _adjustment_quota_maps(merged.days, (receipt,), quotas)
    assert dict(indices) == {dates[0]: (0,), dates[2]: (1,), dates[3]: (1,)}
    repository.load.return_value = replace(facts, days=merged.days, nominal_hours_by_date=nominal,
        plan_indices_by_date=indices, pairs=(ServiceDateAdjustmentPair(1, merged),))
    restored = workflow.preview(facts.case_no,
        ServiceDateAdjustmentIntent((dates[0],), (), reverse_receipt_id=1)).change
    assert restored.total_hours == 16
    assert restored.days == days
    reverse_receipt = _holiday_mapping_receipt(2, restored.removed, restored.inserted, reverse_id=1)
    assert dict(_adjustment_quota_maps(restored.days, (receipt, reverse_receipt), quotas)[1]) == {
        dates[0]: (0,), dates[1]: (0,), dates[2]: (1,), dates[3]: (1,),
    }


def test_ordered_step5_historical_cross_plan_pair_remains_readable_and_reversible():
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _adjustment_quota_maps
    from api.routes.service_date_confirmation import _adjustment_query_payload

    dates = tuple(date(2027, 7, day) for day in (1, 3, 5, 7))
    quotas = (ServiceDayQuota(2, 4), ServiceDayQuota(2, 4))
    original = tuple(ServiceDay(day, 3, None) for day in dates)
    # Construct the same receipt an older version could already persist.
    legacy = plan_service_date_adjustment(original, Decimal(4), dates[1:3],
                                            (AdjustmentTarget(dates[1], 3),))
    receipt = _holiday_mapping_receipt(1, legacy.removed, legacy.inserted)
    nominal, indices = _adjustment_quota_maps(legacy.days, (receipt,), quotas)
    assert dict(indices)[dates[1]] == (0, 1)
    facts = ServiceDateAdjustmentFacts("SYNTH-BOUNDARY", 1, 2, 3, None, Decimal(4),
        legacy.days, ((3, "Synthetic"),), (ServiceDateAdjustmentPair(1, legacy),), 4, (),
        service_day_quotas=quotas, nominal_hours_by_date=nominal, plan_indices_by_date=indices)
    assert _adjustment_query_payload(facts)["total_hours"] == 16
    repository = Mock()
    repository.load.return_value = facts
    workflow = ServiceDateAdjustmentWorkflow(repository, Mock())
    with pytest.raises(ValueError, match="service_date_adjustment_plan_boundary_shift_not_allowed"):
        workflow.preview(facts.case_no, ServiceDateAdjustmentIntent((dates[1],),
            (AdjustmentTarget(dates[1], 3), AdjustmentTarget(dates[2], 3))))
    restored = workflow.preview(facts.case_no,
        ServiceDateAdjustmentIntent((dates[1],), (), reverse_receipt_id=1)).change
    assert restored.days == original


def test_ordered_step5_provenance_does_not_reassign_split_half_by_current_day_position():
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _adjustment_quota_maps

    dates = tuple(date(2027, 7, day) for day in (1, 3, 5, 7))
    quotas = (ServiceDayQuota(2, 8), ServiceDayQuota(2, 8))
    original = tuple(ServiceDay(day, 3, None) for day in dates)
    # Earlier version allowed crossing insertion: preserved source identity
    # is plan 0 even when chronological position is in plan 1.
    legacy = plan_service_date_adjustment(original, Decimal(8), (dates[1],),
        (AdjustmentTarget(dates[1], 3), AdjustmentTarget(date(2027, 7, 8), 3)))
    receipt = _holiday_mapping_receipt(1, legacy.removed, legacy.inserted)
    nominal, indices = _adjustment_quota_maps(legacy.days, (receipt,), quotas)
    assert dict(indices)[date(2027, 7, 8)] == (0,)
    assert dict(indices)[dates[2]] == (1,)
    facts = ServiceDateAdjustmentFacts("SYNTH-BOUNDARY", 1, 2, 3, None, Decimal(8),
        legacy.days, ((3, "Synthetic"),), (ServiceDateAdjustmentPair(1, legacy),), 4, (),
        service_day_quotas=quotas, nominal_hours_by_date=nominal, plan_indices_by_date=indices)
    repository = Mock()
    repository.load.return_value = facts
    workflow = ServiceDateAdjustmentWorkflow(repository, Mock())
    restored = workflow.preview(facts.case_no,
        ServiceDateAdjustmentIntent((date(2027, 7, 8),), (), reverse_receipt_id=1)).change
    assert restored.days == original and restored.total_hours == 32


def test_ordered_step5_shortening_requires_verified_financial_prefix_to_split():
    from dataclasses import replace
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.service_date_adjustment_repository import _adjustment_quota_maps

    dates = tuple(date(2027, 7, day) for day in (1, 3, 5))
    quotas = (ServiceDayQuota(2, 13), ServiceDayQuota(2, 8))
    days = tuple(ServiceDay(day, 3, None) for day in dates)
    nominal, indices = _adjustment_quota_maps(days, (), quotas, confirmed_shortening=True)
    facts = ServiceDateAdjustmentFacts("SYNTH-SHORTENED", 1, 2, 3, 9, Decimal(13),
        days, ((3, "Synthetic"),), (), 3, (), service_day_quotas=quotas,
        nominal_hours_by_date=nominal, plan_indices_by_date=indices, confirmed_shortening=True)
    repository = Mock()
    repository.load.return_value = facts
    workflow = ServiceDateAdjustmentWorkflow(repository, Mock())
    intent = ServiceDateAdjustmentIntent((dates[-1],),
        (AdjustmentTarget(dates[-1], 3), AdjustmentTarget(date(2027, 7, 6), 3)))
    preview = workflow.preview(facts.case_no, intent)
    assert preview.change.total_hours == 34 and len(preview.change.days) == 4
    repository.load.return_value = replace(facts, confirmed_shortening=False)
    with pytest.raises(ValueError, match="service_date_adjustment_plan_boundary_shift_not_allowed"):
        workflow.preview(facts.case_no, intent)
