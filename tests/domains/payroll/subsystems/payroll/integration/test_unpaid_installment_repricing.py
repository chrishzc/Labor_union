from datetime import date

import pytest

from domains.payroll.installments import PayrollInstallment, rebalance_unpaid_installments


CLIENT_DUE = date(2026, 11, 15)
SUBSIDY_DUE = date(2026, 12, 15)


def test_unpaid_client_only_installment_uses_new_total():
    assert rebalance_unpaid_installments(
        (PayrollInstallment("client", 24_000, CLIENT_DUE),), 24_000, 25_500,
    ) == (PayrollInstallment("client", 25_500, CLIENT_DUE),)


@pytest.mark.parametrize("new_total", [12_000, 18_000, 25_500])
def test_repricing_keeps_confirmed_subsidy_and_balances_self_pay(new_total):
    subsidy = PayrollInstallment("subsidy", 12_000, SUBSIDY_DUE)
    result = rebalance_unpaid_installments(
        (PayrollInstallment("client", 12_000, CLIENT_DUE), subsidy), 24_000, new_total,
    )
    assert result == (PayrollInstallment("client", new_total - 12_000, CLIENT_DUE), subsidy)
    assert sum(item.amount for item in result) == new_total


def test_repricing_below_confirmed_subsidy_rejects_before_calculating_new_portions():
    with pytest.raises(ValueError, match="^payroll_installment_amount_below_subsidy$"):
        rebalance_unpaid_installments(
            (PayrollInstallment("client", 12_000, CLIENT_DUE),
             PayrollInstallment("subsidy", 12_000, SUBSIDY_DUE)), 24_000, 11_999,
        )


def test_repricing_rejects_stale_previous_total():
    with pytest.raises(ValueError, match="^staff_subsidy_split_schedule_changed$"):
        rebalance_unpaid_installments(
            (PayrollInstallment("client", 12_000, CLIENT_DUE),), 24_000, 25_500,
        )


def test_early_end_missing_basis_requires_review_instead_of_capping_historical_subsidy():
    from domains.payroll.installments import rebalance_early_end_unpaid_installments

    portions = (
        PayrollInstallment("client", 6000, CLIENT_DUE),
        PayrollInstallment("subsidy", 24_000, SUBSIDY_DUE),
    )
    with pytest.raises(ValueError, match="^staff_funding_review_required$"):
        rebalance_early_end_unpaid_installments(portions, 30_000, 20_000)
    assert rebalance_early_end_unpaid_installments(portions, 30_000, 26_000) == (
        PayrollInstallment("client", 2000, CLIENT_DUE), portions[1],
    )
