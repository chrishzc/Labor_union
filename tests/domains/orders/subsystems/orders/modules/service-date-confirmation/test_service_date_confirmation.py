"""
File: test_service_date_confirmation.py
Description: 驗證服務日期確認 Candidate、歷史 tombstone 日期-only 與可選日期邊界。
"""

from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.routes import service_date_confirmation as routes


from domains.orders.lifecycle import (
    OrderLifecycleRootFacts,
    OrderLifecycleStatus,
    build_historical_restart_arrangement_lifecycle_impact,
)
from domains.orders.terms import OrderAggregateFacts, OrderTerms, ServiceTimeTerms
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.money import MoneyNTD
from domains.orders.service_date_confirmation import (
    ConfirmedServiceDateCandidate,
    group_service_dates_by_calendar_week,
)
from infrastructure.mysql.service_date_confirmation_repository import (
    MySqlServiceDateConfirmationRepository,
)
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from infrastructure.mysql.payroll_terms_writer import (
    load_historical_restart_arrangement_rates,
)
from shared_kernel.fingerprints import PreviewFingerprint
from subsystems.orders.actual_start_workflow import ActualStartQueryFacts, ActualStartWorkflow
from subsystems.orders.historical_restart_arrangement import (
    ArrangementSegmentIntent,
    HistoricalRestartArrangementReceipt,
    HistoricalRestartArrangementLifecycleFacts,
    HistoricalRestartArrangementWorkflow,
    _arrangement_candidate,
)
from subsystems.orders.service_date_confirmation_workflow import (
    RestartSchedulingAssignmentFacts,
    ServiceDateConfirmationFacts,
    ServiceDateConfirmationReceipt,
    ServiceDateConfirmationWorkflow,
    _candidate,
)
from subsystems.orders.terms_workflow import LifecycleImpactPersistenceCommand
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
class _UnitOfWork:
    committed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def commit(self):
        self.committed = True


class _RestartRepository:
    def __init__(self, facts):
        self.facts = facts
        self.commands = []
        self.replay_receipt = None

    def load(self, _case_no, *, lock=False):
        return self.facts

    def replay(self, _key, _fingerprint, *, actor, reason, for_update=False):
        return self.replay_receipt

    def save(self, candidate, **_kwargs):
        self.saved_receipt = ServiceDateConfirmationReceipt(
            candidate.case_no, 1, candidate.order_version,
            candidate.scheduling_version, candidate.service_dates,
            candidate.fingerprint,
        )
        self.replay_receipt = self.saved_receipt
        return self.saved_receipt


class _SnapshotInvalidation:
    def __init__(self):
        self.case_nos = []

    def invalidate_current_snapshot(self, case_no):
        self.case_nos.append(case_no)

    def lock_waiting_deposit_staff(self, case_no):
        return ()

    def reserve_waiting_deposit(self, case_no, actor, locked_staff_ids):
        pass


@pytest.mark.parametrize('conflict', [False, True])
def test_saved_dates_automatically_reserve_under_the_same_outer_commit(conflict):
    selected = (date(2026, 9, 3), date(2026, 9, 4))
    facts = ServiceDateConfirmationFacts('AUTO-LOCK', 3, 7, 2, (), selected, None, ())
    repository = _RestartRepository(facts)
    unit = _UnitOfWork()
    events = []

    class Scheduling(_SnapshotInvalidation):
        def lock_waiting_deposit_staff(self, case_no):
            events.append('mutex')
            assert not hasattr(repository, 'saved_receipt')
            return (99,)
        def reserve_waiting_deposit(self, case_no, actor, locked_staff_ids):
            events.append('reserve')
            assert repository.saved_receipt.case_no == case_no
            assert actor == 'admin' and locked_staff_ids == (99,) and not unit.committed
            if conflict:
                raise ValueError('automatic_waiting_deposit_occupancy_conflict')

    workflow = ServiceDateConfirmationWorkflow(repository, lambda: unit, Scheduling())
    preview = workflow.preview(facts.case_no, selected)
    assert events == []
    def apply():
        return workflow.apply(facts.case_no, selected, expected_order_version=3,
            expected_scheduling_version=7, preview_fingerprint=preview.candidate.fingerprint.value,
            actor='admin', reason='日期與配對確認', idempotency_key='auto-lock-dates')
    if conflict:
        with pytest.raises(ValueError, match='occupancy_conflict'): apply()
    else:
        apply()
        assert apply() == repository.saved_receipt
    assert events == ['mutex', 'reserve']
    assert unit.committed is not conflict


class _EmptyRestartCursor:
    def __init__(self):
        self.statements = []

    def execute(self, statement, parameters):
        self.statements.append((statement, parameters))

    @staticmethod
    def fetchone():
        return None


class _EvidenceOnlyRestartCursor:
    def __init__(self):
        self.statements = []

    def execute(self, statement, parameters):
        self.statements.append((statement, parameters))

    def fetchone(self):
        return {"generation_number": 4}

    def fetchall(self):
        return ({
            "assignment_id": None,
            "staff_id": 12,
            "caregiver_ordinal": 1,
            "staff_name": "王月嫂",
            "service_day_count": 0,
        },)


def test_service_dates_must_match_the_contracted_day_count():
    with pytest.raises(ValueError, match="service date count"):
        ConfirmedServiceDateCandidate(
            "CASE-68",
            1,
            1,
            (date(2026, 8, 2),),
            2,
        )


def test_service_date_week_grouping_starts_on_sunday():
    weeks = group_service_dates_by_calendar_week(
        (date(2026, 8, 8), date(2026, 8, 9), date(2026, 8, 10))
    )

    assert weeks == (
        {
            "week_number": 1,
            "period_start": "2026-08-02",
            "period_end": "2026-08-08",
            "service_dates": ["2026-08-08"],
            "service_day_count": 1,
        },
        {
            "week_number": 2,
            "period_start": "2026-08-09",
            "period_end": "2026-08-15",
            "service_dates": ["2026-08-09", "2026-08-10"],
            "service_day_count": 2,
        },
    )


def test_service_date_must_be_in_the_server_selectable_range():
    facts = ServiceDateConfirmationFacts(
        "CASE-68", 1, 1, 2, (), (date(2026, 8, 1), date(2026, 8, 2)), None, ()
    )

    with pytest.raises(ValueError, match="outside_selectable_range"):
        _candidate(facts, (date(2026, 8, 1), date(2026, 8, 3)))


@pytest.mark.parametrize(
    ("actual_start_date", "expected_start"),
    (
        (date(2026, 9, 15), date(2026, 9, 15)),
        (date(2026, 9, 20), date(2026, 9, 20)),
        (date(2026, 9, 25), date(2026, 9, 25)),
        (None, date(2026, 9, 20)),
    ),
)
def test_selectable_dates_use_confirmed_actual_start_as_the_only_available_basis(
    actual_start_date, expected_start
):
    selectable = MySqlServiceDateConfirmationRepository._selectable_dates(
        {
            "start_date": date(2026, 9, 20),
            "actual_start_date": actual_start_date,
            "service_days": 10,
        }
    )

    assert selectable[0] == expected_start
    assert len(selectable) == 100
    assert selectable[-1] == expected_start + timedelta(days=99)


def test_selectable_range_covers_twenty_services_with_six_weekdays_off():
    start = date(2026, 11, 2)
    selectable = MySqlServiceDateConfirmationRepository._selectable_dates({
        "start_date": start, "actual_start_date": None, "service_days": 20,
    })
    one_service_per_week = tuple(start + timedelta(days=7 * week) for week in range(20))
    assert set(one_service_per_week) <= set(selectable)


def test_selectable_range_exposes_the_first_ten_consecutive_dates_from_actual_start():
    selectable = MySqlServiceDateConfirmationRepository._selectable_dates(
        {
            "start_date": date(2026, 9, 20),
            "actual_start_date": date(2026, 9, 28),
            "service_days": 10,
        }
    )

    assert selectable[:10] == tuple(
        date(2026, 9, day) if day <= 30 else date(2026, 10, day - 30)
        for day in range(28, 38)
    )


def test_evidence_only_historical_binding_remains_query_evidence():
    cursor = _EvidenceOnlyRestartCursor()
    generation, assignments = MySqlServiceDateConfirmationRepository._restart_scheduling_source(
        cursor, "HIST-EVIDENCE-ONLY", 2
    )
    assert "evidence.assignment_id IS NOT NULL" not in cursor.statements[1][0]
    assert generation == 4
    assert assignments[0].staff_name == "王月嫂"
    assert assignments[0].source_assignment_id is None
    assert assignments[0].staff_id == 12


def test_restart_apply_persists_confirmed_dates_without_schedule():
    facts = ServiceDateConfirmationFacts(
        "HIST-70", 3, 7, 2, (),
        (date(2026, 9, 3), date(2026, 9, 4)), None, (), 4,
        (RestartSchedulingAssignmentFacts(91, 12, 1, 0),),
    )
    repository = _RestartRepository(facts)
    invalidation = _SnapshotInvalidation()
    unit = _UnitOfWork()
    workflow = ServiceDateConfirmationWorkflow(repository, lambda: unit, invalidation)
    selected = (date(2026, 9, 3), date(2026, 9, 4))
    preview = workflow.preview(facts.case_no, selected)

    receipt = workflow.apply(
        facts.case_no,
        selected,
        expected_order_version=3,
        expected_scheduling_version=7,
        preview_fingerprint=preview.candidate.fingerprint.value,
        actor="admin",
        reason="人工確認真實服務日期",
        idempotency_key="restart-dates-70",
    )

    assert receipt.scheduling_version == 7
    assert repository.commands == []
    assert invalidation.case_nos == ["HIST-70"]
    assert unit.committed is True


def test_restart_apply_replay_keeps_scheduling_version():
    facts = ServiceDateConfirmationFacts(
        "HIST-71", 3, 7, 2, (),
        (date(2026, 9, 3), date(2026, 9, 4)), None, (), 4,
        (RestartSchedulingAssignmentFacts(91, 12, 1, 0),),
    )
    repository = _RestartRepository(facts)
    invalidation = _SnapshotInvalidation()
    workflow = ServiceDateConfirmationWorkflow(
        repository, _UnitOfWork, invalidation
    )
    selected = (date(2026, 9, 3), date(2026, 9, 4))
    preview = workflow.preview(facts.case_no, selected)
    arguments = dict(
        expected_order_version=3,
        expected_scheduling_version=7,
        preview_fingerprint=preview.candidate.fingerprint.value,
        actor="admin",
        reason="人工確認真實服務日期",
        idempotency_key="restart-dates-71",
    )

    first = workflow.apply(facts.case_no, selected, **arguments)
    replay = workflow.apply(facts.case_no, selected, **arguments)

    assert replay == first
    assert replay.scheduling_version == 7
    assert repository.commands == []
    assert invalidation.case_nos == ["HIST-71"]


def _pending_arrangement_facts():
    return ServiceDateConfirmationFacts(
        "HIST-ARRANGE", 3, 7, 4, (),
        tuple(date(2026, 9, day) for day in range(6, 13)),
        2,
        (date(2026, 9, 8), date(2026, 9, 9),
         date(2026, 9, 10), date(2026, 9, 11)),
        4,
        (
            RestartSchedulingAssignmentFacts(None, 12, 1, 0, "王月嫂"),
            RestartSchedulingAssignmentFacts(92, 13, 2, 0, "李月嫂"),
        ),
        8.0,
    )


def test_historical_arrangement_requires_explicit_contiguous_multi_staff_ownership():
    facts = _pending_arrangement_facts()
    with pytest.raises(ValueError, match="confirmed_dates_stale"):
        _arrangement_candidate(
            replace(facts, current_confirmed_order_version=2),
            (ArrangementSegmentIntent(12, facts.current_dates[:2]),
             ArrangementSegmentIntent(13, facts.current_dates[2:])),
        )
    with pytest.raises(ValueError, match="staff_allocation_required"):
        _arrangement_candidate(facts, (
            ArrangementSegmentIntent(12, facts.current_dates),
        ))
    with pytest.raises(ValueError, match="date_ownership_mismatch"):
        _arrangement_candidate(facts, (
            ArrangementSegmentIntent(12, (facts.current_dates[0], facts.current_dates[2])),
            ArrangementSegmentIntent(13, (facts.current_dates[1], facts.current_dates[3])),
        ))

    candidate = _arrangement_candidate(facts, (
        ArrangementSegmentIntent(13, facts.current_dates[:2]),
        ArrangementSegmentIntent(12, facts.current_dates[2:]),
    ))
    assert candidate.generation_number == 5
    assert candidate.expected_aggregate_version == 7
    assert [
        (item.staff_id, item.source_assignment_id,
         item.assigned_start_date, item.assigned_end_date,
         item.actual_hours)
        for item in candidate.assignments
    ] == [
        (13, 92, date(2026, 9, 6), date(2026, 9, 9), 16),
        (12, None, date(2026, 9, 10), date(2026, 9, 11), 16),
    ]


def _arrangement_lifecycle_facts(facts, actual_start=date(2026, 9, 6)):
    return HistoricalRestartArrangementLifecycleFacts(
        OrderAggregateFacts(
            facts.case_no, facts.order_version,
            OrderTerms(
                date(2026, 9, 6), facts.contracted_service_days, 8,
                MoneyNTD(0), ServiceTimeTerms(time(9), time(17), 0),
            ),
            False, "一般市民",
        ),
        OrderLifecycleRootFacts(
            facts.case_no, OrderLifecycleStatus.ESTABLISHED, False,
            actual_start, actual_start is not None, False, False, True,
        ),
    )


@pytest.mark.parametrize("fail_lifecycle", [False, True])
def test_save_historical_schedule_commits_start_dates_and_multi_staff_generation_together(fail_lifecycle):
    original = _pending_arrangement_facts()
    initial = replace(original, current_dates=(), current_version=None)
    start = original.selectable_dates[0]
    segments = (
        ArrangementSegmentIntent(12, original.current_dates[:2]),
        ArrangementSegmentIntent(13, original.current_dates[2:]),
    )

    class Repository(_RestartRepository):
        actual_start = None
        schedule_receipt = None
        schedule_fingerprint = None
        commits = 0

        def begin(self):
            self.snapshot = self.facts, self.actual_start, self.replay_receipt, self.schedule_receipt

        def rollback(self):
            self.facts, self.actual_start, self.replay_receipt, self.schedule_receipt = self.snapshot

        def commit(self):
            self.commits += 1

        def load_actual_start_query(self, case_no, *, for_update):
            assert for_update
            return ActualStartQueryFacts(
                case_no, self.actual_start, start, False, self.facts.order_version,
                self.facts.scheduling_version, 4, None, None, False, True,
            )

        def save_actual_start_date_only(self, command):
            self.actual_start = command.actual_start_date
            self.facts = replace(self.facts, order_version=command.resulting_order_version)

        def save(self, candidate, **kwargs):
            receipt = super().save(candidate, **kwargs)
            self.facts = replace(
                self.facts, current_dates=receipt.service_dates, current_version=receipt.confirmed_version,
                current_confirmed_order_version=receipt.order_version,
            )
            return receipt

        def load_arrangement_lifecycle(self, _case_no, *, lock):
            return _arrangement_lifecycle_facts(self.facts, self.actual_start)

        def lock_arrangement_staff(self, ids):
            assert ids == (12, 13)

        def validate_arrangement_availability(self, candidate, *, lock):
            assert lock
            assert self.commits == 0
            assert [item.service_dates for item in candidate.assignments] == [
                segment.service_dates for segment in segments
            ]

        def arrangement_rate_fingerprint(self, candidate, *, lock):
            return PreviewFingerprint("a" * 64)

        def replay_arrangement(self, key, fingerprint, *, lock):
            if self.schedule_receipt and self.schedule_fingerprint != fingerprint:
                raise ValueError("historical_arrangement_idempotency_conflict")
            return self.schedule_receipt

        def persist_arrangement(self, command):
            self.schedule_fingerprint = command.command_fingerprint.value
            self.schedule_receipt = HistoricalRestartArrangementReceipt(
                initial.case_no, 8, 5, (101, 102), command.preview_fingerprint,
            )
            return self.schedule_receipt

        def persist_arrangement_lifecycle(self, command):
            assert self.actual_start == start and self.facts.current_dates == original.current_dates
            assert self.commits == 0
            assert command.candidate.actual_end_date == original.current_dates[-1]
            if fail_lifecycle:
                raise ValueError("historical_arrangement_stale_version")
            self.actual_start = command.actual_start_date

    repository = Repository(initial)

    def unit_of_work():
        return MySqlUnitOfWork(repository)

    clock = FixedBusinessClock(datetime(2026, 10, 1, 11, 30, tzinfo=TAIPEI_TIME_ZONE))
    workflow = HistoricalRestartArrangementWorkflow(repository, unit_of_work, clock)
    kwargs = dict(
        actual_start_date=start, expected_order_version=3, expected_scheduling_version=7,
        expected_confirmed_version=None, idempotency_key="save-historical-schedule",
        actor="admin", reason="", correlation_id="save-historical-schedule",
        date_workflow=ServiceDateConfirmationWorkflow(repository, unit_of_work, _SnapshotInvalidation()),
        actual_start_workflow=ActualStartWorkflow(repository, unit_of_work, clock),
        actual_start_repository=repository,
    )
    if fail_lifecycle:
        with pytest.raises(ValueError, match="stale_version"):
            workflow.save_schedule(initial.case_no, segments, **kwargs)
        assert repository.commits == 0
        assert repository.facts == initial
        assert repository.actual_start is None
        assert repository.replay_receipt is None
        assert repository.schedule_receipt is None
    else:
        receipt = workflow.save_schedule(initial.case_no, segments, **kwargs)
        assert receipt == workflow.save_schedule(initial.case_no, segments, **kwargs)
        assert repository.commits == 1
        assert repository.actual_start == date(2026, 9, 8)
        assert repository.facts.current_dates == original.current_dates


@pytest.mark.parametrize(("code", "message"), [
    (
        "historical_arrangement_occupancy_conflict",
        "月嫂檔期衝突，無法儲存班表。請核對月嫂的檔期並調整服務日期。",
    ),
    ("historical_arrangement_stale_version", "版本或預覽已過期，請重新查詢後重試。"),
])
def test_save_historical_schedule_returns_the_conflict_reason(code, message):
    def save(*args, **kwargs):
        raise ValueError(code)

    service_date = date(2026, 10, 1)
    body = routes.HistoricalScheduleSaveBody(
        actual_start_date=service_date,
        expected_order_version=1,
        expected_scheduling_version=1,
        expected_confirmed_version=None,
        segments=[routes.HistoricalArrangementSegmentBody(staff_id=12, service_dates=[service_date])],
    )
    with pytest.raises(HTTPException) as raised:
        routes.save_historical_restart_schedule(
            body, "CASE-1", "schedule-test", "schedule-test", SimpleNamespace(username="admin"), save,
        )

    assert raised.value.status_code == 409
    error = raised.value.detail["error"]
    assert error["category"] == "conflict"
    assert error["code"] == code
    assert error["message"] == message


@pytest.mark.parametrize("adjusted_final_day", [False, True])
def test_historical_arrangement_preview_apply_and_replay_keep_one_generation(adjusted_final_day):
    facts = replace(_pending_arrangement_facts(),
                    restart_assignments=(_pending_arrangement_facts().restart_assignments[0],),
                    contracted_service_days=4)
    segment = ArrangementSegmentIntent(12, facts.current_dates)
    if adjusted_final_day:
        from domains.scheduling.service_date_adjustment import ServiceDay
        adjusted = (ServiceDay(date(2026, 9, 10), 12, None),
                    ServiceDay(date(2026, 9, 11), 12, None),
                    ServiceDay(date(2026, 9, 12), 12, 8),
                    ServiceDay(date(2026, 9, 13), 12, 8))
        facts = replace(facts, first_schedule_basis_dates=facts.current_dates,
                        current_dates=tuple(day.service_date for day in adjusted), first_schedule_adjusted_days=adjusted)

    class Repository:
        def __init__(self):
            self.command = None
            self.receipt = None
            self.locked = ()
            self.lifecycle_commands = []
            self.generation_count = 0

        def load(self, _case_no, *, lock=False):
            return facts

        def load_arrangement_lifecycle(self, _case_no, *, lock):
            return _arrangement_lifecycle_facts(facts)

        def lock_arrangement_staff(self, ids):
            self.locked = ids

        def validate_arrangement_availability(self, candidate, *, lock):
            assert candidate.assignments[0].staff_id == 12

        def arrangement_rate_fingerprint(self, candidate, *, lock):
            return PreviewFingerprint("a" * 64)

        def replay_arrangement(self, key, fingerprint, *, lock):
            return self.receipt

        def persist_arrangement(self, command):
            self.generation_count += 1
            self.command = command
            self.receipt = HistoricalRestartArrangementReceipt(
                facts.case_no, 8, 5, (101,), command.preview_fingerprint,
            )
            return self.receipt

        def persist_arrangement_lifecycle(self, command):
            self.lifecycle_commands.append(command)

    repository = Repository()
    unit = _UnitOfWork()
    clock = FixedBusinessClock(datetime(2026, 10, 1, 11, 30, tzinfo=TAIPEI_TIME_ZONE))
    workflow = HistoricalRestartArrangementWorkflow(repository, lambda: unit, clock)
    preview = workflow.preview(facts.case_no, (segment,))
    kwargs = dict(
        expected_order_version=3,
        expected_scheduling_version=7,
        expected_confirmed_version=2,
        preview_fingerprint=preview.fingerprint.value,
        idempotency_key="hist-arrange-1",
        actor="admin",
        reason="核對既定月嫂與日期",
        correlation_id="hist-arrange-correlation",
    )
    receipt = workflow.apply(facts.case_no, (segment,), **kwargs)
    assert receipt == workflow.apply(facts.case_no, (segment,), **kwargs)
    assert repository.command.command_family == "orders_historical_restart_arrangement"
    assert repository.locked == (12,)
    assert unit.committed
    assert repository.generation_count == 1
    assert len(repository.lifecycle_commands) == 1
    lifecycle = repository.lifecycle_commands[0]
    assert lifecycle.candidate.after_status is OrderLifecycleStatus.IN_SERVICE
    assert lifecycle.candidate.actual_end_date == facts.current_dates[-1]
    if adjusted_final_day:
        assert lifecycle.candidate.completion_instant == datetime(2026, 9, 13, 23, 59, 59, 999999, TAIPEI_TIME_ZONE)
    expected_start = date(2026, 9, 10) if adjusted_final_day else date(2026, 9, 8)
    assert preview.actual_start_date == expected_start
    assert lifecycle.actual_start_date == expected_start
    assert lifecycle.expected_order_version == 3
    assert lifecycle.resulting_order_version == 4
    assert not lifecycle.candidate.service_completion_reached
    assert not lifecycle.candidate.service_data_lock_should_exist
    assert lifecycle.client_settlement_fingerprint is None


@pytest.mark.parametrize("actual_start", [None, date(2026, 9, 6)])
def test_historical_arrangement_does_not_start_unconfirmed_or_future_service(actual_start):
    facts = _pending_arrangement_facts()
    candidate = _arrangement_candidate(facts, (
        ArrangementSegmentIntent(12, facts.current_dates[:2]),
        ArrangementSegmentIntent(13, facts.current_dates[2:]),
    ))
    lifecycle_facts = _arrangement_lifecycle_facts(facts, actual_start)
    impact = build_historical_restart_arrangement_lifecycle_impact(
        lifecycle_facts.lifecycle, lifecycle_facts.order.terms, candidate,
        datetime(2026, 9, 5, 11, 30, tzinfo=TAIPEI_TIME_ZONE),
    )
    assert impact.after_status is OrderLifecycleStatus.ESTABLISHED
    assert impact.actual_end_date == facts.current_dates[-1]
    assert not impact.service_data_lock_should_exist


@pytest.mark.parametrize("root_change", [
    {"historical_precision_restarted": False},
    {"cancellation_effective": True},
    {"service_data_locked": True},
    {"current_status": OrderLifecycleStatus.COMPLETED},
])
def test_historical_arrangement_rejects_non_restart_or_terminal_lifecycle(root_change):
    facts = _pending_arrangement_facts()
    candidate = _arrangement_candidate(facts, (
        ArrangementSegmentIntent(12, facts.current_dates[:2]),
        ArrangementSegmentIntent(13, facts.current_dates[2:]),
    ))
    lifecycle_facts = _arrangement_lifecycle_facts(facts)
    with pytest.raises(ValueError, match="historical_arrangement_lifecycle_blocked"):
        build_historical_restart_arrangement_lifecycle_impact(
            replace(lifecycle_facts.lifecycle, **root_change),
            lifecycle_facts.order.terms, candidate,
            datetime(2026, 10, 1, 11, 30, tzinfo=TAIPEI_TIME_ZONE),
        )


@pytest.mark.parametrize("updated_rows", [1, 0])
@pytest.mark.parametrize("payment_due_date", [None, date(2026, 10, 15)])
def test_arrangement_lifecycle_uses_orders_writer_and_closes_version_conflict(updated_rows, payment_due_date):
    facts = _pending_arrangement_facts()
    candidate = _arrangement_candidate(facts, (
        ArrangementSegmentIntent(12, facts.current_dates[:2]),
        ArrangementSegmentIntent(13, facts.current_dates[2:]),
    ))
    lifecycle_facts = _arrangement_lifecycle_facts(facts)
    impact = build_historical_restart_arrangement_lifecycle_impact(
        lifecycle_facts.lifecycle, lifecycle_facts.order.terms, candidate,
        datetime(2026, 10, 1, 11, 30, tzinfo=TAIPEI_TIME_ZONE),
    )

    class Cursor:
        lastrowid = 21
        rowcount = updated_rows

        def __init__(self):
            self.statements = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement, parameters):
            self.statements.append((statement, parameters))

    cursor = Cursor()

    class Connection:
        def cursor(self):
            return cursor

    repository = MySqlServiceDateConfirmationRepository(Connection())
    command = LifecycleImpactPersistenceCommand(
        impact, 3, 4, None, IdempotencyKey("arrangement-owner-write"),
        ActorContext("admin"), "核對既定服務安排", CorrelationId("arrangement-owner-write"),
        "orders_historical_restart_arrangement",
        staff_payment_due_date=payment_due_date,
    )
    if updated_rows:
        repository.persist_arrangement_lifecycle(command)
    else:
        with pytest.raises(ValueError, match="historical_arrangement_stale_version"):
            repository.persist_arrangement_lifecycle(command)
    statements = cursor.statements
    assert "INSERT INTO order_lifecycle_state_events" in statements[0][0]
    assert "INSERT INTO orders_domain_outbox" in statements[1][0]
    update_sql, parameters = statements[2]
    assert update_sql.startswith("UPDATE orders SET status=%s,actual_end_date=%s,")
    assert "staff_payment_due_date=COALESCE(staff_payment_due_date,%s)" in update_sql
    assert update_sql.endswith("lifecycle_version=%s WHERE case_no=%s AND lifecycle_version=%s")
    assert "actual_start_date=COALESCE(%s,actual_start_date)" in update_sql
    assert parameters == ("服務中", facts.current_dates[-1], None, payment_due_date, 4, facts.case_no, 3)
    assert not any("order_service_data_locks" in sql for sql, _ in statements)


def test_historical_arrangement_carries_source_rate_and_uses_case_policy_only_when_missing():
    class Cursor:
        def execute(self, sql, params):
            self.sql = sql
            self.params = params

        def fetchone(self):
            if "case_staff_assignments" in self.sql:
                return {"case_no": "HIST-RATE", "staff_id": 12}
            return {
                "identity_status": "一般市民",
                "start_date": date(2026, 9, 3),
                "effective_values_json": None,
            }

        def fetchall(self):
            if "assignment_payroll_rate_snapshots" in self.sql:
                return ({
                    "policy_version": "old-v1", "policy_kind": "citizen",
                    "hourly_rate_ntd": 300,
                },)
            return ({
                "policy_version": "current-v2", "policy_kind": "citizen",
                "hourly_rate_ntd": 450,
            },)

    cursor = Cursor()
    facts = (
        type("Assignment", (), {"candidate_key": "a1", "source_assignment_id": 91, "staff_id": 12})(),
        type("Assignment", (), {"candidate_key": "a2", "source_assignment_id": None, "staff_id": 13})(),
    )
    rates = load_historical_restart_arrangement_rates(
        cursor, "HIST-RATE", facts, lock=True,
    )
    assert rates == (
        ("a1", "old-v1", "citizen", 300, "carried-from:91"),
        ("a2", "current-v2", "citizen", 450, "case-policy"),
    )


def test_historical_arrangement_cannot_create_new_assignment_for_retired_staff():
    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _sql, _args):
            pass

        def fetchall(self):
            return ({"id": 12, "status": "active", "lifecycle_state": "retired"},)

    class Connection:
        def cursor(self):
            return Cursor()

    with pytest.raises(ValueError, match="staff_ineligible_blocked"):
        MySqlServiceDateConfirmationRepository(Connection()).lock_arrangement_staff((12,))


def test_regular_service_date_apply_does_not_replace_scheduling():
    facts = ServiceDateConfirmationFacts(
        "CASE-72", 3, 7, 2, (),
        (date(2026, 9, 3), date(2026, 9, 4)), None, (),
    )
    repository = _RestartRepository(facts)
    invalidation = _SnapshotInvalidation()
    unit = _UnitOfWork()
    workflow = ServiceDateConfirmationWorkflow(repository, lambda: unit, invalidation)
    selected = (date(2026, 9, 3), date(2026, 9, 4))
    preview = workflow.preview(facts.case_no, selected)

    receipt = workflow.apply(
        facts.case_no,
        selected,
        expected_order_version=3,
        expected_scheduling_version=7,
        preview_fingerprint=preview.candidate.fingerprint.value,
        actor="admin",
        reason="一般服務日期確認",
        idempotency_key="regular-dates-72",
    )

    assert receipt.scheduling_version == 7
    assert repository.commands == []
    assert invalidation.case_nos == ["CASE-72"]
    assert unit.committed is True


def test_restart_detection_is_bound_to_the_current_generation_receipt():
    cursor = _EmptyRestartCursor()

    result = MySqlServiceDateConfirmationRepository._restart_scheduling_source(
        cursor, "HIST-73", 2
    )

    statement, parameters = cursor.statements[0]
    assert "restart_receipt.resulting_generation_id=generation.id" in statement
    assert (
        "restart_receipt.command_family='orders_historical_precision_restart'"
        in statement
    )
    assert "restart_event.idempotency_key=restart_receipt.idempotency_key" in statement
    assert "restart_event.case_no=aggregate.case_no" in statement
    assert parameters == ("HIST-73",)
    assert result == (None, ())



def test_arrangement_lifecycle_snapshot_keeps_the_confirmed_actual_start_for_continuation():
    from infrastructure.mysql.order_lifecycle_impact_writer import _lifecycle_payload
    from subsystems.orders.historical_restart_arrangement import HistoricalRestartArrangementPreview
    facts=_pending_arrangement_facts()
    segments=(ArrangementSegmentIntent(12,facts.current_dates[:2]),
              ArrangementSegmentIntent(13,facts.current_dates[2:]))
    candidate=_arrangement_candidate(facts,segments)
    roots=_arrangement_lifecycle_facts(facts,date(2026,9,6))
    lifecycle=build_historical_restart_arrangement_lifecycle_impact(
        roots.lifecycle,roots.order.terms,candidate,
        datetime(2026,10,1,11,30,tzinfo=TAIPEI_TIME_ZONE))
    preview=HistoricalRestartArrangementPreview(candidate,3,2,PreviewFingerprint('a'*64),lifecycle,date(2026,9,6))
    class Repository:
        command=None
        def persist_arrangement(self,command): return object()
        def persist_arrangement_lifecycle(self,command): self.command=command
    repository=Repository()
    workflow=HistoricalRestartArrangementWorkflow(repository,lambda:None)
    workflow._persist(preview,'a'*64,'continuation-audit','admin','核對排班','continuation-audit')
    snapshot=_lifecycle_payload(repository.command)
    assert snapshot['actual_start_date']=='2026-09-06'
    assert repository.command.candidate.business_date==date(2026,10,1)


@pytest.mark.parametrize("code, clue", [
    ("office_schedule_contract_completion_blocked", "完約"),
    ("office_schedule_accepted_plan_blocked", "接受"),
    ("office_schedule_signed_archive_blocked", "已簽 PDF"),
    ("office_schedule_confirmed_dates_blocked", "預計服務日期"),
])
def test_office_schedule_prerequisite_errors_name_the_missing_fact(code, clue):
    with pytest.raises(HTTPException) as caught:
        routes._raise_value_error(ValueError(code), CorrelationId("office-prerequisite"))
    assert caught.value.status_code == 409
    error = caught.value.detail["error"]
    assert error["code"] == code
    assert error["category"] == "domain_blocked"
    assert clue in error["message"]


def test_saving_confirmed_service_dates_syncs_negotiation_order_bounds_without_version_bump():
    statements = []

    class Cursor:
        lastrowid = 131
        rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=()):
            statements.append((sql, params))

        def executemany(self, sql, params):
            statements.append((sql, tuple(params)))

        def fetchone(self):
            if statements[-1][0].startswith(("SELECT id FROM caregiver_matching_plans",
                    "SELECT aggregate_version FROM client_finance_accounts",
                    "SELECT deposit_due_date,first_payment_due_date,second_payment_due_date",
                    "SELECT id FROM order_lifecycle_state_events")):
                return None
            return {"next_version": 1, "version": 0}

        def fetchall(self):
            return []

    class Connection:
        def cursor(self):
            return Cursor()

    candidate = ConfirmedServiceDateCandidate(
        "115000215", 1, 0,
        (date(2026, 12, 30), date(2027, 1, 9)),
        2,
    )
    receipt = MySqlServiceDateConfirmationRepository(Connection()).save(
        candidate,
        actor="admin",
        reason="save planned dates",
        idempotency_key="sync-115000215",
        command_fingerprint="f" * 64,
    )
    assert receipt.order_version == 1
    order_updates = [
        (sql, params) for sql, params in statements if sql.startswith("UPDATE orders SET start_date=%s, end_date=%s")
    ]
    assert len(order_updates) == 1
    sql, params = order_updates[0]
    assert "status='洽談中'" in sql
    assert "actual_start_date IS NULL" in sql
    assert "lifecycle_version" not in sql
    assert params == (date(2026, 12, 30), date(2027, 1, 9), "115000215", date(2026, 12, 30), date(2027, 1, 9))


@pytest.mark.parametrize("frozen,changed,has_second", [
    (False, True, True), (False, True, False), (True, True, True), (False, False, True),
])
def test_confirmed_bounds_finance_due_dates_only_on_changed_unfrozen_orders(monkeypatch, frozen, changed, has_second):
    from infrastructure.mysql import accounting_freeze
    from infrastructure.mysql import client_finance_due_date_writer
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from infrastructure.mysql.admin_command_repository import AdminCommandRepository
    writes = []
    admin_receipts = {}
    monkeypatch.setattr(accounting_freeze, "is_case_accounting_intervened", lambda *args, **kw: frozen)
    monkeypatch.setattr(accounting_freeze, "has_root_accounting_marker", lambda *args, **kw: False)
    monkeypatch.setattr(accounting_freeze, "has_staff_payout_history", lambda *args, **kw: False)
    def persist(cursor, case_no, **kw):
        writes.append(kw)
        return client_finance_due_date_writer.DueDateWriteResult(5, True, 3)
    monkeypatch.setattr(client_finance_due_date_writer, "persist_client_due_date_changes", persist)
    monkeypatch.setattr(AdminCommandRepository, "save_receipt",
                        lambda self, family, key, req, preview, actor, reason, data: admin_receipts.update({family: data}))

    class Cursor:
        lastrowid = 131
        rowcount = 1
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, sql, params=()):
            self.sql = sql
            if sql.startswith("UPDATE orders SET start_date="):
                self.rowcount = int(changed)
        def executemany(self, sql, params): pass
        def fetchone(self):
            if self.sql.startswith("SELECT COALESCE(MAX(version)"):
                return {"next_version": 2}
            if self.sql.startswith("SELECT aggregate_version FROM client_finance_accounts"):
                return {"aggregate_version": 4}
            if self.sql.startswith("SELECT deposit_due_date,first_payment_due_date,second_payment_due_date"):
                return {"deposit_due_date": date(2027,1,9), "first_payment_due_date": date(2027,1,18),
                        "second_payment_due_date": date(2027,2,2)}
            if self.sql.startswith("SELECT obligation_identity FROM client_obligations"):
                return {"obligation_identity": "synthetic:second"} if has_second else None
            return None
        def fetchall(self): return ()
    class Connection:
        def cursor(self): return Cursor()
    selected = (date(2027,1,8), date(2027,1,10))
    candidate = ConfirmedServiceDateCandidate("SYN-DATE-DUE", 1, 0, selected, 2)
    receipt = MySqlServiceDateConfirmationRepository(Connection()).save(
        candidate, actor="fixture", reason="確認服務日", idempotency_key="syn-date-due",
        command_fingerprint="b"*64,
    )
    reminder = ACCOUNTING_FREEZE_REMINDER if frozen else None
    assert receipt.accounting_freeze_reminder == reminder
    if changed:
        assert admin_receipts == {"service_date_accounting_sync": {
            "accounting_freeze_reminder": reminder,
            "accounting_due_date_account_version": None if frozen else 5,
        }}
    else:
        assert admin_receipts == {}
    assert receipt.accounting_due_date_account_version == (5 if changed and not frozen else None)
    if changed and not frozen:
        expected = {"deposit": selected[0], "first": selected[0]}
        if has_second:
            expected["second"] = date(2027,1,23)
        assert len(writes) == 1
        assert writes[0]["due_dates"] == expected
        assert writes[0]["expected_account_version"] == 4
        assert writes[0]["mutation_identity"].startswith("service-date-due-sync:")
    else:
        assert writes == []
