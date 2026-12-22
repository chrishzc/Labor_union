"""Payable preflight compares staff obligations with the staff pricing total."""

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from domains.payroll.calculation import AssignmentRateSnapshot, OfficialAssignmentServiceFacts, PayrollPolicyKind, PayrollTerms
from infrastructure.mysql import accounting_workspace_repository, full_subsidy_client_cash
from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
from shared_kernel.money import MoneyNTD
from subsystems.payroll.rebuild_workflow import PayrollRebuildFacts
from infrastructure.mysql.accounts_payable_preflight_repository import load_export_preflight
from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms
from subsystems.finance_import.accounting_workspace import AccountingWorkspace
from subsystems.staff_payables.accounts_payable_export import staff_total_drift_preflight_blocker
from subsystems.staff_payables.case_accounting_query import StaffAccountingItem


@pytest.mark.parametrize(
    ("case_total", "staff_total", "obligations", "blocked"),
    [
        (28_000, 25_600, 25_600, False),
        (28_000, 25_600, 24_000, True),
        (26_000, 26_000, 52_000, True),
        (28_000, None, 28_000, False),
        (28_000, None, 25_600, True),
        (28_000, 0, 0, False),
        (None, 25_600, 24_000, True),
    ],
    ids=["normal-price-spread", "noncitizen-drift", "citizen-shortened",
         "legacy-fallback-match", "legacy-fallback-drift", "zero-is-not-missing",
         "staff-total-without-client-total"],
)
def test_shared_staff_total_drift_guard(case_total, staff_total, obligations, blocked):
    reason = staff_total_drift_preflight_blocker(
        order_status="訂單完成",
        scheme_conflict=False,
        scheme_case_total_ntd=case_total,
        expected_staff_total_ntd=staff_total,
        staff_obligations_total_ntd=obligations,
    )
    assert (reason is not None) is blocked
    if blocked:
        expected = staff_total if staff_total is not None else case_total
        assert f"NT$ {expected:,}" in reason
        assert f"NT$ {obligations:,}" in reason


@pytest.mark.parametrize(
    ("case_total", "staff_total", "obligations", "identity", "scheme", "blocked", "real_projection"),
    [
        (28_000, 25_600, 25_600, "非市民", None, False, False),
        (28_000, 25_600, 24_000, "非市民", None, True, False),
        (26_000, 26_000, 52_000, "一般市民", "advance", True, False),
        (26_000, None, 52_000, "一般市民", "advance", True, False),
        (28_000, 25_600, 25_600, "非市民", None, False, True),
        (28_000, 25_600, 24_000, "非市民", None, True, True),
        (26_000, 26_000, 52_000, "一般市民", "advance", True, True),
        (22_800, 22_800, 24_000, "一般市民", "advance", True, True),
        (22_800, 22_800, 22_800, "一般市民", "advance", False, True),
    ],
    ids=["normal-price-spread", "noncitizen-drift", "citizen-shortened", "legacy-fallback",
         "actual-accounting-normal", "actual-accounting-noncitizen-drift", "actual-accounting-citizen-drift",
         "actual-accounting-citizen-daily-hours-drift", "actual-accounting-citizen-daily-hours-match"],
)
def test_export_preflight_uses_independent_staff_pricing_not_booked_accounting_workspace(
    monkeypatch, case_total, staff_total, obligations, identity, scheme, blocked, real_projection,
):
    target = date(2026, 12, 15)
    case_no = "SYNTHETIC-STAFF-DRIFT"
    row = {
        "case_no": case_no, "identity_status": identity, "order_status": "訂單完成",
        "obligation_identity": "synthetic-staff", "scheme": scheme,
        "scheme_version": 1, "effective_total": obligations,
        "obligation_amount_ntd": obligations, "projection_status": "payable",
        "net_paid_ntd": 0, "has_payment": False, "funding_not_held": True,
        "end_date": None, "staff_payment_due_date": target, "obligation_due": target,
        "frozen_obligation": False,
    }

    class Connection:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=()):
            if "WITH candidates AS" in sql:
                self.rows = [row]
            elif "FROM staff_obligation_installments" in sql:
                self.rows = []
            elif "FROM staff_obligations s" in sql:
                assert params == (case_no,)
                self.rows = [{"case_no": case_no, "staff_total_ntd": obligations}]
            elif ("WHERE c.obligation_type='subsidy_return'" in sql
                  or "c.obligation_type IN ('deposit','first','second')" in sql
                  or "SELECT DISTINCT a.case_no" in sql):
                self.rows = []
            else:
                pytest.fail(f"Unexpected preflight query: {sql}")

        def fetchall(self):
            return self.rows

    case = SimpleNamespace(
        scheme=scheme, scheme_conflict=False, full_subsidy=False, subsidy_plan=None,
        scheme_case_total_ntd=case_total, staff_receivable_ntd=staff_total, subsidy_ntd=0,
    )
    reads = []

    def query(key):
        reads.append(key)
        assert key == case_no
        if real_projection:
            state = SimpleNamespace(case_client=lambda _: "Synthetic", dismissed=lambda *_a, **_kw: {})
            workspace = AccountingWorkspace(
                state, lambda *_a, **_kw: ((), ()),
                lambda *_a, **_kw: ((StaffAccountingItem(
                    "synthetic-staff", "payable", "pay", "Synthetic",
                    obligations, 0, False, "1", None,
                ),), ()),
                case_total=lambda _: case_total, subsidy=lambda _: 0,
                payment_terms=lambda _: ClientCasePaymentTerms(),
            )
            return workspace.query(key)
        return case

    monkeypatch.setattr(
        accounting_workspace_repository, "build_accounting_workspace",
        lambda *_a, **_kw: SimpleNamespace(query=query),
    )
    monkeypatch.setattr(full_subsidy_client_cash, "load_full_subsidy_client_cash", lambda *_a: {})
    def load_pricing(self, key, *, for_update):
        assert key == case_no and for_update is False
        if staff_total is None:
            raise ValueError("payroll_case_account_missing")
        citizen = identity != "非市民"
        dates = tuple(date(2026, 11, 1) + timedelta(days=i) for i in range(10))
        if staff_total == 22_800:
            from infrastructure.mysql import payroll_rebuild_repository as payroll_repo
            from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
            from subsystems.scheduling.holiday_calendar_query import HolidayCalendarFacts

            class ScheduleCursor:
                connection = object()
                def execute(self, sql, params):
                    if "service_hours_override IS NULL" in sql:
                        self.rows = [{"assignment_id": 1, "work_date": d} for d in dates[1:]]
                    elif "scheduling_rebuild_lineage" in sql:
                        self.rows = []
                    elif "FROM staff_schedule" in sql:
                        self.rows = [
                            {"assignment_id": 1, "staff_id": 1, "work_date": d,
                             **({"service_hours_override": 4 if i == 0 else None}
                                if "service_hours_override" in sql else {})}
                            for i, d in enumerate(dates)
                        ]
                    else:
                        pytest.fail(f"Unexpected schedule query: {sql}")
                def fetchall(self):
                    return self.rows

            monkeypatch.setattr("infrastructure.mysql.order_terms_read_model.is_holiday_pricing_excluded",
                                lambda *_a, **_kw: False)
            monkeypatch.setattr(MySqlSchedulingHolidayQuery, "query",
                                lambda *_a, **_kw: HolidayCalendarFacts("fixture", "empty", ()))
            assignments = ({"id": 1, "staff_id": 1},)
            root = {"case_no": case_no, "effective_generation_id": 1,
                    "service_days": 10, "service_hours_per_day": 8}
            schedules = payroll_repo._load_schedules(
                ScheduleCursor(), root, assignments, False,
                **({"include_service_hours": True} if getattr(self, "_preflight_service_hours", False) else {}),
            )
            service = payroll_repo._service_facts(assignments, payroll_repo._schedule_index(assignments, schedules))
            return PayrollRebuildFacts(
                key, 1, service,
                (AssignmentRateSnapshot("assignment:1", "synthetic-price-v1",
                                        PayrollPolicyKind.CITIZEN, MoneyNTD(300)),),
                PayrollTerms(10, Decimal(8), MoneyNTD(0)), (), (), target,
            )
        return PayrollRebuildFacts(
            key, 1,
            (OfficialAssignmentServiceFacts("assignment-1", 1, tuple(
                date(2026, 11, 1) + timedelta(days=i) for i in range(10)
            )),),
            (AssignmentRateSnapshot("assignment-1", "synthetic-price-v1",
                 PayrollPolicyKind.CITIZEN if citizen else PayrollPolicyKind.NON_CITIZEN,
                 MoneyNTD(300 if citizen else 320)),),
            PayrollTerms(20 if citizen else 10, Decimal(8), MoneyNTD(4000 if citizen else 0)),
            (), (), target,
        )

    monkeypatch.setattr(MySqlPayrollRebuildRepository, "load", load_pricing)
    actual = load_export_preflight(Connection(), target)

    assert reads
    assert not actual.unselected_scheme_cases
    assert actual.needs_refresh_count == 0
    if blocked:
        assert len(actual.blocked_settlement_cases) == 1
        entry = actual.blocked_settlement_cases[0]
        assert entry.case_no == case_no
        expected = staff_total if staff_total is not None else case_total
        assert f"NT$ {expected:,}" in entry.reason
        assert f"NT$ {obligations:,}" in entry.reason
    else:
        assert actual.blocked_settlement_cases == ()


@pytest.mark.parametrize("obligations,blocked", [(25_600, False), (24_000, True)])
def test_historical_legacy_pricing_without_formal_generation(monkeypatch, obligations, blocked):
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql import pricing_configuration_repository
    from infrastructure.mysql.accounts_payable_preflight_repository import _expected_staff_service_pay_total
    from subsystems.client_finance.pricing_configuration import CasePricingFacts, HistoricalPricingPerson

    case_no = "SYNTHETIC-HISTORICAL"
    terms = CasePricingTerms(
        "非市民", IdentityRule.NON_CITIZEN, Decimal(0),
        HourlyRates(0, 350), HourlyRates(0, 320),
    )
    person = HistoricalPricingPerson(
        "historical-1", 1, "Synthetic", Decimal(80), 10,
        rate_snapshot=AssignmentRateSnapshot(
            "historical-1", "synthetic-legacy", PayrollPolicyKind.NON_CITIZEN, MoneyNTD(320),
        ),
    )
    facts = CasePricingFacts(
        case_no, 1, (), terms, "legacy", (), 0, historical_service_hours=Decimal(80),
        formal_staff_amount=obligations, historical_people=(person,), historical=True,
    )

    def unavailable(self, key, *, for_update):
        raise ValueError("payroll_scheduling_aggregate_missing")

    def load_history(connection, key, *, readback):
        assert key == case_no and not readback
        return facts

    monkeypatch.setattr(MySqlPayrollRebuildRepository, "load", unavailable)
    monkeypatch.setattr(pricing_configuration_repository, "load_historical_pricing_facts", load_history)
    expected = _expected_staff_service_pay_total(object(), case_no, "歷史訂單－服務完成")
    assert expected == 25_600
    reason = staff_total_drift_preflight_blocker(
        order_status="歷史訂單－服務完成", scheme_conflict=False, scheme_case_total_ntd=28_000,
        expected_staff_total_ntd=expected, staff_obligations_total_ntd=obligations,
    )
    assert (reason is not None) is blocked
