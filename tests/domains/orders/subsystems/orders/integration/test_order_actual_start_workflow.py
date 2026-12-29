"""
File: test_order_actual_start_workflow.py
Description: 驗證實際開工 command 契約及非 AutoComplete workflow 的 lifecycle 邊界。
"""

from dataclasses import replace
from datetime import date, datetime, time
import json
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from pymysql.err import IntegrityError, OperationalError

from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.errors import ErrorCategory
from domains.orders.lifecycle import (
    OrderLifecycleRootFacts,
    OrderLifecycleStatus,
    _alert_codes,
    _lifecycle_status,
)
from domains.orders.actual_start import (
    ActualStartBlocker,
    ActualStartCandidateError,
    ActualStartCandidateKind,
    ActualStartAssignmentFacts,
    ActualStartOrderFacts,
    ActualStartReconfirmationFacts,
    ActualStartReconfirmationState,
    ActualStartReconfirmationAction,
    ActualStartSchedulingFacts,
    build_actual_start_candidate,
    calculate_progressive_segment_service_dates,
    date_bound_manual_overrides,
    to_scheduling_generation_candidate,
)
from domains.orders.terms import OrderAggregateFacts, OrderTerms, ServiceTimeTerms
from domains.scheduling.assignment_plan import StaffOccupancyFact
from domains.scheduling.generation import (
    AssignmentIdentityResolution,
    EffectiveAssignmentSegment,
    SchedulingGenerationFacts,
)
from shared_kernel.money import MoneyNTD
from subsystems.orders.actual_start_workflow import (
    ActualStartApplyRequest,
    ActualStartDateOnlyApplyRequest,
    ActualStartQueryFacts,
    ActualStartServiceDateAdjustmentReset,
    ActualStartWorkflow,
    ActualStartWorkflowContext,
    ActualStartWorkflowError,
)
from subsystems.orders.terms_workflow import CommandClaimState, OrderTermsReceipt, SchedulingReplacementResult, TermsWorkflowFacts
from infrastructure.mysql.order_actual_start_repository import (
    MySqlOrderActualStartRepository,
    _is_effective_staff_date_conflict,
    _receipt_payload,
    _stored_receipt,
)
from infrastructure.mysql.order_terms_read_model import _service_started
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from infrastructure.mysql.payroll_terms_writer import (
    load_actual_start_source_rate_snapshots,
    persist_actual_start_rate_snapshot_carry,
)
from infrastructure.mysql.scheduling_replacement_writer import (
    _preserve_previous_leave_occupancy,
)
from api.dependencies.order_actual_start import ActualStartApplication
from api.routes.order_actual_start import _call_endpoint, _raise_mysql_error, _raise_value_error


def _request(*, reason: str = "confirm service start") -> ActualStartApplyRequest:
    return ActualStartApplyRequest(
        "CASE-1",
        date(2026, 8, 3),
        ExpectedVersion(1),
        ExpectedVersion(2),
        PreviewFingerprint("a" * 64),
        IdempotencyKey("actual-start-1"),
        ActorContext("admin"),
        reason,
        CorrelationId("actual-start-correlation"),
    )


def test_actual_start_request_uses_direct_canonical_source_contract() -> None:
    request = _request()

    assert request.case_no == "CASE-1"
    assert request.new_actual_start_date == date(2026, 8, 3)


def test_actual_start_request_rejects_blank_change_reason() -> None:
    with pytest.raises(ValueError, match="change reason"):
        _request(reason=" ")


@pytest.mark.parametrize("reason", ["", "confirm service start"])
def test_optional_reason_persists_nonempty_audit_without_changing_replay_identity(reason) -> None:
    request = _request(reason=reason)
    fingerprint = PreviewFingerprint("b" * 64)
    repository = Mock()
    repository.replace_scheduling_generation.return_value = SimpleNamespace(scheduling_receipt_id=2)
    preview = SimpleNamespace(
        unpersisted_source_assignment_ids=(), scheduling=SimpleNamespace(),
        after_actual_start_date=request.new_actual_start_date,
        order_version=1, fingerprint=fingerprint,
        reconfirmation=SimpleNamespace(action=ActualStartReconfirmationAction.NO_OP),
        lifecycle_impact=SimpleNamespace(after_status=OrderLifecycleStatus.IN_SERVICE),
        client_settlement=SimpleNamespace(fingerprint=fingerprint),
        actual_start=SimpleNamespace(kind=ActualStartCandidateKind.FIRST_CONFIRMATION, actual_end_date=date(2026, 8, 4)),
        service_date_adjustment_reset=None,
    )
    receipt = SimpleNamespace(order_version=2)
    workflow = ActualStartWorkflow(repository, Mock(), Mock())
    workflow._persist(request, preview, fingerprint, receipt)

    persisted_request = repository.append_actual_start_event.call_args.args[0]
    audit_reason = persisted_request.reason
    assert audit_reason == (reason or "確認／更正實際開始日（未填寫原因）")
    assert repository.replace_scheduling_generation.call_args.args[0].reason == audit_reason
    assert repository.persist_lifecycle_impact.call_args.args[0].reason == audit_reason
    stored = repository.save_actual_start_receipt.call_args.args[0].stored_receipt
    assert stored.command_fingerprint == fingerprint
    assert request.reason == reason


def test_check_constraint_failure_is_a_definite_rejection_not_unknown_outcome() -> None:
    connection = Mock()
    workflow = ActualStartWorkflow(Mock(), lambda: MySqlUnitOfWork(connection), Mock())
    workflow.apply_in_current_unit_of_work = Mock(side_effect=OperationalError(3819, "check constraint failed"))
    with pytest.raises(HTTPException) as caught:
        _call_endpoint(lambda: workflow.apply(_request()), "saved", CorrelationId("constraint-test"))
    assert caught.value.status_code == 422
    assert caught.value.detail["error"]["code"] == "actual_start_persistence_constraint_violation"
    connection.rollback.assert_called_once()
    connection.commit.assert_not_called()


@pytest.mark.parametrize("mysql_code,status", [(1205, 503), (1213, 503), (2013, 500)])
def test_connection_or_lock_errors_are_not_misreported_as_rolled_back(mysql_code, status) -> None:
    with pytest.raises(HTTPException) as caught:
        _raise_mysql_error(OperationalError(mysql_code, "transaction unavailable"), CorrelationId("db-test"))
    assert caught.value.status_code == status
    assert caught.value.detail["error"]["code"] != "actual_start_persistence_constraint_violation"


def test_restarted_historical_tombstone_uses_date_only_route() -> None:
    query = ActualStartQueryFacts(
        "CASE-1", None, date(2026, 8, 1), False, 1,
        2, None, 3, 4, False, True,
    )

    class Repository:
        def load_actual_start_query(self, case_no, *, for_update):
            assert case_no == "CASE-1"
            assert for_update is False
            return query

    calls = []

    class Workflow:
        def preview_date_only(self, facts, actual_start_date):
            calls.append(("preview_date_only", facts, actual_start_date))
            return "date-only-preview"

        def apply_date_only(self, request):
            calls.append(("apply_date_only", request))
            return "date-only-receipt"

        def preview(self, *_args, **_kwargs):
            raise AssertionError("unassigned historical order must not reschedule")

        def apply(self, *_args, **_kwargs):
            raise AssertionError("unassigned historical order must not reschedule")

    application = ActualStartApplication(Repository(), Workflow())

    assert application.preview("CASE-1", date(2026, 8, 3)) == "date-only-preview"
    request = ActualStartDateOnlyApplyRequest(
        "CASE-1", date(2026, 8, 3), ExpectedVersion(1),
        PreviewFingerprint("a" * 64), CorrelationId("date-only"),
    )
    assert application.apply(request) == "date-only-receipt"
    assert calls == [
        ("preview_date_only", query, date(2026, 8, 3)),
        ("apply_date_only", request),
    ]


def test_restarted_tombstone_rejects_stale_reschedule_apply_mode() -> None:
    query = ActualStartQueryFacts(
        "CASE-1", None, date(2026, 8, 1), False, 1,
        2, None, 3, 4, False, True,
    )

    class Repository:
        def load_actual_start_query(self, *_args, **_kwargs):
            return query

    class Workflow:
        def apply(self, *_args):
            raise AssertionError("unassigned case must not enter reschedule")

    with pytest.raises(ActualStartWorkflowError) as error:
        ActualStartApplication(Repository(), Workflow()).apply(_request())
    assert error.value.error.code == "actual_start_mode_changed"


def test_application_routes_unassigned_order_to_date_only_without_downstream_facts() -> None:
    query = ActualStartQueryFacts(
        "CASE-DATE", None, date(2026, 9, 1), False, 7,
        None, None, None, None, False, False,
    )

    class Repository:
        def load_actual_start_query(self, case_no, *, for_update):
            assert (case_no, for_update) == ("CASE-DATE", False)
            return query

        def load_for_preview(self, _case_no):
            raise AssertionError("date-only preview must not load downstream facts")

    class Workflow:
        def preview_date_only(self, facts, new_date):
            assert facts is query
            assert new_date == date(2026, 9, 2)
            return "date-only-preview"

        def preview(self, *_args):
            raise AssertionError("date-only preview must not enter rescheduling")

    application = ActualStartApplication(Repository(), Workflow())

    assert application.query("CASE-DATE") is query
    assert application.preview("CASE-DATE", date(2026, 9, 2)) == "date-only-preview"


def test_date_only_apply_updates_only_orders_root_and_returns_fresh_version() -> None:
    query = ActualStartQueryFacts(
        "CASE-DATE", None, date(2026, 9, 1), False, 7,
        None, None, None, None, False, False,
    )
    class UnitOfWork:
        committed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def commit(self):
            self.committed = True

    class Repository:
        saved = []

        def load_actual_start_query(self, case_no, *, for_update):
            assert (case_no, for_update) == ("CASE-DATE", True)
            return query

        def save_actual_start_date_only(self, command):
            self.saved.append(command)

    repository = Repository()
    unit_of_work = UnitOfWork()
    workflow = ActualStartWorkflow(
        repository,
        lambda: unit_of_work,
        FixedBusinessClock(datetime(2026, 9, 1, tzinfo=TAIPEI_TIME_ZONE)),
    )
    preview = workflow.preview_date_only(query, date(2026, 9, 2))
    request = ActualStartDateOnlyApplyRequest(
        "CASE-DATE",
        date(2026, 9, 2),
        ExpectedVersion(7),
        preview.fingerprint,
        CorrelationId("date-only-apply"),
    )

    result = workflow.apply_date_only(request)

    assert result.actual_start_date == date(2026, 9, 2)
    assert result.order_version == 8
    assert result.changed is True
    assert result.preview_fingerprint == preview.fingerprint
    assert repository.saved[0].expected_order_version == 7
    assert repository.saved[0].resulting_order_version == 8
    assert unit_of_work.committed is True


def test_date_only_apply_reports_typed_conflict_when_formal_assignment_appears() -> None:
    preview_facts = ActualStartQueryFacts(
        "CASE-DATE", None, date(2026, 9, 1), False, 7,
        None, None, None, None, False, False,
    )

    class UnitOfWork:
        committed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def commit(self):
            self.committed = True

    class Repository:
        saved = []

        def load_actual_start_query(self, case_no, *, for_update):
            assert (case_no, for_update) == ("CASE-DATE", True)
            return replace(preview_facts, has_formal_assignments=True)

        def save_actual_start_date_only(self, command):
            self.saved.append(command)

    repository = Repository()
    unit_of_work = UnitOfWork()
    workflow = ActualStartWorkflow(
        repository,
        lambda: unit_of_work,
        FixedBusinessClock(datetime(2026, 9, 1, tzinfo=TAIPEI_TIME_ZONE)),
    )
    preview = workflow.preview_date_only(preview_facts, date(2026, 9, 2))

    with pytest.raises(ActualStartWorkflowError) as exc_info:
        workflow.apply_date_only(ActualStartDateOnlyApplyRequest(
            "CASE-DATE",
            date(2026, 9, 2),
            ExpectedVersion(7),
            preview.fingerprint,
            CorrelationId("date-only-mode-conflict"),
        ))

    assert exc_info.value.error.category is ErrorCategory.CONFLICT
    assert exc_info.value.error.code == "actual_start_mode_changed"
    assert repository.saved == []
    assert unit_of_work.committed is False


def test_mysql_query_allows_missing_scheduling_finance_and_payroll_roots() -> None:
    class Cursor:
        row = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement, _params):
            normalized = " ".join(statement.lower().split())
            if "from orders o where o.case_no" in normalized:
                self.row = {
                    "case_no": "CASE-DATE",
                    "actual_start_date": None,
                    "start_date": date(2026, 9, 1),
                    "lifecycle_version": 7,
                    "service_data_locked": 0,
                }
            else:
                self.row = None

        def fetchone(self):
            return self.row

        def fetchall(self):
            return ()

    class Connection:
        cursor_instance = Cursor()

        def cursor(self):
            return self.cursor_instance

    result = MySqlOrderActualStartRepository(
        Connection()
    ).load_actual_start_query("CASE-DATE", for_update=False)

    assert result.case_no == "CASE-DATE"
    assert result.scheduling_version is None
    assert result.scheduling_generation is None
    assert result.client_finance_version is None
    assert result.payroll_version is None
    assert result.has_formal_assignments is False


def test_date_without_formal_assignment_is_not_projected_as_service_started() -> None:
    assert _service_started(date(2026, 9, 2), (), OrderLifecycleStatus.IN_SERVICE) is False
    assert _service_started(date(2026, 9, 2), (object(),), OrderLifecycleStatus.ESTABLISHED) is False
    assert _service_started(date(2026, 9, 2), (object(),), OrderLifecycleStatus.IN_SERVICE) is True


def test_actual_start_lifecycle_impact_cannot_bypass_auto_completion_owner() -> None:
    roots = OrderLifecycleRootFacts(
        case_no="CASE-1",
        current_status=OrderLifecycleStatus.ESTABLISHED,
        contract_completed=True,
        actual_start_date=date(2026, 8, 20),
        actual_start_reconfirmed=True,
        cancellation_effective=False,
        service_data_locked=False,
    )
    settlement = SimpleNamespace(deposit_settled=True)

    status = _lifecycle_status(
        roots,
        settlement,
        completion_reached=False,
        evaluation_at=datetime(2026, 8, 24, 18, 0, tzinfo=ZoneInfo("Asia/Taipei")),
    )

    assert status is OrderLifecycleStatus.IN_SERVICE


def test_restarted_historical_actual_start_enters_service_without_deposit_or_contract() -> None:
    roots = OrderLifecycleRootFacts(
        case_no="CASE-HISTORICAL-RESTART",
        current_status=OrderLifecycleStatus.ESTABLISHED,
        contract_completed=False,
        actual_start_date=date(2026, 8, 20),
        actual_start_reconfirmed=True,
        cancellation_effective=False,
        service_data_locked=False,
        historical_precision_restarted=True,
    )

    settlement = SimpleNamespace(deposit_settled=False)
    evaluation_at = datetime(2026, 8, 20, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    status = _lifecycle_status(
        roots,
        settlement,
        completion_reached=False,
        evaluation_at=evaluation_at,
    )

    assert status is OrderLifecycleStatus.IN_SERVICE
    assert _alert_codes(roots, settlement, evaluation_at) == ()


@pytest.mark.parametrize("actual_start_date", [None, date(2026, 8, 21)])
def test_restarted_historical_unstarted_or_future_actual_start_stays_established(
    actual_start_date,
) -> None:
    roots = OrderLifecycleRootFacts(
        case_no="CASE-HISTORICAL-FUTURE",
        current_status=OrderLifecycleStatus.ESTABLISHED,
        contract_completed=False,
        actual_start_date=actual_start_date,
        actual_start_reconfirmed=actual_start_date is not None,
        cancellation_effective=False,
        service_data_locked=False,
        historical_precision_restarted=True,
    )

    status = _lifecycle_status(
        roots,
        SimpleNamespace(deposit_settled=False),
        completion_reached=False,
        evaluation_at=datetime(2026, 8, 20, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")),
    )

    assert status is OrderLifecycleStatus.ESTABLISHED


def test_actual_start_maps_effective_staff_date_duplicate_to_typed_conflict() -> None:
    error = IntegrityError(
        1062,
        "Duplicate entry '531-2026-08-20-1' for key "
        "'staff_schedule.uq_staff_schedule_effective_date'",
    )

    assert _is_effective_staff_date_conflict(error) is True
    assert _is_effective_staff_date_conflict(
        IntegrityError(
            1062,
            "Duplicate entry '531-2026-08-11' for key "
            "'scheduling_effective_occupancy.PRIMARY'",
        )
    ) is True
    assert _is_effective_staff_date_conflict(IntegrityError(1062, "other")) is False


def test_actual_start_can_replace_legacy_dates_with_recalculated_official_dates() -> None:
    order = ActualStartOrderFacts(
        "CASE-1",
        3,
        None,
        False,
        ServiceTimeTerms(None, None, None),
    )
    scheduling = ActualStartSchedulingFacts(
        "CASE-1",
        5,
        1,
        date(2026, 8, 1),
        (
            ActualStartAssignmentFacts(
                11,
                22,
                1,
                date(2026, 8, 1),
                date(2026, 8, 3),
                (date(2026, 8, 1), date(2026, 8, 2), date(2026, 8, 3)),
            ),
        ),
    )

    candidate = build_actual_start_candidate(
        order,
        scheduling,
        date(2026, 8, 8),
        8,
        (date(2026, 8, 8), date(2026, 8, 11), date(2026, 8, 12)),
    )

    assert candidate.official_service_dates == (
        date(2026, 8, 8),
        date(2026, 8, 11),
        date(2026, 8, 12),
    )
    assert candidate.actual_end_date == date(2026, 8, 12)


def test_actual_start_recalculation_carries_daily_hours_by_segment_date_order() -> None:
    source_dates = (date(2026, 8, 1), date(2026, 8, 4), date(2026, 8, 6))
    target_dates = (date(2026, 8, 8), date(2026, 8, 11), date(2026, 8, 12))
    order = ActualStartOrderFacts("CASE-1", 3, None, False, ServiceTimeTerms(None, None, None))
    scheduling = ActualStartSchedulingFacts("CASE-1", 5, 1, source_dates[0], (
        ActualStartAssignmentFacts(
            11, 22, 1, source_dates[0], source_dates[-1], source_dates,
            service_hours_overrides=((source_dates[1], 8), (source_dates[2], 4)),
        ),
    ))

    candidate = build_actual_start_candidate(order, scheduling, target_dates[0], 4, target_dates)
    assignment, = to_scheduling_generation_candidate(candidate).assignments

    assert assignment.source_assignment_id == 11
    assert assignment.service_dates == target_dates
    assert assignment.service_hours_overrides == ((target_dates[1], 8), (target_dates[2], 4))
    assert assignment.actual_hours == 16


def test_actual_start_retains_source_identity_when_adjustment_left_no_days_for_segment() -> None:
    root_date = date(2026, 8, 1)
    source_date, target_date = date(2026, 8, 6), date(2026, 8, 11)
    order = ActualStartOrderFacts("CASE-1", 3, root_date, False, ServiceTimeTerms(None, None, None))
    scheduling = ActualStartSchedulingFacts("CASE-1", 5, 1, root_date, (
        ActualStartAssignmentFacts(11, 22, 1, root_date, root_date, (), date_adjusted=True),
        ActualStartAssignmentFacts(12, 23, 2, source_date, source_date, (source_date,),
                                   service_hours_overrides=((source_date, 8),), date_adjusted=True),
    ))

    candidate = build_actual_start_candidate(order, scheduling, target_date, 4, (target_date,))
    replacement = to_scheduling_generation_candidate(candidate)
    empty, serving = replacement.assignments

    assert (empty.source_assignment_id, empty.staff_id, empty.service_dates, empty.actual_hours) == (11, 22, (), 0)
    assert (serving.source_assignment_id, serving.staff_id, serving.service_dates, serving.actual_hours) == (12, 23, (target_date,), 8)
    assert serving.service_hours_overrides == ((target_date, 8),)
    assert [buffer.staff_id for buffer in replacement.buffers] == [23]


def test_formal_actual_start_reset_restores_contract_distribution_and_replays() -> None:
    first, second = date(2026, 8, 3), date(2026, 8, 4)
    requested = date(2026, 8, 8)
    new_dates = (requested, date(2026, 8, 9))
    service_time = ServiceTimeTerms(time(8), time(12), 0)
    facts = TermsWorkflowFacts(
        order=OrderAggregateFacts("CASE-1", 1, OrderTerms(first, 2, 4, MoneyNTD(0), service_time),
                                  False, "municipal"),
        scheduling=SchedulingGenerationFacts("CASE-1", 2, 1, (
            EffectiveAssignmentSegment(11, 7, 1, 0, first, first, (), date_adjusted=True),
            EffectiveAssignmentSegment(
                12, 8, 2, 1, second, second, (second,),
                service_hours_overrides=((second, 8),), date_adjusted=True,
            ),
        )),
        planned_service_dates=(first, second),
        planned_end_date=second,
        client_finance=SimpleNamespace(
            case_no="CASE-1", account_version=3, existing_obligations=(),
            deposit_gate_override_active=False, open_nonstage_obligation_count=0,
            payment_terms=SimpleNamespace(deposit_service_days=0),
        ),
        payroll=SimpleNamespace(payroll_version=4),
        lifecycle=OrderLifecycleRootFacts(
            "CASE-1", OrderLifecycleStatus.ESTABLISHED, True, first, True, False, False,
        ),
    )
    cursor = Mock()
    cursor.__enter__ = Mock(return_value=cursor)
    cursor.__exit__ = Mock(return_value=False)
    cursor.fetchone.return_value = {"service_days": 2, "effective_generation_id": 13, "confirmed_version": 5}
    cursor.fetchall.return_value = (
        {"assignment_id": 11, "work_date": first},
        {"assignment_id": 12, "work_date": second},
    )
    mysql = MySqlOrderActualStartRepository(SimpleNamespace(cursor=lambda: cursor))
    repository = Mock()
    context = ActualStartWorkflowContext(facts, ActualStartReconfirmationFacts(
        ActualStartReconfirmationState.NOT_REQUIRED, None, None, True,
    ))
    repository.load_for_preview.return_value = context
    repository.load_for_apply.return_value = context
    repository.load_formal_adjustment_reset_basis = mysql.load_formal_adjustment_reset_basis
    repository.calculate_progressive_service_dates.return_value = (new_dates, "calendar-version")
    repository.preflight_impacted_staff_ids.return_value = (7, 8)
    repository.claim_actual_start_command.return_value = CommandClaimState.CREATED
    repository.find_actual_start_receipt.return_value = None
    repository.replace_scheduling_generation.return_value = SimpleNamespace(scheduling_receipt_id=9)
    repository.save_confirmed_adjustment_reset.return_value = ActualStartServiceDateAdjustmentReset(new_dates, 4, 6)
    workflow = ActualStartWorkflow(
        repository, Mock(),
        FixedBusinessClock(datetime(2026, 8, 1, tzinfo=TAIPEI_TIME_ZONE)),
    )

    preview = workflow.preview("CASE-1", requested)
    assert preview.service_date_adjustment_reset == ActualStartServiceDateAdjustmentReset(new_dates, 4, 5)
    assignments = preview.scheduling.assignments
    assert [(item.source_assignment_id, item.staff_id, item.service_dates, item.actual_hours,
             item.service_hours_overrides) for item in assignments] == [
        (11, 7, (new_dates[0],), 4, ()),
        (12, 8, (new_dates[1],), 4, ()),
    ]
    repository.replace_scheduling_generation.assert_not_called()
    repository.save_confirmed_adjustment_reset.assert_not_called()
    request = replace(_request(), new_actual_start_date=requested, preview_fingerprint=preview.fingerprint)

    with pytest.raises(ActualStartWorkflowError) as caught:
        workflow.apply_in_current_unit_of_work(request)
    assert caught.value.error.code == "actual_start_adjustment_reset_confirmation_mismatch"
    repository.replace_scheduling_generation.assert_not_called()

    approved = replace(request, reset_service_date_adjustments=True)
    receipt = workflow.apply_in_current_unit_of_work(approved)
    assert (receipt.official_service_day_count, receipt.official_service_hours) == (2, 8)
    assert (receipt.order_version, receipt.scheduling_version, receipt.scheduling_generation) == (2, 3, 2)
    assert (receipt.client_finance_version, receipt.payroll_version) == (3, 4)
    assert receipt.service_date_adjustment_reset.confirmed_version == 6
    persisted = repository.save_actual_start_receipt.call_args.args[0].stored_receipt
    snapshot = _receipt_payload(persisted.receipt)
    stored = _stored_receipt({
        **snapshot,
        "command_fingerprint": persisted.command_fingerprint.value,
        "result_snapshot": json.dumps(snapshot),
    })
    repository.claim_actual_start_command.return_value = CommandClaimState.MATCHED
    repository.find_actual_start_receipt.return_value = stored
    assert workflow.apply_in_current_unit_of_work(approved) == receipt
    repository.replace_scheduling_generation.assert_called_once()
    repository.save_confirmed_adjustment_reset.assert_called_once()


@pytest.mark.parametrize("apply_change", ["none", "occupancy", "order_version"])
@pytest.mark.parametrize("select_weekend_extension", [False, True])
def test_actual_start_uses_first_formal_day_after_a_rest_day(
    monkeypatch, apply_change, select_weekend_extension,
) -> None:
    import infrastructure.mysql.order_actual_start_repository as mysql_repository

    old_dates = (date(2026, 8, 3), date(2026, 8, 4), date(2026, 8, 5))
    requested_date = date(2026, 8, 9)
    new_dates = (date(2026, 8, 10), date(2026, 8, 11), date(2026, 8, 12))
    selected_dates = (requested_date, new_dates[0], date(2026, 9, 5)) if select_weekend_extension else None
    official_dates = selected_dates or new_dates
    service_time = ServiceTimeTerms(time(8), time(12), 0)
    facts = TermsWorkflowFacts(
        order=OrderAggregateFacts(
            "CASE-1", 1,
            OrderTerms(old_dates[0], 3, 4, MoneyNTD(0), service_time),
            False, "municipal",
        ),
        scheduling=SchedulingGenerationFacts("CASE-1", 2, 1, (
            EffectiveAssignmentSegment(11, 7, 1, 3, old_dates[0], old_dates[-1], old_dates),
        )),
        planned_service_dates=old_dates,
        planned_end_date=old_dates[-1],
        client_finance=SimpleNamespace(
            case_no="CASE-1", account_version=3, existing_obligations=(),
            deposit_gate_override_active=False, open_nonstage_obligation_count=0,
            payment_terms=SimpleNamespace(deposit_service_days=0),
        ),
        payroll=SimpleNamespace(payroll_version=4),
        lifecycle=OrderLifecycleRootFacts(
            "CASE-1", OrderLifecycleStatus.ESTABLISHED, True, old_dates[0],
            True, False, False,
        ),
    )
    context = ActualStartWorkflowContext(facts, ActualStartReconfirmationFacts(
        ActualStartReconfirmationState.NOT_REQUIRED, None, None, True,
    ))
    cursor = Mock()
    cursor.__enter__ = Mock(return_value=cursor)
    cursor.__exit__ = Mock(return_value=False)
    cursor.fetchall.return_value = ({"id": 7, "status": "active", "lifecycle_state": "active"},)
    mysql = MySqlOrderActualStartRepository(SimpleNamespace(cursor=lambda: cursor))
    occupancy_calls = []
    occupied = []

    def load_occupancy(selected_cursor, staff_ids, case_no, *, lock, actual_start_date):
        assert selected_cursor is cursor
        assert (staff_ids, case_no) == ((7,), "CASE-1")
        occupancy_calls.append((actual_start_date, lock))
        return tuple(occupied), ()

    monkeypatch.setattr(mysql_repository, "load_occupancy_snapshot", load_occupancy)
    monkeypatch.setattr(mysql_repository, "load_case_service_time", lambda *_args, **_kwargs: service_time)
    repository = Mock()
    repository.load_for_preview.return_value = context
    repository.load_for_apply.return_value = context
    repository.calculate_progressive_service_dates.side_effect = (
        lambda *_args, **kwargs: (kwargs.get("selected_service_dates", new_dates), "calendar-version")
    )
    repository.validate_replacement_availability = mysql.validate_replacement_availability
    repository.preflight_impacted_staff_ids.return_value = (7,)
    repository.claim_actual_start_command.return_value = CommandClaimState.CREATED
    repository.find_actual_start_receipt.return_value = None
    repository.replace_scheduling_generation.return_value = SimpleNamespace(scheduling_receipt_id=9)
    workflow = ActualStartWorkflow(
        repository, Mock(),
        FixedBusinessClock(datetime(2026, 8, 9, 12, tzinfo=TAIPEI_TIME_ZONE)),
    )

    if select_weekend_extension:
        with pytest.raises(ValueError, match="actual_start_confirmed_dates_invalid"):
            workflow.preview("CASE-1", requested_date, selected_service_dates=(requested_date,))
        repository.calculate_progressive_service_dates.assert_not_called()

    preview = workflow.preview("CASE-1", requested_date, selected_service_dates=selected_dates)

    assert preview.actual_start.new_actual_start_date == requested_date
    assert preview.after_actual_start_date == official_dates[0]
    assert preview.actual_start.actual_end_date == official_dates[-1]
    assert preview.scheduling.assignments[0].service_dates == official_dates
    assert preview.lifecycle_impact.after_status is (
        OrderLifecycleStatus.IN_SERVICE if select_weekend_extension else OrderLifecycleStatus.ESTABLISHED
    )
    assert occupancy_calls == [(official_dates[0], False)]
    repository.update_actual_start.assert_not_called()
    repository.replace_scheduling_generation.assert_not_called()
    request = replace(
        _request(), new_actual_start_date=requested_date, preview_fingerprint=preview.fingerprint,
        selected_service_dates=selected_dates,
    )
    if apply_change == "occupancy":
        occupied.append(StaffOccupancyFact(
            7, official_dates[-1], "OTHER", service_time, actual_start_date=official_dates[-1],
        ))
    elif apply_change == "order_version":
        repository.load_for_apply.return_value = replace(
            context, shared_facts=replace(facts, order=replace(facts.order, version=2)),
        )

    if apply_change != "none":
        with pytest.raises(HTTPException) as caught:
            _call_endpoint(
                lambda: workflow.apply_in_current_unit_of_work(request),
                "saved", request.correlation_id,
            )
        assert caught.value.status_code == 409
        assert caught.value.detail["error"]["code"] == (
            "actual_start_staff_schedule_conflict" if apply_change == "occupancy" else "order_version_conflict"
        )
        repository.update_actual_start.assert_not_called()
        repository.replace_scheduling_generation.assert_not_called()
        repository.save_actual_start_receipt.assert_not_called()
    else:
        receipt = workflow.apply_in_current_unit_of_work(request)
        assert receipt.official_service_day_count == 3
        assert receipt.preview_fingerprint == preview.fingerprint
        assert repository.update_actual_start.call_args.args[0].actual_start_date == official_dates[0]
        assert repository.update_actual_start.call_args.args[0].actual_end_date == official_dates[-1]
        assert repository.persist_lifecycle_impact.call_args.args[0].actual_start_date == official_dates[0]
        assert repository.replace_scheduling_generation.call_args.args[0].actual_start_date == official_dates[0]
        assert repository.append_actual_start_event.call_args.args[1].after_actual_start_date == official_dates[0]
    assert occupancy_calls == (
        [(official_dates[0], False)]
        if apply_change == "order_version"
        else [(official_dates[0], False), (official_dates[0], True)]
    )


def test_actual_start_recalculates_each_segment_from_previous_end() -> None:
    assignments = (
        ActualStartAssignmentFacts(
            11, 21, 1, date(2026, 8, 3), date(2026, 8, 4),
            (date(2026, 8, 3), date(2026, 8, 4)),
        ),
        ActualStartAssignmentFacts(
            12, 22, 2, date(2026, 8, 5), date(2026, 8, 6),
            (date(2026, 8, 5), date(2026, 8, 6)),
        ),
    )
    recalculated = calculate_progressive_segment_service_dates(
        date(2026, 9, 6), assignments, "週休2日", (date(2026, 9, 7),),
    )
    candidate = build_actual_start_candidate(
        ActualStartOrderFacts(
            "CASE-SEGMENTS", 3, None, False, ServiceTimeTerms(None, None, None),
        ),
        ActualStartSchedulingFacts(
            "CASE-SEGMENTS", 5, 1, date(2026, 8, 3), assignments,
        ),
        date(2026, 9, 6), 8, recalculated,
    )

    assert recalculated == (
        date(2026, 9, 8), date(2026, 9, 9),
        date(2026, 9, 10), date(2026, 9, 11),
    )
    assert [
        (item.source_assignment_id, item.staff_id, item.sequence,
         item.assigned_start_date, item.assigned_end_date, item.service_dates)
        for item in candidate.assignments
    ] == [
        (11, 21, 1, date(2026, 9, 6), date(2026, 9, 9), recalculated[:2]),
        (12, 22, 2, date(2026, 9, 10), date(2026, 9, 11), recalculated[2:]),
    ]


def test_actual_start_recalculates_around_effective_leave_per_caregiver() -> None:
    assignments = (
        ActualStartAssignmentFacts(
            11, 21, 1, date(2026, 8, 3), date(2026, 8, 4),
            (date(2026, 8, 3), date(2026, 8, 4)),
        ),
        ActualStartAssignmentFacts(
            12, 22, 2, date(2026, 8, 5), date(2026, 8, 6),
            (date(2026, 8, 5), date(2026, 8, 6)),
        ),
    )
    assert calculate_progressive_segment_service_dates(
        date(2026, 9, 8), assignments, "連續服務", (),
        ((21, date(2026, 9, 8)), (22, date(2026, 9, 11))),
    ) == (
        date(2026, 9, 9), date(2026, 9, 10),
        date(2026, 9, 12), date(2026, 9, 13),
    )


def test_actual_start_preserves_leave_occupancy_only_for_valid_successor() -> None:
    class Cursor:
        def __init__(self):
            self.statements = []
            self.rowcount = 0

        def execute(self, sql, parameters):
            self.statements.append((sql, parameters))
            self.rowcount = 1 if sql.startswith("UPDATE") else 0

        def fetchall(self):
            return ({
                "staff_id": 21,
                "occupancy_date": date(2026, 9, 8),
                "resulting_staff_id": 22,
                "resulting_service_date": date(2026, 9, 10),
            },)

    valid = SimpleNamespace(preserve_leave_occupancy=False, candidate=SimpleNamespace(assignments=(
        SimpleNamespace(staff_id=21, service_dates=(date(2026, 9, 9),)),
        SimpleNamespace(staff_id=22, service_dates=(date(2026, 9, 10),)),
    )))
    cursor = Cursor()
    _preserve_previous_leave_occupancy(cursor, valid, 7, 8)
    assert cursor.statements[-1] == (
        "UPDATE scheduling_leave_occupancy_days SET generation_id=%s "
        "WHERE generation_id=%s AND active_marker=1",
        (8, 7),
    )
    invalid = SimpleNamespace(preserve_leave_occupancy=False, candidate=SimpleNamespace(assignments=(
        SimpleNamespace(staff_id=21, service_dates=(date(2026, 9, 8),)),
        SimpleNamespace(staff_id=22, service_dates=(date(2026, 9, 10),)),
    )))
    with pytest.raises(ValueError, match="actual_start_leave_outcome_conflict"):
        _preserve_previous_leave_occupancy(Cursor(), invalid, 7, 8)


def test_actual_start_leave_outcome_conflict_is_typed_409() -> None:
    with pytest.raises(HTTPException) as caught:
        _raise_value_error(
            ValueError("actual_start_leave_outcome_conflict"),
            CorrelationId("actual-start-leave-test"),
        )
    assert caught.value.status_code == 409
    assert caught.value.detail["error"]["code"] == "actual_start_leave_outcome_conflict"


def test_actual_start_rate_snapshots_are_copied_exactly_without_payroll_root_write() -> None:
    class Cursor:
        statements = []

        def execute(self, sql, args):
            self.statements.append((sql, args))

        def fetchall(self):
            source_id = self.statements[-1][1][0]
            return ({
                "policy_version": 7,
                "policy_kind": "municipal",
                "hourly_rate_ntd": 380 if source_id == 11 else 420,
            },)

        def executemany(self, sql, rows):
            self.statements.append((sql, rows))

    assignments = (
        SimpleNamespace(
            source_assignment_id=11,
            lineage_source_assignment_ids=(11,),
            candidate_key="a1",
        ),
        SimpleNamespace(
            source_assignment_id=12,
            lineage_source_assignment_ids=(12,),
            candidate_key="a2",
        ),
    )
    cursor = Cursor()
    command = SimpleNamespace(candidate=SimpleNamespace(assignments=assignments))
    result = SimpleNamespace(assignment_resolution=SimpleNamespace(
        assignment_id_by_candidate_key={"a1": 101, "a2": 102},
    ))
    persist_actual_start_rate_snapshot_carry(cursor, command, result)

    assert cursor.statements[-1][1] == (
        (101, 7, "municipal", 380, "carried-from:11"),
        (102, 7, "municipal", 420, "carried-from:12"),
    )
    assert all(
        "payroll_case_accounts" not in sql and "staff_obligations" not in sql
        for sql, _ in cursor.statements
    )
    with pytest.raises(ValueError, match="lineage_invalid"):
        load_actual_start_source_rate_snapshots(
            cursor,
            (SimpleNamespace(source_assignment_id=None,
                             lineage_source_assignment_ids=()),),
            lock=False,
        )


def test_actual_start_mysql_calculator_uses_one_locked_holiday_snapshot_for_segments() -> None:
    statements = []
    mode = ["週休二日"]
    leave_rows = []
    confirmation = [None]
    actual_start_generation = [False]
    confirmed_days = [date(2026, 8, 3), date(2026, 8, 4)]

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, parameters):
            statements.append((sql, parameters))

        def fetchone(self):
            if "FROM confirmed_service_date_versions" in statements[-1][0]:
                return confirmation[0]
            if "FROM scheduling_aggregates g" in statements[-1][0]:
                return {"actual_start_generation": 1} if actual_start_generation[0] else None
            return {"service_type": mode[0]}

        def fetchall(self):
            if "FROM confirmed_service_date_days" in statements[-1][0]:
                return tuple({"service_date": day} for day in confirmed_days)
            if "FROM holidays" not in statements[-1][0]:
                return tuple(leave_rows)
            return ({
                "holiday_date": date(2026, 9, 7),
                "holiday_name": "休假",
                "is_double_pay_default": 0,
            },)

    class Connection:
        def cursor(self):
            return Cursor()

    assignment = ActualStartAssignmentFacts(
        11, 21, 1, date(2026, 8, 3), date(2026, 8, 4),
        (date(2026, 8, 3), date(2026, 8, 4)),
    )
    dates, version = MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 6), (assignment,), lock=True,
    )
    assert dates == (date(2026, 9, 8), date(2026, 9, 9))
    assert len(version) == 64
    assert all("FOR UPDATE" in sql for sql, _ in statements)
    mode[0] = "休周日"
    same_dates, changed_version = MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 8), (assignment,), lock=True,
    )
    mode[0] = "週休二日"
    _, original_rule_version = MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 8), (assignment,), lock=True,
    )
    assert same_dates == (date(2026, 9, 8), date(2026, 9, 9))
    assert changed_version != original_rule_version

    confirmation[0] = {
        "id": 42, "version": 1, "service_day_count": 2,
        "service_date_fingerprint": "a" * 64,
    }
    _, confirmed_version = MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 8), (assignment,), lock=True,
    )
    confirmation[0] = {**confirmation[0], "version": 2}
    _, changed_confirmation_version = MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 8), (assignment,), lock=True,
    )
    assert confirmed_version != changed_confirmation_version
    assert any("confirmed_service_date_days" in sql and "FOR UPDATE" in sql for sql, _ in statements)
    confirmed_days[1] = date(2026, 8, 5)
    _, changed_confirmation_dates = MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 8), (assignment,), lock=True,
    )
    assert changed_confirmation_dates != changed_confirmation_version

    confirmed_days[:] = [date(2026, 9, 7), date(2026, 9, 8)]
    holiday_work_assignment = ActualStartAssignmentFacts(
        12, 21, 1, date(2026, 9, 7), date(2026, 9, 8),
        (date(2026, 9, 7), date(2026, 9, 8)),
    )
    confirmed_work_dates, _ = MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 7), (holiday_work_assignment,), lock=True,
    )
    assert confirmed_work_dates == (date(2026, 9, 7), date(2026, 9, 8))
    confirmation[0] = None
    with pytest.raises(ValueError, match="actual_start_manual_work_confirmation_required"):
        MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
            "CASE-CALENDAR", date(2026, 9, 7), (holiday_work_assignment,), lock=True,
        )

    repository = MySqlOrderActualStartRepository(Connection())
    manual_dates = (date(2026, 9, 7), date(2026, 10, 3))
    assert repository.calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 7), (holiday_work_assignment,), lock=True,
        selected_service_dates=manual_dates,
    )[0] == manual_dates
    actual_start_generation[0] = True
    assert repository.calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 7), (holiday_work_assignment,), lock=True,
    )[0] == (date(2026, 9, 7), date(2026, 9, 8))
    actual_start_generation[0] = False

    mode[0] = "連續服務"
    leave_rows.append({
        "id": 101,
        "outcome_id": 201,
        "staff_id": 21,
        "occupancy_date": date(2026, 9, 8),
        "resolution_type": "defer_following_assignments",
        "resulting_staff_id": 21,
        "resulting_service_date": date(2026, 9, 10),
    })
    leave_dates, leave_version = MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
        "CASE-CALENDAR", date(2026, 9, 8), (assignment,), lock=True,
    )
    assert leave_dates == (date(2026, 9, 9), date(2026, 9, 10))
    assert leave_version != original_rule_version
    leave_rows[0] = {**leave_rows[0], "resulting_service_date": date(2026, 9, 11)}
    with pytest.raises(ValueError, match="actual_start_leave_outcome_conflict"):
        MySqlOrderActualStartRepository(Connection()).calculate_progressive_service_dates(
            "CASE-CALENDAR", date(2026, 9, 8), (assignment,), lock=True,
        )


def test_actual_start_preserves_only_same_date_same_staff_manual_choices() -> None:
    source = (
        ActualStartAssignmentFacts(
            11, 21, 1, date(2026, 9, 6), date(2026, 9, 8),
            (date(2026, 9, 6), date(2026, 9, 8)),
        ),
        ActualStartAssignmentFacts(
            12, 22, 2, date(2026, 9, 9), date(2026, 9, 11),
            (date(2026, 9, 9), date(2026, 9, 11)),
        ),
    )
    holidays = (date(2026, 9, 7),)
    work, rest = date_bound_manual_overrides(
        source, "休周日", holidays,
        (date(2026, 9, 6), date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 11)),
        date(2026, 9, 6), date(2026, 10, 1),
    )
    assert work == ((21, date(2026, 9, 6)),)
    assert rest == ((22, date(2026, 9, 10)),)
    assert calculate_progressive_segment_service_dates(
        date(2026, 9, 6), source, "休周日", holidays, (), work, rest,
    ) == (
        date(2026, 9, 6), date(2026, 9, 8),
        date(2026, 9, 9), date(2026, 9, 11),
    )
    assert calculate_progressive_segment_service_dates(
        date(2026, 9, 7), source, "休周日", holidays, (), work, rest,
    ) == (
        date(2026, 9, 8), date(2026, 9, 9),
        date(2026, 9, 11), date(2026, 9, 12),
    )
    assert calculate_progressive_segment_service_dates(
        date(2026, 9, 6), source, "休周日", holidays,
        ((21, date(2026, 9, 6)),), work, rest,
    ) == (
        date(2026, 9, 8), date(2026, 9, 9),
        date(2026, 9, 11), date(2026, 9, 12),
    )


def test_actual_start_holiday_work_is_not_shifted_to_new_date() -> None:
    source = (ActualStartAssignmentFacts(
        11, 21, 1, date(2026, 9, 7), date(2026, 9, 8),
        (date(2026, 9, 7), date(2026, 9, 8)),
    ),)
    holidays = (date(2026, 9, 7), date(2026, 9, 10))
    work, rest = date_bound_manual_overrides(
        source, "連續服務", holidays,
        (date(2026, 9, 7), date(2026, 9, 8)),
        date(2026, 9, 7), date(2026, 9, 30),
    )
    assert work == ((21, date(2026, 9, 7)),)
    assert rest == ()
    assert calculate_progressive_segment_service_dates(
        date(2026, 9, 10), source, "連續服務", holidays, (), work, rest,
    ) == (date(2026, 9, 11), date(2026, 9, 12))

    with pytest.raises(ValueError, match="actual_start_manual_work_confirmation_required"):
        date_bound_manual_overrides(
            source, "連續服務", holidays, (),
            date(2026, 9, 7), date(2026, 9, 30),
        )
    with pytest.raises(HTTPException) as caught:
        _raise_value_error(
            ValueError("actual_start_manual_work_confirmation_required"),
            CorrelationId("unconfirmed-holiday-work"),
        )
    assert caught.value.status_code == 409
    assert caught.value.detail["error"]["code"] == "actual_start_manual_work_confirmation_required"


def test_actual_start_keeps_current_service_data_lock_blocker() -> None:
    order = ActualStartOrderFacts(
        "CASE-LOCKED", 3, None, True, ServiceTimeTerms(None, None, None)
    )
    scheduling = ActualStartSchedulingFacts(
        "CASE-LOCKED",
        5,
        1,
        date(2026, 8, 1),
        (
            ActualStartAssignmentFacts(
                11, 22, 1, date(2026, 8, 1), date(2026, 8, 1),
                (date(2026, 8, 1),),
            ),
        ),
    )

    with pytest.raises(ActualStartCandidateError) as error:
        build_actual_start_candidate(order, scheduling, date(2026, 8, 2), 8)

    assert error.value.blocker is ActualStartBlocker.SERVICE_DATA_LOCKED


def test_normal_actual_start_still_requires_canonical_scheduling_assignment() -> None:
    order = ActualStartOrderFacts(
        "CASE-NORMAL", 3, None, False, ServiceTimeTerms(None, None, None)
    )
    scheduling = ActualStartSchedulingFacts(
        "CASE-NORMAL", 5, 1, date(2026, 8, 1), ()
    )

    with pytest.raises(ActualStartCandidateError) as error:
        build_actual_start_candidate(order, scheduling, date(2026, 8, 2), 8)

    assert error.value.blocker is ActualStartBlocker.SCHEDULING_ASSIGNMENTS_REQUIRED


def test_actual_start_auto_cancels_or_recomputes_unoccurred_future_defer(monkeypatch) -> None:
    from infrastructure.mysql.order_actual_start_repository import MySqlOrderActualStartRepository
    from infrastructure.mysql.scheduling_replacement_writer import _preserve_previous_leave_occupancy
    from shared_kernel.identities import ActorContext

    monkeypatch.setattr(
        "infrastructure.mysql.order_actual_start_repository.MySqlSchedulingHolidayQuery",
        lambda _conn: SimpleNamespace(
            query=lambda *_a, **_kw: SimpleNamespace(holidays=(), holiday_version="v1"),
        ),
    )
    leave_row = {
        "id": 101,
        "outcome_id": 201,
        "staff_id": 21,
        "occupancy_date": date(2026, 9, 8),
        "resolution_type": "defer_following_assignments",
        "resulting_staff_id": 21,
        "resulting_service_date": date(2026, 9, 10),
    }

    class CalendarCursor:
        def __init__(self) -> None:
            self.last_sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, _params=()):
            self.last_sql = sql

        def fetchone(self):
            if "FROM orders o JOIN clients" in self.last_sql:
                return {"service_type": "連續服務"}
            return None

        def fetchall(self):
            if "FROM scheduling_aggregates" in self.last_sql:
                return (leave_row,)
            return ()

    class CalendarConnection:
        def cursor(self):
            return CalendarCursor()

    assignment = ActualStartAssignmentFacts(
        11, 21, 1, date(2026, 9, 8), date(2026, 9, 9), (date(2026, 9, 8), date(2026, 9, 9)),
    )
    repo = MySqlOrderActualStartRepository(CalendarConnection())

    # Earlier start moves window completely before 2026-09-08 -> future defer is allowed to be dropped.
    earlier_dates, _ = repo.calculate_progressive_service_dates(
        "CASE-DEFER", date(2026, 9, 2), (assignment,), lock=True, business_today=date(2026, 9, 1),
    )
    assert earlier_dates == (date(2026, 9, 2), date(2026, 9, 3))

    # Start on 2026-09-07 still spans 2026-09-08 -> 2026-09-08 stays skipped and deferred end updates to 2026-09-09.
    spanning_dates, _ = repo.calculate_progressive_service_dates(
        "CASE-DEFER", date(2026, 9, 7), (assignment,), lock=True, business_today=date(2026, 9, 1),
    )
    assert spanning_dates == (date(2026, 9, 7), date(2026, 9, 9))

    # Once occupancy_date <= business_today, the defer is no longer unoccurred and remains protected.
    with pytest.raises(ValueError, match="actual_start_leave_outcome_conflict"):
        repo.calculate_progressive_service_dates(
            "CASE-DEFER", date(2026, 9, 2), (assignment,), lock=True, business_today=date(2026, 9, 8),
        )

    class WriterCursor:
        def __init__(self) -> None:
            self.statements: list[tuple[str, tuple[object, ...]]] = []
            self.rowcount = 0

        def execute(self, sql, parameters):
            self.statements.append((sql, parameters))
            self.rowcount = 1 if sql.startswith("UPDATE") else 0

        def fetchall(self):
            return (leave_row,)

    # Writer auto-cancels future defer when occupancy_date is outside new service window.
    cancel_cursor = WriterCursor()
    _preserve_previous_leave_occupancy(
        cancel_cursor,
        SimpleNamespace(
            command_family="orders_actual_start_rebuild",
            preserve_leave_occupancy=False,
            business_today=date(2026, 9, 1),
            actor=ActorContext("admin:1"),
            candidate=SimpleNamespace(assignments=(SimpleNamespace(staff_id=21, service_dates=earlier_dates),)),
        ),
        7,
        8,
    )
    assert any(
        "UPDATE scheduling_leave_occupancy_days SET status='cancelled'" in sql
        for sql, _ in cancel_cursor.statements
    )

    # Writer preserves future defer and updates resulting_service_date when inside new window.
    preserve_cursor = WriterCursor()
    _preserve_previous_leave_occupancy(
        preserve_cursor,
        SimpleNamespace(
            command_family="orders_actual_start_rebuild",
            preserve_leave_occupancy=False,
            business_today=date(2026, 9, 1),
            actor=ActorContext("admin:1"),
            candidate=SimpleNamespace(assignments=(SimpleNamespace(staff_id=21, service_dates=spanning_dates),)),
        ),
        7,
        8,
    )
    assert any(
        "UPDATE scheduling_leave_substitution_outcomes SET resulting_service_date=%s WHERE id=%s" in sql
        and params == (date(2026, 9, 9), 201)
        for sql, params in preserve_cursor.statements
    )
    assert any(
        "UPDATE scheduling_leave_occupancy_days SET generation_id=%s" in sql
        and params == (8, 7)
        for sql, params in preserve_cursor.statements
    )


def test_actual_start_syncs_client_and_payroll_in_same_uow_and_respects_22a_protection(monkeypatch) -> None:
    from infrastructure.mysql import accounting_due_date, accounting_freeze
    from infrastructure.mysql import order_actual_start_repository as repo_mod
    from infrastructure.mysql import automatic_client_accounting, holiday_repricing, order_terms_read_model, payroll_rebuild_repository
    from subsystems.payroll import rebuild_workflow

    calls = []
    statements = []
    root_marker = False

    class FakeCursor:
        def __init__(self, has_active_staff_obligation: bool):
            self._has_active_staff_obligation = has_active_staff_obligation

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=()):
            self._last = sql
            statements.append((sql, params))

        def fetchone(self):
            if "FROM finance_case_accounting_markers" in self._last:
                return {"1": 1} if root_marker else None
            if "FROM staff_obligations" in self._last and "direction='payable_to_staff'" in self._last:
                return {"1": 1} if self._has_active_staff_obligation else None
            return None

        def fetchall(self):
            return ()

    class FakeConnection:
        def __init__(self, has_active_staff_obligation: bool):
            self._has_active_staff_obligation = has_active_staff_obligation

        def cursor(self):
            return FakeCursor(self._has_active_staff_obligation)

    monkeypatch.setattr(order_terms_read_model, "select_order", lambda *a, **kw: {"case_no": "CASE-1"})
    monkeypatch.setattr(order_terms_read_model, "_enabled_holiday_dates", lambda *a, **kw: (date(2026, 9, 28),))
    monkeypatch.setattr(
        automatic_client_accounting, "synchronize_client_charges",
        lambda *a, **kw: calls.append(("client", kw["source_family"], kw["source_id"])),
    )
    monkeypatch.setattr(
        rebuild_workflow.PayrollRebuildWorkflow, "synchronize_in_unit_of_work",
        lambda self, case_no, **kw: calls.append(("payroll", case_no)),
    )
    monkeypatch.setattr(payroll_rebuild_repository, "MySqlPayrollRebuildRepository", lambda conn: object())
    monkeypatch.setattr(
        accounting_due_date, "sync_unpaid_case_due_dates",
        lambda cursor, case_no, **kw: calls.append(("due_dates", case_no)),
    )

    preview = SimpleNamespace(
        scheduling=SimpleNamespace(assignments=(SimpleNamespace(service_dates=(date(2026, 9, 20), date(2026, 9, 21))),))
    )
    receipt = SimpleNamespace(lifecycle_status="訂單成立")
    request = SimpleNamespace(
        case_no="CASE-1",
        idempotency_key=IdempotencyKey("actual-start-1"),
        actor=ActorContext("admin"),
        correlation_id=CorrelationId("actual-start-1"),
    )

    # First-time sync with no existing payroll_case_accounts or staff_obligations auto-initializes payroll account.
    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_amounts", lambda *a, **kw: None)
    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_case_total", lambda *a, **kw: None)
    repo_mod.MySqlOrderActualStartRepository(FakeConnection(False)).synchronize_accounting_after_actual_start(
        request, preview, receipt, 99,
    )
    assert calls == [("client", "actual_start", "99"), ("payroll", "CASE-1"), ("due_dates", "CASE-1")]
    assert any(
        "INSERT IGNORE INTO payroll_case_accounts(case_no) VALUES(%s)" in sql and params == ("CASE-1",)
        for sql, params in statements
    )

    # With 22A formal cash history and existing staff obligations, preserve protected amounts and only sync due dates.
    calls.clear()
    statements.clear()
    holiday_preview = SimpleNamespace(
        scheduling=SimpleNamespace(assignments=(SimpleNamespace(service_dates=(date(2026, 9, 28),)),))
    )
    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_amounts", lambda *a, **kw: (40000, 30000))
    repo_mod.MySqlOrderActualStartRepository(FakeConnection(True)).synchronize_accounting_after_actual_start(
        request, holiday_preview, receipt, 100,
    )
    assert calls == [("due_dates", "CASE-1")]

    # Shared intervention freeze also protects non-holiday intervened cases that already have active staff obligations.
    calls.clear()
    statements.clear()
    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_amounts", lambda *a, **kw: None)
    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_case_total", lambda *a, **kw: None)
    monkeypatch.setattr(accounting_freeze, "is_case_accounting_intervened", lambda *a, **kw: True)
    repo_mod.MySqlOrderActualStartRepository(FakeConnection(True)).synchronize_accounting_after_actual_start(
        request, preview, receipt, 101,
    )
    assert calls == [("due_dates", "CASE-1")]

    # Staff payout/manual override freeze blocks payroll recalculation even when no active staff obligation exists.
    calls.clear()
    statements.clear()
    monkeypatch.setattr(accounting_freeze, "is_case_accounting_intervened", lambda *a, **kw: True)
    monkeypatch.setattr(accounting_freeze, "is_staff_payroll_accounting_frozen", lambda *a, **kw: True)
    repo_mod.MySqlOrderActualStartRepository(FakeConnection(False)).synchronize_accounting_after_actual_start(
        request, preview, receipt, 102,
    )
    assert calls == [("due_dates", "CASE-1")]

    # A Root marker protects the case even when it has no active payroll rows.
    calls.clear()
    statements.clear()
    root_marker = True
    monkeypatch.setattr(accounting_freeze, "is_staff_payroll_accounting_frozen", lambda *a, **kw: False)
    repo_mod.MySqlOrderActualStartRepository(FakeConnection(False)).synchronize_accounting_after_actual_start(
        request, preview, receipt, 103,
    )
    assert not calls
    assert len(statements) == 1 and "finance_case_accounting_markers" in statements[0][0]
    assert statements[0][0].endswith("FOR UPDATE")



def test_actual_start_bootstraps_staff_obligation_when_client_deposit_reconciled_and_enters_ap_preview(monkeypatch) -> None:
    from contextlib import nullcontext
    from datetime import datetime
    from domains.payroll.tiered_rates import funding_due_date
    from domains.staff_payables.reconciliation import StaffPayableStatus
    from infrastructure.mysql import accounting_due_date, automatic_client_accounting, holiday_repricing
    from infrastructure.mysql import order_actual_start_repository as repo_mod
    from infrastructure.mysql import payroll_rebuild_repository
    from shared_kernel.money import MoneyNTD
    from subsystems.payroll import rebuild_workflow
    from subsystems.staff_payables.accounts_payable_export import (
        AccountsPayableExportWorkflow,
        StaffPayableExportFact,
    )

    state: dict[str, object] = {
        "payroll_case_accounts": set(),
        "staff_obligations": [],
        "client_sync_called": False,
        "payroll_sync_called": False,
    }

    class FakeCursor:
        def __init__(self) -> None:
            self._last = ""

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=()):
            self._last = sql
            if "INSERT IGNORE INTO payroll_case_accounts" in sql:
                state["payroll_case_accounts"].add(params[0])

        def fetchone(self):
            if "FROM staff_obligations" in self._last and "direction='payable_to_staff'" in self._last:
                return {"1": 1} if state["staff_obligations"] else None
            return None

        def fetchall(self):
            return ()

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

    # Client has already paid & reconciled a deposit -> load_frozen_holiday_amounts is non-None,
    # so is_case_accounting_intervened() evaluates to True, while staff side has no payouts/overrides.
    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_amounts", lambda *a, **kw: (30000, 0))
    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_case_total", lambda *a, **kw: None)
    monkeypatch.setattr(
        automatic_client_accounting,
        "synchronize_client_charges",
        lambda *a, **kw: state.__setitem__("client_sync_called", True),
    )

    def _fake_payroll_sync(self, case_no, **kw):
        assert case_no in state["payroll_case_accounts"], "payroll_case_accounts must be initialized before rebuild"
        state["payroll_sync_called"] = True
        state["staff_obligations"].append(
            {
                "obligation_identity": f"staff-formal:{case_no}:1",
                "case_no": case_no,
                "staff_id": 77,
                "recipient_name": "林月嫂",
                "bank_code": "8070019",
                "bank_account": "12345678901234",
                "amount_ntd": 28000,
                "due_date": None,
            }
        )

    def _fake_sync_due_dates(cursor, case_no, **kw):
        computed_due = funding_due_date(date(2026, 9, 25), directly_subsidized=False)
        for item in state["staff_obligations"]:
            if item["case_no"] == case_no:
                item["due_date"] = computed_due

    monkeypatch.setattr(rebuild_workflow.PayrollRebuildWorkflow, "synchronize_in_unit_of_work", _fake_payroll_sync)
    monkeypatch.setattr(payroll_rebuild_repository, "MySqlPayrollRebuildRepository", lambda conn: object())
    monkeypatch.setattr(accounting_due_date, "sync_unpaid_case_due_dates", _fake_sync_due_dates)

    preview = SimpleNamespace(
        scheduling=SimpleNamespace(assignments=(SimpleNamespace(service_dates=(date(2026, 9, 10), date(2026, 9, 25))),))
    )
    receipt = SimpleNamespace(lifecycle_status=OrderLifecycleStatus.IN_SERVICE)
    request = SimpleNamespace(
        case_no="115000201",
        idempotency_key=IdempotencyKey("actual-start-deposit-paid"),
        actor=ActorContext("admin"),
        correlation_id=CorrelationId("actual-start-deposit-paid"),
    )

    repo_mod.MySqlOrderActualStartRepository(FakeConnection()).synchronize_accounting_after_actual_start(
        request, preview, receipt, 201,
    )

    assert state["client_sync_called"] is False
    assert state["payroll_sync_called"] is True
    assert "115000201" in state["payroll_case_accounts"]
    assert len(state["staff_obligations"]) == 1
    created = state["staff_obligations"][0]
    expected_due = date(2026, 10, 15)
    assert created["due_date"] == expected_due

    class _CreatedStaffSource:
        def load(self, target_payment_date: date):
            return tuple(
                StaffPayableExportFact(
                    obligation_identity=item["obligation_identity"],
                    case_no=item["case_no"],
                    staff_id=item["staff_id"],
                    recipient_name=item["recipient_name"],
                    bank_code=item["bank_code"],
                    bank_account=item["bank_account"],
                    amount=MoneyNTD(item["amount_ntd"]),
                    payment_date=item["due_date"],
                    status=StaffPayableStatus.PAYABLE,
                )
                for item in state["staff_obligations"]
                if item["due_date"] is not None
                and (item["due_date"].year, item["due_date"].month)
                == (target_payment_date.year, target_payment_date.month)
            )

    class _EmptyRefundSource:
        def load(self, target_payment_date: date):
            return ()

    export_workflow = AccountsPayableExportWorkflow(
        staff_source=_CreatedStaffSource(),
        refund_source=_EmptyRefundSource(),
        archive=SimpleNamespace(),
        read_snapshot_factory=nullcontext,
        clock=lambda: datetime(2026, 10, 1, 9, 0, 0),
    )
    rows, preflight = export_workflow.preview(expected_due)
    assert len(rows) == 1
    assert rows[0].case_numbers == ("115000201",)
    assert rows[0].payment_date == expected_due
    assert rows[0].amount == MoneyNTD(28000)
    assert preflight.blocked_settlement_cases == ()


def test_actual_start_workflow_propagates_accounting_freeze_reminder_and_receipt_roundtrip() -> None:
    from datetime import timedelta
    from infrastructure.mysql.order_actual_start_repository import _receipt_from_payload, _require_exact_receipt_keys
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from shared_kernel.fingerprints import fingerprint_payload
    from subsystems.orders.actual_start_workflow import _build_receipt, _preview_result

    target = date(2026, 8, 3)
    base_facts = SimpleNamespace(
        order=SimpleNamespace(case_no="CASE-1", version=2),
        scheduling=SimpleNamespace(aggregate_version=3, generation_number=2),
        client_finance=SimpleNamespace(account_version=1),
        payroll=SimpleNamespace(payroll_version=1),
        lifecycle=SimpleNamespace(actual_start_date=date(2026, 8, 1)),
        accounting_frozen=True,
    )
    preview_res = _preview_result(
        base_facts,
        SimpleNamespace(
            actual_start_date=target,
            actual_end_date=target + timedelta(days=5),
            fingerprint=fingerprint_payload({"actual": 1}),
        ),
        SimpleNamespace(
            case_no="CASE-1",
            resulting_aggregate_version=4,
            generation_number=3,
            cancelled_assignment_ids=(),
            assignments=(SimpleNamespace(candidate_key="a:1", service_dates=(target,), actual_hours=8.0),),
        ),
        SimpleNamespace(deposit_settled=True, all_formal_obligations_settled=False, fingerprint=fingerprint_payload({"cs": 1})),
        SimpleNamespace(
            after_status=OrderLifecycleStatus.IN_SERVICE,
            service_data_lock_should_exist=True,
            service_data_lock_was_present=False,
            fingerprint=fingerprint_payload({"lc": 1}),
        ),
        ActualStartReconfirmationAction if False else SimpleNamespace(
            action=ActualStartReconfirmationAction.NO_OP, settlement_identity=None, fingerprint=fingerprint_payload({"rc": 1}),
        ),
        (),
    )
    assert preview_res.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
    receipt = _build_receipt(preview_res)
    assert isinstance(receipt, OrderTermsReceipt)
    assert receipt.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
    payload = json.loads(json.dumps(_receipt_payload(receipt)))
    _require_exact_receipt_keys(payload)
    assert _receipt_from_payload(payload) == receipt


@pytest.mark.parametrize("hours", ((24, 8), (8, 24)))
def test_ordered_actual_start_reschedule_preserves_nominal_occupancy_and_public_contract(hours):
    from decimal import Decimal
    from api.routes import order_actual_start, order_cancellation, order_terms
    from api.schemas.order_actual_start import ActualStartAssignmentView, ActualStartSchedulingView
    from api.scheduling_preview_projection import scheduling_preview_payload
    from domains.orders.service_day_quota import ServiceDayQuota
    from domains.scheduling.assignment_plan import collect_shift_conflicts

    source_dates = (date(2027, 5, 1), date(2027, 5, 2))
    target_dates = (date(2027, 5, 6), date(2027, 5, 9))
    shift = ServiceTimeTerms(time(8), time(8), 1)
    order = ActualStartOrderFacts("SYN", 3, None, False, shift)
    scheduling = ActualStartSchedulingFacts("SYN", 5, 1, source_dates[0], tuple(
        ActualStartAssignmentFacts(i, i, i, day, day, (day,))
        for i, day in enumerate(source_dates, 1)
    ))
    quotas = tuple(ServiceDayQuota(1, Decimal(hour)) for hour in hours)
    candidate = build_actual_start_candidate(
        order, scheduling, target_dates[0], hours[0], target_dates,
        service_day_quotas=quotas,
    )
    replacement = to_scheduling_generation_candidate(candidate)
    assert [assignment.actual_hours for assignment in replacement.assignments] == list(hours)
    assert [assignment.nominal_service_hours_by_date for assignment in replacement.assignments] == [
        ((day, Decimal(hour)),) for day, hour in zip(target_dates, hours)
    ]
    assert all(not assignment.service_hours_overrides for assignment in replacement.assignments)
    competing = tuple(StaffOccupancyFact(i, day, "OTHER", ServiceTimeTerms(time(18), time(20), 0))
                      for i, day in enumerate(target_dates, 1))
    assert [conflict.date for conflict in collect_shift_conflicts(
        "SYN", shift, replacement.assignments, competing
    )] == [target_dates[hours.index(24)]]

    # ActualStart uses a strict schema; other Orders preview routes use the
    # same public generation projection and may never leak internal quota data.
    for route in (order_actual_start, order_cancellation, order_terms):
        payload = scheduling_preview_payload(replacement, route._materialize)
        ActualStartSchedulingView.model_validate(payload)
        assert all("nominal_service_hours_by_date" not in a for a in payload["assignments"])

    # Existing special 4h override survives reallocation and is not replaced
    # by the nominal 8h/24h plan quota.
    first, second = scheduling.assignments
    override_source = replace(first, service_hours_overrides=((source_dates[0], 4),))
    overridden = build_actual_start_candidate(
        order, replace(scheduling, assignments=(override_source, second)),
        target_dates[0], hours[0], target_dates, service_day_quotas=quotas,
    )
    first_new, second_new = to_scheduling_generation_candidate(overridden).assignments
    assert first_new.actual_hours == 4
    assert first_new.service_hours_overrides == ((target_dates[0], 4),)
    assert second_new.actual_hours == hours[1]


def test_segmented_actual_start_reset_receipt_has_fixed_per_day_basis_and_legacy_compatibility():
    from datetime import timedelta
    from infrastructure.mysql.order_actual_start_repository import _receipt_from_payload
    from api.routes.order_actual_start import _adjustment_reset_payload
    from shared_kernel.fingerprints import fingerprint_payload
    from subsystems.orders.actual_start_workflow import ActualStartRescheduleReceipt
    from domains.orders.service_day_quota import ServiceDayQuota
    from subsystems.orders.actual_start_workflow import actual_start_reset_nominal_hours

    dates = tuple(date(2027, 5, 1) + timedelta(days=i) for i in range(44))
    nominal = actual_start_reset_nominal_hours((ServiceDayQuota(24, 13), ServiceDayQuota(20, 8)), dates)
    assert nominal == (13,) * 24 + (8,) * 20
    reset = ActualStartServiceDateAdjustmentReset(dates, 13, 2, nominal_daily_hours=nominal)
    assert fingerprint_payload(reset.fingerprint_payload()) != fingerprint_payload(
        replace(reset, nominal_daily_hours=tuple(reversed(nominal))).fingerprint_payload())
    base = OrderTermsReceipt("SYNTH-RESET", 2, 3, 2, 1, 1, OrderLifecycleStatus.IN_SERVICE,
        True, (), ("new:1",), 44, 472, fingerprint_payload(reset.fingerprint_payload()))
    receipt = ActualStartRescheduleReceipt.with_adjustment_reset(base, reset)
    payload = json.loads(json.dumps(_receipt_payload(receipt)))
    assert _receipt_from_payload(payload) == receipt
    assert _adjustment_reset_payload(reset)["service_date_adjustment_reset"]["nominal_daily_hours"] == nominal
    for changed in ([13] * 44, [13] * 43, [13] * 43 + [0]):
        bad = {**payload, "service_date_adjustment_reset": {
            **payload["service_date_adjustment_reset"], "nominal_daily_hours": changed}}
        with pytest.raises(ValueError, match="actual_start_receipt_integrity_violation"):
            _receipt_from_payload(bad)
    legacy = ActualStartServiceDateAdjustmentReset(dates, 13, 2)
    legacy_receipt = ActualStartRescheduleReceipt.with_adjustment_reset(replace(base, official_service_hours=572), legacy)
    legacy_payload = json.loads(json.dumps(_receipt_payload(legacy_receipt)))
    assert "nominal_daily_hours" not in legacy_payload["service_date_adjustment_reset"]
    assert _receipt_from_payload(legacy_payload) == legacy_receipt
