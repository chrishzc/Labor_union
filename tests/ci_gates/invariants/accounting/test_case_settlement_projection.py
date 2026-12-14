from dataclasses import replace

import pytest

from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
from subsystems.client_finance.case_accounting_query import (
    ClientAccountingItem,
    ClientCasePaymentTerms,
)
from subsystems.finance_import.case_list_accounting import resolve_case_collection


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
