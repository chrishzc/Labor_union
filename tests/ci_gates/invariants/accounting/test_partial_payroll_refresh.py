"""Payroll detail freeze: a frozen discrepancy may coexist with a committed sibling repair."""

from subsystems.finance_import.open_accounting_refresh import (
    CaseRefreshResult,
    RefreshedCaseSettlement,
    refresh_open_accounting,
)


class Port:
    def count_root_or_settled(self):
        return 0

    def candidates(self, after, limit):
        assert limit > 0
        return ("historical-case",) if not after else ()

    def refresh_case(self, case_no, *, actor):
        assert (case_no, actor) == ("historical-case", "test-admin")
        return CaseRefreshResult(recomputed_principal=1, staff_obligations=1, settlement_blocked=True)

    def read_settlement_states(self, case_nos):
        assert case_nos == ("historical-case",)
        return (RefreshedCaseSettlement("historical-case", False, ("staff_payroll_pending",)),)


def test_refresh_reports_repaired_unpaid_sibling_alongside_frozen_difference():
    """03_Payroll_Domain: protect the settled fact without withholding the unpaid sibling."""
    result = refresh_open_accounting(Port(), actor="test-admin")
    assert result.updated_cases == result.recomputed_principal_cases == result.updated_staff_obligations == 1
    assert result.blocked_settlement_cases == ("historical-case",)
    assert result.failed_cases == 0
    assert result.settlement_states == (
        RefreshedCaseSettlement("historical-case", False, ("staff_payroll_pending",)),
    )
