"""
File: test_order_auto_completion_workflow.py
Description: 驗證 canonical Orders 服務完成 Preview、Apply、冪等與 typed blocker。
"""

from datetime import date, datetime, tzinfo
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from domains.orders.auto_completion import build_auto_completion_candidate
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.payroll.calculation import (
    OfficialAssignmentServiceFacts,
    PayrollPolicyKind,
    PayrollTerms,
    rate_snapshot,
)
from infrastructure.mysql import payroll_rebuild_repository
from infrastructure.mysql.order_auto_completion_repository import (
    MySqlOrderAutoCompletionRepository,
)
from shared_kernel.durable_job_queue import DurableJobCommand
from shared_kernel.errors import ErrorCategory
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from shared_kernel.money import MoneyNTD
from subsystems.orders import auto_completion_workflow
from subsystems.orders.auto_completion_workflow import (
    AutoCompleteOrderService,
    AutoCompletionApplyRequest,
    AutoCompletionClaimState,
    AutoCompletionPreviewRequest,
    AutoCompletionRepositoryConflictError,
    AutoCompletionRepositoryIntegrityError,
    AutoCompletionRepositoryNotFoundError,
    AutoCompletionWorkflowError,
    CompletionDateSyncRequest,
)
from subsystems.payroll.rebuild_workflow import (
    PayrollRebuildFacts,
    StaffObligationActionKind,
)


class _UnitOfWork:
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def commit(self): self.committed = True


class _Repository:
    def __init__(self, facts):
        self.facts, self.receipt, self.writes, self.failed_job = facts, None, [], False

    def claim_command(self, *_): return AutoCompletionClaimState.CREATED
    def find_receipt(self, *_): return self.receipt
    def load_locked_facts(self, _): return self.facts
    def load_preview_facts(self, _): return self.facts
    def append_lifecycle_event(self, *_): self.writes.append("event"); return 9
    def update_order(self, *_): self.writes.append("order")
    def append_outbox(self, *_): self.writes.append("outbox")
    def save_receipt(self, receipt): self.writes.append("receipt"); self.receipt = type("Stored", (), {"command_fingerprint": receipt.command_fingerprint, "receipt": receipt})()
    def has_failed_auto_completion_job(self, *_): return self.failed_job
    def enqueue_auto_completion(self, command: DurableJobCommand) -> None:
        self.writes.append(command)

    def update_actual_end_date(self, case_no, expected_version, actual_end_date):
        self.writes.append(("actual_end_date", case_no, expected_version, actual_end_date))
        self.facts["authoritative_facts"]["actual_end_date"] = actual_end_date
        self.facts["locked_order"]["lifecycle_version"] = expected_version + 1


class _ReplayRepository(_Repository):
    def __init__(self, facts):
        super().__init__(facts)
        self.claims = {}
        self.receipts = {}

    def claim_command(self, request, fingerprint):
        key = request.idempotency_key.value
        prior = self.claims.get(key)
        if prior is None:
            self.claims[key] = fingerprint
            return AutoCompletionClaimState.CREATED
        return AutoCompletionClaimState.MATCHED if prior == fingerprint else AutoCompletionClaimState.MISMATCH

    def find_receipt(self, key):
        return self.receipts.get(key.value)

    def save_receipt(self, receipt):
        super().save_receipt(receipt)
        self.receipts[receipt.idempotency_key.value] = self.receipt


def _request(evaluation_at="2026-08-04T17:00:00+08:00", preview_fingerprint=None, *, case_no="G05-CASE", key="g05-unit-key", expected_version=3, reason="scheduled completion evaluation"):
    return AutoCompletionApplyRequest(case_no, ExpectedVersion(expected_version), datetime.fromisoformat(evaluation_at), IdempotencyKey(key), ActorContext("g05-test"), reason, CorrelationId("g05-unit"), preview_fingerprint)


def _facts(*, blockers=(), status="服務中", cancellation=False, completion="2026-08-04T17:00:00+08:00"):
    return {
        "locked_order": {"status": status, "lifecycle_version": 3},
        "authoritative_facts": {
            "cancellation": cancellation,
            "cancellation_reason": "fixture cancellation" if cancellation else None,
            "deposit_reconciled": False,
            "deposit_settlement_identity": None,
            "actual_start_date": "2026-08-04",
            "actual_end_date": "2026-08-04",
            "evaluation_at": "2026-08-04T17:00:00+08:00",
            "completion_instant": completion,
            "completion_facts_consistent": True,
            "actual_start_reconfirmed": True,
            "effective_scheduling_generation_id": 1,
            "official_service_dates": ("2026-08-04",),
            "transition_blockers": {"enter_service": (), "auto_complete": blockers},
            "manual_correction_target": None,
        },
    }


def _sync_facts(
    *, status: str = "服務中", actual_end: str | None = "2026-12-04",
    official: tuple[str, ...] = ("2026-11-25", "2026-11-26"),
    completion: str = "2026-11-26T17:00:00+08:00", blockers: tuple[str, ...] = (),
):
    facts = _facts(status=status, completion=completion, blockers=blockers)
    facts["authoritative_facts"]["actual_end_date"] = actual_end
    facts["authoritative_facts"]["official_service_dates"] = official
    if not official:
        facts["authoritative_facts"]["effective_scheduling_generation_id"] = None
        facts["authoritative_facts"]["completion_facts_consistent"] = False
        facts["authoritative_facts"]["completion_instant"] = None
    return facts


def _sync_request(service, case_no="G05-CASE"):
    status = service.query(AutoCompletionPreviewRequest(case_no, datetime.fromisoformat("2026-12-01T09:00:00+08:00"), CorrelationId("sync")))
    return status, CompletionDateSyncRequest(case_no, ExpectedVersion(status.expected_order_version), PreviewFingerprint(status.completion_date_sync_fingerprint or "0" * 64), ActorContext("sync-test"), CorrelationId("sync"))


@pytest.fixture
def sync_clock_at_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    class SyncClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime.fromisoformat("2026-11-26T17:00:00+08:00").astimezone(tz)

    monkeypatch.setattr(auto_completion_workflow, "datetime", SyncClock)


@pytest.mark.usefixtures("sync_clock_at_completion")
def test_completion_date_sync_enqueues_due_completion_at_the_updated_version() -> None:
    repository = _Repository(_sync_facts())
    service = AutoCompleteOrderService(repository, _UnitOfWork)
    status, request = _sync_request(service)
    assert status.completion_date_sync_available is True
    assert status.current_actual_end_date == "2026-12-04"
    assert status.formal_last_service_date == "2026-11-26"
    receipt = service.sync_completion_date(request)
    assert receipt.changed is True
    assert receipt.order_version == 4
    assert receipt.actual_end_date == "2026-11-26"
    date_update, command = repository.writes
    assert date_update == ("actual_end_date", "G05-CASE", 3, "2026-11-26")
    assert isinstance(command, DurableJobCommand)
    assert command.command_type == "orders_auto_completion_apply"
    assert command.payload["case_no"] == "G05-CASE"
    assert command.payload["expected_order_version"] == 4
    assert command.payload["evaluation_at"] == "2026-11-26T17:00:00+08:00"

    replay = service.sync_completion_date(request)
    assert replay.changed is False
    assert replay.order_version == 4
    assert repository.writes == [date_update, command]


@pytest.mark.usefixtures("sync_clock_at_completion")
@pytest.mark.parametrize(
    ("completion", "blockers"),
    [
        pytest.param("2026-11-26T17:00:00.000001+08:00", (), id="future"),
        pytest.param("2026-11-26T17:00:00+08:00", ("auto_complete.human_hold_active",), id="blocked"),
    ],
)
def test_completion_date_sync_updates_only_actual_end_date_when_not_eligible(
    completion: str, blockers: tuple[str, ...],
) -> None:
    repository = _Repository(_sync_facts(completion=completion, blockers=blockers))
    service = AutoCompleteOrderService(repository, _UnitOfWork)
    _, request = _sync_request(service)
    receipt = service.sync_completion_date(request)
    assert receipt.changed is True
    assert receipt.order_version == 4
    assert receipt.actual_end_date == "2026-11-26"
    assert repository.writes == [("actual_end_date", "G05-CASE", 3, "2026-11-26")]


@pytest.mark.parametrize("facts", [
    _sync_facts(status="訂單成立"),
    _sync_facts(official=()),
    _sync_facts(actual_end="2026-11-26"),
    _sync_facts(actual_end=None),
])
def test_completion_date_sync_unavailable_cases_write_nothing(facts):
    repository = _Repository(facts)
    service = AutoCompleteOrderService(repository, _UnitOfWork)
    status = service.query(AutoCompletionPreviewRequest("G05-CASE", datetime.fromisoformat("2026-12-01T09:00:00+08:00"), CorrelationId("sync")))
    assert status.completion_date_sync_available is False
    assert repository.writes == []


def test_completion_date_sync_stale_version_conflicts_without_write():
    repository = _Repository(_sync_facts())
    service = AutoCompleteOrderService(repository, _UnitOfWork)
    _, request = _sync_request(service)
    repository.facts["locked_order"]["lifecycle_version"] = 4
    with pytest.raises(AutoCompletionWorkflowError) as error:
        service.sync_completion_date(request)
    assert error.value.error.category is ErrorCategory.CONFLICT
    assert repository.writes == []


def test_auto_completion_applies_only_orders_lifecycle_and_outbox_once():
    repository = _Repository(_facts())
    service = AutoCompleteOrderService(repository, _UnitOfWork)
    receipt = service.apply(_request())
    assert receipt.order_version == 4
    assert repository.writes == ["event", "order", "outbox", "receipt"]


@pytest.mark.parametrize('status,blockers,evaluation,state', [
    ('服務中', (), '2026-08-04T16:00:00+08:00', 'waiting'),
    ('服務中', (), '2026-08-04T17:00:00+08:00', 'due'),
    ('服務中', ('auto_complete.hold_active',), '2026-08-04T17:00:00+08:00', 'blocked'),
    ('訂單成立', (), '2026-08-04T17:00:00+08:00', 'awaiting_service'),
    ('訂單完成', (), '2026-08-04T17:00:00+08:00', 'completed'),
])
def test_readonly_completion_status_preserves_authoritative_deadline_without_mutation(status, blockers, evaluation, state):
    repository = _Repository(_facts(status=status, blockers=blockers))
    service = AutoCompleteOrderService(repository, _UnitOfWork)
    result = service.query(AutoCompletionPreviewRequest('G05-CASE', datetime.fromisoformat(evaluation), CorrelationId('completion-status')))
    assert result.state == state
    assert result.completion_instant == datetime.fromisoformat('2026-08-04T17:00:00+08:00')
    assert result.background_job_failed is False


def test_due_status_surfaces_failed_background_job_without_mutating_state():
    repository = _Repository(_facts(status='服務中'))
    repository.failed_job = True
    service = AutoCompleteOrderService(repository, _UnitOfWork)
    result = service.query(AutoCompletionPreviewRequest('G05-CASE', datetime.fromisoformat('2026-08-04T17:00:00+08:00'), CorrelationId('completion-status')))
    assert result.state == 'due'
    assert result.background_job_failed is True
    assert repository.writes == []


class _SqlCursor:
    def __init__(self):
        self.statements = []
        self.current = None
        self.lastrowid = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement, parameters):
        self.statements.append((" ".join(statement.split()), parameters))
        if "FROM orders o JOIN clients c" in statement:
            self.current = {"line_user_id": None}
        elif "INSERT INTO order_lifecycle_state_events" in statement:
            self.lastrowid = 77
            self.current = None
        else:
            self.current = None

    def fetchone(self):
        return self.current


class _SqlConnection:
    def __init__(self):
        self.cursor_value = _SqlCursor()

    def cursor(self):
        return self.cursor_value


def test_formal_completion_forms_baseline_payment_date_without_a_subsidy_plan(monkeypatch):
    monkeypatch.setattr("infrastructure.mysql.accounting_freeze.has_root_accounting_marker", lambda *a, **k: False)
    monkeypatch.setattr("infrastructure.mysql.automatic_client_accounting.completed_service_shortening", lambda *a: False)
    connection = _SqlConnection()
    request = _request()
    facts = _facts()
    day = date.fromisoformat(facts["authoritative_facts"]["official_service_dates"][0])
    assignment_identity = "assignment:7"
    persisted_payroll = []

    class PayrollRepository:
        def load(self, case_no, *, for_update):
            assert for_update and case_no == request.case_no
            due_date = payroll_rebuild_repository._payment_due_date({
                "staff_payment_due_date": None,
                "actual_end_date": day,
                "client_payable_ntd": None,
                "identity_status": "一般市民",
                "service_hours_per_day": 8,
            }, SimpleNamespace(subsidy_hours=40), service_day_count=1)
            return PayrollRebuildFacts(
                case_no, 0,
                (OfficialAssignmentServiceFacts(assignment_identity, 17, (day,)),),
                (rate_snapshot(assignment_identity, "policy-v1", PayrollPolicyKind.CITIZEN),),
                PayrollTerms(1, 8, MoneyNTD(0)),
                (), (), due_date, OrderLifecycleStatus.COMPLETED,
            )

        def find_receipt(self, key):
            return None

        def persist_rebuild(self, persistence):
            persisted_payroll.append(persistence)

    def make_payroll_repository(caller_connection, *, finalize_projected_due_date):
        assert caller_connection is connection and finalize_projected_due_date
        return PayrollRepository()

    class CompletionRepository(_ReplayRepository):
        def append_outbox(self, request, candidate, lifecycle_event_id):
            MySqlOrderAutoCompletionRepository(connection).synchronize_completion_accounting(
                request, lifecycle_event_id,
            )
            super().append_outbox(request, candidate, lifecycle_event_id)

    called = []
    monkeypatch.setattr(payroll_rebuild_repository, "MySqlPayrollRebuildRepository", make_payroll_repository)
    monkeypatch.setattr("infrastructure.mysql.automatic_client_accounting.synchronize_terminal_subsidy_outcomes",
                        lambda *args, **kwargs: called.append("subsidy"))
    synchronize_refund = Mock(side_effect=lambda *args, **kwargs: called.append("refund"))
    monkeypatch.setattr("infrastructure.mysql.automatic_client_accounting.synchronize_client_refund_at_completion",
                        synchronize_refund)
    monkeypatch.setattr("infrastructure.mysql.order_auto_completion_repository._is_accounting_intervened",
                        lambda *args: False)

    repository = CompletionRepository(facts)
    completion = AutoCompleteOrderService(repository, _UnitOfWork)
    receipt = completion.apply(request)
    assert completion.apply(request) == receipt
    assert repository.writes == ["event", "order", "outbox", "receipt"]
    synchronize_refund.assert_called_once_with(
        connection.cursor_value, request.case_no, key=request.idempotency_key.value,
        actor=request.actor.actor_id, reason=request.reason, accounting_intervened=False,
    )
    assert called == ["refund", "subsidy"]
    assert len(persisted_payroll) == 1
    action, = persisted_payroll[0].preview.actions
    assert action.action is StaffObligationActionKind.CREATE
    assert action.assignment_identity == assignment_identity
    assert action.after_amount == MoneyNTD(2400)
    assert action.due_date == date(2026, 9, 15)
    (statement, parameters), = connection.cursor_value.statements
    assert statement.startswith("UPDATE orders SET staff_payment_due_date=%s")
    assert "status='訂單完成'" in statement and "DAY(staff_payment_due_date)=15" in statement
    assert "NOT EXISTS" in statement and "historical_staff_payout_projections" in statement
    assert parameters == (date(2026, 9, 15), "G05-CASE")


def test_formal_completion_repairs_only_payroll_gaps_when_case_intervened(monkeypatch):
    monkeypatch.setattr("infrastructure.mysql.accounting_freeze.has_root_accounting_marker", lambda *a, **k: False)
    monkeypatch.setattr("infrastructure.mysql.automatic_client_accounting.completed_service_shortening", lambda *a: False)
    from subsystems.payroll.rebuild_workflow import CompletedPayrollBackfillResult

    connection = _SqlConnection()
    request = _request()
    called = []
    monkeypatch.setattr("infrastructure.mysql.order_auto_completion_repository._is_accounting_intervened",
                        lambda *args: True)
    monkeypatch.setattr(payroll_rebuild_repository, "MySqlPayrollRebuildRepository",
                        lambda *args: called.append("payroll"))
    def fill_gaps(*args, **kwargs):
        called.append("gap-fill")
        return CompletedPayrollBackfillResult("unchanged")

    monkeypatch.setattr(payroll_rebuild_repository, "fill_completed_payroll_gaps", fill_gaps)
    monkeypatch.setattr("infrastructure.mysql.automatic_client_accounting.synchronize_terminal_subsidy_outcomes",
                        lambda *args, **kwargs: called.append("subsidy"))

    synchronize_refund = Mock(side_effect=lambda *args, **kwargs: called.append("refund"))
    monkeypatch.setattr("infrastructure.mysql.automatic_client_accounting.synchronize_client_refund_at_completion",
                        synchronize_refund)

    MySqlOrderAutoCompletionRepository(connection).synchronize_completion_accounting(request, 77)

    synchronize_refund.assert_called_once_with(
        connection.cursor_value, request.case_no, key=request.idempotency_key.value,
        actor=request.actor.actor_id, reason=request.reason, accounting_intervened=True,
    )
    assert called == ["gap-fill", "refund", "subsidy"]
    assert connection.cursor_value.statements == []


def test_auto_completion_event_immediately_forms_financial_principal_lock():
    connection = _SqlConnection()
    request = _request()
    candidate = build_auto_completion_candidate(
        case_no=request.case_no,
        expected_order_version=request.expected_order_version.value,
        completion_instant=request.evaluation_at,
        evaluation_at=request.evaluation_at,
    )

    event_id = MySqlOrderAutoCompletionRepository(connection).append_lifecycle_event(
        request,
        candidate,
        _facts(),
    )

    assert event_id == 77
    lock_statement, lock_values = connection.cursor_value.statements[-1]
    assert "INSERT INTO order_service_data_locks" in lock_statement
    assert lock_values[0:2] == ("G05-CASE", 77)
    assert len(lock_values[2]) == 64


def test_manual_preview_binds_same_facts_to_apply() -> None:
    repository = _Repository(_facts())
    service = AutoCompleteOrderService(repository, _UnitOfWork)
    preview = service.preview(
        AutoCompletionPreviewRequest(
            "G05-CASE",
            datetime.fromisoformat("2026-08-04T17:00:00+08:00"),
            CorrelationId("g05-preview"),
        )
    )

    receipt = service.apply(_request(preview_fingerprint=preview.fingerprint))

    assert preview.current_status == "服務中"
    assert preview.expected_order_version == 3
    assert preview.resulting_order_version == 4
    assert preview.official_service_dates == ("2026-08-04",)
    assert receipt.order_version == 4


def test_manual_apply_rejects_stale_preview_without_lifecycle_writes() -> None:
    repository = _Repository(_facts())
    service = AutoCompleteOrderService(repository, _UnitOfWork)

    with pytest.raises(AutoCompletionWorkflowError) as error:
        service.apply(_request(preview_fingerprint=PreviewFingerprint("f" * 64)))

    assert error.value.error.code == "stale_preview"
    assert repository.writes == []


def test_auto_completion_before_instant_is_domain_blocked_without_writes():
    repository = _Repository(_facts(completion="2026-08-04T17:01:00+08:00"))
    with pytest.raises(AutoCompletionWorkflowError) as error:
        AutoCompleteOrderService(repository, _UnitOfWork).apply(_request())
    assert error.value.error.category is ErrorCategory.DOMAIN_BLOCKED
    assert repository.writes == []


def test_auto_completion_human_hold_is_domain_blocked_without_writes():
    repository = _Repository(_facts(blockers=("auto_complete.human_hold_active",)))
    with pytest.raises(AutoCompletionWorkflowError) as error:
        AutoCompleteOrderService(repository, _UnitOfWork).apply(_request())
    assert error.value.error.domain_blockers == ("auto_complete.human_hold_active",)
    assert repository.writes == []


@pytest.mark.parametrize(
    "facts",
    (_facts(status="訂單完成"), _facts(cancellation=True)),
)
def test_non_service_or_cancelled_order_is_domain_blocked_without_writes(facts):
    repository = _Repository(facts)
    with pytest.raises(AutoCompletionWorkflowError) as error:
        AutoCompleteOrderService(repository, _UnitOfWork).apply(_request())
    assert error.value.error.category is ErrorCategory.DOMAIN_BLOCKED
    assert repository.writes == []


def test_normal_apply_blocks_historical_in_service_order_without_writes() -> None:
    repository = _Repository(_facts(status=OrderLifecycleStatus.HISTORICAL_IN_SERVICE.value))
    with pytest.raises(AutoCompletionWorkflowError) as error:
        AutoCompleteOrderService(repository, _UnitOfWork).apply(_request())
    assert error.value.error.category is ErrorCategory.DOMAIN_BLOCKED
    assert error.value.error.domain_blockers == ("auto_complete.order_not_in_service",)
    assert repository.writes == []


def test_same_instant_is_normalized_to_taipei_before_fingerprinting():
    request = _request("2026-08-04T09:00:00+00:00")
    assert request.evaluation_at.isoformat() == "2026-08-04T17:00:00+08:00"


def test_idempotency_mismatch_is_typed_without_writes():
    repository = _Repository(_facts())
    repository.claim_command = lambda *_: AutoCompletionClaimState.MISMATCH
    with pytest.raises(AutoCompletionWorkflowError) as error:
        AutoCompleteOrderService(repository, _UnitOfWork).apply(_request())
    assert error.value.error.category is ErrorCategory.IDEMPOTENCY_MISMATCH
    assert repository.writes == []


@pytest.mark.parametrize(
    "exception, category, code",
    (
        (AutoCompletionRepositoryConflictError("stale"), ErrorCategory.CONFLICT, "order_version_conflict"),
        (AutoCompletionRepositoryIntegrityError("bad facts"), ErrorCategory.DOMAIN_BLOCKED, "auto_completion_authoritative_facts_invalid"),
        (AutoCompletionRepositoryNotFoundError("missing"), ErrorCategory.NOT_FOUND, "order_not_found"),
    ),
)
def test_repository_errors_keep_their_typed_meaning(exception, category, code):
    repository = _Repository(_facts())
    repository.load_locked_facts = lambda _: (_ for _ in ()).throw(exception)
    with pytest.raises(AutoCompletionWorkflowError) as error:
        AutoCompleteOrderService(repository, _UnitOfWork).apply(_request())
    assert error.value.error.category is category
    assert error.value.error.code == code
    assert repository.writes == []
