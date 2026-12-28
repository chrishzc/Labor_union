"""Coverage at the read-only MySQL fact mapping and subsidy return projection boundary."""

from datetime import date
from decimal import Decimal
import json

import pytest

from infrastructure.mysql.subsidy_return_query_repository import _facts
from subsystems.client_finance.subsidy_return_query import query_subsidy_returns


def _source_row(**overrides):
    return dict(
        case_no='CASE-6', client_name='測試客戶', order_status='訂單完成', identity_status='一般市民',
        service_days=6, service_hours_per_day=8, floor_fee=0, actual_service_hours=None,
        client_hourly_rate_ntd=300, actual_end_date=date(2026, 11, 30), return_count=0,
        open_return_count=0, formal_amount_ntd=None, formal_due_date=None, due_date_count=0,
        missing_due_count=0, settled_return_count=0, pricing_active=True, pricing_rule='citizen',
        pricing_subsidy_hours=40, pricing_client_covered=300, pricing_client_excess=300,
        pricing_payroll_covered=300, pricing_payroll_excess=300, pricing_daily_subsidy_hours=4,
        actual_start_date=None, historical_adopted=False, schedule_days=None,
    ) | overrides


class _Repository:
    def __init__(self, source_row):
        self._fact = _facts(source_row)

    def query_facts(self, **_):
        return (self._fact,)


@pytest.mark.parametrize("overrides,expected", [
    ({}, 7_200),  # Agreed 6 × 8h; 6 × 4 covered hours.
    (dict(pricing_active=False), 7_200),
    (dict(pricing_daily_subsidy_hours=3), 5_400),  # Frozen configured cap wins.
    (dict(pricing_daily_subsidy_hours=6, schedule_days=json.dumps([[f'2026-11-{day}', hours, True] for day, hours in
                                   zip(range(21, 27), (4, 8, 8, 8, 8, 8), strict=True)])), 10_200),
    (dict(actual_service_hours=Decimal(48), historical_adopted=True), 12_000),
    (dict(order_status='歷史訂單－服務完成'), 12_000),
])
def test_estimate_caps_per_day_only_when_daily_facts_are_known(overrides, expected):
    row, = query_subsidy_returns(_Repository(_source_row(**overrides))).rows
    assert (row.amount_ntd, row.is_estimate) == (expected, True)


def test_formal_and_settled_returns_are_not_recomputed():
    due = date(2026, 12, 1)
    row, = query_subsidy_returns(_Repository(_source_row(return_count=1, open_return_count=1,
        formal_amount_ntd=8_000, formal_due_date=due, due_date_count=1))).rows
    assert (row.amount_ntd, row.due_date, row.is_estimate) == (8_000, due, False)
    assert not query_subsidy_returns(_Repository(_source_row(return_count=1, settled_return_count=1))).rows


def _ordered_row(reverse=False, eligible_rule="citizen", **overrides):
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload
    from datetime import timedelta

    selfpay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                               HourlyRates(0, 350), HourlyRates(0, 320))
    eligible = CasePricingTerms("補助市民", IdentityRule(eligible_rule), Decimal(40),
                                HourlyRates(325, 350), HourlyRates(325, 320), daily_subsidy_hours=Decimal(4))
    plans = (ServicePricingPlan(3, Decimal(24), selfpay), ServicePricingPlan(4, Decimal(8), eligible))
    if reverse:
        plans = plans[::-1]
    # Legacy scalar schedule hours are 24h. For ordered plans, unmodified
    # days must follow the plan quota rather than this compatibility scalar.
    days = [[(date(2026, 11, 24) + timedelta(days=i)).isoformat(), 24, False] for i in range(7)]
    return _source_row(**(dict(service_days=7, service_hours_per_day=24,
        schedule_days=json.dumps(days), ordered_pricing_payload=json.dumps(ordered_plans_payload(eligible, plans)),
        identity_status="補助市民", actual_end_date=date(2026, 11, 30)) | overrides))


@pytest.mark.parametrize("reverse", [False, True])
def test_ordered_return_estimate_only_uses_citizen_covered_client_rate(reverse):
    row, = query_subsidy_returns(_Repository(_ordered_row(reverse))).rows
    # 4 days × citizen daily cap 4h × actual client covered rate 325;
    # NOT the root compatibility rate 300 or the self-pay days.
    assert (row.amount_ntd, row.due_date, row.is_estimate) == (5200, date(2027, 1, 15), True)


@pytest.mark.parametrize("reverse", [False, True])
def test_ordered_return_social_direct_subsidy_is_not_customer_return(reverse):
    assert not query_subsidy_returns(_Repository(_ordered_row(reverse, eligible_rule="social"))).rows


def test_ordered_return_protected_formal_and_settled_state_overrides_bad_schedule_or_current_identity():
    source = _ordered_row(True, identity_status="非市民", schedule_days=None,
        return_count=1, open_return_count=1, formal_amount_ntd=12345,
        formal_due_date=date(2026, 9, 15), due_date_count=1)
    row, = query_subsidy_returns(_Repository(source)).rows
    assert (row.amount_ntd, row.due_date, row.is_estimate) == (12345, date(2026, 9, 15), False)
    assert not query_subsidy_returns(_Repository(source | {"open_return_count": 0, "settled_return_count": 1})).rows
    assert not query_subsidy_returns(_Repository(source | {"open_return_count": 0, "settled_return_count": 0})).rows


def test_ordered_return_cancels_before_citizen_segment_and_historical_aggregate_stays_unknown():
    source = _ordered_row()
    first_three = json.loads(source["schedule_days"])[:3]
    assert not query_subsidy_returns(_Repository(source | {"schedule_days": json.dumps(first_three), "order_status": "訂單取消"})).rows
    row, = query_subsidy_returns(_Repository(source | {"actual_service_hours": 60, "historical_adopted": True})).rows
    assert row.is_estimate and row.amount_ntd is None


def test_ordered_return_explicit_daily_override_and_ambiguous_partial_day():
    source = _ordered_row()
    days = json.loads(source["schedule_days"])
    days[3][1:]=[2, True]
    row, = query_subsidy_returns(_Repository(source | {"schedule_days": json.dumps(days)})).rows
    assert row.amount_ntd == 4550
    days.append([days[3][0], 24, False])
    row, = query_subsidy_returns(_Repository(source | {"schedule_days": json.dumps(days)})).rows
    assert row.amount_ntd is None


def test_query_selects_actual_bound_events_and_formal_open_roots():
    from contextlib import nullcontext
    from types import SimpleNamespace
    from infrastructure.mysql.subsidy_return_query_repository import MySqlSubsidyReturnQueryRepository

    rows = (_ordered_row(False), _ordered_row(True))
    statements = []
    cursor = SimpleNamespace(execute=lambda sql, args: statements.append((sql, args)), fetchall=lambda: rows)
    repository = MySqlSubsidyReturnQueryRepository(SimpleNamespace(cursor=lambda: nullcontext(cursor)))
    result = query_subsidy_returns(repository, page_size=10)
    assert [row.amount_ntd for row in result.rows] == [5200, 5200]
    sql, args = statements[0]
    assert "ordered_event.id=o.pricing_override_event_id" in sql
    assert "ordered_event.case_no=o.case_no" in sql
    assert "JSON_CONTAINS_PATH(ordered_event.pricing_json,'one','$.ordered_service_plans')" in sql
    assert "OR ordered_event.id IS NOT NULL OR payable.open_return_count>0" in sql
    assert args == (11,)


@pytest.mark.parametrize("reverse", [False, True])
def test_agreed_ordered_return_can_estimate_before_schedule_but_not_guess_actual_boundary(reverse):
    source = _ordered_row(reverse, schedule_days=None, order_status="洽談中")
    row, = query_subsidy_returns(_Repository(source)).rows
    assert row.amount_ntd == 5200 and row.is_estimate
    row, = query_subsidy_returns(_Repository(source | {"order_status": "服務中"})).rows
    assert row.amount_ntd is None and row.is_estimate


def test_ordered_return_excludes_all_selfpay_and_shares_cap_across_separate_eligible_rates():
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_from_payload, ordered_plans_payload, terms_from_payload
    from dataclasses import replace

    source = _ordered_row()
    selfpay, eligible = ordered_plans_from_payload(source["ordered_pricing_payload"])
    entitlement = terms_from_payload(source["ordered_pricing_payload"])
    selfpay_only = (replace(selfpay, service_days=7),)
    all_selfpay = source | {"ordered_pricing_payload": json.dumps(ordered_plans_payload(entitlement, selfpay_only))}
    assert not query_subsidy_returns(_Repository(all_selfpay)).rows
    # 2 eligible days, self-pay gap, then another 4 eligible days sharing a
    # smaller 12h cap. First uses 325/h, last only 4h at new 400/h.
    entitlement = replace(entitlement, subsidy_hours=Decimal(12))
    first = ServicePricingPlan(2, Decimal(8), entitlement)
    last = ServicePricingPlan(4, Decimal(8), replace(entitlement,
        client=replace(entitlement.client, covered=400),
        payroll=replace(entitlement.payroll, covered=400)))
    plans = (first, replace(selfpay, service_days=1), last)
    mixed = source | {"ordered_pricing_payload": json.dumps(ordered_plans_payload(entitlement, plans))}
    row, = query_subsidy_returns(_Repository(mixed)).rows
    assert row.amount_ntd == 8*325 + 4*400
    row, = query_subsidy_returns(_Repository(mixed | {"schedule_days": None, "order_status": "洽談中"})).rows
    assert row.amount_ntd == 8*325 + 4*400
