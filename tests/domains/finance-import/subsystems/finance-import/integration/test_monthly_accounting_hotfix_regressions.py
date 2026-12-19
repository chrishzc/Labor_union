"""Regression tests for v1.0.10 monthly accounting DI wiring and zero-row filtering."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from api.dependencies.finance_import import get_monthly_accounting_query
from domains.client_finance.obligation_planning import PaymentStage
from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
from subsystems.client_finance.case_accounting_query import ClientAccountingItem
from subsystems.finance_import.accounting_workspace import (
    AccountingWorkspace,
    CaseAccounting,
    ClientCasePaymentTerms,
)
from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery
from subsystems.staff_payables.case_accounting_query import (
    StaffAccountingItem,
    StaffFundingPortion,
)


class _DummyWorkspaceState:
    def __init__(self, clients: dict[str, str]):
        self._clients = clients
        self.connection = object()

    def case_client(self, case_no: str) -> str:
        return self._clients[case_no]

    def marker(self, _case_no: str):
        return None

    def dismissed(self, _case_no: str, **_kwargs):
        return {}

    def arrangement(self, _case_no: str):
        return None


def test_get_monthly_accounting_query_di_resolves_advance_sinopac_without_inventing_forecasts(
    monkeypatch,
) -> None:
    """Verify DI wires include_collection_scheme=True so scheme/subsidy are resolved without heavy sources."""
    bank_calls: list[str] = []
    availability_calls: list[str] = []
    cancellation_calls: list[str] = []
    payment_terms_calls: list[str] = []

    advance_staff = StaffAccountingItem(
        "staff:adv-case:1",
        "payable",
        "月嫂付款",
        "王月嫂",
        36000,
        0,
        True,
        "v1",
        "2027-01-15",
    )
    advance_client_stages = (
        ClientAccountingItem(
            "client:adv-case:deposit", "receivable", "訂金", "張客戶", 12000, 12000, True, "v1", "2026-11-01",
            settled=True, payment_stage="deposit",
        ),
        ClientAccountingItem(
            "client:adv-case:first", "receivable", "一期款", "張客戶", 24000, 24000, True, "v1", "2026-12-01",
            settled=True, payment_stage="first",
        ),
    )

    def client_reader(case_no: str, **_kwargs):
        if case_no == "ADV-1":
            return advance_client_stages, (SimpleNamespace(amount_ntd=36000),)
        return (), ()

    def staff_reader(case_no: str, **_kwargs):
        if case_no == "ADV-1":
            return (advance_staff,), ()
        return (), ()

    def payment_terms(case_no: str):
        payment_terms_calls.append(case_no)
        if case_no == "ADV-1":
            return ClientCasePaymentTerms(zero_stages=(PaymentStage.SECOND,))
        return ClientCasePaymentTerms()

    def subsidy_reader(case_no: str) -> int:
        return 12000 if case_no in {"ADV-1", "IN-SVC-1"} else 0

    def case_total(case_no: str, **_kwargs) -> int:
        return 36000 if case_no == "ADV-1" else 48000

    def plan_reader(case_no: str):
        if case_no in {"ADV-1", "IN-SVC-1"}:
            return SimpleNamespace(selected_scheme="advance", confirmation_source="manual", events=())
        return None

    def evidence_reader(case_no: str, **_kwargs):
        if case_no == "ADV-1":
            return ReconciledSubsidyEvidence(receipts=(("finance-import-row:1", 36000),))
        return ReconciledSubsidyEvidence()

    application = AccountingWorkspace(
        _DummyWorkspaceState({"ADV-1": "張客戶", "IN-SVC-1": "林客戶"}),
        client_reader,
        staff_reader,
        bank=lambda case_no: (bank_calls.append(case_no), ())[1],
        subsidy=subsidy_reader,
        payment_terms=payment_terms,
        plan=plan_reader,
        cancellation=lambda case_no: (cancellation_calls.append(case_no), None)[1],
        case_total=case_total,
        subsidy_evidence=evidence_reader,
        staff_availability=lambda case_no: (availability_calls.append(case_no), ())[1],
    )

    class _FakeMonthlySource:
        def __init__(self, _connection):
            pass

        def case_categories(self):
            return {"ADV-1": "subsidy", "IN-SVC-1": "subsidy"}

        def historical_markers(self):
            return ()

        def reporting_cases(self, _start, _end):
            return ("ADV-1",)

        def prior_receivable_cases(self, _before):
            return ()

        def bank_facts(self, _start, _end):
            return ()

        def recognitions(self, _start, _end):
            return ()

        def in_service_forecast_ends(self, _start, _end):
            return {"IN-SVC-1": date(2026, 12, 31)}

    monkeypatch.setattr(
        "infrastructure.mysql.monthly_accounting_repository.MySqlMonthlyAccountingSource",
        _FakeMonthlySource,
    )
    monkeypatch.setattr(
        "infrastructure.mysql.accounts_payable_export_sources.query_verified_unsplit_advance_bank",
        lambda _conn, case_no: case_no == "ADV-1",
    )

    monthly_query = get_monthly_accounting_query(application=application)
    report = monthly_query.query("2027-01", "2027-01", "all", today=date(2026, 12, 18))
    (row,) = report.rows

    payables = [item for item in row.items if item.direction == "payable"]
    assert len(payables) == 1
    assert payables[0].case_no == "ADV-1"
    assert payables[0].payout_account == "sinopac"
    assert row.sinopac_out_ntd == 36000

    # IN-SVC-1 only has the customer gross; there is no staff forecast source.
    assert row.forecast_items == ()

    # Heavy workspace sources remain skipped on the monthly accounting path.
    assert bank_calls == []
    assert availability_calls == []
    assert cancellation_calls == []
    assert payment_terms_calls == ["ADV-1", "IN-SVC-1"]

    payment_terms_calls.clear()
    receivables = monthly_query.receivables("2026-11", "all")
    assert [item.identity for item in receivables.items] == ["client:adv-case:deposit"]
    assert payment_terms_calls == []


@pytest.mark.parametrize("staff_evidence", (None, 0, 42000))
def test_monthly_forecast_uses_staff_amount_not_distinct_customer_gross(staff_evidence):
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.client_finance.subsidy_coverage import AgreedVolume
    from domains.payroll.estimate import estimate_service_pay
    from domains.payroll.tiered_rates import TieredPayrollRate
    from shared_kernel.money import MoneyNTD

    end = date(2026, 12, 31)
    terms = CasePricingTerms(
        "non-citizen", IdentityRule.NON_CITIZEN, Decimal(0),
        HourlyRates(0, 300), HourlyRates(0, 210),
    )
    customer_gross = terms.calculate_total_for_volume(AgreedVolume(25, Decimal(8)), 0)
    payroll_amount = estimate_service_pay(
        TieredPayrollRate(210, 210, Decimal(0), False),
        25, Decimal(8), MoneyNTD(0), end,
    ).total.amount
    assert (customer_gross, payroll_amount) == (60000, 42000)

    class Source:
        def case_categories(self):
            return {"DISTINCT-1": "non_citizen"}

        def historical_markers(self):
            return ()

        def reporting_cases(self, *_):
            return ()

        def in_service_forecast_ends(self, *_):
            return {"DISTINCT-1": end}

    case = SimpleNamespace(
        case_no="DISTINCT-1", client_name="測試客戶", client_items=(), staff_items=(),
        scheme="advance", full_subsidy=False, scheme_conflict=False, subsidy_ntd=0,
        staff_receivable_ntd=staff_evidence, scheme_case_total_ntd=customer_gross,
    )
    query = MonthlyAccountingQuery(Source(), lambda _: case)
    *_, forecasts = query._items(date(2027, 1, 1), date(2027, 1, 1), "all", include_forecasts=True)
    assert [item.expected_ntd for item in forecasts] == ([payroll_amount] if staff_evidence else [])


@pytest.mark.parametrize("basis", ("confirmed", "no_policy", "no_schedule", "holiday", "adjusted", "formal", "zero"))
def test_monthly_reader_forecasts_from_bound_payroll_and_keeps_estimate_out_of_payables(monkeypatch, basis):
    from contextlib import nullcontext
    from datetime import timedelta

    from domains.client_finance.obligation_planning import ClientChargeDay
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource

    end = date(2026, 12, 31)
    queries = []

    class Cursor:
        def execute(self, sql, params=()):
            queries.append(sql)
            assert sql.startswith("SELECT") and "FOR UPDATE" not in sql
            if "candidate.service_end" in sql:
                self.rows = ({"case_no": "PAYROLL-1", "service_end": end},)
            elif "JOIN clients" in sql:
                self.rows = ({
                    "case_no": "PAYROLL-1", "status": "服務中", "effective_end_date": end,
                    "service_days": 25, "service_hours_per_day": Decimal("8.0"), "floor_fee": Decimal("0.00"),
                    "pricing_override_event_id": None if basis == "no_policy" else 13,
                    "pricing_policy_id": None,
                },)
            elif "FROM case_pricing_events" in sql:
                assert params == (13, "PAYROLL-1")
                self.rows = ({"pricing_json": {
                    "identity_name": "非市民", "rule": "non_citizen", "subsidy_hours": 0,
                    "client": {"covered": 0, "excess": 300}, "payroll": {"covered": 0, "excess": 210},
                }},)
            elif "FROM payroll_adjustment_events" in sql:
                self.rows = ({"formal": basis == "formal", "adjusted": basis == "adjusted"},)
            else:
                raise AssertionError(f"unexpected read: {sql}")

        def fetchone(self):
            return self.rows[0] if self.rows else None

        def fetchall(self):
            return self.rows

    def schedule(_cursor, order, *, lock, allow_planned):
        assert order["case_no"] == "PAYROLL-1"
        assert not lock and not allow_planned
        if basis == "no_schedule":
            return ()
        return tuple(ClientChargeDay(end - timedelta(days=day), basis == "holiday" and day == 0)
                     for day in range(24, -1, -1))

    monkeypatch.setattr("infrastructure.mysql.order_terms_read_model.load_client_pricing_charge_days", schedule)

    class Source(MySqlMonthlyAccountingSource):
        def case_categories(self):
            return {"PAYROLL-1": "non_citizen"}

        def cancelled_cases(self):
            return ()

        def historical_markers(self):
            return ()

        def reporting_cases(self, *_):
            return ()

        def prior_receivable_cases(self, *_):
            return ()

        def bank_facts(self, *_):
            return ()

        def recognitions(self, *_):
            return ()

    source = Source(SimpleNamespace(cursor=lambda: nullcontext(Cursor())))
    case = SimpleNamespace(
        case_no="PAYROLL-1", client_name="測試客戶", client_items=(), staff_items=(),
        scheme="advance", full_subsidy=False, scheme_conflict=False, subsidy_ntd=0,
        staff_receivable_ntd=0 if basis == "zero" else None, scheme_case_total_ntd=60000,
    )
    query = MonthlyAccountingQuery(source, lambda _: case)
    (row,) = query.query("2027-01", "2027-01", "all", today=date(2026, 12, 18)).rows
    assert row.expected_out_ntd == row.remaining_out_ntd == row.sinopac_out_ntd == 0
    if basis == "confirmed":
        from io import BytesIO

        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from openpyxl import load_workbook

        from api.dependencies.finance_import import get_accounting_workspace
        from api.routes.finance_statement_workspace import require_admin, router

        (forecast,) = row.forecast_items
        assert (forecast.expected_ntd, forecast.due_date, forecast.payout_account) == (42000, "2027-01-15", None)
        monkeypatch.setattr("infrastructure.mysql.monthly_accounting_repository.MySqlMonthlyAccountingSource", Source)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[require_admin] = lambda: object()
        app.dependency_overrides[get_accounting_workspace] = lambda: SimpleNamespace(
            state=SimpleNamespace(connection=source.connection), query=lambda _, **_kwargs: case,
        )
        with TestClient(app) as client:
            params = {"start_month": "2027-01", "end_month": "2027-01", "category": "all"}
            response = client.get("/accounting/monthly", params=params)
            assert response.status_code == 200
            result = response.json()["data"]["rows"][0]
            assert result["forecast_items"][0]["expected_ntd"] == 42000
            assert result["expected_out_ntd"] == 0
            exported = client.get("/accounting/monthly/export", params=params)
            assert exported.status_code == 200
            workbook = load_workbook(BytesIO(exported.content), data_only=True)
            assert (workbook.active["F2"].value, workbook.active["I2"].value) == (0, 0)
    else:
        assert row.forecast_items == ()
    if basis == "zero":
        assert len(queries) == 1  # No estimate lookup when staff amount is explicitly zero.
    calls = len(queries)
    assert query.receivables("2027-01", "all").items == ()
    assert len(queries) == calls  # No forecast or payroll queries on receivables.


def test_monthly_accounting_filters_all_zero_funding_portion_while_keeping_settled_nonzero_rows() -> None:
    """Drop all-zero residual portions (e.g. 115000038) while keeping settled nonzero rows."""
    case_no = "ZERO-PORTION-1"
    staff_item = StaffAccountingItem(
        "staff-obligation:zero-test:1",
        "payable",
        "月嫂付款",
        "陳月嫂",
        12000,
        12000,
        True,
        "v1",
        "2027-01-15",
        funding_portions=(
            StaffFundingPortion("client", 12000, date(2027, 1, 15), 12000, 0),
            StaffFundingPortion("subsidy", 0, date(2027, 1, 15), 0, 0),
        ),
    )
    case_accounting = CaseAccounting(
        case_no, "吳客戶", None, None, 12000, 12000, 0, (), (staff_item,), (), ()
    )

    class _Source:
        def case_categories(self):
            return {case_no: "subsidy"}

        def historical_markers(self):
            return ()

        def reporting_cases(self, _start, _end):
            return (case_no,)

        def prior_receivable_cases(self, _before):
            return ()

        def bank_facts(self, _start, _end):
            return ()

        def recognitions(self, _start, _end):
            return ()

    report = MonthlyAccountingQuery(_Source(), lambda _: case_accounting).query(
        "2027-01", "2027-01", "all", today=date(2027, 1, 20),
    )
    (row,) = report.rows
    payables = [item for item in row.items if item.direction == "payable"]
    assert len(payables) == 1
    assert payables[0].identity == "staff-obligation:zero-test:1:portion:client"
    assert payables[0].expected_ntd == 12000
    assert payables[0].actual_ntd == 12000
    assert payables[0].remaining_ntd == 0
    assert payables[0].payout_account == "sinopac"
