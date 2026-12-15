from datetime import date
from decimal import Decimal

from domains.client_finance.obligation_planning import (
    ClientFinanceTermsSourceFacts,
    ClientPaymentTerms,
    build_client_finance_cancellation_impact,
)
from domains.client_finance.pricing_policy import (
    CasePricingTerms,
    HourlyRates,
    IdentityRule,
    calculate_case_total_amount,
)
from domains.orders.terms import OrderTerms, ServiceTimeTerms
from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
from shared_kernel.money import MoneyNTD


def test_unused_daily_subsidy_does_not_transfer_to_another_day():
    """04_Client_Finance_Domain.md PRICE-04: chronological cap cannot be pooled."""
    first, last = date(2027, 1, 4), date(2027, 1, 5)
    rates = HourlyRates(300, 500)
    pricing = CasePricingTerms("一般市民", IdentityRule.CITIZEN, Decimal(40), rates, rates,
                               daily_subsidy_hours=Decimal(6))
    payment_terms = ClientPaymentTerms(0, MoneyNTD(300), first, last, last)
    source = ClientFinanceTermsSourceFacts("case-test", 0, payment_terms, (), (),
                                          existing_subsidy_return_count=1, pricing=pricing)
    order = OrderTerms(first, 2, 8, MoneyNTD(0), ServiceTimeTerms(None, None, None))
    assignment = AssignmentCandidate("salary", None, 1, 1, first, last, (first, last), 12,
                                     service_hours_overrides=((first, 4),))
    generation = SchedulingGenerationCandidate("case-test", 1, 0, 1, (), (assignment,), ())

    impact = build_client_finance_cancellation_impact(source, order, generation, "cancel")
    assert impact.subsidy_return_plan is not None
    # Day one contributes 4h and day two 6h. The last 2h are self-pay.
    assert impact.subsidy_return_plan.amount.amount == 3_000
    assert calculate_case_total_amount(pricing, ((Decimal(4), False), (Decimal(8), False)), 0) == 4_000
