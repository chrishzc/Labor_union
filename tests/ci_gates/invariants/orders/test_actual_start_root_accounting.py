"""Payroll §3.2: formal actual-start synchronization must preserve Root-closed accounting."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql import accounting_due_date, accounting_freeze, automatic_client_accounting, payroll_rebuild_repository
from infrastructure.mysql.order_actual_start_repository import MySqlOrderActualStartRepository
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.payroll import rebuild_workflow


@pytest.mark.parametrize("root_marked", [True, False], ids=["root-closed", "client-intervention-only"])
def test_actual_start_bootstraps_only_unmarked_staff_accounting(monkeypatch, root_marked):
    """On formal Actual Start, preserve Root-closed accounts but bootstrap missing payroll after a client receipt."""
    case_no = "synthetic-actual-start"
    statements = []

    class Cursor:
        def execute(self, sql, params):
            statements.append((sql, params))

        def fetchone(self):
            sql, params = statements[-1]
            assert params == (case_no,)
            if "FROM finance_case_accounting_markers" in sql:
                assert sql.endswith("FOR UPDATE")
                return {"1": 1} if root_marked else None
            assert "FROM staff_obligations" in sql
            return None  # No active staff obligations yet.

    client_sync = Mock()
    staff_sync = Mock()
    due_date_sync = Mock()
    monkeypatch.setattr(accounting_freeze, "is_case_accounting_intervened", lambda *args, **kwargs: True)
    monkeypatch.setattr(accounting_freeze, "is_staff_payroll_accounting_frozen", lambda *args, **kwargs: False)
    monkeypatch.setattr(automatic_client_accounting, "synchronize_client_charges", client_sync)
    monkeypatch.setattr(payroll_rebuild_repository, "MySqlPayrollRebuildRepository", lambda connection: object())
    monkeypatch.setattr(rebuild_workflow.PayrollRebuildWorkflow, "synchronize_in_unit_of_work", staff_sync)
    monkeypatch.setattr(accounting_due_date, "sync_unpaid_case_due_dates", due_date_sync)

    repository = MySqlOrderActualStartRepository(SimpleNamespace(cursor=lambda: nullcontext(Cursor())))
    request = SimpleNamespace(
        case_no=case_no, actor=ActorContext("fixture"), idempotency_key=IdempotencyKey("actual-start-fixture"),
        correlation_id=CorrelationId("actual-start-fixture"),
    )
    repository.synchronize_accounting_after_actual_start(
        request,
        SimpleNamespace(scheduling=SimpleNamespace(assignments=(object(),))),
        SimpleNamespace(lifecycle_status=OrderLifecycleStatus.ESTABLISHED),
        1,
    )

    client_sync.assert_not_called()
    if root_marked:
        staff_sync.assert_not_called()
        due_date_sync.assert_not_called()
        assert len(statements) == 1
    else:
        assert any("INSERT IGNORE INTO payroll_case_accounts" in sql for sql, _ in statements)
        staff_sync.assert_called_once()
        due_date_sync.assert_called_once()
