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
    StaffAccountingTransaction,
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
            assert (workbook["月度摘要"]["F2"].value, workbook["月度摘要"]["I2"].value) == (0, 0)
            assert workbook["應付明細（出）"].max_row == 2
            assert workbook["應付明細（出）"]["I2"].value == 0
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


def test_monthly_accounting_query_uses_single_request_batch_loaders_for_advance_and_forecasts() -> None:
    """Ensure MonthlyAccountingQuery batches cases, advance routes, and payroll estimates once per request."""
    advance_cases = ("115000100", "115000129", "115000163")
    forecast_cases = ("115000201", "115000202")
    split_case = "115000301"

    def make_advance_case(case_no: str) -> CaseAccounting:
        staff = StaffAccountingItem(
            f"staff:{case_no}:1", "payable", "月嫂付款", "王月嫂", 36000, 0, True, "v1", "2027-01-15",
        )
        return CaseAccounting(
            case_no, f"客戶-{case_no}", None, None, 36000, 0, 0, (), (staff,), (), (),
            subsidy_ntd=12000, scheme="advance", full_subsidy=False, scheme_conflict=False,
        )

    split_staff = StaffAccountingItem(
        f"staff:{split_case}:1", "payable", "月嫂付款", "林月嫂", 36000, 0, True, "v1", "2027-01-15",
        funding_portions=(
            StaffFundingPortion("client", 24000, date(2027, 1, 15), 0, 24000),
            StaffFundingPortion("subsidy", 12000, date(2027, 2, 15), 0, 12000),
        ),
    )
    split_accounting = CaseAccounting(
        split_case, "客戶-split", None, None, 36000, 0, 0, (), (split_staff,), (), (),
        subsidy_ntd=12000, scheme="split", full_subsidy=False, scheme_conflict=False,
    )

    def make_forecast_case(case_no: str) -> CaseAccounting:
        return CaseAccounting(
            case_no, f"客戶-{case_no}", None, None, None, None, 0, (), (), (), (),
            subsidy_ntd=0, scheme="advance", full_subsidy=False, scheme_conflict=False,
            staff_receivable_ntd=None,
        )

    all_cases = {
        **{c: make_advance_case(c) for c in advance_cases},
        split_case: split_accounting,
        **{c: make_forecast_case(c) for c in forecast_cases},
    }

    batch_case_calls: list[tuple[str, ...]] = []
    batch_advance_calls: list[tuple[str, ...]] = []
    batch_payroll_calls: list[dict[str, date]] = []

    def fail_single_case(_case_no: str):
        raise AssertionError("single-case query must not be called when monthly_cases_batch is wired")

    def fail_single_advance(_case_no: str):
        raise AssertionError("single-case advance_route must not be called when advance_route_batch is wired")

    class _Source:
        def case_categories(self):
            return {case_no: "subsidy" for case_no in all_cases}

        def historical_markers(self):
            return ()

        def reporting_cases(self, _start, _end):
            return (*advance_cases, split_case)

        def prior_receivable_cases(self, _before):
            return ()

        def bank_facts(self, _start, _end):
            return ()

        def recognitions(self, _start, _end):
            return ()

        def in_service_forecast_ends(self, _start, _end):
            return {c: date(2026, 12, 31) for c in forecast_cases}

    def monthly_cases_batch(case_nos: tuple[str, ...]):
        batch_case_calls.append(case_nos)
        return {c: all_cases[c] for c in case_nos}

    def advance_route_batch(case_nos: tuple[str, ...]):
        batch_advance_calls.append(case_nos)
        return {c: c in advance_cases for c in case_nos}

    def payroll_estimates_batch(forecast_ends: dict[str, date]):
        batch_payroll_calls.append(dict(forecast_ends))
        return {c: 42000 for c in forecast_ends}

    query = MonthlyAccountingQuery(
        _Source(),
        fail_single_case,
        monthly_case_query=fail_single_case,
        advance_route=fail_single_advance,
        monthly_cases_batch=monthly_cases_batch,
        advance_route_batch=advance_route_batch,
        payroll_estimates_batch=payroll_estimates_batch,
    )
    report = query.query("2027-01", "2027-02", "all", today=date(2026, 12, 19))

    assert len(batch_case_calls) == 1
    assert set(batch_case_calls[0]) == set(all_cases.keys())
    assert batch_advance_calls == [advance_cases]
    assert batch_payroll_calls == [{c: date(2026, 12, 31) for c in forecast_cases}]

    jan, feb = report.rows
    jan_payables = {item.case_no: item.payout_account for item in jan.items if item.direction == "payable"}
    assert jan_payables == {
        "115000100": "sinopac",
        "115000129": "sinopac",
        "115000163": "sinopac",
        split_case: "sinopac",
    }
    feb_payables = {item.case_no: item.payout_account for item in feb.items if item.direction == "payable"}
    assert feb_payables == {split_case: "taishin"}
    assert [item.case_no for item in jan.forecast_items] == list(forecast_cases)
    assert all(item.expected_ntd == 42000 for item in jan.forecast_items)


def test_query_verified_unsplit_advance_bank_batch_reuses_preloaded_cases_without_rebuilding_workspace(
    monkeypatch,
) -> None:
    """Verify advance batch verification skips per-case AccountingWorkspace.query and preserves routing."""
    from contextlib import nullcontext
    from infrastructure.mysql.accounts_payable_export_sources import query_verified_unsplit_advance_bank_batch

    executed_sql: list[str] = []

    class _Cursor:
        def execute(self, sql, params=()):
            executed_sql.append(sql)
            if "FROM orders o WHERE o.case_no IN" in sql:
                self._rows = tuple(
                    {"case_no": case_no, "status": "訂單完成", "has_customer_subsidy_payable": 1}
                    for case_no in params
                )
            elif "FROM finance_import_rows b" in sql:
                self._rows = ()
            else:
                raise AssertionError(f"unexpected SQL: {sql}")

        def fetchall(self):
            return self._rows

    conn = SimpleNamespace(cursor=lambda: nullcontext(_Cursor()))
    handoff_calls: list[tuple[str, bool]] = []

    def fake_build_workspace(*_args, **_kwargs):
        raise AssertionError("build_accounting_workspace must not be called when preloaded_cases are provided")

    def fake_handoff(_conn, case_no, *, preloaded_case=None, preloaded_order_row=None, **_kwargs):
        handoff_calls.append((case_no, preloaded_case is not None and preloaded_order_row is not None))
        return SimpleNamespace(
            scheme="advance",
            confirmed=(case_no != "UNCONFIRMED-1"),
            service_completed=True,
            full_subsidy=False,
            staff_subsidy_reason=None,
            confirmation_required=False,
            subsidy_ntd=12000,
        )

    monkeypatch.setattr("infrastructure.mysql.accounting_workspace_repository.build_accounting_workspace", fake_build_workspace)
    monkeypatch.setattr("infrastructure.mysql.accounting_workspace_repository.query_subsidy_payable_handoff", fake_handoff)

    case_nos = ("115000100", "115000129", "115000163", "UNCONFIRMED-1")
    preloaded_cases = {
        c: CaseAccounting(c, "測試客戶", None, None, 36000, 0, 0, (), (), (), (), subsidy_ntd=12000, scheme="advance")
        for c in case_nos
    }
    preloaded_evidences = {c: ReconciledSubsidyEvidence() for c in case_nos}

    result = query_verified_unsplit_advance_bank_batch(
        conn, case_nos, preloaded_cases=preloaded_cases, preloaded_evidences=preloaded_evidences,
    )

    assert result == {
        "115000100": True,
        "115000129": True,
        "115000163": True,
        "UNCONFIRMED-1": False,
    }
    assert handoff_calls == [(c, True) for c in case_nos]
    assert len(executed_sql) == 2


def test_in_service_payroll_estimates_batch_reuses_preloaded_pricing_with_single_status_query(
    monkeypatch,
) -> None:
    """Verify multi-case payroll estimates reuse preloaded pricing and issue only one batch SQL."""
    from contextlib import nullcontext
    from datetime import timedelta
    from domains.client_finance.obligation_planning import ClientChargeDay
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource

    end = date(2026, 12, 31)
    executed_sql: list[str] = []

    class _Cursor:
        def execute(self, sql, params=()):
            executed_sql.append(sql)
            assert "staff_obligations" in sql and "payroll_adjustment_events" in sql
            self._rows = ({"case_no": "FC-BLOCKED"},)

        def fetchall(self):
            return self._rows

    terms = CasePricingTerms(
        "non-citizen", IdentityRule.NON_CITIZEN, Decimal(0),
        HourlyRates(0, 300), HourlyRates(0, 210),
    )

    def make_pricing_facts(case_no: str):
        return SimpleNamespace(
            order={
                "case_no": case_no,
                "status": "服務中",
                "effective_end_date": end,
                "service_days": 25,
                "service_hours_per_day": Decimal("8.0"),
                "floor_fee": Decimal("0.00"),
            },
            service=object(),
            pricing=lambda: terms,
        )

    monkeypatch.setattr(
        "infrastructure.mysql.order_terms_read_model.client_pricing_charge_days_from_batch",
        lambda _order, _service, *, allow_planned: tuple(
            ClientChargeDay(end - timedelta(days=day), False) for day in range(24, -1, -1)
        ),
    )

    source = MySqlMonthlyAccountingSource(SimpleNamespace(cursor=lambda: nullcontext(_Cursor())))
    estimates = source.in_service_payroll_estimates_batch(
        {"FC-1": end, "FC-2": end, "FC-BLOCKED": end},
        preloaded_pricing={
            "FC-1": make_pricing_facts("FC-1"),
            "FC-2": make_pricing_facts("FC-2"),
            "FC-BLOCKED": make_pricing_facts("FC-BLOCKED"),
        },
    )

    assert estimates == {"FC-1": 42000, "FC-2": 42000, "FC-BLOCKED": None}
    assert len(executed_sql) == 1


def test_monthly_batch_preserves_invalid_single_case_pricing_boundary(monkeypatch) -> None:
    """One invalid price yields no total; missing facts still raise."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    import pytest

    from infrastructure.mysql import (
        accounting_workspace_repository, client_payments_query_repository,
        government_subsidy_period_repository, monthly_accounting_repository,
        order_terms_read_model, pricing_configuration_repository, staff_case_settlement_repository,
    )
    from subsystems.finance_import import accounting_workspace

    cursor = SimpleNamespace(execute=lambda *_: None, fetchall=lambda: ())
    conn = SimpleNamespace(cursor=lambda: nullcontext(cursor))

    def select_order(_cursor, case_no, **_kwargs):
        if case_no == "missing":
            raise LookupError("missing")
        if case_no == "invalid":
            raise ValueError("invalid")
        return {"status": "歷史訂單－服務完成", "client_identity_status": "一般市民"}

    monkeypatch.setattr(order_terms_read_model, "select_order", select_order)
    monkeypatch.setattr(pricing_configuration_repository, "load_case_pricing", lambda *_a, **_k: None)
    monkeypatch.setattr(pricing_configuration_repository, "load_legacy_case_pricing", lambda *_a, **_k: None)

    empty = lambda *_a, **_k: {}
    for module, name in (
        (accounting_workspace_repository, "query_reconciled_subsidy_evidence_batch"),
        (client_payments_query_repository, "query_case_payment_terms_batch"),
        (government_subsidy_period_repository, "query_case_subsidy_amount_batch"),
        (pricing_configuration_repository, "load_case_list_pricing_facts"),
        (staff_case_settlement_repository, "query_staff_case_settlement_batch"),
    ):
        monkeypatch.setattr(module, name, empty)
    monkeypatch.setattr(pricing_configuration_repository, "query_case_pricing_total_batch",
                        lambda *_a, **_k: {"invalid": ValueError("invalid"), "valid": (3000, 3500),
                                           "missing": LookupError("missing")})
    monkeypatch.setattr(accounting_workspace, "AccountingWorkspace",
                        lambda *_a, **kw: SimpleNamespace(query=lambda c, **_opts: kw["case_total"](c)))
    state = SimpleNamespace(connection=conn, case_list_markers_batch=empty, case_list_plan_arrangement_batch=empty)
    fields = dict.fromkeys((
        "client", "staff", "bank", "subsidy", "payment_terms", "plan", "cancellation",
        "bank_memos", "subsidy_plan_preview", "subsidy_plan_apply", "subsidy_evidence",
        "subsidy_coverage_pending_reason", "subsidy_detail", "order_status_allows_accounting_close",
        "staff_settlement", "staff_availability", "proven_correction_refund",
    ))
    single = lambda c: pricing_configuration_repository.query_case_pricing_total(conn, c)
    batch, *_ = monthly_accounting_repository.build_monthly_batch_loaders(
        conn, SimpleNamespace(state=state, case_total=single, **fields), None,
    )
    assert single("invalid") is None
    assert batch(("invalid", "valid")) == {"invalid": None, "valid": 3000}
    with pytest.raises(LookupError, match="missing"):
        single("missing")
    with pytest.raises(LookupError, match="missing"):
        batch(("missing",))


def _staff_case_accounting(
    case_no: str,
    staff_item: StaffAccountingItem,
    *,
    scheme: str = "advance",
    subsidy_ntd: int | None = 12000,
    full_subsidy: bool = False,
    scheme_conflict: bool = False,
    transactions: tuple[StaffAccountingTransaction, ...] = (),
) -> CaseAccounting:
    return CaseAccounting(
        case_no=case_no,
        client_name=f"客戶-{case_no}",
        receivable_ntd=36000,
        received_ntd=36000,
        payable_ntd=staff_item.expected_ntd,
        paid_ntd=staff_item.actual_ntd,
        pending_warning_count=0,
        client_items=(),
        staff_items=(staff_item,),
        transactions=transactions,
        warnings=(),
        remaining_in_ntd=0,
        remaining_out_ntd=staff_item.remaining_ntd,
        staff_receivable_ntd=staff_item.expected_ntd,
        customer_amount_ntd=24000,
        customer_fully_received=True,
        subsidy_ntd=subsidy_ntd,
        scheme=scheme,
        full_subsidy=full_subsidy,
        scheme_conflict=scheme_conflict,
    )


def test_advance_settled_root_closed_and_uncompleted_route_to_sinopac_without_inflating_remaining(
    monkeypatch,
) -> None:
    """Settled, Root-closed, and confirmed-uncompleted advance staff payables route to sinopac."""
    from contextlib import nullcontext
    from domains.staff_payables.subsidy_handoff import SubsidyPayableHandoff
    from infrastructure.mysql import accounting_workspace_repository, accounts_payable_export_sources
    from infrastructure.mysql.accounts_payable_export_sources import (
        _staff_payment_route,
        query_verified_unsplit_advance_bank,
        query_verified_unsplit_advance_bank_batch,
    )

    handoffs = {
        "ADV-SETTLED": SubsidyPayableHandoff(
            scheme="advance", manual=True, service_completed=True,
            subsidy_ntd=12000, full_subsidy=False, confirmed=True,
        ),
        "ADV-ROOT": SubsidyPayableHandoff(
            scheme="advance", manual=True, service_completed=True,
            subsidy_ntd=12000, full_subsidy=False, confirmed=True,
        ),
        "ADV-FUTURE": SubsidyPayableHandoff(
            scheme="advance", manual=True, service_completed=False,
            subsidy_ntd=12000, full_subsidy=False, confirmed=True,
            staff_subsidy_reason="服務尚未正式結束，補助款尚未交接應付流程。",
        ),
        "ADV-CONFLICT": SubsidyPayableHandoff(
            scheme="advance", manual=True, service_completed=False,
            subsidy_ntd=12000, full_subsidy=False, confirmed=True,
            staff_subsidy_reason="本案有政府直付安排，請沿原入口核對。",
        ),
    }

    def fake_handoff(_conn, case_no, **_kwargs):
        return handoffs[case_no]

    monkeypatch.setattr(accounting_workspace_repository, "query_subsidy_payable_handoff", fake_handoff)

    class _FakeCursor:
        def execute(self, *_args):
            return None

        def fetchall(self):
            return [
                {"case_no": c, "status": "服務中" if c in {"ADV-FUTURE", "ADV-CONFLICT"} else "訂單完成",
                 "has_customer_subsidy_payable": 0}
                for c in handoffs
            ]

    conn = SimpleNamespace(cursor=lambda: nullcontext(_FakeCursor()))
    single_routes = {c: query_verified_unsplit_advance_bank(conn, c) for c in handoffs}
    batch_routes = query_verified_unsplit_advance_bank_batch(conn, tuple(handoffs.keys()))
    assert single_routes == {
        "ADV-SETTLED": True,
        "ADV-ROOT": True,
        "ADV-FUTURE": True,
        "ADV-CONFLICT": False,
    }
    assert batch_routes == single_routes

    # AP Export keeps its incomplete-service anomaly block untouched.
    ap_route = _staff_payment_route({"export_amount_ntd": 36000}, handoffs["ADV-FUTURE"])
    assert ap_route["payout_status"] == "anomaly"
    assert ap_route["funding_reason"] == "服務尚未正式結束，補助款尚未交接應付流程。"

    settled_item = StaffAccountingItem(
        "staff:ADV-SETTLED:1", "payable", "月嫂付款", "王月嫂",
        36000, 36000, True, 1, "2026-12-15", settled=True, staff_id=1, staff_union_no="U001",
    )
    root_item = StaffAccountingItem(
        "staff:ADV-ROOT:1", "payable", "月嫂付款", "林月嫂",
        36000, 0, False, 1, "2026-12-15", root_settled_ntd=36000,
        staff_id=2, staff_union_no="U002",
    )
    future_item = StaffAccountingItem(
        "staff:ADV-FUTURE:1", "payable", "月嫂付款", "陳月嫂",
        36000, 0, False, 1, "2026-12-15", staff_id=3, staff_union_no="U003",
    )
    cases = {
        "ADV-SETTLED": _staff_case_accounting("ADV-SETTLED", settled_item, scheme="advance"),
        "ADV-ROOT": _staff_case_accounting("ADV-ROOT", root_item, scheme="advance"),
        "ADV-FUTURE": _staff_case_accounting("ADV-FUTURE", future_item, scheme="advance"),
    }

    class _Source:
        def case_categories(self):
            return {c: "subsidy" for c in cases}

        def historical_markers(self):
            return ("ADV-ROOT",)

        def reporting_cases(self, _start, _end):
            return tuple(cases.keys())

        def prior_receivable_cases(self, _before):
            return ()

        def bank_facts(self, _start, _end):
            return ()

        def recognitions(self, _start, _end):
            return ()

    query = MonthlyAccountingQuery(
        _Source(),
        lambda c: cases[c],
        advance_route=lambda c: query_verified_unsplit_advance_bank(conn, c),
    )
    report = query.query("2026-12", "2026-12", "all", today=date(2026, 12, 20))
    row = report.rows[0]
    by_case = {item.case_no: item for item in row.items}
    assert by_case["ADV-SETTLED"].payout_account == "sinopac"
    assert by_case["ADV-SETTLED"].remaining_ntd == 0
    assert by_case["ADV-ROOT"].payout_account == "sinopac"
    assert by_case["ADV-ROOT"].remaining_ntd == 0
    assert by_case["ADV-FUTURE"].payout_account == "sinopac"
    assert by_case["ADV-FUTURE"].remaining_ntd == 36000
    # Only remaining_ntd is summed into sinopac_out_ntd (settled and root-closed add 0).
    assert row.sinopac_out_ntd == 36000
    assert row.taishin_out_ntd == 0


def test_unconfirmed_split_conflict_and_defensive_single_row_fallbacks() -> None:
    """Keep ambiguous cases unassigned while routing deterministic fallbacks safely."""
    def _item(case_no: str, *, portions: tuple = (), expected: int = 36000, actual: int = 0):
        return StaffAccountingItem(
            f"staff:{case_no}:1", "payable", "月嫂付款", "王月嫂",
            expected, actual, actual > 0, 1, "2026-12-15",
            settled=(actual >= expected),
            funding_portions=portions, staff_id=1, staff_union_no="U001",
        )

    def _payout(case_no: str, event: str, bank: str, amount: int) -> StaffAccountingTransaction:
        return StaffAccountingTransaction(
            f"staff-event:{event}:staff:{case_no}:1", f"staff:{case_no}:1", "2026-12-15",
            "payout", amount, bank, bank_amount_ntd=amount, payout_event_identity=f"staff-event:{event}",
        )

    cases = {
        "UNKNOWN": _staff_case_accounting("UNKNOWN", _item("UNKNOWN"), scheme="unknown", subsidy_ntd=12000),
        "SPLIT-UNSPLIT": _staff_case_accounting("SPLIT-UNSPLIT", _item("SPLIT-UNSPLIT"), scheme="split", subsidy_ntd=12000),
        "CONFLICT": _staff_case_accounting("CONFLICT", _item("CONFLICT"), scheme="advance", subsidy_ntd=12000, scheme_conflict=True),
        "BANK-PS": _staff_case_accounting(
            "BANK-PS", _item("BANK-PS", actual=36000), scheme="unknown", subsidy_ntd=12000,
            transactions=(_payout("BANK-PS", "b-ps", "sinopac", 36000),),
        ),
        "BANK-PT": _staff_case_accounting(
            "BANK-PT", _item("BANK-PT", actual=36000), scheme="unknown", subsidy_ntd=12000,
            transactions=(_payout("BANK-PT", "b-pt", "taishin", 36000),),
        ),
        "BANK-MIXED": _staff_case_accounting(
            "BANK-MIXED", _item("BANK-MIXED", actual=36000), scheme="unknown", subsidy_ntd=12000,
            transactions=(
                _payout("BANK-MIXED", "b-ps2", "sinopac", 24000),
                _payout("BANK-MIXED", "b-pt2", "taishin", 12000),
            ),
        ),
        "PORTION-FALLBACK-CLIENT": _staff_case_accounting(
            "PORTION-FALLBACK-CLIENT",
            _item(
                "PORTION-FALLBACK-CLIENT",
                # settled_ntd=None forces split projection to fall back to single row.
                portions=(StaffFundingPortion("client", 36000, date(2026, 12, 15), None, None),),
            ),
            scheme="unknown",
            subsidy_ntd=12000,
        ),
        "PORTION-FALLBACK-SUBSIDY": _staff_case_accounting(
            "PORTION-FALLBACK-SUBSIDY",
            _item(
                "PORTION-FALLBACK-SUBSIDY",
                portions=(StaffFundingPortion("subsidy", 36000, date(2026, 12, 15), None, None),),
            ),
            scheme="unknown",
            subsidy_ntd=36000,
        ),
        "FULL-SUBSIDY-SPLIT": _staff_case_accounting(
            "FULL-SUBSIDY-SPLIT", _item("FULL-SUBSIDY-SPLIT"), scheme="split", subsidy_ntd=36000, full_subsidy=True,
        ),
        "DIRECT-NO-FULL": _staff_case_accounting(
            "DIRECT-NO-FULL", _item("DIRECT-NO-FULL"), scheme="direct", subsidy_ntd=12000, full_subsidy=False,
        ),
    }

    class _Source:
        def case_categories(self):
            return {c: "subsidy" for c in cases}

        def historical_markers(self):
            return ()

        def reporting_cases(self, _start, _end):
            return tuple(cases.keys())

        def prior_receivable_cases(self, _before):
            return ()

        def bank_facts(self, _start, _end):
            return ()

        def recognitions(self, _start, _end):
            return ()

    query = MonthlyAccountingQuery(_Source(), lambda c: cases[c], advance_route=lambda _c: True)
    report = query.query("2026-12", "2026-12", "all", today=date(2026, 12, 20))
    accounts = {item.case_no: item.payout_account for item in report.rows[0].items}
    assert accounts == {
        "UNKNOWN": None,
        "SPLIT-UNSPLIT": None,
        "CONFLICT": None,
        "BANK-PS": "sinopac",
        "BANK-PT": "taishin",
        "BANK-MIXED": None,
        "PORTION-FALLBACK-CLIENT": "sinopac",
        "PORTION-FALLBACK-SUBSIDY": "taishin",
        "FULL-SUBSIDY-SPLIT": "taishin",
        "DIRECT-NO-FULL": "sinopac",
    }
