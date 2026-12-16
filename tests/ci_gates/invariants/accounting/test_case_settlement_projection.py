from dataclasses import replace
from decimal import Decimal

import pytest

from domains.finance_import.statement_archive import (
    CaseSubsidyPlan,
    ReconciledSubsidyEvidence,
    SubsidyPlanEvent,
)
from subsystems.client_finance.case_accounting_query import (
    ClientAccountingItem,
    ClientCaseFunding,
    ClientCasePaymentTerms,
)
from subsystems.finance_import.case_list_accounting import resolve_case_collection
from subsystems.finance_import.staff_case_settlement import (
    StaffSettlementFacts,
    StaffSettlementLine,
)


@pytest.mark.parametrize("historical", [False, True])
def test_open_refund_keeps_a_paid_case_in_ongoing(historical):
    """22A §2.2 SCHEME-SETTLE-01: customer cash does not prove customer refunds settled."""
    items = tuple(
        ClientAccountingItem(stage, "receivable", "", "", 1000, 1000, True, "v1", None, payment_stage=stage)
        for stage in ("deposit", "first", "second")
    )
    refund = ClientAccountingItem("refund", "payable", "", "", 100, 0, False, "v1", None, obligation_type="refund")

    def project(*refunds):
        return resolve_case_collection(
            (*items, *refunds), ClientCasePaymentTerms(historical_stages=historical),
            has_client_cash=True, staff_total=3000, subsidy=0, gross_total=3000,
            evidence=ReconciledSubsidyEvidence(), arrangement=None, plan=None,
        )

    assert project().ongoing_completed is True
    pending = project(refund)
    assert pending.fully_received is True
    assert pending.ongoing_completed is False
    assert pending.ongoing_blocking_reasons == ("client_refund_pending",)
    settled = project(replace(refund, settled=True, actual_ntd=100, has_payment=True))
    assert settled.ongoing_completed is True
    assert settled.ongoing_blocking_reasons == ()


@pytest.mark.parametrize("confirmed", [False, True])
def test_saved_advance_plan_and_paid_periods_do_not_clear_open_refund(confirmed):
    """22B §3.2: distinguish a finished collection/plan from finished settlement."""
    items = tuple(
        ClientAccountingItem(stage, "receivable", "", "", 1000, 1000, True, "v1", None, payment_stage=stage)
        for stage in ("deposit", "first", "second")
    )
    refund = ClientAccountingItem("return", "payable", "", "", 100, 0, False, "v1", None,
                                  obligation_type="subsidy_return")
    plan = CaseSubsidyPlan("case", 1, (SubsidyPlanEvent(1, "advance", "fixture", "2026-10-01"),)) if confirmed else None
    result = resolve_case_collection(
        (*items, refund), ClientCasePaymentTerms(), has_client_cash=True, staff_total=3000, subsidy=100,
        gross_total=3000, evidence=ReconciledSubsidyEvidence(), arrangement=None, plan=plan,
    )
    assert result.collection_progress.stage == "scheme"  # existing legacy filter is unchanged
    assert result.customer_collection_and_plan_complete is confirmed
    assert result.ongoing_completed is False
    assert "client_refund_pending" in result.ongoing_blocking_reasons


@pytest.mark.parametrize("historical", [False, True], ids=["formal", "historical"])
@pytest.mark.parametrize("caregivers", [1, 2])
@pytest.mark.parametrize("scheme", ["none", "split", "advance", "direct"])
def test_three_schemes_and_zero_subsidy_do_not_close_without_each_caregiver(historical, caregivers, scheme):
    """22B §3.2: same case closure in historical/formal sources, independently of number of owners."""
    total = 3000
    subsidy = 0 if scheme == "none" else 600
    bill = total - subsidy if scheme in {"split", "direct"} else total
    installments = tuple(
        ClientAccountingItem(stage, "receivable", "", "", bill // 3, bill // 3, True, "v1", None, payment_stage=stage)
        for stage in ("deposit", "first", "second")
    )
    refund = (
        ClientAccountingItem("return", "payable", "", "", subsidy, subsidy, True, "v1", None,
                             obligation_type="subsidy_return", settled=True),
    ) if scheme == "advance" else ()
    evidence = ReconciledSubsidyEvidence(receipts=(("customer-cash", bill),),
        staff_payouts=("taishin-payout",) if scheme == "split" else (),
        staff_subsidy_paid_ntd=subsidy if scheme == "split" else None)
    plan = CaseSubsidyPlan("case", 1, (SubsidyPlanEvent(1, scheme, "fixture", "2026-10-01"),)) if subsidy else None
    owners = tuple(StaffSettlementLine(f"payable:{i}", i, i, total // caregivers, total // caregivers)
                   for i in range(1, caregivers + 1))
    assignments = tuple((i, i, ()) for i in range(1, caregivers + 1))

    def project(lines):
        return resolve_case_collection(
            (*installments, *refund), ClientCasePaymentTerms(historical_stages=historical),
            has_client_cash=True, staff_total=total, subsidy=subsidy, gross_total=total, evidence=evidence,
            arrangement=None, plan=plan,
            staff_settlement=StaffSettlementFacts(lines, assignments, roster_known=True),
        )

    assert project(owners).ongoing_completed
    short = (*owners[:-1], replace(owners[-1], actual_ntd=0))
    assert project(short).ongoing_blocking_reasons == ("staff_payroll_pending",)
    assert not project(short).ongoing_completed


@pytest.mark.parametrize("historical", [False, True])
def test_full_subsidy_without_client_cash_still_needs_formal_staff_payout(historical):
    """22B §3.2: zero co-pay does not prove the union paid the caregiver."""
    terms = ClientCasePaymentTerms(
        funding=ClientCaseFunding("case", "補助市民", Decimal(8), Decimal(40), 3000, floor_fee_ntd=0),
        historical_stages=historical, full_subsidy_eligibility=True,
    )
    plan = CaseSubsidyPlan("case", 1, (SubsidyPlanEvent(1, "split", "fixture", "2026-10-01"),))

    def case_after(paid, *, recognized=0):
        return resolve_case_collection(
            (), terms, has_client_cash=False, staff_total=3000, subsidy=3000, gross_total=3000,
            evidence=ReconciledSubsidyEvidence(staff_payouts=("taishin-payout",) if paid else (),
                                               staff_subsidy_paid_ntd=paid),
            arrangement=None, plan=plan,
            staff_settlement=StaffSettlementFacts(
                (StaffSettlementLine("staff", 1, 1, 3000, paid, recognized_ntd=recognized),), ((1, 1, ()),), roster_known=True,
            ),
        )

    assert case_after(3000).ongoing_completed
    assert case_after(0, recognized=3000).ongoing_completed is historical
    assert case_after(0).ongoing_blocking_reasons == (
        ("staff_payroll_pending",) if historical else ("subsidy_coverage_pending", "staff_payroll_pending")
    )


@pytest.mark.parametrize("historical", [False, True], ids=["formal", "historical"])
def test_noncash_adjustment_clears_balance_without_increasing_cash(historical):
    """22A/22B: same payable balance with noncash, but cash evidence stays at actual receipts."""
    amounts = (1000, 1000, 600)
    client_items = tuple(
        ClientAccountingItem(stage, "receivable", "", "", 1000, cash, True, "v1", None, payment_stage=stage)
        for stage, cash in zip(("deposit", "first", "second"), amounts, strict=True)
    )
    staff = StaffSettlementFacts((StaffSettlementLine("staff", 1, 1, 3000, 3000),),
                                 ((1, 1, ()),), roster_known=True)

    def project(last):
        return resolve_case_collection(
            (*client_items[:-1], last), ClientCasePaymentTerms(historical_stages=historical),
            has_client_cash=True, staff_total=3000, subsidy=0, gross_total=3000,
            evidence=ReconciledSubsidyEvidence(receipts=(("customer", 2600),)),
            arrangement=None, plan=None, staff_settlement=staff,
        )

    open_stage = project(client_items[-1])
    recognized_stage = replace(client_items[-1], recognized_ntd=400)
    closed = project(recognized_stage)
    assert recognized_stage.actual_ntd == 600
    assert recognized_stage.remaining_ntd == 0
    assert open_stage.ongoing_completed is False
    assert closed.ongoing_completed is True
    assert closed.ongoing_blocking_reasons == ()


@pytest.mark.parametrize(("historical", "billed", "paid", "refund", "refund_paid", "payroll", "reasons"), [
    (True, 48000, 36000, 0, 0, "recognized", ()),
    (True, 36000, 36000, 0, 0, "cash", ()),
    (True, 48000, 39000, 3000, 3000, "recognized", ()),
    (True, 48000, 39000, 3000, 3000, "unpaid", ("staff_payroll_pending",)),
    (True, 48000, 35999, 0, 0, "recognized", ("client_collection_pending",)),
    (True, 36000, 36000, 0, 0, "unpaid", ("staff_payroll_pending",)),
    (True, 36000, 36000, 0, 0, "overpaid", ("staff_payroll_overpayment",)),
    (True, 36000, 36000, 0, 0, "unverified", ("staff_payroll_unverified",)),
    (True, 36000, 36000, 0, 0, "missing", ("staff_payroll_missing",)),
    (True, 48000, 39000, 3000, 0, "cash", ("client_refund_pending",)),
    (False, 36000, 36000, 0, 0, "cash", ("subsidy_coverage_pending",)),
])
def test_historical_split_requires_independent_client_and_staff_settlement(
    historical, billed, paid, refund, refund_paid, payroll, reasons,
):
    from subsystems.finance_import.case_list_accounting import historical_obligations_mismatch

    items = (
        ClientAccountingItem("deposit", "receivable", "", "", 0, 0, True, "v1", None, payment_stage="deposit"),
        ClientAccountingItem("first", "receivable", "", "", billed, paid, True, "v1", None, payment_stage="first"),
        ClientAccountingItem("second", "receivable", "", "", 0, 0, True, "v1", None, payment_stage="second"),
    )
    if refund:
        items += (ClientAccountingItem("refund", "payable", "", "", refund, refund_paid, True, "v1", None,
                                       obligation_type="refund"),)
    staff_paid = {"recognized": 0, "cash": 24000, "unpaid": 0, "overpaid": 24001, "unverified": 24000}.get(payroll, 0)
    staff = StaffSettlementFacts(
        (StaffSettlementLine("staff-a", 1, 1, 24000, 24000),) + (() if payroll == "missing" else (
            StaffSettlementLine("staff-b", 2, 2, 24000, staff_paid,
                                recognized_ntd=24000 if payroll == "recognized" else 0,
                                funding_unverified=payroll == "unverified"),
        )), ((1, 1, ()), (2, 2, ())), roster_known=True,
    )
    result = resolve_case_collection(
        items, ClientCasePaymentTerms(historical_stages=historical),
        has_client_cash=True, staff_total=48000, subsidy=12000, gross_total=48000,
        evidence=ReconciledSubsidyEvidence(receipts=(("customer", paid),)),
        arrangement=None, plan=CaseSubsidyPlan("case", 1, (SubsidyPlanEvent(1, "split", "fixture", "2026-10-01"),)),
        staff_settlement=staff,
    )

    assert result.ongoing_blocking_reasons == reasons
    assert result.ongoing_completed is (not reasons)
    if not reasons or (refund_paid and payroll == "unpaid"):
        assert not historical_obligations_mismatch(items, result, 48000)


@pytest.mark.parametrize(("ambiguous", "subsidy_refund", "reasons"), [
    (False, False, ()),
    (True, False, ("subsidy_evidence_ambiguous",)),
    (False, True, ("subsidy_payout_conflict",)),
])
def test_saved_historical_split_does_not_reinfer_retired_payout_but_preserves_conflicts(
    ambiguous, subsidy_refund, reasons,
):
    item = ClientAccountingItem("first", "receivable", "", "", 36000, 36000, True, "1", None,
                                payment_stage="first")
    plan = CaseSubsidyPlan("A", 1, (SubsidyPlanEvent(1, "split", "fixture", "2026-09-10",
                                                source="bank", bank_row_identity="old payout"),))
    result = resolve_case_collection(
        (item,), ClientCasePaymentTerms(historical_stages=True), has_client_cash=True, staff_total=48000,
        subsidy=12000, gross_total=48000, evidence=ReconciledSubsidyEvidence(
            ambiguous=ambiguous, customer_refunds=("source:refund",) if subsidy_refund else (),
        ),
        arrangement=None, plan=plan, staff_settlement=StaffSettlementFacts(
            (StaffSettlementLine("owner", 1, 1, 48000, 48000),), ((1, 1, ()),), roster_known=True,
        ),
    )
    assert result.ongoing_completed is (not reasons)
    assert result.ongoing_blocking_reasons == reasons
