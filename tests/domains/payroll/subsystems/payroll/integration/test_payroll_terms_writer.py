from datetime import date
from types import SimpleNamespace

import pytest

from infrastructure.mysql.payroll_terms_writer import (
    _action_requires_event,
    _rebalanced_successor_installments,
)
from shared_kernel.money import MoneyNTD
from subsystems.payroll.terms_impact import (
    _candidate,
    PayrollTermsActionKind,
)


def test_zero_amount_payroll_action_does_not_create_an_immutable_event():
    action = SimpleNamespace(
        action=PayrollTermsActionKind.ESTABLISH,
        amount=MoneyNTD(0),
    )

    assert _action_requires_event(action) is False


def test_nonzero_payroll_action_still_creates_an_immutable_event():
    action = SimpleNamespace(
        action=PayrollTermsActionKind.CLOSE_UNPAID,
        amount=MoneyNTD(1),
    )

    assert _action_requires_event(action) is True


def test_legacy_dates_do_not_create_payroll_events_or_change_candidate_fingerprint():
    def facts(service_date):
        return SimpleNamespace(
            case_no="CASE-1",
            payroll_version=3,
            scheduling=SimpleNamespace(
                assignments=(
                    SimpleNamespace(
                        candidate_key="case-1:g2:a1",
                        sequence=1,
                        double_pay_dates=(service_date,),
                    ),
                )
            ),
        )

    payroll = SimpleNamespace(fingerprint=SimpleNamespace(value="payroll-facts"))

    first = _candidate(facts(date(2026, 8, 8)), payroll, (), ())
    second = _candidate(facts(date(2026, 8, 9)), payroll, (), ())

    assert first.special_pay_events == ()
    assert first.fingerprint == second.fingerprint


class InstallmentCursor:
    def __init__(self):
        self.calls = []
        self.statement = ""

    def execute(self, statement, parameters):
        self.statement = statement
        self.calls.append((statement, parameters))

    def executemany(self, statement, parameters):
        for row in parameters:
            self.execute(statement, row)

    def fetchone(self):
        if "AS effective_total" in self.statement:
            return {"effective_total": 5800}
        if "AS effective_end_date" in self.statement:
            return {"effective_end_date": date(2026, 10, 2)}
        return None

    def fetchall(self):
        if "FROM staff_obligations" in self.statement:
            return ({"obligation_identity": "new-unpaid-root"},)
        return ()


def _tiered_terms_command(frozen):
    from subsystems.orders.terms_workflow import PayrollImpactPersistenceCommand
    from subsystems.payroll.terms_impact import PayrollTermsImpactCandidate
    from shared_kernel.fingerprints import fingerprint_payload
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey

    assignment = SimpleNamespace(
        assignment_identity="tiered:g2:a1", staff_id=7, tiered_pricing=True,
        directly_subsidized=True, covered_salary=2400, covered_holiday_salary=0, total_payable=MoneyNTD(5800),
    )
    candidate = PayrollTermsImpactCandidate(
        "TIERED", 2, 3, SimpleNamespace(assignments=(assignment,)), (), (), (),
        fingerprint_payload({"case": "TIERED"}), frozen_settlements=frozen,
    )
    return PayrollImpactPersistenceCommand(
        candidate, SimpleNamespace(assignment_id_by_candidate_key={assignment.assignment_identity: 200}),
        IdempotencyKey("tiered-terms"), ActorContext("synthetic"), "confirmed shorter service",
        CorrelationId("tiered-terms"), 1,
    )


def _isolate_terms_side_effects(monkeypatch):
    from infrastructure.mysql import payroll_terms_writer as writer
    from infrastructure.mysql import payroll_amount_correction_repository as amounts
    from infrastructure.mysql import staff_payable_payroll_correction as corrections

    calls = []
    monkeypatch.setattr(writer, "persist_payroll_rate_snapshots", lambda *args: None)
    monkeypatch.setattr(amounts, "controlled_payroll_terms", lambda *args: (set(), {}))
    monkeypatch.setattr(writer, "_advance_payroll_version", lambda *args: calls.append("version"))
    monkeypatch.setattr(writer, "_append_outbox", lambda *args: calls.append("outbox"))
    monkeypatch.setattr(corrections, "persist_staff_payable_payroll_corrections",
                        lambda connection, command: calls.append(command.candidate.frozen_settlements))
    return writer, calls


@pytest.mark.parametrize("previous", [5800, 13000])
def test_tiered_paid_root_keeps_original_installments_after_assignment_replacement(monkeypatch, previous):
    from subsystems.payroll.terms_impact import PayrollFrozenSettlement

    frozen = PayrollFrozenSettlement(
        "original-paid-root", "staff-handover:correction" if previous != 5800 else None,
        7, MoneyNTD(previous), MoneyNTD(5800), MoneyNTD(1000), MoneyNTD(0), "tiered:g2:a1",
    )
    command = _tiered_terms_command((frozen,))
    cursor = InstallmentCursor()
    cursor.connection = object()
    writer, calls = _isolate_terms_side_effects(monkeypatch)

    writer.persist_payroll_terms_impact(cursor, command)

    # The retained paid root belongs to assignment 1, not the replacement 200.
    # No root lookup or installment write may replace its funding evidence.
    assert cursor.calls == []
    assert calls == ["version", "outbox", (frozen,)]
    assert frozen.obligation_identity == "original-paid-root"
    assert frozen.paid_net_amount == MoneyNTD(1000)


def test_tiered_unpaid_replacement_still_persists_the_owner_installment_plan(monkeypatch):
    command = _tiered_terms_command(())
    cursor = InstallmentCursor()
    writer, calls = _isolate_terms_side_effects(monkeypatch)

    writer.persist_payroll_terms_impact(cursor, command)

    root_query = next(parameters for statement, parameters in cursor.calls if "FROM staff_obligations" in statement)
    assert root_query == ("TIERED", 200)
    inserts = [parameters for statement, parameters in cursor.calls
               if statement.startswith("INSERT INTO staff_obligation_installments")]
    assert inserts == [
        ("new-unpaid-root", "client", 3400, date(2026, 11, 15)),
        ("new-unpaid-root", "subsidy", 2400, date(2026, 12, 15)),
    ]
    assert calls == ["version", "outbox"]


@pytest.mark.parametrize("kind,controlled", [
    (PayrollTermsActionKind.KEEP_FROZEN, set()),
    (PayrollTermsActionKind.CLOSE_UNPAID, {"old-root"}),
])
def test_successor_rebalance_skips_split_query_without_an_eligible_closure(kind, controlled):
    action = SimpleNamespace(action=kind, obligation_identity="old-root")
    candidate = SimpleNamespace(case_no="TIERED", actions=(action,))
    cursor = InstallmentCursor()

    assert _rebalanced_successor_installments(cursor, candidate, controlled, {}) == {}
    assert cursor.calls == []


def test_successor_rebalance_preserves_confirmed_subsidy_and_due_dates():
    client_due = date(2026, 11, 15)
    subsidy_due = date(2026, 12, 15)

    class ConfirmedSplitCursor(InstallmentCursor):
        def fetchone(self):
            if "FROM finance_case_subsidy_plan_events" in self.statement:
                return {"scheme": "split"}
            assert "FROM staff_obligations" in self.statement
            return {"status": "open", "payout_history_exists": False,
                    "has_payout": False, "settlement_base_ntd": None}

        def fetchall(self):
            assert "FROM staff_obligation_installments" in self.statement
            return (
                {"funding_kind": "client", "amount_ntd": 3400, "due_date": client_due},
                {"funding_kind": "subsidy", "amount_ntd": 2400, "due_date": subsidy_due},
            )

    close = SimpleNamespace(action=PayrollTermsActionKind.CLOSE_UNPAID, source_assignment_id=200,
                            staff_id=7, obligation_identity="old-root", amount=MoneyNTD(5800))
    successor = SimpleNamespace(action=PayrollTermsActionKind.ESTABLISH, source_assignment_id=200,
                                staff_id=7, obligation_identity="new-root", amount=MoneyNTD(6800))
    candidate = SimpleNamespace(case_no="TIERED", actions=(close, successor))
    cursor = ConfirmedSplitCursor()

    result = _rebalanced_successor_installments(cursor, candidate, set(), {})

    assert list(result) == ["new-root"]
    assert [(p.funding_kind, p.amount, p.due_date) for p in result["new-root"]] == [
        ("client", 4400, client_due), ("subsidy", 2400, subsidy_due),
    ]
    assert [params for _, params in cursor.calls] == [("TIERED",), ("old-root",), ("old-root",)]
    assert "FROM finance_case_subsidy_plan_events" in cursor.calls[0][0]


def test_preserved_funding_mismatch_stays_unknown_for_original_confirmation(monkeypatch):
    from infrastructure.mysql import staff_payout_repository as payouts

    original = (
        {"funding_kind": "client", "amount_ntd": 1000, "due_date": date(2026, 11, 15)},
        {"funding_kind": "subsidy", "amount_ntd": 12000, "due_date": date(2026, 12, 15)},
    )

    class FundingCursor:
        calls = []

        def execute(self, statement, parameters):
            self.calls.append((statement, parameters))

        def fetchall(self):
            return original

    cursor = FundingCursor()
    monkeypatch.setattr(payouts, "_funding_settlements",
                        lambda *args: ({"client": 1000, "subsidy": 0}, False))

    portions = payouts.query_staff_funding_portions(
        cursor, "original-paid-root", settled_total=1000, amount_total=5800,
    )

    assert [(p.funding_kind, p.amount_ntd, p.due_date) for p in portions] == [
        (row["funding_kind"], row["amount_ntd"], row["due_date"]) for row in original
    ]
    assert all(p.settled_ntd is None and p.remaining_ntd is None for p in portions)
    assert all(statement.startswith("SELECT ") for statement, _ in cursor.calls)


def test_early_end_payroll_keeps_snapshot_already_carried_by_scheduling(monkeypatch):
    from dataclasses import replace
    from infrastructure.mysql import accounting_freeze, payroll_installments

    command = replace(_tiered_terms_command(()), early_end_unpaid_only=True)
    writer, calls = _isolate_terms_side_effects(monkeypatch)
    monkeypatch.setattr(writer, "persist_payroll_rate_snapshots", lambda *_: pytest.fail("overwriting carried snapshot"))
    monkeypatch.setattr(accounting_freeze, "classify_staff_obligation_mutability",
                        lambda *_a, **_kw: SimpleNamespace(root_closed=False))
    monkeypatch.setattr(payroll_installments, "persist_payroll_installments", lambda *_a, **_kw: None)
    cursor = InstallmentCursor()
    cursor.connection = object()
    writer.persist_payroll_terms_impact(cursor, command)
    assert calls == ["version", "outbox"]


@pytest.mark.parametrize("split_pairs,expected_code", [
    ((("tiered:g2:a1", 5800),), None),
    ((("tiered:g2:a1", 5801),), "staff_subsidy_split_amount_conflict"),
    ((("wrong-assignment", 5800),), "staff_funding_review_required"),
    ((("tiered:g2:a1", 5800), ("tiered:g2:a1", 5800)), "staff_funding_review_required"),
])
def test_early_end_verified_split_is_validated_before_any_principal_write(
    monkeypatch, split_pairs, expected_code,
):
    from dataclasses import replace
    from infrastructure.mysql import accounting_freeze, payroll_installments, accounting_due_date
    from subsystems.payroll.terms_impact import PayrollTermsAction, StaffObligationKind, StaffObligationDirection

    command = replace(_tiered_terms_command(()), early_end_unpaid_only=True)
    action = PayrollTermsAction(
        PayrollTermsActionKind.ESTABLISH, "new-unpaid-root", None, 200, "tiered:g2:a1", 7,
        StaffObligationKind.SERVICE_PAY, StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(5800), date(2026, 11, 15),
    )
    command = replace(command, candidate=replace(
        command.candidate, actions=(action,), early_end_split_amounts=split_pairs,
    ))
    writer, calls = _isolate_terms_side_effects(monkeypatch)
    monkeypatch.setattr(accounting_freeze, "classify_staff_obligation_mutability",
                        lambda *_a, **_kw: SimpleNamespace(root_closed=False,
                            decision=lambda _: SimpleNamespace(mutable=True)))
    monkeypatch.setattr(accounting_due_date, "select_effective_end_date", lambda *_: date(2026, 10, 2))
    monkeypatch.setattr(writer, "_append_obligation_event", lambda *_: calls.append("event") or 1)
    monkeypatch.setattr(writer, "_persist_projection", lambda *_: calls.append("principal"))
    monkeypatch.setattr(payroll_installments, "persist_payroll_installments", lambda *_a, **_kw: None)
    cursor = InstallmentCursor()
    if expected_code:
        with pytest.raises(ValueError, match=f"^{expected_code}$"):
            writer.persist_payroll_terms_impact(cursor, command)
        assert calls == [] and cursor.calls == []
        return

    writer.persist_payroll_terms_impact(cursor, command)
    inserts = [params for sql, params in cursor.calls
               if sql.startswith("INSERT INTO staff_obligation_installments")]
    assert inserts == [
        ("new-unpaid-root", "client", 0, date(2026, 11, 15)),
        ("new-unpaid-root", "subsidy", 5800, date(2026, 12, 15)),
    ]
    assert calls == ["event", "principal", "version", "outbox"]


def test_early_end_funding_review_candidate_cannot_be_applied_by_writer_directly():
    from dataclasses import replace
    from infrastructure.mysql import payroll_terms_writer

    command = replace(_tiered_terms_command(()), early_end_unpaid_only=True)
    command = replace(command, candidate=replace(command.candidate, blockers=("staff_funding_review_required",)))
    cursor = InstallmentCursor()
    with pytest.raises(ValueError, match="^staff_funding_review_required$"):
        payroll_terms_writer.persist_payroll_terms_impact(cursor, command)
    assert cursor.calls == []


@pytest.mark.parametrize("scheme_version,order_version,schedule_version,expected", [
    (4,7,3,True), (5,7,3,False), (4,8,3,False), (4,7,4,False), (True,7,3,False),
])
def test_unestablished_split_hold_matches_current_receipt_and_plan_version(
        scheme_version,order_version,schedule_version,expected):
    from unittest.mock import Mock
    from infrastructure.mysql.payroll_installments import unestablished_split_funding_deferred
    cursor = Mock()
    cursor.fetchone.return_value = {"order_version": 7, "scheduling_version": 3, "lifecycle_status": "服務中", "result_snapshot": {
        "early_end_accounting_reconciled": True,
        "early_end_split_basis": {"scheme_version": 4},
        "unestablished_split_funding_deferred": {"scheme_version":4},
    }}
    assert unestablished_split_funding_deferred(
        cursor,"CASE-1",scheme_version,order_version=order_version,scheduling_version=schedule_version,lock=True,
    ) is expected
    if type(scheme_version) is int:
        query, args = cursor.execute.call_args.args
        assert "ORDER BY id DESC LIMIT 1 FOR UPDATE" in query
        assert args == ("CASE-1",)
