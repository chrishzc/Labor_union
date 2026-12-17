"""Invariant and API tests for Actual Start draft conflict preview and substitute split."""

from __future__ import annotations

from datetime import date, datetime, time
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

from api.dependencies.order_actual_start import ActualStartApplication
from api.routes.order_actual_start import (
    ActualStartApplyBody,
    ActualStartPreviewBody,
    apply_actual_start,
    preview_actual_start,
)
from api.schemas.order_actual_start import (
    ActualStartReschedulePreviewView,
    ActualStartRescheduleReceiptView,
)
from domains.client_finance.obligation_planning import (
    ClientFinanceTermsFacts,
    ClientPaymentTerms,
)
from domains.orders.actual_start import (
    ActualStartAssignmentFacts,
    ActualStartOrderFacts,
    ActualStartReconfirmationFacts,
    ActualStartReconfirmationState,
    ActualStartSchedulingFacts,
    build_actual_start_candidate,
    to_scheduling_generation_candidate,
)
from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
from domains.orders.terms import (
    OrderAggregateFacts,
    OrderTerms,
    ServiceTimeTerms,
)
from domains.scheduling.assignment_plan import StaffOccupancyFact
from domains.scheduling.generation import (
    EffectiveAssignmentSegment,
    SchedulingGenerationFacts,
)
from infrastructure.mysql import order_actual_start_repository as mysql_repository
from infrastructure.mysql.order_actual_start_repository import MySqlOrderActualStartRepository
from infrastructure.mysql.payroll_terms_writer import (
    persist_actual_start_rate_snapshot_carry,
)
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from shared_kernel.money import MoneyNTD
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.orders.actual_start_workflow import (
    ActualStartApplyRequest,
    ActualStartQueryFacts,
    ActualStartWorkflow,
    ActualStartWorkflowContext,
)
from subsystems.orders.terms_workflow import CommandClaimState, TermsWorkflowFacts


def _service_time() -> ServiceTimeTerms:
    return ServiceTimeTerms(time(9, 0), time(17, 0), 0)


def _workflow_context(
    *,
    case_no: str = "115000118",
    staff_id: int = 10,
    old_dates: tuple[date, ...],
) -> ActualStartWorkflowContext:
    terms = OrderTerms(
        planned_start_date=old_dates[0],
        service_days=len(old_dates),
        service_hours_per_day=8,
        floor_fee=MoneyNTD(3000),
        service_time=_service_time(),
    )
    facts = TermsWorkflowFacts(
        order=OrderAggregateFacts(case_no, 1, terms, False, "municipal"),
        scheduling=SchedulingGenerationFacts(
            case_no=case_no,
            aggregate_version=2,
            generation_number=1,
            segments=(
                EffectiveAssignmentSegment(
                    assignment_id=11,
                    staff_id=staff_id,
                    sequence=1,
                    service_day_count=len(old_dates),
                    assigned_start_date=old_dates[0],
                    assigned_end_date=old_dates[-1],
                    official_service_dates=old_dates,
                ),
            ),
            service_started=False,
        ),
        planned_service_dates=old_dates,
        planned_end_date=old_dates[-1],
        client_finance=SimpleNamespace(
            case_no=case_no,
            account_version=3,
            existing_obligations=(),
            deposit_gate_override_active=False,
            open_nonstage_obligation_count=0,
            payment_terms=SimpleNamespace(deposit_service_days=0),
        ),
        payroll=SimpleNamespace(payroll_version=4),
        lifecycle=OrderLifecycleRootFacts(
            case_no,
            OrderLifecycleStatus.ESTABLISHED,
            True,
            None,
            True,
            False,
            False,
        ),
    )
    return ActualStartWorkflowContext(
        facts,
        ActualStartReconfirmationFacts(
            ActualStartReconfirmationState.NOT_REQUIRED, None, None, True
        ),
    )


def _setup_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    occupied: list[StaffOccupancyFact],
    staff_rows: dict[int, dict[str, object]],
    old_dates: tuple[date, ...],
    new_dates: tuple[date, ...],
):
    context = _workflow_context(old_dates=old_dates)

    class Cursor:
        def __init__(self) -> None:
            self.last_sql = ""
            self.last_args: tuple[object, ...] = ()

        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def execute(self, sql: str, args: tuple[object, ...] = ()) -> None:
            self.last_sql = sql
            self.last_args = args

        def fetchall(self) -> tuple[dict[str, object], ...]:
            if "FROM staff s" in self.last_sql:
                return tuple(
                    staff_rows[int(sid)]
                    for sid in self.last_args
                    if int(sid) in staff_rows
                )
            return ()

        def fetchone(self) -> dict[str, object] | None:
            return None

    cursor = Cursor()
    mysql = MySqlOrderActualStartRepository(SimpleNamespace(cursor=lambda: cursor))
    locked_staff_history: list[tuple[int, ...]] = []

    def fake_load_occupancy(
        _cursor: object,
        staff_ids: tuple[int, ...],
        case_no: str,
        *,
        lock: bool,
        actual_start_date: date | None = None,
    ) -> tuple[tuple[StaffOccupancyFact, ...], tuple[int, ...]]:
        del lock, actual_start_date
        return (
            tuple(
                fact
                for fact in occupied
                if fact.staff_id in staff_ids and fact.source_case_no != case_no
            ),
            (),
        )

    monkeypatch.setattr(mysql_repository, "load_occupancy_snapshot", fake_load_occupancy)
    monkeypatch.setattr(
        mysql_repository,
        "load_case_service_time",
        lambda *_args, **_kwargs: _service_time(),
    )

    repository = Mock()
    repository.load_actual_start_query.return_value = ActualStartQueryFacts(
        case_no="115000118",
        current_actual_start_date=None,
        planned_start_date=old_dates[0],
        service_data_locked=False,
        order_version=1,
        scheduling_version=2,
        scheduling_generation=1,
        client_finance_version=3,
        payroll_version=4,
        has_formal_assignments=True,
        historical_precision_restarted=False,
    )
    repository.load_for_preview.return_value = context
    repository.preflight_impacted_staff_ids.return_value = (10,)

    def fake_load_for_apply(
        _case_no: str, staff_ids: tuple[int, ...]
    ) -> ActualStartWorkflowContext:
        locked_staff_history.append(staff_ids)
        return context

    repository.load_for_apply.side_effect = fake_load_for_apply
    repository.calculate_progressive_service_dates.side_effect = (
        lambda *_args, **kwargs: (
            kwargs.get("selected_service_dates", new_dates),
            "calendar-v1",
        )
    )
    repository.collect_replacement_conflicts = mysql.collect_replacement_conflicts
    repository.validate_replacement_availability = mysql.validate_replacement_availability
    repository.sync_confirmed_service_dates_after_actual_start = Mock()
    repository.claim_actual_start_command.return_value = CommandClaimState.CREATED
    repository.find_actual_start_receipt.return_value = None
    repository.replace_scheduling_generation.return_value = SimpleNamespace(
        scheduling_receipt_id=91
    )

    uow = Mock()
    uow.__enter__ = Mock(return_value=uow)
    uow.__exit__ = Mock(return_value=False)
    workflow = ActualStartWorkflow(
        repository,
        lambda: uow,
        FixedBusinessClock(datetime(2027, 1, 10, 10, tzinfo=TAIPEI_TIME_ZONE)),
    )
    application = ActualStartApplication(repository, workflow)
    principal = AdminPrincipal(
        id=1,
        username="admin",
        display_name="Admin",
        role="admin",
    )

    class RouteClient:
        def preview(self, body: dict[str, object]) -> dict[str, object]:
            parsed_body = ActualStartPreviewBody.model_validate(body)
            response = preview_actual_start(
                parsed_body,
                case_no="115000118",
                correlation_id="corr-preview",
                principal=principal,
                application=application,
            )
            assert response.success is True
            validated = ActualStartReschedulePreviewView.model_validate(response.data)
            return validated.model_dump(mode="json")

        def apply(
            self, body: dict[str, object], *, idempotency_key: str
        ) -> dict[str, object]:
            parsed_body = ActualStartApplyBody.model_validate(body)
            response = apply_actual_start(
                parsed_body,
                case_no="115000118",
                idempotency_key=idempotency_key,
                correlation_id="corr-apply",
                principal=principal,
                application=application,
            )
            assert response.success is True
            validated = ActualStartRescheduleReceiptView.model_validate(response.data)
            return validated.model_dump(mode="json")

    return RouteClient(), workflow, repository, locked_staff_history


def test_domain_build_candidate_splits_segments_with_date_staff_overrides() -> None:
    order = ActualStartOrderFacts("115000118", 1, None, False, _service_time())
    old_dates = (
        date(2027, 1, 18),
        date(2027, 1, 19),
        date(2027, 1, 20),
        date(2027, 1, 21),
    )
    scheduling = ActualStartSchedulingFacts(
        "115000118",
        2,
        1,
        date(2027, 1, 18),
        (
            ActualStartAssignmentFacts(
                11, 10, 1, old_dates[0], old_dates[-1], old_dates
            ),
        ),
    )
    new_dates = (
        date(2027, 1, 25),
        date(2027, 1, 26),
        date(2027, 1, 27),
        date(2027, 1, 28),
    )
    candidate = build_actual_start_candidate(
        order,
        scheduling,
        date(2027, 1, 25),
        8,
        new_dates,
        date_staff_overrides=(
            (date(2027, 1, 27), 20),
            (date(2027, 1, 28), 20),
        ),
    )
    assert len(candidate.assignments) == 2
    assert candidate.assignments[0].staff_id == 10
    assert candidate.assignments[0].source_assignment_id == 11
    assert candidate.assignments[0].service_dates == (
        date(2027, 1, 25),
        date(2027, 1, 26),
    )
    assert candidate.assignments[1].staff_id == 20
    assert candidate.assignments[1].source_assignment_id is None
    assert candidate.assignments[1].lineage_source_assignment_ids == (11,)
    assert candidate.assignments[1].service_dates == (
        date(2027, 1, 27),
        date(2027, 1, 28),
    )
    gen = to_scheduling_generation_candidate(candidate)
    assert gen.cancelled_assignment_ids == (11,)
    assert gen.assignments[0].lineage_source_assignment_ids == (11,)
    assert gen.assignments[1].lineage_source_assignment_ids == (11,)


def test_preview_returns_draft_conflicts_and_apply_blocks_until_substitute_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_dates = (
        date(2027, 1, 18),
        date(2027, 1, 19),
        date(2027, 1, 20),
        date(2027, 1, 21),
    )
    new_dates = (
        date(2027, 1, 25),
        date(2027, 1, 26),
        date(2027, 1, 27),
        date(2027, 1, 28),
    )
    occupied = [
        StaffOccupancyFact(
            10,
            date(2027, 1, 27),
            "115000204",
            _service_time(),
            actual_start_date=date(2027, 1, 27),
        ),
        StaffOccupancyFact(
            10,
            date(2027, 1, 28),
            "115000204",
            _service_time(),
            actual_start_date=date(2027, 1, 27),
        ),
    ]
    staff_rows = {
        10: {"id": 10, "name": "林敏真", "status": "active", "lifecycle_state": "active"},
        20: {"id": 20, "name": "王代班", "status": "active", "lifecycle_state": "active"},
    }
    client, _workflow, repository, locked_staff_history = _setup_harness(
        monkeypatch,
        occupied=occupied,
        staff_rows=staff_rows,
        old_dates=old_dates,
        new_dates=new_dates,
    )

    conflict_data = client.preview({"new_actual_start_date": "2027-01-25"})
    assert conflict_data["can_apply"] is False
    assert conflict_data["preview_fingerprint"] is None
    assert conflict_data["conflicts"] == [
        {
            "date": "2027-01-27",
            "staff_id": 10,
            "staff_name": "林敏真",
            "conflict_type": "case_schedule",
            "conflict_case_no": "115000204",
            "message": "與案件 115000204 排班衝突",
        },
        {
            "date": "2027-01-28",
            "staff_id": 10,
            "staff_name": "林敏真",
            "conflict_type": "case_schedule",
            "conflict_case_no": "115000204",
            "message": "與案件 115000204 排班衝突",
        },
    ]

    with pytest.raises(HTTPException) as rejected_apply:
        client.apply(
            {
                "operation": "reschedule",
                "new_actual_start_date": "2027-01-25",
                "expected_order_version": 1,
                "expected_scheduling_version": 2,
                "preview_fingerprint": "0" * 64,
            },
            idempotency_key="idem-conflict-apply",
        )
    assert rejected_apply.value.status_code == 409
    assert rejected_apply.value.detail["error"]["code"] == "actual_start_staff_schedule_conflict"
    repository.replace_scheduling_generation.assert_not_called()

    resolved_data = client.preview(
        {
            "new_actual_start_date": "2027-01-25",
            "date_staff_overrides": {"2027-01-27": 20, "2027-01-28": 20},
        }
    )
    assert resolved_data["can_apply"] is True
    assert resolved_data["conflicts"] == []
    assert isinstance(resolved_data["preview_fingerprint"], str)
    assert len(resolved_data["preview_fingerprint"]) == 64
    assert [
        (item["staff_id"], item["service_dates"])
        for item in resolved_data["scheduling"]["assignments"]
    ] == [
        (10, ["2027-01-25", "2027-01-26"]),
        (20, ["2027-01-27", "2027-01-28"]),
    ]

    receipt = client.apply(
        {
            "operation": "reschedule",
            "new_actual_start_date": "2027-01-25",
            "date_staff_overrides": {"2027-01-27": 20, "2027-01-28": 20},
            "expected_order_version": 1,
            "expected_scheduling_version": 2,
            "preview_fingerprint": resolved_data["preview_fingerprint"],
            "reason": "尾段改派代班月嫂",
        },
        idempotency_key="idem-resolved-apply",
    )
    assert receipt["official_service_day_count"] == 4
    assert receipt["official_service_hours"] == 32
    assert receipt["cancelled_assignment_ids"] == [11]
    assert receipt["created_assignment_keys"] == ["115000118:g2:a1", "115000118:g2:a2"]
    assert locked_staff_history == [(10,), (10, 20)]
    repository.sync_confirmed_service_dates_after_actual_start.assert_called_once()


def test_substitute_conflict_and_concurrent_booking_are_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_dates = (date(2027, 1, 18), date(2027, 1, 19))
    new_dates = (date(2027, 1, 25), date(2027, 1, 26))
    occupied = [
        StaffOccupancyFact(
            10,
            date(2027, 1, 26),
            "115000204",
            _service_time(),
            actual_start_date=date(2027, 1, 26),
        ),
        StaffOccupancyFact(
            20,
            date(2027, 1, 26),
            "staff_unavailability",
            all_day=True,
            block_end=date(2027, 1, 26),
        ),
    ]
    staff_rows = {
        10: {"id": 10, "name": "林敏真", "status": "active", "lifecycle_state": "active"},
        20: {"id": 20, "name": "王代班", "status": "active", "lifecycle_state": "active"},
        30: {"id": 30, "name": "張無衝突", "status": "active", "lifecycle_state": "active"},
    }
    client, _workflow, repository, _ = _setup_harness(
        monkeypatch,
        occupied=occupied,
        staff_rows=staff_rows,
        old_dates=old_dates,
        new_dates=new_dates,
    )

    sub_data = client.preview(
        {
            "new_actual_start_date": "2027-01-25",
            "date_staff_overrides": {"2027-01-26": 20},
        }
    )
    assert sub_data["can_apply"] is False
    assert sub_data["preview_fingerprint"] is None
    assert sub_data["conflicts"] == [
        {
            "date": "2027-01-26",
            "staff_id": 20,
            "staff_name": "王代班",
            "conflict_type": "unavailability_block",
            "conflict_case_no": None,
            "message": "月嫂已設定不可排班區塊",
        }
    ]

    clean_preview = client.preview(
        {
            "new_actual_start_date": "2027-01-25",
            "date_staff_overrides": {"2027-01-26": 30},
        }
    )
    fingerprint = clean_preview["preview_fingerprint"]
    assert isinstance(fingerprint, str)

    occupied.append(
        StaffOccupancyFact(
            30,
            date(2027, 1, 26),
            "115000999",
            _service_time(),
            actual_start_date=date(2027, 1, 26),
        )
    )
    with pytest.raises(HTTPException) as raced_apply:
        client.apply(
            {
                "operation": "reschedule",
                "new_actual_start_date": "2027-01-25",
                "date_staff_overrides": {"2027-01-26": 30},
                "expected_order_version": 1,
                "expected_scheduling_version": 2,
                "preview_fingerprint": fingerprint,
            },
            idempotency_key="idem-raced-sub",
        )
    assert raced_apply.value.status_code == 409
    assert raced_apply.value.detail["error"]["code"] == "actual_start_staff_schedule_conflict"
    repository.replace_scheduling_generation.assert_not_called()

    with pytest.raises(HTTPException) as invalid_override:
        client.preview(
            {
                "new_actual_start_date": "2027-01-25",
                "date_staff_overrides": {"2027-02-01": 30},
            }
        )
    assert invalid_override.value.status_code == 422
    assert invalid_override.value.detail["error"]["code"] == "actual_start_date_staff_overrides_invalid"


def test_split_rate_snapshot_carry_supports_substitute_segment() -> None:
    class Cursor:
        def __init__(self) -> None:
            self.statements: list[tuple[str, object]] = []
            self.last_sql = ""
            self.last_args: tuple[object, ...] = ()

        def execute(self, sql: str, args: tuple[object, ...] = ()) -> None:
            self.last_sql = sql
            self.last_args = args
            self.statements.append((sql, args))

        def fetchone(self) -> dict[str, object] | None:
            if "FROM orders JOIN clients" in self.last_sql:
                return {
                    "identity_status": "一般身份",
                    "start_date": date(2027, 1, 18),
                    "effective_values_json": None,
                }
            return None

        def fetchall(self) -> tuple[dict[str, object], ...]:
            if "FROM assignment_payroll_rate_snapshots" in self.last_sql:
                return ({
                    "policy_version": 5,
                    "policy_kind": "standard",
                    "hourly_rate_ntd": 400,
                },)
            if "FROM case_payroll_rate_policy_snapshots" in self.last_sql:
                return ({
                    "policy_version": 6,
                    "policy_kind": "standard",
                    "hourly_rate_ntd": 420,
                },)
            return ()

        def executemany(self, sql: str, rows: object) -> None:
            self.statements.append((sql, rows))

    assignments = (
        SimpleNamespace(
            candidate_key="115000118:g2:a1",
            source_assignment_id=11,
            lineage_source_assignment_ids=(11,),
        ),
        SimpleNamespace(
            candidate_key="115000118:g2:a2",
            source_assignment_id=None,
            lineage_source_assignment_ids=(11,),
        ),
    )
    cursor = Cursor()
    command = SimpleNamespace(
        candidate=SimpleNamespace(case_no="115000118", assignments=assignments)
    )
    result = SimpleNamespace(
        assignment_resolution=SimpleNamespace(
            assignment_id_by_candidate_key={
                "115000118:g2:a1": 201,
                "115000118:g2:a2": 202,
            }
        )
    )
    persist_actual_start_rate_snapshot_carry(cursor, command, result)
    assert cursor.statements[-1][1] == (
        (201, 5, "standard", 400, "carried-from:11"),
        (202, 6, "standard", 420, "case-policy"),
    )


def test_sync_confirmed_service_dates_persists_per_day_staff_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_calls: list[tuple[object, ...]] = []

    class FakeServiceDateRepo:
        def __init__(self, _connection: object) -> None:
            pass

        def save(self, candidate: object, **kwargs: object) -> None:
            saved_calls.append((candidate, kwargs))

    class FakeMatchingRepo:
        def __init__(self, _connection: object) -> None:
            pass

        def invalidate_current_snapshot(self, case_no: str) -> None:
            saved_calls.append(("invalidated", case_no))

    monkeypatch.setattr(
        mysql_repository,
        "MySqlServiceDateConfirmationRepository",
        FakeServiceDateRepo,
    )
    monkeypatch.setattr(
        mysql_repository,
        "MySqlMatchingScheduleConfirmationRepository",
        FakeMatchingRepo,
    )

    class Cursor:
        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def execute(self, _sql: str, _args: tuple[object, ...] = ()) -> None:
            pass

        def fetchone(self) -> dict[str, object]:
            return {"version": 3}

    repo = MySqlOrderActualStartRepository(SimpleNamespace(cursor=lambda: Cursor()))
    request = ActualStartApplyRequest(
        "115000118",
        date(2027, 1, 25),
        ExpectedVersion(1),
        ExpectedVersion(2),
        PreviewFingerprint("a" * 64),
        IdempotencyKey("idem-sync-1"),
        ActorContext("admin"),
        "split substitute",
        CorrelationId("corr-sync-1"),
        date_staff_overrides=((date(2027, 1, 27), 20), (date(2027, 1, 28), 20)),
    )
    preview = SimpleNamespace(
        scheduling=SimpleNamespace(
            assignments=(
                SimpleNamespace(
                    staff_id=10,
                    service_dates=(date(2027, 1, 25), date(2027, 1, 26)),
                ),
                SimpleNamespace(
                    staff_id=20,
                    service_dates=(date(2027, 1, 27), date(2027, 1, 28)),
                ),
            )
        )
    )
    receipt = SimpleNamespace(order_version=2, scheduling_version=3)
    repo.sync_confirmed_service_dates_after_actual_start(
        request, preview, receipt, PreviewFingerprint("b" * 64)
    )
    assert len(saved_calls) == 2
    candidate, kwargs = saved_calls[0]
    assert candidate.service_dates == (
        date(2027, 1, 25),
        date(2027, 1, 26),
        date(2027, 1, 27),
        date(2027, 1, 28),
    )
    assert candidate.current_confirmed_version == 3
    assert kwargs["staff_ids"] == (10, 10, 20, 20)
    assert saved_calls[1] == ("invalidated", "115000118")
