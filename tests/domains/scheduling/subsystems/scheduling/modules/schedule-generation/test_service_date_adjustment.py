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
    from infrastructure.mysql.service_date_adjustment_repository import resolve_holiday_priced_rows
    first, second, target = date(2026, 11, 9), date(2026, 11, 12), date(2026, 11, 10)
    originals = (ServiceDay(first, 3, None), ServiceDay(second, 7, None))
    merged = (ServiceDay(target, 3, 8),)
    rows = resolve_holiday_priced_rows(
        ({"assignment_id": 101, "work_date": first}, {"assignment_id": 202, "work_date": second}),
        ({"assignment_id": 101, "staff_id": 3, "work_date": first, "service_hours_override": None},
         {"assignment_id": 202, "staff_id": 7, "work_date": second, "service_hours_override": None}),
        {101: 3, 202: 7},
        (_holiday_mapping_receipt(1, originals, merged), _holiday_mapping_receipt(2, merged, originals, 1)),
        Decimal(4), frozenset((target,)),
    )
    assert [row["holiday_hours"] for row in rows] == [0, 0]


def test_holiday_mapping_rejects_missing_per_source_split_instead_of_guessing():
    from infrastructure.mysql.service_date_adjustment_repository import resolve_holiday_priced_rows, HolidayServiceAttributionError
    first, second, merged, left, right = (date(2026, 11, value) for value in range(1, 6))
    receipt = _holiday_mapping_receipt(1,
        (ServiceDay(first, 3, None), ServiceDay(second, 7, None)), (ServiceDay(merged, 3, 8),))
    split = _holiday_mapping_receipt(2, (ServiceDay(merged, 3, 8),),
        (ServiceDay(left, 3, 4), ServiceDay(right, 7, 4)))
    with pytest.raises(HolidayServiceAttributionError) as failure:
        resolve_holiday_priced_rows(
            ({"assignment_id": 101, "work_date": first}, {"assignment_id": 202, "work_date": second}),
            ({"assignment_id": 101, "staff_id": 3, "work_date": left, "service_hours_override": 4},
             {"assignment_id": 202, "staff_id": 7, "work_date": right, "service_hours_override": 4}),
            {101: 3, 202: 7}, (receipt, split), Decimal(4), frozenset((left,)),
        )
    assert failure.value.code == "holiday_service_attribution_ambiguous"
    assert failure.value.missing_mapping == ("per_financial_source_to_target_hour_mapping",)


class FormalReceiptBatchConnection:
    def __init__(self, rows=(), error=None):
        self.rows = rows
        self.error = error
        self.calls = []
        self.cursor_count = 0

    def cursor(self):
        self.cursor_count += 1
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))
        assert sql.lstrip().upper().startswith(("SELECT", "WITH"))
        assert "FOR UPDATE" not in sql.upper()
        if self.error is not None:
            raise self.error

    def fetchall(self):
        return self.rows

    def commit(self):
        raise AssertionError("a receipt source must not commit")

    def rollback(self):
        raise AssertionError("a receipt source must not own rollback")


def formal_receipt_batch_row(receipt_id=None, *, requested="CASE-A", canonical="CASE-A",
                             scheduling=9, confirmed=8, confirmation_scheduling=9,
                             barrier=6, planned=False, reverse=None, removed=None,
                             inserted=None, receipt_scheduling=9, receipt_confirmed=None,
                             command_count=0, payload_valid=1):
    return {
        "requested_case_no": requested, "case_no": canonical,
        "aggregate_version": scheduling,
        "current_confirmed_version": confirmed,
        "current_confirmation_scheduling_version": confirmation_scheduling,
        "reset_scheduling_version": barrier,
        "command_history_count": command_count,
        "receipt_id": receipt_id, "reverse_receipt_id": reverse,
        "receipt_is_planned": int(planned), "receipt_payload_valid": payload_valid,
        "receipt_snapshot": {
            "scheduling_version": receipt_scheduling,
            "confirmed_version": receipt_confirmed,
            "removed": [formal_receipt_snapshot_day(date(2026, 11, 1), 3, 4),
                        formal_receipt_snapshot_day(date(2026, 11, 2), 7, 4)] if removed is None else removed,
            "inserted": [formal_receipt_snapshot_day(date(2026, 11, 3), 7, 8)] if inserted is None else inserted,
        },
    }


def formal_receipt_snapshot_day(day, staff, hours):
    return {"service_date": day.isoformat(), "staff_id": staff, "hours_override": hours}


def legacy_formal_receipt_ids(rows, confirmation_versions):
    first = rows[0]
    legacy = tuple({"id": row["receipt_id"], "reverse_receipt_id": row["reverse_receipt_id"],
                    "result_snapshot": row["receipt_snapshot"]} for row in rows
                   if row["receipt_id"] is not None)
    cursor = Mock()
    barrier = first["reset_scheduling_version"]
    cursor.fetchone.return_value = None if barrier is None else {"resulting_scheduling_version": barrier}
    cursor.fetchall.side_effect = [legacy, confirmation_versions]
    current = None if first["current_confirmed_version"] is None else {
        "version": first["current_confirmed_version"],
        "scheduling_version": first["current_confirmation_scheduling_version"],
    }
    return tuple(row["id"] for row in _load_formal_receipts(cursor, first["case_no"], current, ""))


def test_formal_receipt_batch_preserves_reset_and_current_planned_chain(monkeypatch):
    import json
    from infrastructure.mysql import service_date_adjustment_repository as repository

    rows = [
        formal_receipt_batch_row(1, planned=True, receipt_scheduling=0, receipt_confirmed=2),
        formal_receipt_batch_row(2, receipt_scheduling=5, receipt_confirmed=3),
        formal_receipt_batch_row(3, receipt_scheduling=6, receipt_confirmed=4),
        formal_receipt_batch_row(4, receipt_scheduling=7, receipt_confirmed=4),
        formal_receipt_batch_row(5, planned=True, receipt_scheduling=9, receipt_confirmed=4),
        formal_receipt_batch_row(6, planned=True, receipt_scheduling=9, receipt_confirmed=7),
        formal_receipt_batch_row(7, planned=True, receipt_scheduling=9, receipt_confirmed=8),
    ]
    confirmations = [
        {"version": 2, "scheduling_version": 0},
        {"version": 3, "scheduling_version": 3},
        {"version": 4, "scheduling_version": 9},
        {"version": 7, "scheduling_version": 9},
        {"version": 8, "scheduling_version": 9},
    ]
    expected = legacy_formal_receipt_ids(rows, confirmations)
    assert expected == (4, 6, 7)
    rows[3] = dict(rows[3], receipt_snapshot=json.dumps(rows[3]["receipt_snapshot"]))
    monkeypatch.setattr(repository, "_load_formal_receipts", Mock(side_effect=AssertionError("per-case SQL")))
    monkeypatch.setattr(repository, "_load_receipts", Mock(side_effect=AssertionError("per-case SQL")))
    connection = FormalReceiptBatchConnection(rows)

    result = repository.query_formal_service_date_adjustment_receipts_batch(connection, ("CASE-A",))

    source = result["CASE-A"]
    assert source.case_no == "CASE-A"
    assert source.scheduling_version == 9
    assert source.confirmed_version == 8
    assert source.current_confirmation_scheduling_version == 9
    assert source.reset_scheduling_version == 6
    assert source.missing_reasons == ()
    assert tuple(receipt.receipt_id for receipt in source.receipts) == expected
    assert len(connection.calls) == connection.cursor_count == 1


def test_formal_receipt_batch_retains_exact_source_people_dates_and_reverse_identity():
    from infrastructure.mysql.service_date_adjustment_repository import query_formal_service_date_adjustment_receipts_batch

    first, second, merged = date(2026, 11, 9), date(2026, 12, 12), date(2027, 1, 10)
    original = [formal_receipt_snapshot_day(first, 3, None), formal_receipt_snapshot_day(second, 7, 4)]
    target = [formal_receipt_snapshot_day(merged, 7, 8)]
    rows = [
        formal_receipt_batch_row(11, removed=original, inserted=target),
        formal_receipt_batch_row(12, reverse=11, removed=target, inserted=original),
        formal_receipt_batch_row(21, requested="CASE-B", canonical="CASE-B", reverse=11,
                                 removed=target, inserted=original),
    ]
    result = query_formal_service_date_adjustment_receipts_batch(FormalReceiptBatchConnection(rows),
                                                               ("CASE-A", "CASE-B"))

    merged_receipt, restored = result["CASE-A"].receipts
    assert merged_receipt.removed == (ServiceDay(first, 3, None), ServiceDay(second, 7, 4))
    assert merged_receipt.inserted == (ServiceDay(merged, 7, 8),)
    assert restored.reverse_receipt_id == 11
    assert restored.removed == merged_receipt.inserted
    assert restored.inserted == merged_receipt.removed
    assert tuple(receipt.receipt_id for receipt in result["CASE-B"].receipts) == (21,)
    assert result["CASE-B"].receipts[0].reverse_receipt_id == 11
    assert restored.scheduling_version == 9
    assert restored.confirmed_version is None


@pytest.mark.parametrize("barrier", [None, 6])
def test_formal_receipt_batch_matches_single_case_without_current_confirmation(barrier):
    from infrastructure.mysql.service_date_adjustment_repository import query_formal_service_date_adjustment_receipts_batch

    rows = [
        formal_receipt_batch_row(1, confirmed=None, confirmation_scheduling=None, barrier=barrier,
                                 receipt_scheduling=4, receipt_confirmed=1, planned=True),
        formal_receipt_batch_row(2, confirmed=None, confirmation_scheduling=None, barrier=barrier,
                                 receipt_scheduling=7, receipt_confirmed=None),
    ]
    expected = legacy_formal_receipt_ids(rows, [{"version": 1, "scheduling_version": 4}])
    assert expected == (2,)
    source = query_formal_service_date_adjustment_receipts_batch(FormalReceiptBatchConnection(rows),
                                                               ("CASE-A",))["CASE-A"]
    assert tuple(receipt.receipt_id for receipt in source.receipts) == expected
    assert source.confirmed_version is None


def test_formal_receipt_batch_bounds_aliases_missing_and_unadjusted_cases():
    from infrastructure.mysql.service_date_adjustment_repository import query_formal_service_date_adjustment_receipts_batch

    empty = FormalReceiptBatchConnection()
    assert query_formal_service_date_adjustment_receipts_batch(empty, ()) == {}
    assert empty.calls == [] and empty.cursor_count == 0
    cases = tuple(f"CASE-{number}" for number in range(98)) + ("case-a", "CASE-A")
    rows = [formal_receipt_batch_row(requested=alias) for alias in ("case-a", "CASE-A")]
    connection = FormalReceiptBatchConnection(rows)
    result = query_formal_service_date_adjustment_receipts_batch(connection, cases)
    assert tuple(result) == cases
    assert len(connection.calls) == 1
    assert result["CASE-0"] is None
    for alias in ("case-a", "CASE-A"):
        assert result[alias].case_no == "CASE-A"
        assert result[alias].receipts == ()
        assert result[alias].missing_reasons == ()
    with pytest.raises(ValueError, match="batch_too_large"):
        query_formal_service_date_adjustment_receipts_batch(empty, ("CASE-A",) * 101)
    assert empty.calls == []


@pytest.mark.parametrize("count,expected_reason", [(1000, None), (1001, "receipt_history_limit")])
def test_formal_receipt_batch_never_exposes_a_partial_receipt_chain(count, expected_reason):
    from infrastructure.mysql.service_date_adjustment_repository import query_formal_service_date_adjustment_receipts_batch

    connection = FormalReceiptBatchConnection([formal_receipt_batch_row(number) for number in range(1, count + 1)])
    source = query_formal_service_date_adjustment_receipts_batch(connection, ("CASE-A",))["CASE-A"]
    assert len(connection.calls) == 1
    if expected_reason is None:
        assert len(source.receipts) == count and source.missing_reasons == ()
    else:
        assert source.receipts == ()
        assert expected_reason in source.missing_reasons


def test_formal_receipt_batch_reset_limit_is_unknown_and_database_error_is_preserved():
    from infrastructure.mysql.service_date_adjustment_repository import query_formal_service_date_adjustment_receipts_batch

    source = query_formal_service_date_adjustment_receipts_batch(
        FormalReceiptBatchConnection([formal_receipt_batch_row(1, command_count=1001)]), ("CASE-A",))["CASE-A"]
    assert source.receipts == () and "reset_history_limit" in source.missing_reasons
    failure = RuntimeError("database unavailable")
    with pytest.raises(RuntimeError) as error:
        query_formal_service_date_adjustment_receipts_batch(FormalReceiptBatchConnection(error=failure), ("CASE-A",))
    assert error.value is failure


@pytest.mark.parametrize("kind", ["limit", "malformed_json", "not_object", "not_array", "three_days", "bad_date", "boolean_staff", "bad_override"])
def test_formal_receipt_batch_invalid_payload_leaves_the_whole_case_unknown(kind):
    from infrastructure.mysql.service_date_adjustment_repository import query_formal_service_date_adjustment_receipts_batch

    valid = formal_receipt_batch_row(1)
    invalid = formal_receipt_batch_row(2)
    expected_reason = "receipt_payload_invalid"
    if kind == "limit":
        invalid["receipt_payload_valid"] = 0
        expected_reason = "receipt_payload_limit"
    elif kind == "malformed_json":
        invalid["receipt_snapshot"] = "{"
    elif kind == "not_object":
        invalid["receipt_snapshot"] = []
    elif kind == "not_array":
        invalid["receipt_snapshot"]["removed"] = {}
    elif kind == "three_days":
        invalid["receipt_snapshot"]["inserted"] *= 3
    elif kind == "bad_date":
        invalid["receipt_snapshot"]["removed"][0]["service_date"] = "not-a-date"
    elif kind == "boolean_staff":
        invalid["receipt_snapshot"]["removed"][0]["staff_id"] = True
    else:
        invalid["receipt_snapshot"]["removed"][0]["hours_override"] = 6
    result = query_formal_service_date_adjustment_receipts_batch(
        FormalReceiptBatchConnection((valid, invalid, formal_receipt_batch_row(3, requested="CASE-B", canonical="CASE-B"))),
        ("CASE-A", "CASE-B"),
    )
    assert result["CASE-A"].receipts == ()
    assert result["CASE-A"].missing_reasons == (expected_reason,)
    assert tuple(receipt.receipt_id for receipt in result["CASE-B"].receipts) == (3,)
    assert result["CASE-B"].missing_reasons == ()


@pytest.mark.parametrize("invalid", [None, 7, "", "   ", "A" * 51])
def test_formal_receipt_batch_rejects_invalid_case_identity_before_query(invalid):
    from infrastructure.mysql.service_date_adjustment_repository import query_formal_service_date_adjustment_receipts_batch

    connection = FormalReceiptBatchConnection()
    with pytest.raises(ValueError, match="invalid_case_no"):
        query_formal_service_date_adjustment_receipts_batch(connection, (invalid,))
    assert connection.calls == [] and connection.cursor_count == 0


def test_formal_receipt_batch_preserves_nullable_planned_source_staff():
    from infrastructure.mysql.service_date_adjustment_repository import query_formal_service_date_adjustment_receipts_batch

    removed = [formal_receipt_snapshot_day(date(2026, 11, 1), None, None)]
    rows = [formal_receipt_batch_row(3, planned=True, receipt_scheduling=9, receipt_confirmed=8, removed=removed)]
    expected = legacy_formal_receipt_ids(rows, [{"version": 8, "scheduling_version": 9}])
    source = query_formal_service_date_adjustment_receipts_batch(FormalReceiptBatchConnection(rows), ("CASE-A",))["CASE-A"]
    assert tuple(receipt.receipt_id for receipt in source.receipts) == expected == (3,)
    assert source.receipts[0].removed == (ServiceDay(date(2026, 11, 1), None, None),)
    assert source.missing_reasons == ()
