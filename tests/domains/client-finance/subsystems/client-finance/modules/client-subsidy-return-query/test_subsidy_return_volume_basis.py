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
