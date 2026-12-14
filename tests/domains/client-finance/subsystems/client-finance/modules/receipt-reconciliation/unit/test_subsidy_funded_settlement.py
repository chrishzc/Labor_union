from dataclasses import replace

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
    InvalidatedCoverageSource,
    PayoutAllocation,
    ReceivableCoverageProof,
    SettledGeneralRefund,
    plan_subsidy_coverage_reversal,
    plan_subsidy_funded_settlement,
)

from shared_kernel.money import MoneyNTD


PAYOUT = PayoutAllocation("A", "payout-link:10", 12_000)
TARGET = ReceivableCoverageProof("A", PAYOUT.allocation_id, "receivable:30", "owner-proof:40", 12_000, 12_000)
CASH = CustomerCash("A", ("receipt:20",), 36_000)
GOVERNMENT = GovernmentFunding("A", "funded-member:50", 12_000)


def split_facts(**overrides):
    return replace(CoverageFacts(
        "A", 48_000, 12_000, CASH, GOVERNMENT, staff_payouts=(PAYOUT,),
        targets=(TARGET,), billing_basis="gross",
    ), **overrides)


def test_subsidy_credit_is_the_proven_receivable_portion_not_cash_or_nominal_price():
    facts = split_facts()
    # The source owner verified 11,985 bank cash plus 15 fees as 12,000 allocated.
    first = plan_subsidy_funded_settlement(facts)
    assert first.status == CoverageStatus.READY
    credit, = first.credits
    assert credit.payout_allocation_id == PAYOUT.allocation_id
    assert credit.government_member_id == GOVERNMENT.member_id
    assert credit.customer_receipt_ids == CASH.receipt_ids
    assert credit.targets == (TARGET,)
    assert facts.cash == CASH and facts.total_ntd == 48_000

    larger = replace(TARGET, remaining_ntd=15_000)
    adjusted, = plan_subsidy_funded_settlement(split_facts(targets=(larger,))).credits
    assert adjusted.targets[0].covered_ntd == 12_000
    assert adjusted.targets[0].remaining_ntd - adjusted.targets[0].covered_ntd == 3_000
    assert adjusted.source_key == credit.source_key


def test_verified_general_refund_explains_only_the_non_receivable_subsidy_portion():
    refund = SettledGeneralRefund("client:21", 2400)
    target = replace(TARGET, covered_ntd=9600, remaining_ntd=9600)
    facts = split_facts(
        total_ntd=15600, cash=CustomerCash("A", ("client:20",), 6000, refund), targets=(target,),
    )
    plan = plan_subsidy_funded_settlement(facts)
    assert plan.status == CoverageStatus.READY
    credit, = plan.credits
    assert credit.targets == (target,)
    assert credit.settled_general_refund == refund
    assert credit.targets[0].covered_ntd + refund.amount_ntd == facts.subsidy_ntd
    assert not plan_subsidy_funded_settlement(replace(facts, applied=(credit,), targets=())).credits

    for source in (None, replace(refund, amount_ntd=2399), replace(refund, ledger_entry_id="client:20")):
        assert plan_subsidy_funded_settlement(replace(
            facts, cash=replace(facts.cash, settled_general_refund=source),
        )).status == CoverageStatus.PENDING
    assert plan_subsidy_funded_settlement(replace(facts, targets=(TARGET,))).status == CoverageStatus.PENDING


def test_coverage_receipt_proves_exact_ordinary_refund_and_preserves_prior_payload_version():
    import json
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
        CoverageReceiptLineage, CoverageReceiptPayload, CoverageReceiptTarget, CoverageTargetProof,
        _decode, _fingerprint, _key, _snapshot,
    )

    standard = CoverageReceiptLineage("A", (20,), "c" * 64, (CoverageTargetProof("receivable:30", 99),))
    original = CoverageReceiptPayload("A", 10, (CoverageReceiptTarget("receivable:30", 9600),), "test", "",
                                      lineage=standard, government_period_receipt_id=50)
    for version, proof in ((2, standard), (3, replace(standard, general_refund_ledger_id=21, general_refund_ntd=2400))):
        payload = replace(original, lineage=proof)
        snapshot = _snapshot(payload)
        data = json.loads(snapshot)
        assert data["operation"] == f"subsidy_coverage_apply.v{version}"
        assert ("general_refund_ntd" in data["lineage"]) is (version == 3)
        stored = _decode({
            "id": 999, "case_no": "A", "idempotency_key": _key("A", 10, False),
            "resulting_account_version": 3, "result_snapshot": snapshot,
            "command_fingerprint": _fingerprint(snapshot),
        }, "A")
        assert stored.payload == payload


def test_subsidy_credit_waits_for_last_formal_source_in_either_order_and_does_not_recredit():
    for overrides in ({"staff_payouts": ()}, {"cash": None}):
        assert plan_subsidy_funded_settlement(split_facts(**overrides)).status == CoverageStatus.PENDING
    facts = split_facts()
    credit, = plan_subsidy_funded_settlement(facts).credits
    later = plan_subsidy_funded_settlement(replace(facts, applied=(credit,), targets=()))
    assert later.status == CoverageStatus.READY and later.credits == ()


def test_subsidy_credit_does_not_reopen_or_recredit_a_net_bill_or_existing_customer_refund():
    net = plan_subsidy_funded_settlement(split_facts(billing_basis="net", targets=()))
    assert net.status == CoverageStatus.NO_COVERAGE_REQUIRED and not net.credits
    refund = plan_subsidy_funded_settlement(split_facts(
        cash=replace(CASH, amount_ntd=48_000), staff_payouts=(), customer_refunds=(PAYOUT,),
    ))
    assert refund.status == CoverageStatus.RETAIN_EXISTING_REFUND and not refund.credits


@pytest.mark.parametrize("overrides,reason", [
    ({"cash": replace(CASH, amount_ntd=35_000)}, "subsidy_recipient_mismatch"),
    ({"cash": replace(CASH, amount_ntd=48_000)}, "subsidy_recipient_mismatch"),
    ({"staff_payouts": (), "customer_refunds": (PAYOUT,)}, "subsidy_recipient_mismatch"),
    ({"customer_refunds": (PAYOUT,)}, "subsidy_evidence_conflict"),
    ({"conflicting_evidence": True}, "subsidy_evidence_conflict"),
    ({"staff_payouts": (replace(PAYOUT, allocated_ntd=10_000),)}, "subsidy_payout_amount_mismatch"),
    ({"staff_payouts": (replace(PAYOUT, case_no="B"),)}, "subsidy_payout_unverified"),
    ({"government": replace(GOVERNMENT, amount_ntd=10_000)}, "government_funding_unverified"),
    ({"targets": ()}, "receivable_coverage_unverified"),
    ({"targets": (replace(TARGET, case_no="B"),)}, "receivable_coverage_unverified"),
    ({"targets": (replace(TARGET, evidence_id=""),)}, "receivable_coverage_unverified"),
    ({"billing_basis": None}, "receivable_basis_unverified"),
    ({"targets": (replace(TARGET, covered_ntd=9_000),)}, "receivable_coverage_unverified"),
])
def test_subsidy_credit_fails_closed_when_owner_evidence_does_not_match(overrides, reason):
    plan = plan_subsidy_funded_settlement(split_facts(**overrides))
    assert plan.status == CoverageStatus.PENDING
    assert plan.reason == reason
    assert plan.credits == ()


def test_subsidy_credit_uses_original_allocations_and_jointly_caps_one_receivable():
    first = replace(PAYOUT, allocated_ntd=5_000)
    second = replace(PAYOUT, allocation_id="payout-link:11", allocated_ntd=7_000)
    part1 = replace(TARGET, covered_ntd=5_000)
    part2 = replace(TARGET, payout_allocation_id=second.allocation_id, covered_ntd=7_000)
    result = plan_subsidy_funded_settlement(split_facts(
        staff_payouts=(second, first), targets=(part2, part1),
    ))
    assert [credit.targets for credit in result.credits] == [(part1,), (part2,)]
    capped = plan_subsidy_funded_settlement(split_facts(
        staff_payouts=(second, first), targets=(replace(part1, remaining_ntd=11_000),
                                                replace(part2, remaining_ntd=11_000)),
    ))
    assert capped.status == CoverageStatus.PENDING and capped.credits == ()


def test_subsidy_coverage_reversal_only_compensates_the_original_proven_non_cash_portion():
    credit, = plan_subsidy_funded_settlement(split_facts()).credits
    for kind, identity in (
        ("staff_payout", PAYOUT.allocation_id),
        ("government_funding", GOVERNMENT.member_id),
        ("customer_cash", CASH.receipt_ids[0]),
    ):
        invalidation = InvalidatedCoverageSource("A", kind, identity)
        result = plan_subsidy_coverage_reversal(credit, invalidation)
        assert result is not None
        assert result.original.targets == credit.targets
        assert result.source_key == f"{credit.source_key}:reverse"
    assert plan_subsidy_coverage_reversal(credit, InvalidatedCoverageSource("B", "staff_payout", PAYOUT.allocation_id)) is None
    assert plan_subsidy_coverage_reversal(credit, InvalidatedCoverageSource("A", "staff_payout", CASH.receipt_ids[0])) is None


FORMAL_STAGE = ObligationBalanceFacts(
    "A", "receivable:30", "gross", MoneyNTD(48_000), MoneyNTD(36_000), MoneyNTD(0),
)
FORMAL_COVERAGE = VerifiedCoverageReceipt(
    "A", 7, 10, (("receivable:30", MoneyNTD(12_000)),), government_receipt_id=50,
)


def test_obligation_projection_keeps_nominal_actual_cash_and_payout_fees_separate():
    # Owner verification supplies the allocation amount (12,000), not the bank
    # transfer net of its 15 fee (11,985).
    result = project_obligation_balances("A", (FORMAL_STAGE,), (FORMAL_COVERAGE,))
    assert isinstance(result, tuple)
    (balance,) = result
    assert balance.facts == FORMAL_STAGE
    assert balance.subsidy_coverage == MoneyNTD(12_000)
    assert balance.due == MoneyNTD(0)
    assert balance.settled

    pending = project_obligation_balances("A", (FORMAL_STAGE,), ())
    assert isinstance(pending, tuple)
    assert pending[0].due == MoneyNTD(12_000)
    assert not pending[0].settled


def test_obligation_projection_uses_shared_stage_balance_for_partial_relief_and_cash_overreceipt():
    partial = replace(FORMAL_STAGE, cash_received=MoneyNTD(30_000), manual_relief=MoneyNTD(6_000))
    partial_coverage = replace(FORMAL_COVERAGE, targets=((partial.identity, MoneyNTD(6_000)),))
    result = project_obligation_balances("A", (partial,), (partial_coverage,))
    assert isinstance(result, tuple)
    assert result[0].due == MoneyNTD(6_000)
    assert result[0].subsidy_coverage == MoneyNTD(6_000)
    assert result[0].facts.cash_received == MoneyNTD(30_000)

    exact = replace(FORMAL_STAGE, cash_received=MoneyNTD(30_000), manual_relief=MoneyNTD(6_000))
    result = project_obligation_balances("A", (exact,), (FORMAL_COVERAGE,))
    assert isinstance(result, tuple)
    assert result[0].due == MoneyNTD(0) and result[0].settled

    overreceived = replace(FORMAL_STAGE, cash_received=MoneyNTD(50_000))
    result = project_obligation_balances("A", (overreceived,), ())
    assert isinstance(result, tuple)
    assert result[0].due == MoneyNTD(0) and result[0].settled
    assert result[0].facts.cash_received == MoneyNTD(50_000)
    assert project_obligation_balances("A", (overreceived,), (FORMAL_COVERAGE,)) == BalanceReconciliationNeeded(
        ReconciliationReason.COVERAGE_EXCEEDS_AVAILABLE, overreceived.identity, MoneyNTD(12_000),
    )


def test_obligation_projection_reversal_reopens_only_the_original_coverage():
    other = replace(FORMAL_STAGE, identity="receivable:31", nominal=MoneyNTD(8_000),
                    cash_received=MoneyNTD(1_000), manual_relief=MoneyNTD(2_000))
    second = replace(FORMAL_COVERAGE, receipt_id=8, payout_allocation_id=11,
                     targets=((other.identity, MoneyNTD(3_000)),))
    reversal = replace(FORMAL_COVERAGE, receipt_id=9, original_receipt_id=7)
    result = project_obligation_balances("A", (FORMAL_STAGE, other), (reversal, second, FORMAL_COVERAGE))
    assert isinstance(result, tuple)
    stage, unaffected = result
    assert stage.due == MoneyNTD(12_000) and stage.subsidy_coverage.is_zero
    assert unaffected.due == MoneyNTD(2_000)
    assert unaffected.subsidy_coverage == MoneyNTD(3_000)
    assert unaffected.facts.manual_relief == MoneyNTD(2_000)


def test_obligation_projection_net_pricing_needs_no_coverage_and_refuses_an_active_receipt():
    net = replace(FORMAL_STAGE, billing_basis="net", nominal=MoneyNTD(36_000))
    result = project_obligation_balances("A", (net,), ())
    assert isinstance(result, tuple)
    assert result[0].settled and result[0].subsidy_coverage.is_zero
    assert project_obligation_balances("A", (net,), (FORMAL_COVERAGE,)) == BalanceReconciliationNeeded(
        ReconciliationReason.GROSS_BASIS_NOT_VERIFIED, net.identity, MoneyNTD(12_000),
    )


@pytest.mark.parametrize("receipt", [
    replace(FORMAL_COVERAGE, case_no="B"),
    FORMAL_COVERAGE,
    replace(FORMAL_COVERAGE, receipt_id=8),
    replace(FORMAL_COVERAGE, receipt_id=8, original_receipt_id=6),
    replace(FORMAL_COVERAGE, receipt_id=8, original_receipt_id=7, government_receipt_id=51),
    replace(FORMAL_COVERAGE, receipt_id=8, original_receipt_id=7,
            targets=((FORMAL_STAGE.identity, MoneyNTD(11_985)),)),
])
def test_obligation_projection_refuses_duplicate_or_inconsistent_lineage(receipt):
    assert project_obligation_balances("A", (FORMAL_STAGE,), (FORMAL_COVERAGE, receipt)) == (
        BalanceReconciliationNeeded(ReconciliationReason.INVALID_COVERAGE_LINEAGE)
    )


def test_obligation_projection_refuses_missing_exact_target_or_foreign_obligation():
    assert project_obligation_balances("A", (), (FORMAL_COVERAGE,)) == BalanceReconciliationNeeded(
        ReconciliationReason.TARGET_NOT_FOUND, FORMAL_STAGE.identity,
    )
    wrong_case = replace(FORMAL_STAGE, case_no="B")
    assert project_obligation_balances("A", (wrong_case,), (FORMAL_COVERAGE,)) == BalanceReconciliationNeeded(
        ReconciliationReason.INVALID_OBLIGATION_FACTS, FORMAL_STAGE.identity,
    )


def test_obligation_projection_repricing_keeps_full_coverage_pending_without_refund():
    repriced = replace(FORMAL_STAGE, nominal=MoneyNTD(45_000))
    assert project_obligation_balances("A", (repriced,), (FORMAL_COVERAGE,)) == BalanceReconciliationNeeded(
        ReconciliationReason.COVERAGE_EXCEEDS_AVAILABLE, repriced.identity, MoneyNTD(12_000),
    )
    assert repriced.cash_received == MoneyNTD(36_000)
    assert FORMAL_COVERAGE.targets == ((repriced.identity, MoneyNTD(12_000)),)

@pytest.mark.parametrize("kind,source,ids", [
    ("staff_allocation", 11, (8,)),
    ("staff_allocation", 10, ()),
    ("staff_allocation", 13, (11,)),
    ("government_receipt", 50, (8,)),
    ("government_receipt", 51, (10,)),
    ("customer_receipt", 101, (8,)),
    ("customer_receipt", 102, (10,)),
    ("customer_receipt", 999, ()),
    ("customer_receipt", 104, (11,)),
    ("general_refund", 103, (10,)),
    ("general_refund", 101, ()),
])
def test_original_subsidy_source_reversal_targets_active_case_receipts_across_pages(
    monkeypatch, kind, source, ids,
):
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
        CoverageReceiptLineage, CoverageReceiptPage, CoverageReceiptPayload,
        CoverageReceiptReversal, CoverageReceiptTarget, CoverageTargetProof,
        MySqlClientSubsidyCoverageReceipts, StoredCoverageReceipt,
    )

    def original(receipt_id, allocation, government, cash):
        proof = CoverageTargetProof("receivable:30", 20)
        lineage = CoverageReceiptLineage(
            "A", (cash,), "a" * 64, (proof,), 103 if receipt_id == 10 else None, 200 if receipt_id == 10 else None,
        )
        payload = CoverageReceiptPayload(
            "A", allocation, (CoverageReceiptTarget(proof.obligation_identity, 1000),),
            "tester", "synthetic", lineage=lineage, government_period_receipt_id=government,
        )
        return StoredCoverageReceipt(receipt_id, f"{allocation}:apply", receipt_id, payload)

    retired, kept, other = original(7, 10, 50, 101), original(8, 11, 50, 101), original(10, 12, 51, 102)
    unbound = original(11, 13, None, 104)
    reversal = StoredCoverageReceipt(
        9, "10:reverse", 9, replace(retired.payload, reversal=CoverageReceiptReversal(7, "source:90")),
    )
    repo = MySqlClientSubsidyCoverageReceipts(object())
    reads = []

    def page(case_no, *, after_key, lock):
        reads.append((case_no, after_key, lock))
        if after_key is None:
            return CoverageReceiptPage((retired,), "10:apply")
        return CoverageReceiptPage((reversal, kept, other, unbound), None)

    monkeypatch.setattr(repo, "list_for_case", page)
    result = repo.list_active_for_source("A", source_kind=kind, source_id=source, lock=True)
    assert tuple(receipt.id for receipt in result) == ids
    assert reads == [("A", None, True), ("A", "10:apply", True)]
