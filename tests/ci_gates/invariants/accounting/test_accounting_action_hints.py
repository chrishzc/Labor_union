"""22B §3.3: report formal accounting actions without attempting any write."""
from dataclasses import replace

from subsystems.client_finance.case_accounting_query import ClientAccountingItem
from subsystems.finance_import.accounting_workspace import case_accounting_action_hints
from subsystems.staff_payables.case_accounting_query import (
    StaffAccountingItem,
    StaffFundingPortion,
)


def test_advance_reconfirmation_distinguishes_missing_unpaid_changed_and_already_paid_refund():
    refund = ClientAccountingItem(
        "return", "payable", "", "", 12000, 0, False, "v1", None, obligation_type="subsidy_return",
    )

    def project(*rows):
        return case_accounting_action_hints(
            rows, (), (), order_status="訂單完成", historical=False, saved_scheme="advance",
            subsidy_ntd=9600, conflict=False, scheme_reason=None, no_subsidy_required=False, reasons=(),
        )

    assert project().subsidy_refund_pending
    changed = project(refund)
    assert changed.subsidy_reconfirmation_required and changed.unpaid_subsidy_refund_ntd == 12000
    assert not changed.subsidy_refund_pending
    paid = project(replace(refund, settled=True, has_payment=True, actual_ntd=12000))
    assert not paid.subsidy_reconfirmation_required and paid.unpaid_subsidy_refund_ntd is None


def test_split_review_requires_a_real_funding_shortfall_after_completion():
    root = StaffAccountingItem("staff", "payable", "", "", 20000, 0, False, "v1", None)

    def project(item, status="訂單完成", *, reasons=()):
        return case_accounting_action_hints(
            (), (item,), (), order_status=status, historical=False, saved_scheme="split", subsidy_ntd=12000,
            conflict=False, scheme_reason=None, no_subsidy_required=False, reasons=reasons,
        )

    assert project(root).subsidy_installments_pending
    assert not project(root, "服務中").subsidy_reconfirmation_required
    funded = replace(root, funding_portions=(StaffFundingPortion("subsidy", 12000, None, 0, 12000),))
    assert not project(funded).subsidy_reconfirmation_required
    assert project(root, reasons=("staff_payroll_missing",)).payroll_review_required
    assert not project(root, reasons=("staff_payroll_pending",)).payroll_review_required
