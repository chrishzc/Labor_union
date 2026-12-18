from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from domains.client_finance.deposit_skip import (
    DepositSkipCandidate,
    DepositSkipFacts,
    build_deposit_skip_candidate,
)
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from subsystems.client_finance.deposit_skip_workflow import (
    DepositSkipApplyRequest,
    DepositSkipError,
    DepositSkipReceipt,
    DepositSkipSelection,
    DepositSkipWorkflow,
    StoredDepositSkipReceipt,
)
from subsystems.scheduling.assignment_plan_impacts import (
    _assignment_plan_readiness_blockers,
)


def facts(*, identity_status: str = "一般市民", received: int = 0) -> DepositSkipFacts:
    return DepositSkipFacts("CASE-001", 3, identity_status, 12000, received, False, "洽談中")


@pytest.mark.parametrize('active,changed,expected', [
    (True, False, True), (True, True, False), (False, False, False),
])
def test_payment_terms_change_expires_unpaid_override(active, changed, expected):
    from datetime import date
    from domains.client_finance.obligation_planning import (
        ClientPaymentTerms, deposit_gate_override_survives_terms_impact,
    )
    from shared_kernel.money import MoneyNTD
    terms = ClientPaymentTerms(5, MoneyNTD(300), date(2026, 10, 16), date(2026, 11, 15), None)
    source = SimpleNamespace(deposit_gate_override_active=active, payment_terms=terms)
    candidate = SimpleNamespace(payment_terms=(replace(terms, client_hourly_rate=MoneyNTD(350)) if changed else terms))
    assert deposit_gate_override_survives_terms_impact(source, candidate) is expected


def test_unknown_identity_cannot_use_manual_deposit_skip() -> None:
    candidate = build_deposit_skip_candidate(facts(identity_status="未分類"))

    assert candidate.blockers == ("deposit_skip.general_citizen_required",)
    assert candidate.mutates is False
    assert candidate.resulting_account_version == 3


def test_general_citizen_override_keeps_deposit_amount_and_allows_progression() -> None:
    candidate = build_deposit_skip_candidate(facts())

    assert candidate.blockers == ()
    assert candidate.deposit_required_ntd == 12000
    assert candidate.deposit_net_received_ntd == 0
    assert candidate.override_active is True
    assert candidate.mutates is True
    assert candidate.resulting_account_version == 4


def test_current_gate_query_does_not_report_the_preview_result_as_an_active_override():
    class ReadonlyRepository:
        def load(self, selection, *, for_update):
            assert selection.case_no == 'CASE-001'
            assert for_update is False
            return facts()
    def forbidden_transaction():
        raise AssertionError('readonly gate query must not open a write transaction')
    workflow = DepositSkipWorkflow(ReadonlyRepository(), forbidden_transaction)
    current = workflow.query(DepositSkipSelection('CASE-001'))
    expected = workflow.preview(DepositSkipSelection('CASE-001'))
    assert current.unpaid_progression_allowed is False
    assert expected.override_active is True
    assert current.deposit_required_ntd == 12000
    assert current.deposit_net_received_ntd == 0


def test_existing_override_repairs_pending_order_without_changing_finance_version() -> None:
    candidate = build_deposit_skip_candidate(
        DepositSkipFacts("CASE-001", 4, "一般市民", 12000, 0, True, "洽談中")
    )

    assert candidate.mutates is True
    assert candidate.resulting_account_version == 4
    assert candidate.override_active is True


def test_fully_settled_deposit_does_not_need_override() -> None:
    candidate = build_deposit_skip_candidate(facts(received=12000))

    assert candidate.blockers == (
        "deposit_skip.deposit_already_settled",
    )


def test_assignment_gate_accepts_override_without_marking_deposit_settled() -> None:
    workflow_facts = SimpleNamespace(
        assignment_plan=SimpleNamespace(
            current_waiting_lock_ids=(1,), effective_assignments=(), office_schedule=False,
            automatic_first_schedule=False, explicit_service_start_result=False,
        ),
        lifecycle=SimpleNamespace(contract_completed=True),
        order_terms=SimpleNamespace(service_time=SimpleNamespace(complete=True)),
        client_finance=SimpleNamespace(deposit_gate_override_active=True),
    )

    blockers = _assignment_plan_readiness_blockers(
        workflow_facts,
        SimpleNamespace(deposit_settled=False),
    )

    assert blockers == ()


class UnitOfWork(AbstractContextManager["UnitOfWork"]):
    committed = False

    def __exit__(self, *_: object) -> None:
        return None

    def commit(self) -> None:
        self.committed = True


class Repository:
    def __init__(self, identity_status: str = "一般市民") -> None:
        self.current = facts(identity_status=identity_status)
        self.receipts: dict[str, StoredDepositSkipReceipt] = {}
        self.audit: tuple[str, str] | None = None

    def load(self, selection: DepositSkipSelection, *, for_update: bool) -> DepositSkipFacts:
        assert selection.case_no == self.current.case_no
        return self.current

    def find_receipt(self, key: IdempotencyKey) -> StoredDepositSkipReceipt | None:
        return self.receipts.get(key.value)

    def apply(self, candidate: DepositSkipCandidate, request: DepositSkipApplyRequest) -> None:
        self.audit = (request.actor.actor_id, request.reason)
        self.current = replace(
            self.current,
            account_version=candidate.resulting_account_version,
            override_active=candidate.override_active,
        )

    def save_receipt(
        self,
        key: IdempotencyKey,
        stored: StoredDepositSkipReceipt,
        preview: object,
    ) -> None:
        self.receipts[key.value] = stored


@pytest.mark.parametrize(
    "identity_status",
    ["一般市民", "補助市民", "原住民", "非市民", "社福", "低收入戶", "中低收入戶", "原民", "原住民市民"],
)
def test_apply_keeps_actor_reason_and_replays_same_command(identity_status: str) -> None:
    repository = Repository(identity_status)
    workflow = DepositSkipWorkflow(repository, UnitOfWork)
    selection = DepositSkipSelection("CASE-001")
    assert workflow.query(selection).blockers == ()
    preview = workflow.preview(selection)
    request = DepositSkipApplyRequest(
        selection=selection,
        expected_account_version=ExpectedVersion(3),
        preview_fingerprint=preview.fingerprint,
        idempotency_key=IdempotencyKey("deposit-skip-001"),
        actor=ActorContext("system-admin"),
        reason="公會突發狀況測試",
        correlation_id=CorrelationId("correlation-001"),
    )

    first = workflow.apply(request)
    replay = workflow.apply(request)

    assert first == DepositSkipReceipt("CASE-001", 4, True, False)
    assert replay == DepositSkipReceipt("CASE-001", 4, True, True)
    assert repository.audit == ("system-admin", "公會突發狀況測試")
    current = workflow.query(selection)
    assert current.unpaid_progression_allowed is True
    assert current.deposit_required_ntd == 12000
    assert current.deposit_net_received_ntd == 0


def test_apply_rejects_stale_preview() -> None:
    repository = Repository()
    workflow = DepositSkipWorkflow(repository, UnitOfWork)
    preview = workflow.preview(DepositSkipSelection("CASE-001"))
    repository.current = DepositSkipFacts("CASE-001", 4, "一般市民", 12000, 0, False, "洽談中")
    request = DepositSkipApplyRequest(
        selection=DepositSkipSelection("CASE-001"),
        expected_account_version=ExpectedVersion(3),
        preview_fingerprint=preview.fingerprint,
        idempotency_key=IdempotencyKey("deposit-skip-stale"),
        actor=ActorContext("system-admin"),
        reason="公會突發狀況測試",
        correlation_id=CorrelationId("correlation-002"),
    )

    with pytest.raises(DepositSkipError) as caught:
        workflow.apply(request)

    assert caught.value.error.code == "deposit_skip.candidate_stale"


def test_first_schedule_deposit_satisfied_accepts_deposit_gate_override(monkeypatch) -> None:
    from unittest.mock import Mock
    import infrastructure.mysql.client_payments_query_repository as payments
    import infrastructure.mysql.order_terms_read_model as reader

    cursor = Mock()
    cursor.fetchone.side_effect = (
        {"settlement_state": "unsettled"},
        {"deposit_gate_override_active": 1},
    )
    monkeypatch.setattr(reader, "load_calculable_client_finance_facts", Mock(return_value=(None, None)))
    order = {
        "case_no": "115000206",
        "status": "訂單成立",
        "actual_end_date": None,
        "end_date": None,
        "start_date": "2026-12-28",
        "service_days": 30,
        "service_hours_per_day": 8,
        "floor_fee": 0,
        "client_identity_status": "一般市民",
        "pricing_policy_id": None,
        "pricing_override_event_id": None,
    }
    assert payments.first_schedule_deposit_satisfied(cursor, order, lock=True) is True


def test_outbox_consumer_claims_unpaid_progression_override_events() -> None:
    from unittest.mock import Mock
    from subsystems.orders.client_finance_outbox_consumer import _claim_next_event

    cursor = Mock()
    cursor.fetchone.return_value = None
    connection = Mock()
    connection.cursor.return_value.__enter__ = Mock(return_value=cursor)
    connection.cursor.return_value.__exit__ = Mock(return_value=False)

    assert _claim_next_event(connection) is None
    sql = cursor.execute.call_args.args[0]
    assert "intent_type='projection_refresh'" in sql
    assert "unpaid_progression_allowed" in sql


def test_deposit_skip_application_dispatches_automatic_schedule_after_override(monkeypatch) -> None:
    from unittest.mock import Mock
    import api.dependencies.client_deposit_skip as dep
    import api.dependencies.service_arrangement_automation as auto_dep

    dispatched: list[tuple[str, int]] = []
    monkeypatch.setattr(
        dep,
        "consume_client_finance_orders_case_override",
        lambda _conn, _case_no: True,
    )
    monkeypatch.setattr(
        auto_dep,
        "build_service_arrangement_automation",
        lambda _conn: SimpleNamespace(
            dispatch_case=lambda case_no, plan_id: dispatched.append((case_no, plan_id)),
        ),
    )

    cursor = Mock()
    cursor.fetchone.return_value = {"id": 42}
    connection = Mock()
    connection.cursor.return_value.__enter__ = Mock(return_value=cursor)
    connection.cursor.return_value.__exit__ = Mock(return_value=False)

    workflow = Mock()
    expected_receipt = DepositSkipReceipt("115000206", 4, True, False)
    workflow.apply.return_value = expected_receipt
    app = dep.Application(workflow=workflow, connection=connection)

    selection = DepositSkipSelection("115000206")
    request = DepositSkipApplyRequest(
        selection=selection,
        expected_account_version=ExpectedVersion(3),
        preview_fingerprint=build_deposit_skip_candidate(facts()).fingerprint,
        idempotency_key=IdempotencyKey("deposit-skip-115000206"),
        actor=ActorContext("system-admin"),
        reason="人工放行",
        correlation_id=CorrelationId("corr-115000206"),
    )
    assert app.apply(request) == expected_receipt
    assert dispatched == [("115000206", 42)]


def test_deposit_skip_best_effort_dispatch_requires_accepted_matching_plan(monkeypatch) -> None:
    import sqlite3
    import api.dependencies.client_deposit_skip as dep
    import api.dependencies.service_arrangement_automation as auto_dep

    raw_conn = sqlite3.connect(":memory:")
    raw_conn.row_factory = sqlite3.Row
    raw_conn.create_function("JSON_UNQUOTE", 1, lambda value: value)
    raw_conn.executescript('''
        CREATE TABLE caregiver_matching_plans (id INTEGER, case_no TEXT, is_active INTEGER, status TEXT);
        CREATE TABLE order_lifecycle_state_events (id INTEGER, case_no TEXT, trigger_event TEXT, facts_snapshot TEXT);
        INSERT INTO caregiver_matching_plans VALUES (73, 'SYNTH-PLAN-01', 1, 'proposed');
    ''')

    class Cursor:
        def __init__(self):
            self.cursor = raw_conn.cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.cursor.close()

        def execute(self, sql, params=()):
            self.cursor.execute(sql.replace("%s", "?"), params)

        def fetchone(self):
            row = self.cursor.fetchone()
            return dict(row) if row is not None else None

    conn = SimpleNamespace(cursor=Cursor, rollback=lambda: None)
    dispatched: list[tuple[str, int]] = []
    monkeypatch.setattr(
        auto_dep,
        "build_service_arrangement_automation",
        lambda _conn: SimpleNamespace(
            dispatch_case=lambda case_no, plan_id: dispatched.append((case_no, plan_id)),
        ),
    )

    try:
        dep._dispatch_automatic_first_schedule_best_effort(conn, "SYNTH-PLAN-01")
        assert dispatched == []

        raw_conn.execute("UPDATE caregiver_matching_plans SET status='accepted' WHERE id=73")
        dep._dispatch_automatic_first_schedule_best_effort(conn, "SYNTH-PLAN-01")
        assert dispatched == [("SYNTH-PLAN-01", 73)]
    finally:
        raw_conn.close()
