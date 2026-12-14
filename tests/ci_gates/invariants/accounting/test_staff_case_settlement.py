from dataclasses import replace

import pytest

from subsystems.finance_import.staff_case_settlement import (
    StaffSettlementFacts,
    StaffSettlementLine,
    staff_settlement_blockers,
)

_A = StaffSettlementLine("a", 11, 101, 14_400, 14_400)
_B = StaffSettlementLine("b", 12, 102, 4_800, 4_800)
_KNOWN = StaffSettlementFacts((_A, _B), ((11, 101, ()), (12, 102, ())), roster_known=True)


@pytest.mark.parametrize("historical", [False, True])
def test_unchanged_sum_does_not_clear_another_payee(historical):
    """Finance 22A §2.2: case settlement must respect obligations per person."""
    from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
    from subsystems.client_finance.case_accounting_query import (
        ClientAccountingItem,
        ClientCasePaymentTerms,
    )
    from subsystems.finance_import.case_list_accounting import resolve_case_collection

    incoming = tuple(
        ClientAccountingItem(stage, "receivable", "", "", 1000, 1000, True, "v1", None, payment_stage=stage)
        for stage in ("deposit", "first", "second")
    )

    def project(facts):
        return resolve_case_collection(
            incoming, ClientCasePaymentTerms(historical_stages=historical), has_client_cash=True,
            staff_total=19200, subsidy=0, gross_total=3000, evidence=ReconciledSubsidyEvidence(),
            arrangement=None, plan=None, staff_settlement=facts,
        )

    changed = replace(_KNOWN, lines=(replace(_A, actual_ntd=19_200), replace(_B, actual_ntd=0)))
    assert sum(line.actual_ntd for line in changed.lines) == sum(line.expected_ntd for line in changed.lines)
    assert project(_KNOWN).ongoing_completed
    assert not project(changed).ongoing_completed
    assert project(changed).ongoing_blocking_reasons == ("staff_payroll_overpayment", "staff_payroll_pending")


@pytest.mark.parametrize(("facts", "reasons"), [
    (replace(_KNOWN, lines=(_A,)), ("staff_payroll_missing",)),
    (replace(_KNOWN, roster_known=False), ("staff_payroll_unverified",)),
    (replace(_KNOWN, recovery_open=True), ("staff_payroll_overpayment",)),
    (replace(_KNOWN, lines=(replace(_A, actual_ntd=19200, disposed_overpayment_ntd=4800), _B)), ()),
    (replace(_KNOWN, lines=(replace(_A, actual_ntd=0, recognized_ntd=14_400), _B)), ()),
    (StaffSettlementFacts((), roster_known=True), ()),
    (StaffSettlementFacts(()), ("staff_payroll_unverified",)),
    (replace(_KNOWN, required_assignments=((99, 101, (11,)), (12, 102, ()))), ()),
    (replace(_KNOWN, required_assignments=((99, 102, (11,)), (12, 102, ()))), ("staff_payroll_missing",)),
])
def test_staff_settlement_evidence_controls(facts, reasons):
    """A positive current roster, owner proof and resolution are each required."""
    assert staff_settlement_blockers(facts) == reasons
