"""Explicit locking and conservative evidence for the inactive subsidy adapter."""

from dataclasses import replace

import pytest

from domains.client_finance.subsidy_funded_settlement import (
    CoverageFacts,
    CoverageStatus,
    CustomerCash,
    GovernmentFunding,
    PayoutAllocation,
    ReceivableCoverageProof,
    plan_subsidy_funded_settlement,
)
from domains.finance_import.planning import SubsidyClientObligationSelection
from infrastructure.mysql import client_subsidy_coverage_evidence as evidence
from subsystems.finance_import.import_workflow import SubsidyCoverageRejected


_CASE = "CASE-2026-001"
_SELECTION = SubsidyClientObligationSelection("finance-import-row:9", _CASE, "second-001")


class _Connection:
    def __init__(self):
        self.version = 4
        self.snapshot_version = 3
        self.subsidy = 12000
        self.mode = "manual"
        self.total = 48000
        self.status = "歷史訂單－服務完成"
        self.prior = ()
        self.rows = [
            dict(case_no=_CASE, obligation_identity="deposit-001", obligation_type="deposit",
                 current_event_id=4, amount_due_ntd=0, projection_version=3, status="settled", nominal=6000),
            dict(case_no=_CASE, obligation_identity="second-001", obligation_type="second",
                 current_event_id=5, amount_due_ntd=12000, projection_version=4, status="open", nominal=42000),
        ]
        self.cash = [
            dict(id=7, case_no=_CASE, amount_ntd=38000, finance_import_row_id=8, direction="incoming",
                 reversal_id=12, reversal_case=_CASE, reversal_type="reversal", reversed_ntd=2000),
        ]
        self.allocation_cases = [_CASE]
        self.calls = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, query, params):
        self.calls.append((query, params))
        assert query.rstrip().endswith("FOR UPDATE")
        if "FROM orders" in query:
            self.data = [{"case_no": _CASE}]
        elif "FROM client_finance_accounts" in query:
            self.data = [{"case_no": _CASE, "aggregate_version": self.version}]
        elif "FROM client_obligations o" in query:
            self.data = self.rows
        elif "FROM historical_client_payment_projections" in query:
            self.data = []
        elif "WHERE a.obligation_identity" in query:
            self.data = [dict(case_no=_CASE, entry_type="receipt", amount_ntd=30000,
                              original_case=None, original_entry_type=None)]
        elif "FROM client_finance_noncash_events" in query:
            self.data = []
        elif "FROM client_ledger_entries e" in query:
            self.data = self.cash
        elif "FROM client_ledger_obligation_allocations a" in query:
            assert params == (7, 12) or params == (7,)
            self.data = [{"case_no": case} for case in self.allocation_cases]
        elif "FROM client_over_refund_recovery_events" in query:
            self.data = []
        elif "FROM government_subsidy_amount_controls" in query:
            self.data = [dict(case_no=_CASE, amount_mode=self.mode, effective_ntd=self.subsidy)]
        elif "FROM historical_service_day_projections" in query:
            self.data = [{"case_no": _CASE}]
        else:
            raise AssertionError(query)

    def fetchone(self):
        return self.data[0] if self.data else None

    def fetchall(self):
        return self.data


@pytest.fixture
def connection(monkeypatch):
    conn = _Connection()

    def order(cursor, case_no, *, lock):
        assert cursor is conn and case_no == _CASE and lock
        return {"case_no": _CASE, "status": conn.status}

    def source_pricing(cursor, order_row, *, lock):
        assert cursor is conn and order_row["case_no"] == _CASE and lock
        return object()

    def total(connection, case_no, *, for_update):
        assert connection is conn and case_no == _CASE and for_update
        return conn.total

    def prior(connection, case_no, *, limit, lock):
        assert connection is conn and case_no == _CASE and limit == 1 and lock
        return type("Page", (), {"receipts": conn.prior})()

    monkeypatch.setattr(evidence, "select_order", order)
    monkeypatch.setattr(evidence, "load_case_pricing", source_pricing)
    monkeypatch.setattr(evidence, "query_case_pricing_total", total)
    monkeypatch.setattr(evidence.MySqlClientSubsidyCoverageReceipts, "list_for_case",
                        lambda self, case_no, *, limit, lock: prior(self._connection, case_no, limit=limit, lock=lock))
    return conn


def test_case_subsidy_evidence_uses_same_case_current_gross_and_net_cash(connection):
    adapter = evidence.MySqlClientFinanceCoverageEvidence()
    target = adapter.lock_original_target(connection, _SELECTION)
    assert target.account_version == 4 != connection.snapshot_version
    assert target.target.remaining_ntd == 12000
    facts = adapter.read_fresh_case_facts(connection, target)
    assert facts.cash == CustomerCash(_CASE, ("client:7",), 36000)
    assert (facts.total_ntd, facts.subsidy_ntd, facts.billing_basis) == (48000, 12000, "gross")
    plan = plan_subsidy_funded_settlement(CoverageFacts(
        _CASE, facts.total_ntd, facts.subsidy_ntd, facts.cash, GovernmentFunding(_CASE, "21", 12000),
        (PayoutAllocation(_CASE, "29", 12000),),
        targets=(ReceivableCoverageProof(_CASE, "29", target.target.identity, "selected", 12000, 12000),),
        billing_basis=facts.billing_basis,
    ))
    assert plan.status is CoverageStatus.READY
    assert plan.credits[0].customer_receipt_ids == ("client:7",)


def test_case_subsidy_evidence_rejects_cross_case_target_and_cash(connection):
    adapter = evidence.MySqlClientFinanceCoverageEvidence()
    with pytest.raises(SubsidyCoverageRejected, match="target_missing"):
        adapter.lock_original_target(connection, replace(_SELECTION, original_client_obligation_identity="foreign"))
    target = adapter.lock_original_target(connection, _SELECTION)
    connection.allocation_cases = ["CASE-2026-002"]
    assert adapter.read_fresh_case_facts(connection, target).cash is None
    connection.allocation_cases = [_CASE]
    connection.cash[0]["reversal_case"] = "CASE-2026-002"
    assert adapter.read_fresh_case_facts(connection, target).cash is None


def test_case_subsidy_evidence_retains_full_reversal_zero_and_stale_version(connection):
    adapter = evidence.MySqlClientFinanceCoverageEvidence()
    target = adapter.lock_original_target(connection, _SELECTION)
    connection.cash[0]["reversed_ntd"] = 38000
    connection.total, connection.subsidy = 0, 0
    facts = adapter.read_fresh_case_facts(connection, target)
    assert (facts.total_ntd, facts.subsidy_ntd, facts.cash) == (0, 0, CustomerCash(_CASE, (), 0))
    connection.version = 5
    with pytest.raises(SubsidyCoverageRejected, match="account_stale"):
        adapter.read_fresh_case_facts(connection, target)


def test_case_subsidy_evidence_does_not_guess_net_basis_or_prior_lineage(connection):
    adapter = evidence.MySqlClientFinanceCoverageEvidence()
    connection.rows[0]["nominal"] = 0
    connection.rows[1]["nominal"] = 36000
    target = adapter.lock_original_target(connection, _SELECTION)
    assert adapter.read_fresh_case_facts(connection, target).billing_basis is None
    connection.prior = (object(),)
    with pytest.raises(SubsidyCoverageRejected, match="existing_lineage_unverified"):
        adapter.read_fresh_case_facts(connection, target)


def test_case_subsidy_evidence_unproven_current_pricing_and_automatic_subsidy_stay_unknown(connection):
    adapter = evidence.MySqlClientFinanceCoverageEvidence()
    target = adapter.lock_original_target(connection, _SELECTION)
    connection.status, connection.mode = "訂單完成", "automatic"
    facts = adapter.read_fresh_case_facts(connection, target)
    assert facts.total_ntd is facts.subsidy_ntd is facts.billing_basis is None
