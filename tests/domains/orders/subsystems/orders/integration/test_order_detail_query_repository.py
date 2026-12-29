from datetime import date

import pytest

from infrastructure.mysql.order_detail_query_repository import (
    MySqlOrderDetailQueryRepository,
)


class _Cursor:
    def __init__(self) -> None:
        self.statement = None
        self.parameters = None

    def __enter__(self):
        return self

    def __exit__(self, *_arguments):
        return False

    def execute(self, statement, parameters):
        self.statement = statement
        self.parameters = parameters

    def fetchone(self):
        return {"case_no": "CASE-1", "start_date": date(2026, 1, 5)}


class _Connection:
    def __init__(self) -> None:
        self.cursor_instance = _Cursor()

    def cursor(self):
        return self.cursor_instance


def test_repository_selects_declared_fields_for_only_one_case() -> None:
    connection = _Connection()

    row = MySqlOrderDetailQueryRepository(connection).fetch_by_case_no("CASE-1")

    assert row == {"case_no": "CASE-1", "start_date": date(2026, 1, 5)}
    assert connection.cursor_instance.parameters == ("CASE-1",)
    assert "SELECT *" not in connection.cursor_instance.statement
    assert "binding.group_id AS line_group_id" in connection.cursor_instance.statement
    assert "LEFT JOIN line_order_group_bindings binding ON binding.case_no = o.case_no" in (
        connection.cursor_instance.statement
    )
    assert "o.line_group_id" not in connection.cursor_instance.statement
    assert "WHERE o.case_no = %s" in connection.cursor_instance.statement


@pytest.mark.parametrize("reverse, days, status, receipt, expected, reads_receipt", [
    (False, 44, "服務中", None, [(24, 13), (20, 8)], False),
    (True, 44, "服務中", None, [(20, 8), (24, 13)], False),
    (False, 30, "服務中", {"id": 7, "lifecycle_status": "服務中", "scheduling_version": 8, "before_days": 44, "after_days": 30}, [(24, 13), (6, 8)], True),
    (True, 30, "訂單完成", {"id": 7, "lifecycle_status": "服務中", "scheduling_version": 8, "before_days": 44, "after_days": 30}, [(20, 8), (10, 13)], True),
    (False, 15, "服務中", {"id": 7, "lifecycle_status": "服務中", "scheduling_version": 8, "before_days": 30, "after_days": 15}, [(15, 13)], True),
    (False, 30, "服務中", None, [(24, 13), (20, 8)], True),
    (False, 30, "服務中", {"id": 7, "lifecycle_status": "洽談中", "scheduling_version": 8, "before_days": 44, "after_days": 30}, [(24, 13), (20, 8)], True),
    (False, 30, "服務中", {"id": 7, "lifecycle_status": "服務中", "scheduling_version": 8, "before_days": 44, "after_days": 29}, [(24, 13), (20, 8)], True),
    (False, 30, "服務中", {"id": 7, "lifecycle_status": "服務中", "scheduling_version": 8, "before_days": 25, "after_days": 30}, [(24, 13), (20, 8)], True),
    (False, 30, "洽談中", {"id": 7, "lifecycle_status": "服務中", "scheduling_version": 8, "before_days": 44, "after_days": 30}, [(24, 13), (20, 8)], False),
    (False, 0, "訂單取消", None, [(24, 13), (20, 8)], False),
    (False, 45, "服務中", None, [(24, 13), (20, 8)], False),
])
def test_repository_uses_bound_snapshot_and_never_leaks_event_pointer_or_pricing(
    reverse, days, status, receipt, expected, reads_receipt,
) -> None:
    from decimal import Decimal
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload

    selfpay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), HourlyRates(0, 350), HourlyRates(0, 320))
    eligible = CasePricingTerms("補助市民", IdentityRule.CITIZEN, Decimal(120), HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), selfpay), ServicePricingPlan(20, Decimal(8), eligible))
    payload = ordered_plans_payload(eligible, plans[::-1] if reverse else plans)
    receipt_queries = []

    class SegmentedCursor(_Cursor):
        def execute(self, statement, parameters):
            super().execute(statement, parameters)
            assert statement.lstrip().startswith("SELECT")
            if "case_pricing_events" in statement:
                assert parameters == (42, "CASE-1")
            if "FROM order_terms_apply_receipts receipt" in statement:
                assert parameters == ("CASE-1",)
                assert "event.case_no=receipt.case_no" in statement
                assert "ORDER BY receipt.order_version DESC LIMIT 1" in statement
                receipt_queries.append(statement)

        def fetchone(self):
            if "case_pricing_events" in self.statement:
                return {"pricing_json": payload}
            if "FROM order_terms_apply_receipts receipt" in self.statement:
                return receipt
            return {"case_no": "CASE-1", "start_date": date(2026, 1, 5), "pricing_override_event_id": 42,
                    "order_status": status, "service_days": days}

    connection = _Connection()
    connection.cursor_instance = SegmentedCursor()
    row = MySqlOrderDetailQueryRepository(connection).fetch_by_case_no("CASE-1")
    assert row == {"case_no": "CASE-1", "start_date": date(2026, 1, 5), "order_status": status, "service_days": days,
                   "service_day_quotas": tuple(ServiceDayQuota(n, Decimal(hours)) for n, hours in expected)}
    assert bool(receipt_queries) is reads_receipt
