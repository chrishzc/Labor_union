"""Payable preflight compares staff obligations with the staff pricing total."""

from datetime import date
from types import SimpleNamespace

import pytest

from infrastructure.mysql import accounting_workspace_repository, full_subsidy_client_cash
from infrastructure.mysql.accounts_payable_preflight_repository import load_export_preflight
from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms
from subsystems.finance_import.accounting_workspace import AccountingWorkspace
from subsystems.staff_payables.accounts_payable_export import staff_total_drift_preflight_blocker
from subsystems.staff_payables.case_accounting_query import StaffAccountingItem


@pytest.mark.parametrize(
    ("case_total", "staff_total", "obligations", "blocked"),
    [
        (28_000, 25_600, 25_600, False),
        (28_000, 25_600, 24_000, True),
        (26_000, 26_000, 52_000, True),
        (28_000, None, 28_000, False),
        (28_000, None, 25_600, True),
        (28_000, 0, 0, False),
        (None, 25_600, 24_000, True),
    ],
    ids=["normal-price-spread", "noncitizen-drift", "citizen-shortened",
         "legacy-fallback-match", "legacy-fallback-drift", "zero-is-not-missing",
         "staff-total-without-client-total"],
)
def test_shared_staff_total_drift_guard(case_total, staff_total, obligations, blocked):
    reason = staff_total_drift_preflight_blocker(
        order_status="訂單完成",
        scheme_conflict=False,
        scheme_case_total_ntd=case_total,
        expected_staff_total_ntd=staff_total,
        staff_obligations_total_ntd=obligations,
    )
    assert (reason is not None) is blocked
    if blocked:
        expected = staff_total if staff_total is not None else case_total
        assert f"NT$ {expected:,}" in reason
        assert f"NT$ {obligations:,}" in reason


@pytest.mark.parametrize(
    ("case_total", "staff_total", "obligations", "identity", "scheme", "blocked", "real_projection"),
    [
        (28_000, 25_600, 25_600, "非市民", None, False, False),
        (28_000, 25_600, 24_000, "非市民", None, True, False),
        (26_000, 26_000, 52_000, "一般市民", "advance", True, False),
        (26_000, None, 52_000, "一般市民", "advance", True, False),
        (28_000, 25_600, 25_600, "非市民", None, False, True),
        (28_000, 25_600, 24_000, "非市民", None, True, True),
        (26_000, 26_000, 52_000, "一般市民", "advance", True, True),
    ],
    ids=["normal-price-spread", "noncitizen-drift", "citizen-shortened", "legacy-fallback",
         "actual-accounting-normal", "actual-accounting-noncitizen-drift", "actual-accounting-citizen-drift"],
)
def test_export_preflight_uses_staff_receivable_from_accounting_workspace(
    monkeypatch, case_total, staff_total, obligations, identity, scheme, blocked, real_projection,
):
    target = date(2026, 12, 15)
    case_no = "SYNTHETIC-STAFF-DRIFT"
    row = {
        "case_no": case_no, "identity_status": identity, "order_status": "訂單完成",
        "obligation_identity": "synthetic-staff", "scheme": scheme,
        "scheme_version": 1, "effective_total": obligations,
        "obligation_amount_ntd": obligations, "projection_status": "payable",
        "net_paid_ntd": 0, "has_payment": False, "funding_not_held": True,
        "end_date": None, "staff_payment_due_date": target, "obligation_due": target,
        "frozen_obligation": False,
    }

    class Connection:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=()):
            if "WITH candidates AS" in sql:
                self.rows = [row]
            elif "FROM staff_obligation_installments" in sql:
                self.rows = []
            elif "FROM staff_obligations s" in sql:
                assert params == (case_no,)
                self.rows = [{"case_no": case_no, "staff_total_ntd": obligations}]
            elif ("WHERE c.obligation_type='subsidy_return'" in sql
                  or "c.obligation_type IN ('deposit','first','second')" in sql
                  or "SELECT DISTINCT a.case_no" in sql):
                self.rows = []
            else:
                pytest.fail(f"Unexpected preflight query: {sql}")

        def fetchall(self):
            return self.rows

    case = SimpleNamespace(
        scheme=scheme, scheme_conflict=False, full_subsidy=False, subsidy_plan=None,
        scheme_case_total_ntd=case_total, staff_receivable_ntd=staff_total, subsidy_ntd=0,
    )
    reads = []

    def query(key):
        reads.append(key)
        assert key == case_no
        if real_projection:
            state = SimpleNamespace(case_client=lambda _: "Synthetic", dismissed=lambda *_a, **_kw: {})
            workspace = AccountingWorkspace(
                state, lambda *_a, **_kw: ((), ()),
                lambda *_a, **_kw: ((StaffAccountingItem(
                    "synthetic-staff", "payable", "pay", "Synthetic",
                    obligations, 0, False, "1", None,
                ),), ()),
                case_total=lambda _: case_total, subsidy=lambda _: 0,
                payment_terms=lambda _: ClientCasePaymentTerms(),
            )
            return workspace.query(key)
        return case

    monkeypatch.setattr(
        accounting_workspace_repository, "build_accounting_workspace",
        lambda *_a, **_kw: SimpleNamespace(query=query),
    )
    monkeypatch.setattr(full_subsidy_client_cash, "load_full_subsidy_client_cash", lambda *_a: {})
    actual = load_export_preflight(Connection(), target)

    assert reads
    assert not actual.unselected_scheme_cases
    assert actual.needs_refresh_count == 0
    if blocked:
        assert len(actual.blocked_settlement_cases) == 1
        entry = actual.blocked_settlement_cases[0]
        assert entry.case_no == case_no
        expected = staff_total if staff_total is not None else case_total
        assert f"NT$ {expected:,}" in entry.reason
        assert f"NT$ {obligations:,}" in entry.reason
    else:
        assert actual.blocked_settlement_cases == ()
