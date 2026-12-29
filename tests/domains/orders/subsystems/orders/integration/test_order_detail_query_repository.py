from datetime import date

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


def test_repository_uses_bound_snapshot_and_never_leaks_event_pointer_or_pricing() -> None:
    from decimal import Decimal
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_payload

    selfpay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), HourlyRates(0, 350), HourlyRates(0, 320))
    eligible = CasePricingTerms("補助市民", IdentityRule.CITIZEN, Decimal(120), HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    payload = ordered_plans_payload(eligible, (ServicePricingPlan(24, Decimal(13), selfpay), ServicePricingPlan(20, Decimal(8), eligible)))

    class SegmentedCursor(_Cursor):
        def execute(self, statement, parameters):
            super().execute(statement, parameters)
            assert statement.lstrip().startswith("SELECT")
            if "case_pricing_events" in statement:
                assert parameters == (42, "CASE-1")

        def fetchone(self):
            if "case_pricing_events" in self.statement:
                return {"pricing_json": payload}
            return {"case_no": "CASE-1", "start_date": date(2026, 1, 5), "pricing_override_event_id": 42}

    connection = _Connection()
    connection.cursor_instance = SegmentedCursor()
    row = MySqlOrderDetailQueryRepository(connection).fetch_by_case_no("CASE-1")
    assert row == {"case_no": "CASE-1", "start_date": date(2026, 1, 5),
                   "service_day_quotas": (ServiceDayQuota(24, Decimal(13)), ServiceDayQuota(20, Decimal(8)))}
