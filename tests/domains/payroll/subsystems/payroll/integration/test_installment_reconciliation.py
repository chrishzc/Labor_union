from datetime import date

import pytest

from domains.payroll.installment_reconciliation import (
    NeedsOverpaymentOrReview,
    Rebalanced,
    reconcile_obligation_installments_and_balance,
)
from domains.payroll.installments import PayrollInstallment

PORTIONS = (
    PayrollInstallment("client", 36_000, date(2026, 11, 15)),
    PayrollInstallment("subsidy", 12_000, date(2026, 12, 15)),
)


def test_partial_settlement_rebalances_only_client_and_keeps_funding_dates():
    result = reconcile_obligation_installments_and_balance(
        40_000, PORTIONS, net_paid=20_000, settled_by_kind={"client": 20_000},
        unconfirmed_payout=False, funding_held=False,
    )
    assert result == Rebalanced((
        PayrollInstallment("client", 28_000, PORTIONS[0].due_date), PORTIONS[1],
    ), 20_000, "partially_paid")


@pytest.mark.parametrize(("total", "paid", "settled", "unknown", "held", "reason"), [
    (18_000, 20_000, {"client": 20_000}, False, False, "staff_settlement_review_required"),
    (20_000, 20_000, {"client": 20_000}, False, False, "staff_settlement_review_required"),
    (40_000, 30_000, {"client": 30_000}, False, False, "staff_funding_overpayment_review_required"),
    (40_000, 20_000, {"subsidy": 20_000}, False, False, "staff_funding_overpayment_review_required"),
    (40_000, 20_000, {"client": 18_000}, False, False, "staff_funding_settlement_unconfirmed"),
    (40_000, 20_000, {"client": 20_000}, True, False, "staff_funding_settlement_unconfirmed"),
    (40_000, 0, {}, False, True, "staff_funding_review_required"),
    (11_999, 0, {}, False, False, "payroll_installment_amount_below_subsidy"),
])
def test_unsafe_projection_is_rejected(total, paid, settled, unknown, held, reason):
    assert reconcile_obligation_installments_and_balance(
        total, PORTIONS, net_paid=paid, settled_by_kind=settled,
        unconfirmed_payout=unknown, funding_held=held,
    ) == NeedsOverpaymentOrReview(reason)
