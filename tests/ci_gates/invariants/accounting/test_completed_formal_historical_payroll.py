"""Payroll §3.2: a completed history with published service uses formal service facts."""
from contextlib import nullcontext
from datetime import date
from types import SimpleNamespace

import pytest

from domains.orders.lifecycle import OrderLifecycleStatus
from domains.payroll.calculation import OfficialAssignmentServiceFacts, PayrollPolicyKind, PayrollTerms, rate_snapshot
from infrastructure.mysql import accounting_freeze
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.payroll import historical_baseline_obligation_sync as sync
from subsystems.payroll.rebuild_workflow import ExistingServicePayOwner, PayrollRebuildFacts


@pytest.mark.parametrize(
    ("has_formal_schedule", "existing_owner", "root_closed", "source_error", "expected"),
    (
        (True, False, False, False, ("created", None, (41, 42))),
        (False, False, False, False, ("skipped", "historical_payroll_service_basis_missing", ())),
        (True, True, False, False, ("created", None, (42,))),
        (True, False, True, False, ("skipped", "historical_payroll_root_accounting_closed", ())),
        (True, False, False, True, ("skipped", "payroll_effective_generation_missing", ())),
    ),
)
def test_completion_backfill_uses_authoritative_schedule_without_duplicate_principal(
    monkeypatch, has_formal_schedule, existing_owner, root_closed, source_error, expected,
):
    class Cursor:
        def execute(self, query, args):
            assert args == ("CASE-1",)
            self.row = (
                {"status": OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED}
                if "FROM orders" in query else {"effective_generation_id": 1 if has_formal_schedule else None}
            )

        def fetchone(self):
            return self.row

    due = date(2026, 9, 15)
    assignments = tuple(
        OfficialAssignmentServiceFacts(f"assignment:{aid}", aid, (date(2026, 8, day),))
        for aid, day in ((41, 3), (42, 4))
    )
    facts = PayrollRebuildFacts(
        "CASE-1", 0, assignments, tuple(
            rate_snapshot(item.assignment_identity, "snapshot", PayrollPolicyKind.CITIZEN)
            for item in assignments
        ), PayrollTerms(2, 8, MoneyNTD(0)), (), (), due,
        order_status=OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
    )
    writes = []

    class Repository:
        def __init__(self, _connection, **_kwargs):
            pass

        def load(self, case_no, *, for_update):
            assert (case_no, for_update) == ("CASE-1", True)
            if source_error:
                raise ValueError("payroll_effective_generation_missing")
            return facts

        def find_receipt(self, key):
            return None

        def persist_rebuild(self, persistence):
            writes.append(persistence)

    legacy_calls = []

    def legacy(*args, **kwargs):
        legacy_calls.append(args[1])
        return {"action": "skipped", "reason": "historical_payroll_service_basis_missing"}

    monkeypatch.setattr(sync, "MySqlPayrollRebuildRepository", Repository)
    monkeypatch.setattr(sync, "synchronize_historical_payroll", legacy)
    monkeypatch.setattr(sync, "lock_service_pay_owners", lambda *_args:
                        (ExistingServicePayOwner(41, 41, False),) if existing_owner else ())
    monkeypatch.setattr(accounting_freeze, "classify_staff_obligation_mutability",
                        lambda *_args, **_kwargs: SimpleNamespace(root_closed=root_closed))
    result = sync.synchronize_missing_completed_payroll(
        SimpleNamespace(cursor=lambda: nullcontext(Cursor())), "CASE-1",
        actor=ActorContext("synthetic"), key=IdempotencyKey("historical-formal"),
        correlation_id=CorrelationId("historical-formal"),
    )

    assert (result.action, result.reason, result.created_assignment_ids) == expected
    assert legacy_calls == ([] if has_formal_schedule else ["CASE-1"])
    if result.action == "created":
        persistence, = writes
        assert [(row.assignment_identity, row.after_amount.amount, row.due_date)
                for row in persistence.preview.actions] == [
            (f"assignment:{aid}", 2400, due) for aid in ((42,) if existing_owner else (41, 42))
        ]
        assert not persistence.synchronize_funding
        assert not persistence.synchronize_due_date
    else:
        assert not writes
