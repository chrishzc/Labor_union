"""Requirements 04 §補助代付 / 22A §2.2: exact independently reconciled cash and subsidy."""
from dataclasses import replace
from decimal import Decimal
import json

import pytest

from domains.client_finance.obligation_balance_projection import (
    BalanceReconciliationNeeded,
    ObligationBalanceFacts,
    ReconciliationReason,
    VerifiedCoverageReceipt,
    project_obligation_balances,
)
from domains.client_finance.subsidy_funded_settlement import (
    CoverageFacts,
    CoverageStatus,
    CustomerCash,
    GovernmentFunding,
    PayoutAllocation,
    ReceivableCoverageProof,
    plan_subsidy_funded_settlement,
)
from domains.finance_import.statement_archive import CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent
from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
    CoverageReceiptPayload,
    SubsidyCoverageReceiptConflict,
    _decode,
    _fingerprint,
    _key,
)
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCaseFunding, ClientCasePaymentTerms
from subsystems.finance_import.case_list_accounting import resolve_case_collection


def test_split_coverage_accepts_two_formal_sources_without_government_entry():
    cash = CustomerCash("A", ("client:20",), 36_000)
    facts = CoverageFacts(
        "A", 48_000, 12_000, cash, None,
        staff_payouts=(PayoutAllocation("A", "7", 12_000),),
        targets=(ReceivableCoverageProof("A", "7", "first:A", "event:3", 12_000, 12_000),),
        billing_basis="gross",
    )
    plan = plan_subsidy_funded_settlement(facts)
    assert plan.status == CoverageStatus.READY
    (receipt,) = plan.credits
    assert receipt.government_member_id is None
    assert receipt.payout_allocation_id == "7" and receipt.customer_receipt_ids == ("client:20",)
    for bad_facts in (
        replace(facts, cash=replace(cash, amount_ntd=35_999)),
        replace(facts, staff_payouts=()),
        replace(facts, staff_payouts=(PayoutAllocation("A", "7", 11_999),)),
        replace(facts, government=GovernmentFunding("A", "50", 11_999)),
    ):
        assert plan_subsidy_funded_settlement(bad_facts).status == CoverageStatus.PENDING

    legacy = replace(receipt, government_member_id="50")
    later = plan_subsidy_funded_settlement(replace(facts, applied=(legacy,), targets=()))
    assert later.status == CoverageStatus.READY and not later.credits


@pytest.mark.parametrize("government_receipt", [None, 51])
def test_active_and_reversed_split_balance_match_exact_optional_lineage(government_receipt):
    charge = ObligationBalanceFacts("A", "first:A", "gross", MoneyNTD(48_000), MoneyNTD(36_000), MoneyNTD(0))
    original = VerifiedCoverageReceipt(
        case_no="A", receipt_id=11, payout_allocation_id=7, government_receipt_id=government_receipt,
        targets=(("first:A", MoneyNTD(12_000)),),
    )
    active = project_obligation_balances("A", (charge,), (original,))
    assert isinstance(active, tuple)
    assert active[0].settled and active[0].subsidy_coverage.amount == 12_000
    assert active[0].facts.cash_received.amount == 36_000
    reversal = replace(original, receipt_id=12, original_receipt_id=11)
    reopened = project_obligation_balances("A", (charge,), (original, reversal))
    assert isinstance(reopened, tuple)
    assert reopened[0].due.amount == 12_000 and reopened[0].subsidy_coverage.amount == 0
    mismatch = replace(reversal, government_receipt_id=52 if government_receipt is None else None)
    assert project_obligation_balances("A", (charge,), (original, mismatch)) == BalanceReconciliationNeeded(
        ReconciliationReason.INVALID_COVERAGE_LINEAGE,
    )


@pytest.mark.parametrize("encoding, value, valid", [
    ("missing", None, True), ("explicit", None, True), ("explicit", 51, True),
    ("explicit", 0, False), ("explicit", True, False), ("explicit", "51", False),
])
def test_receipt_decoder_accepts_legacy_positive_id_and_both_encodings_of_absence(encoding, value, valid):
    body = {
        "operation": "subsidy_coverage_apply.v1", "case_no": "A", "payout_allocation_id": 7,
        "targets": [{"obligation_identity": "first:A", "amount_ntd": 12_000}],
        "actor": "fixture", "reason": "fixture", "reversal": None,
    }
    if encoding == "explicit":
        body["government_period_receipt_id"] = value
    snapshot = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    row = {
        "id": 11, "case_no": "A", "idempotency_key": _key("A", 7, False),
        "resulting_account_version": 1, "result_snapshot": snapshot, "command_fingerprint": _fingerprint(snapshot),
    }
    if not valid:
        with pytest.raises(SubsidyCoverageReceiptConflict):
            _decode(row, "A")
        return
    payload = _decode(row, "A").payload
    assert isinstance(payload, CoverageReceiptPayload)
    assert payload.government_period_receipt_id == value
    with pytest.raises(SubsidyCoverageReceiptConflict):
        _decode(dict(row, command_fingerprint="f" * 64), "A")


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("gross, coverage, reconciled_payout, expected", [
    (True, 0, 12_000, False),
    (True, 12_000, None, True),
    (False, 0, None, False),
    (False, 0, 11_999, False),
    (False, 0, 12_000, True),
])
def test_split_requires_source_appropriate_payroll_proof(historical, gross, coverage, reconciled_payout, expected):
    items = (ClientAccountingItem(
        "first:A", "receivable", "", "", 48_000 if gross else 36_000, 36_000, True, "", None,
        payment_stage="first", subsidy_covered_ntd=coverage,
    ),)
    terms = ClientCasePaymentTerms(historical_stages=historical)
    plan = CaseSubsidyPlan("A", 1, (SubsidyPlanEvent(1, "split", "fixture", "2026-09-10"),))
    for government_received in (False, True):
        evidence = ReconciledSubsidyEvidence(
            (("client:20", 36_000),), staff_payouts=("bank:7",) if reconciled_payout else (),
            government_received=government_received, staff_subsidy_paid_ntd=reconciled_payout,
        )
        result = resolve_case_collection(
            items, terms, has_client_cash=True, staff_total=48_000, subsidy=12_000, gross_total=48_000,
            evidence=evidence, arrangement=None, plan=plan,
        )
        assert result.ongoing_completed is (expected and not historical)
        if historical:
            assert "staff_payroll_unverified" in result.ongoing_blocking_reasons



@pytest.mark.parametrize("paid, expected", [(None, False), (11_999, False), (12_000, True)])
def test_full_subsidy_split_stays_ongoing_until_the_staff_payout(paid, expected):
    funding = ClientCaseFunding("A", "補助市民", Decimal(40), Decimal(120), 12_000, floor_fee_ntd=0)
    terms = ClientCasePaymentTerms(funding=funding)
    plan = CaseSubsidyPlan("A", 1, (SubsidyPlanEvent(1, "split", "fixture", "2026-09-10"),))
    evidence = ReconciledSubsidyEvidence(
        staff_payouts=("bank:7",) if paid else (), staff_subsidy_paid_ntd=paid,
    )
    actual = resolve_case_collection(
        (), terms, has_client_cash=False, staff_total=12_000, subsidy=12_000, gross_total=12_000,
        evidence=evidence, arrangement=None, plan=plan,
    )
    assert actual.full_subsidy and actual.customer_amount == 0
    assert actual.ongoing_completed is expected



def test_legacy_staff_bank_link_proves_paid_amount_without_synthesizing_a_subsidy_installment():
    from infrastructure.mysql.case_list_accounting_repository import _StaffEvidence, _assemble_evidence

    links = (
        _StaffEvidence(finance_import_row_id=7, allocated_amount_ntd=12_000, has_subsidy_installment=False),
        _StaffEvidence(finance_import_row_id=8, allocated_amount_ntd=2_000, has_subsidy_installment=False,
                       reconciliation_status="excluded"),
    )
    evidence = _assemble_evidence((), links, government_received=False, cross_case=False)
    assert evidence.staff_subsidy_paid_ntd == 12_000
    assert evidence.staff_payouts == ()
