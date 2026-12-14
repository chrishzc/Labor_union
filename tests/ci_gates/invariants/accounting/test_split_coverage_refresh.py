"""CF-SUBSIDY-COVERAGE-01/02 and SCHEME-RECIPIENT-01: coverage must use an existing split."""

from types import SimpleNamespace

import pytest

from infrastructure.mysql import open_accounting_refresh_repository as repository
from infrastructure.mysql.client_subsidy_obligation_writer import SubsidyCoverageLockContention


class CaseTransaction:
    def __init__(self, scheme, result, *, formal_historical=False):
        self.scheme = scheme
        self.result = result
        self.formal_historical = formal_historical
        self.commits = self.rollbacks = 0
        self.trace = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def begin(self):
        pass

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def execute(self, sql, params):
        assert params == ("test-case",)
        if sql.startswith("SELECT case_no FROM orders"):
            self.trace.append("order")
            self.row = {"case_no": "test-case"}
        elif sql.startswith("SELECT 1 FROM finance_case_accounting_markers"):
            self.row = None
        elif "AS client_open" in sql:
            self.row = {
                "client_open": True, "staff_open": False, "stale_at_start": False, "saved_scheme": self.scheme,
                "formal_historical": self.formal_historical,
            }
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.row


def test_refresh_commits_a_coverage_only_repair_and_replay_does_not_commit(monkeypatch):
    """A confirmed split with both sources needs no principal rewrite; a retry cannot reapply it."""
    conn = CaseTransaction("split", [object()])
    _stub_pipeline(monkeypatch, conn)
    refresh = repository.MySqlOpenAccountingRefreshRepository(conn)
    first = refresh.refresh_case("test-case", actor="test-admin")
    second = refresh.refresh_case("test-case", actor="test-admin")
    assert first.changed and first.created_subsidy_coverage_receipts == 1
    assert first.recomputed_principal == 0
    assert not second.changed and second.created_subsidy_coverage_receipts == 0
    assert conn.commits == 1
    assert conn.trace == (["order", "client", "proof", "plan", "dates", "coverage"] * 2)


def test_coverage_lock_contention_rolls_back_the_refresh(monkeypatch):
    """A lock conflict cannot be recorded as a successful change or as absent evidence."""
    conn = CaseTransaction("split", SubsidyCoverageLockContention("retry exact case"))
    _stub_pipeline(monkeypatch, conn)
    result = repository.MySqlOpenAccountingRefreshRepository(conn).refresh_case("test-case", actor="test-admin")
    assert result.settlement_blocked and not result.changed
    assert conn.commits == 0 and conn.rollbacks == 1


def _stub_pipeline(monkeypatch, conn):
    def no_principal(_):
        raise AssertionError("verified coverage must not change principal")

    def attempt(_, **kwargs):
        assert kwargs == {"case_no": "test-case", "actor": "test-admin", "reason": "open_accounting_refresh"}
        conn.trace.append("coverage")
        if isinstance(conn.result, Exception):
            raise conn.result
        return (conn.result.pop(),) if conn.result else ()

    monkeypatch.setattr(repository, "MySqlUnsettledAccountingAdjustment", no_principal)
    monkeypatch.setattr(repository, "_require_early_end_refund_covered", lambda *_: None)
    monkeypatch.setattr(repository, "lock_subsidy_coverage_account", lambda *_: not conn.trace.append("client"))
    monkeypatch.setattr(repository, "subsidy_coverage_is_ready", lambda *_, **__: not conn.trace.append("proof"))
    monkeypatch.setattr(repository, "attempt_subsidy_coverage", attempt)
    monkeypatch.setattr(
        repository, "_sync_confirmed_subsidy_plan",
        lambda *_, **__: conn.trace.append("plan") or repository._FundingRefresh(),
    )
    monkeypatch.setattr(
        repository, "sync_unpaid_case_due_dates",
        lambda *_, **__: conn.trace.append("dates") or SimpleNamespace(
            orders=0, staff_obligations=0, installments=0, refunds=0, rebalanced_installments=0,
            synced_projections=0,
        ),
    )


def test_confirmed_split_calls_coverage_and_returns_retryable_conflict(monkeypatch):
    """SCHEME-RECIPIENT-01: confirmation is an entry point for sources received earlier."""
    from infrastructure.mysql import accounting_due_date, client_subsidy_obligation_writer as writer
    from infrastructure.mysql.subsidy_confirmation_repository import apply_manual_subsidy_plan
    from subsystems.finance_import.accounting_workspace import AccountingConflict

    conn = CaseTransaction("split", None)
    preview = SimpleNamespace(
        case_no="test-case", scheme="split", blocker=None, refund_adjustment_event_id=None,
        isolated_refund=False, obsolete_staff_subsidy_portions=(), confirmation_only=True,
    )
    monkeypatch.setattr(accounting_due_date, "sync_unpaid_case_due_dates", lambda *_, **__: conn.trace.append("dates"))
    monkeypatch.setattr(writer, "lock_subsidy_coverage_account", lambda *_: not conn.trace.append("client"))

    def coverage(connection, **kwargs):
        assert connection is conn
        assert kwargs == {"case_no": "test-case", "actor": "test-admin", "reason": "confirmed_split_subsidy_plan"}
        raise SubsidyCoverageLockContention("retry")

    monkeypatch.setattr(writer, "attempt_subsidy_coverage", coverage)
    with pytest.raises(AccountingConflict, match="subsidy_coverage_retry_required"):
        apply_manual_subsidy_plan(conn, preview, "test-admin", "manual")
    assert conn.trace == ["dates", "client"]
    assert conn.commits == 0  # The plan owner, not this adapter, owns the transaction.


@pytest.mark.parametrize("refund_needs_review", [False, True])
def test_historical_refresh_preserves_independent_payroll_and_split_coverage(monkeypatch, refund_needs_review):
    """CF-SUBSIDY-COVERAGE-01 and PAYROLL-DETAIL-FREEZE-01: each owner keeps its existing guard."""
    conn = CaseTransaction("split", [object()], formal_historical=True)
    _stub_pipeline(monkeypatch, conn)

    def payroll(cursor, case_no, *, actor, refresh_client, staff_review_reasons):
        assert cursor is conn and case_no == "test-case" and actor == "test-admin"
        assert not refresh_client
        conn.trace.append("payroll")
        staff_review_reasons.append("payroll_frozen_difference_requires_review")
        return True

    def refund_check(*_):
        if refund_needs_review:
            raise repository.SettlementReviewRequired("client_early_end_refund_missing")

    monkeypatch.setattr(repository, "MySqlUnsettledAccountingAdjustment",
                        lambda _: SimpleNamespace(refresh_in_transaction=payroll))
    monkeypatch.setattr(repository, "_require_early_end_refund_covered", refund_check)
    result = repository.MySqlOpenAccountingRefreshRepository(conn).refresh_case("test-case", actor="test-admin")
    assert result.changed and result.recomputed_principal == 1 and result.settlement_blocked
    assert result.created_subsidy_coverage_receipts == int(not refund_needs_review)
    assert conn.commits == 1
    assert conn.trace == (
        ["order", "payroll", "dates"] if refund_needs_review
        else ["order", "client", "payroll", "plan", "dates", "coverage"]
    )
