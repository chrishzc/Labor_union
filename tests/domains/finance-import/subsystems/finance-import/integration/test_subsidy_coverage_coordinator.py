"""Oracle for a scoped subsidy posting callback; no database or HTTP claims."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from domains.client_finance.subsidy_funded_settlement import CustomerCash, GovernmentFunding, PayoutAllocation
from domains.finance_import.planning import FinanceClassificationType, SubsidyClientObligationSelection
from infrastructure.mysql import client_subsidy_coverage_coordinator as coordinator
from infrastructure.mysql.client_subsidy_disbursement_facts import (
    SubsidyDisbursementFacts,
    read_selected_bank_staff_payout,
)
from infrastructure.mysql.client_subsidy_obligation_writer import PreparedCoverageTarget
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.finance_import.import_workflow import (
    FinanceDispatchOutcome,
    FinanceImportApplyRequest,
    FinanceImportDispatchResult,
    FinanceImportWorkflow,
    FinanceImportWorkflowError,
    StoredFinanceImportReceipt,
)

_CASE = "COVERAGE-A"
_ROW = "finance-import-row:41"
_TARGET = "client-receivable:first"
_SELECTION = SubsidyClientObligationSelection(_ROW, _CASE, _TARGET)
_REQUEST = FinanceImportApplyRequest(
    "coverage-example", ExpectedVersion(3), PreviewFingerprint("a" * 64), IdempotencyKey("apply:example"),
    ActorContext("staff:1"), "selected original obligation", CorrelationId("coverage-example"),
    staff_subsidy_selections=((_ROW, _CASE),),
    review_row_identity=_ROW, subsidy_client_obligation_selection=_SELECTION,
)
_PAYOUT = PayoutAllocation(_CASE, "63", 12000)
_RESULT = FinanceImportDispatchResult(_ROW, FinanceDispatchOutcome.RECONCILED, "staff-payables:" + "b" * 64)


class _ApplyTransaction:
    def __init__(self):
        self.committed = []
        self.buffer = []
        self.order = []
        self.receipt = None

    def __enter__(self):
        assert not self.buffer
        return self

    def __exit__(self, *_):
        self.buffer.clear()
        return False

    def commit(self):
        self.order.append("commit")
        self.committed.extend(self.buffer)
        self.receipt = next((item for item in self.buffer if isinstance(item, StoredFinanceImportReceipt)), None)

    def cursor(self):
        return nullcontext(object())


def _exercise(monkeypatch, *, bank_payout=_PAYOUT, locked_remaining=12000, inject=True):
    tx = _ApplyTransaction()

    def find_receipt(key, **_):
        assert key == _REQUEST.idempotency_key
        return tx.receipt

    repository = SimpleNamespace(
        find_receipt=find_receipt, load=lambda *_, **__: object(),
        append_dispatch_audit=lambda *_: tx.buffer.append("audit"),
        append_outbox=lambda *_: tx.buffer.append("outbox"),
        advance_batch_version=lambda *_: tx.buffer.append("version"),
        save_receipt=lambda key, receipt: tx.buffer.append(receipt),
    )

    def post(row):
        assert row.row_identity == _ROW
        tx.order.append("payout")
        tx.buffer.append(("payout", 11985, 15))  # only a synthetic formal posting
        return _RESULT

    class Evidence:
        def lock_original_target(self, connection, selection):
            assert connection is tx and selection == _SELECTION and not tx.buffer
            tx.order.append("orders_then_client_finance")
            return coordinator.LockedCoverageTarget(
                _CASE, 2, PreparedCoverageTarget(_TARGET, 48000, 36000, 0, locked_remaining, 7),
            )

        def read_fresh_case_facts(self, connection, target):
            assert connection is tx and tx.buffer == [("payout", 11985, 15)]
            tx.order.append("read_formal_facts")
            return coordinator.ClientFinanceCoverageFacts(
                48000, 12000, CustomerCash(_CASE, ("client:42",), 36000), "gross",
            )

    def read_selected(cursor, case_no, bank_row_id):
        assert cursor is not None and case_no == _CASE and bank_row_id == 41
        assert tx.buffer == [("payout", 11985, 15)]
        return bank_payout

    def write(connection, command):
        assert connection is tx
        tx.order.append("write_noncash")
        tx.buffer.append(command)

    monkeypatch.setattr(coordinator, "read_selected_bank_staff_payout", read_selected)
    monkeypatch.setattr(coordinator, "read_subsidy_disbursement_facts", lambda *_: SubsidyDisbursementFacts(
        GovernmentFunding(_CASE, "77", 12000), None, (_PAYOUT,), (), False,
    ))
    monkeypatch.setattr(coordinator, "apply_subsidy_obligation_balance", write)

    workflow = FinanceImportWorkflow(
        repository, SimpleNamespace(post=post), lambda: tx,
        subsidy_coverage=coordinator.MySqlSubsidyCoverageCoordinator(tx, Evidence()) if inject else None,
    )
    row = SimpleNamespace(row_identity=_ROW, classification_type=FinanceClassificationType.STAFF_PAYOUT,
                          subsidy_client_obligation_selection=_SELECTION)
    plan = SimpleNamespace(dispatchable_rows=(row,), batch_identity="coverage-example", batch_version=3,
                           fingerprint=_REQUEST.preview_fingerprint, rows=())
    monkeypatch.setattr(workflow, "_fresh_plan", lambda *_: plan)
    return workflow, tx


def test_subsidy_coverage_coordinator_selects_one_formal_payout_and_replays(monkeypatch):
    workflow, tx = _exercise(monkeypatch)
    receipt = workflow.apply(_REQUEST)
    assert receipt.reconciled_count == 1
    assert tx.order == ["orders_then_client_finance", "payout", "read_formal_facts", "write_noncash", "commit"]
    assert tx.committed[0] == ("payout", 11985, 15)
    command = tx.committed[1]
    assert command.receipt.payout_allocation_id == 63
    assert command.receipt.government_period_receipt_id == 77
    assert command.receipt.targets == (coordinator.CoverageReceiptTarget(_TARGET, 12000),)
    assert command.receipt.lineage == coordinator.CoverageReceiptLineage(
        _CASE, (42,), _REQUEST.preview_fingerprint.value, (coordinator.CoverageTargetProof(_TARGET, 7),),
    )
    assert command.targets[0].cash_ntd == 36000 and command.targets[0].nominal_ntd == 48000
    committed = tuple(tx.committed)
    assert workflow.apply(_REQUEST) == receipt
    assert tuple(tx.committed) == committed


@pytest.mark.parametrize(("allocation", "remaining", "reason"), [
    (PayoutAllocation("DIFFERENT-CASE", "63", 12000), 12000, "subsidy_coverage_bank_allocation_unverified"),
    (PayoutAllocation(_CASE, "999", 12000), 12000, "subsidy_coverage_bank_allocation_unverified"),
    (_PAYOUT, 11999, "receivable_coverage_unverified"),
])
def test_subsidy_coverage_coordinator_rolls_back_on_unproven_credit(monkeypatch, allocation, remaining, reason):
    workflow, tx = _exercise(monkeypatch, bank_payout=allocation, locked_remaining=remaining)
    with pytest.raises(FinanceImportWorkflowError) as error:
        workflow.apply(_REQUEST)
    assert error.value.error.code == reason
    assert "payout" in tx.order
    assert "write_noncash" not in tx.order
    assert tx.committed == [] and tx.receipt is None


def test_subsidy_coverage_coordinator_unconfigured_keeps_existing_guard(monkeypatch):
    workflow, tx = _exercise(monkeypatch, inject=False)
    with pytest.raises(FinanceImportWorkflowError) as error:
        workflow.apply(_REQUEST)
    assert error.value.error.code == "subsidy_client_obligation_not_enabled"
    assert not tx.order and not tx.committed


def test_subsidy_coverage_coordinator_bank_query_bounds_formal_event_row():
    calls = []
    row = {"format_id": "taishin", "direction": "outgoing", "manual_source": False, "recipient_valid": True,
           "allocated": 12000, "reversed": 0, "invalid_reversal": False, "id": 63}
    cursor = SimpleNamespace(execute=lambda sql, params: calls.append((sql, params)), fetchall=lambda: [row])
    assert read_selected_bank_staff_payout(cursor, _CASE, 41) == _PAYOUT
    assert calls[0][1] == (_CASE, _CASE, 41)
    assert "bank.id=%s" in calls[0][0]
    assert "reconciliation_status" not in calls[0][0]
    assert "e.event_type='payout'" in calls[0][0]
    cursor.fetchall = lambda: [row, {**row, "id": 64}]
    assert read_selected_bank_staff_payout(cursor, _CASE, 41) is None
