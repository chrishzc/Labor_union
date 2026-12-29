"""Payment-stage readback must use the same immutable ordered-plan volume."""
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from domains.client_finance.obligation_planning import (
    ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
    ExistingClientStageObligation,
)
from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.client_finance.reconciliation import PaymentStage
from infrastructure.mysql.client_payments_query_repository import _current_terms_from_facts
from shared_kernel.money import MoneyNTD


_START = date(2027, 1, 4)
_SUBSIDY = CasePricingTerms(
    "補助市民", IdentityRule.SOCIAL, Decimal(120),
    HourlyRates(300, 400), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8),
)
_SELF_PAY = CasePricingTerms(
    "非市民", IdentityRule.NON_CITIZEN, Decimal(0),
    HourlyRates(0, 350), HourlyRates(0, 320),
)


def _case(mode, status):
    if mode == "full":
        plans = (ServicePricingPlan(5, Decimal(4), _SUBSIDY), ServicePricingPlan(6, Decimal(8), _SUBSIDY))
    elif mode == "mixed-under-cap":
        plans = (ServicePricingPlan(2, Decimal(3), _SELF_PAY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    else:
        plans = (ServicePricingPlan(24, Decimal(13), _SELF_PAY), ServicePricingPlan(20, Decimal(8), _SUBSIDY))
    count = sum(plan.service_days for plan in plans)
    days = tuple(ClientChargeDay(_START + timedelta(days=i), False) for i in range(count))
    facts = ClientFinanceTermsFacts(
        "SYNTH-PAYMENT-PLAN", 1, plans[0].daily_hours, MoneyNTD(0), days,
        ClientPaymentTerms(0, MoneyNTD(300), _START, _START, _START + timedelta(days=15)),
        (), identity_status="補助市民", pricing=_SUBSIDY, ordered_pricing_plans=plans,
    )
    order = {
        "case_no": facts.case_no, "status": status, "service_days": count,
        "service_hours_per_day": plans[0].daily_hours, "floor_fee": 0,
        "ordered_service_plans": plans,
    }
    return order, facts


@pytest.mark.parametrize("status", ["服務中", "訂單完成"])
@pytest.mark.parametrize("mode,hours,gross,zero_stages,full", [
    ("full", 68, 20_400, {PaymentStage.DEPOSIT, PaymentStage.FIRST, PaymentStage.SECOND}, True),
    ("mixed-under-cap", 38, 11_700, {PaymentStage.DEPOSIT, PaymentStage.SECOND}, False),
    ("mixed-44", 472, 161_200, {PaymentStage.DEPOSIT}, False),
])
def test_segmented_payment_terms_readback(status, mode, hours, gross, zero_stages, full):
    order, facts = _case(mode, status)
    result = _current_terms_from_facts(order, facts.charge_days[-1].service_date, facts)
    assert facts.total_charge_hours == Decimal(hours)
    assert result.zero_stages == frozenset(zero_stages)
    assert result.funding.service_hours == Decimal(hours)
    assert result.funding.total_ntd == gross
    assert result.full_subsidy_eligibility is full
    assert result.funding.full_subsidy is full


@pytest.mark.parametrize("status", ["服務中", "訂單完成", "訂單取消", "成立後未服務"])
def test_segmented_payment_terms_do_not_waive_real_mismatch_or_cancellation(status):
    order, facts = _case("full", status)
    if status in {"服務中", "訂單完成"}:
        # A genuinely changed actual day (without a formal accounting
        # correction) is still not proof that all payment stages are zero.
        facts = replace(facts, charge_days=(
            replace(facts.charge_days[0], service_hours=Decimal(3)), *facts.charge_days[1:],
        ))
        assert facts.total_charge_hours == Decimal(67)
    result = _current_terms_from_facts(order, facts.charge_days[-1].service_date, facts)
    assert result.zero_stages == frozenset()


def test_segmented_completed_terms_still_require_formal_obligation_consistency():
    order, facts = _case("full", "訂單完成")
    facts = replace(facts, existing_obligations=(
        ExistingClientStageObligation("SYNTH-POSITIVE", PaymentStage.FIRST, MoneyNTD(1_000),
                                      MoneyNTD(0), _START, False),
    ))
    result = _current_terms_from_facts(order, facts.charge_days[-1].service_date, facts)
    assert result.zero_stages == frozenset()


def test_ordered_funding_gross_uses_each_plan_and_self_pay_is_not_fully_subsidized():
    order, facts = _case("mixed-under-cap", "服務中")
    result = _current_terms_from_facts(order, facts.charge_days[-1].service_date, facts)
    # Even though all actual hours fit within the entitlement, six hours
    # explicitly belong to a non-citizen plan and must be self-paid.
    assert result.full_subsidy_eligibility is False
    assert result.funding.full_subsidy is False
    assert result.funding.total_ntd == 11_700


@pytest.mark.parametrize("mode,expected", [("full", False), ("mixed-under-cap", True)])
def test_staff_payout_does_not_infer_full_subsidy_from_ordered_aggregate_hours(mode, expected, monkeypatch):
    from types import SimpleNamespace
    from infrastructure.mysql import staff_payout_repository, client_payments_query_repository, accounting_workspace_repository

    order, facts = _case(mode, "訂單完成")
    terms = _current_terms_from_facts(order, facts.charge_days[-1].service_date, facts)
    monkeypatch.setattr(client_payments_query_repository, "query_case_payment_terms", lambda *_: terms)
    monkeypatch.setattr(staff_payout_repository, "_sinopac_unsplit_settlement_allowed", lambda *_, **__: True)
    monkeypatch.setattr(accounting_workspace_repository, "MySqlAccountingWorkspaceState",
                        lambda _: SimpleNamespace(arrangement=lambda *_, **__: SimpleNamespace(direct_confirmed=False)))
    assert staff_payout_repository._sinopac_unsplit_underpayment_allowed(
        object(), object(), ({"direction": "outgoing"},),
        ({"case_no": facts.case_no, "subsidy_plan_scheme": None},), (), lock=False,
    ) is expected


@pytest.mark.parametrize("snapshot_form", ["selected-event", "batch-json"])
def test_payment_read_materializes_the_bound_snapshot_for_both_reader_forms(snapshot_form):
    import json
    from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts
    from infrastructure.mysql.order_terms_read_model import _materialize_contract_client_finance_facts
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload

    order, seed = _case("mixed-44", "訂單完成")
    if snapshot_form == "batch-json":
        order.pop("ordered_service_plans")
        order["ordered_service_plans_json"] = json.dumps(
            ordered_plans_payload(_SUBSIDY, seed.ordered_pricing_plans)["ordered_service_plans"],
            ensure_ascii=False,
        )
    facts = _materialize_contract_client_finance_facts(order, seed.charge_days, ClientFinanceTermsSourceFacts(
        seed.case_no, 1, seed.payment_terms, (), (), identity_status=seed.identity_status, pricing=seed.pricing,
    ))
    assert facts.ordered_pricing_plans == seed.ordered_pricing_plans
    result = _current_terms_from_facts(order, seed.charge_days[-1].service_date, facts)
    assert result.funding.service_hours == Decimal(472)
    assert result.funding.total_ntd == 161_200
    assert result.zero_stages == frozenset({PaymentStage.DEPOSIT})
