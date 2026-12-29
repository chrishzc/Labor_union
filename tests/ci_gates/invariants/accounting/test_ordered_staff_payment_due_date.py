"""Payroll §2.1: derive the root payment month from the bound ordered funding allocation."""
from datetime import date, timedelta
from decimal import Decimal

import pytest

from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from infrastructure.mysql import accounting_due_date, pricing_configuration_repository as pricing
from infrastructure.mysql import service_date_adjustment_repository as schedule
from infrastructure.mysql.staff_payable_refresh_writer import SettlementReviewRequired

_END = date(2027, 6, 30)
_CLIENT_DUE = date(2027, 7, 15)
_SUBSIDY_DUE = date(2027, 8, 15)
_CASE = "SYNTHETIC-DUE"
_SELF_PAY = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), HourlyRates(0, 350), HourlyRates(0, 320))
_SUBSIDY = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120), HourlyRates(300, 350), HourlyRates(300, 320))


def source(plans, *, formal=True, order_status=None):
    return {
        "case_no": _CASE, "status": order_status or ("服務中" if formal else "洽談中"),
        "client_identity_status": "補助市民", "service_days": sum(plan.service_days for plan in plans),
        "service_hours_per_day": plans[0].daily_hours, "floor_fee": 0,
        "pricing_override_event_id": 10, "work_hours": None,
    }


class Cursor:
    def __init__(self, formal, valid=True):
        self.formal = formal
        self.valid = valid
        self.rows = []

    def execute(self, sql, params):
        if "FROM scheduling_aggregates" in sql:
            self.rows = [{"effective_generation_id": 1, "generation_id": 1, "generation_status": "effective",
                          "generation_marker": 1, "formal_schedule_published": self.formal and self.valid,
                          "has_work_days": self.formal, "requires_formal_days": self.formal}]
            if not self.valid:
                self.rows[0]["generation_status"] = "superseded"
        elif "FROM case_staff_assignments" in sql:
            self.rows = [{"id": 1, "staff_id": 1}]
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


@pytest.fixture
def install_source(monkeypatch):
    def setup(plans, rows=(), *, corrupt=False, slices=None):
        monkeypatch.setattr(pricing, "load_case_ordered_service_plans", lambda *_a, **_k: plans)
        monkeypatch.setattr(pricing, "load_case_pricing", lambda *_a, **_k: _SUBSIDY)
        monkeypatch.setattr(pricing, "find_service_shortening_pricing_basis", lambda *_a, **_k: None)
        monkeypatch.setattr(schedule, "load_payroll_service_dates", lambda *_a, **_k: rows)
        from infrastructure.mysql import terms_financial_slices
        monkeypatch.setattr(terms_financial_slices, "load_current_financial_slices", lambda *_a, **_k: slices)

        def verify_ledger(*_a, **_k):
            if corrupt:
                raise schedule.HolidayServiceAttributionError("effective_day_to_receipt_chain")
            return {row["work_date"]: row.get("service_hours_override") or Decimal(8) for row in rows}

        monkeypatch.setattr(schedule, "load_ordered_effective_service_hours", verify_ledger)
    return setup


@pytest.mark.parametrize("formal", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_plan_is_not_fully_subsidized_even_below_the_case_cap(install_source, formal, reverse):
    plans = (ServicePricingPlan(1, Decimal(13), _SELF_PAY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    if reverse:
        plans = tuple(reversed(plans))
    rows = tuple({"assignment_id": 1, "work_date": _END - timedelta(days=4-i), "service_hours_override": None}
                 for i in range(5))
    install_source(plans, rows)
    assert accounting_due_date._formal_staff_date(Cursor(formal), source(plans, formal=formal), _END) == _CLIENT_DUE


@pytest.mark.parametrize("formal", [False, True])
def test_entirely_subsidized_or_daily_excess_follows_existing_funding_rule(install_source, formal):
    plans = (ServicePricingPlan(1, Decimal(4), _SUBSIDY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    rows = tuple({"assignment_id": 1, "work_date": _END - timedelta(days=4-i), "service_hours_override": None}
                 for i in range(5))
    install_source(plans, rows)
    assert accounting_due_date._formal_staff_date(Cursor(formal), source(plans, formal=formal), _END) == _SUBSIDY_DUE
    plans = (ServicePricingPlan(1, Decimal(9), _SUBSIDY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    install_source(plans, rows)
    assert accounting_due_date._formal_staff_date(Cursor(formal), source(plans, formal=formal), _END) == _CLIENT_DUE


def test_corrupt_segmented_receipt_is_not_silently_priced_from_scalar(install_source):
    plans = (ServicePricingPlan(1, Decimal(13), _SELF_PAY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    install_source(plans, corrupt=True)
    with pytest.raises(SettlementReviewRequired):
        accounting_due_date._formal_staff_date(Cursor(True), source(plans), _END)
    with pytest.raises(SettlementReviewRequired):
        accounting_due_date._formal_staff_date(Cursor(True, valid=False), source(plans), _END)


@pytest.mark.parametrize("refresh", [False, True])
def test_actual_date_sync_and_refresh_preserve_funding_and_protected_peer(install_source, monkeypatch, refresh):
    from infrastructure.mysql import open_staff_payable_refresh as payable_refresh, staff_payable_refresh_writer as writer
    from infrastructure.mysql.accounting_freeze import StaffDetailMutability, StaffInstallmentMutability, StaffObligationMutability

    plans = (ServicePricingPlan(1, Decimal(13), _SELF_PAY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    rows = tuple({"assignment_id": 1, "work_date": _END - timedelta(days=4-i), "service_hours_override": None}
                 for i in range(5))
    install_source(plans, rows)

    class SyncCursor(Cursor):
        def __init__(self, closed=False):
            super().__init__(True)
            self.closed = closed
            self.writes = []

        def execute(self, sql, params):
            if "SELECT o.case_no,o.status" in sql:
                self.rows = [{**source(plans), "effective_end_date": _END, "staff_payment_due_date": _SUBSIDY_DUE}]
            elif "FROM finance_case_accounting_markers" in sql:
                self.rows = [{}] if self.closed else []
            elif sql.startswith("UPDATE"):
                self.writes.append((sql, params))
            else:
                super().execute(sql, params)

    protected = StaffDetailMutability("payroll_detail_reconciled", 100)
    open_root = StaffDetailMutability()
    roots = tuple({
        "obligation_identity": name, "due_date": _SUBSIDY_DUE, "funding_not_held": True,
        "projected_status": "payable", "effective_total": 100,
        "obligation_amount_ntd": 100, "balance_ntd": 100,
    } for name in ("mutable", "paid"))
    mutability = StaffObligationMutability(False, {"mutable": open_root, "paid": protected}, {
        name: (StaffInstallmentMutability("client", 60, _SUBSIDY_DUE, decision),
               StaffInstallmentMutability("subsidy", 40, _SUBSIDY_DUE, decision))
        for name, decision in (("mutable", open_root), ("paid", protected))
    }, {})
    monkeypatch.setattr(writer, "lock_staff_payable_refresh_roots", lambda *_: (roots, mutability))
    monkeypatch.setattr(payable_refresh, "lock_staff_payable_refresh_roots", lambda *_: (roots, mutability))
    cursor = SyncCursor()
    changed = accounting_due_date.sync_unpaid_case_due_dates(
        cursor, _CASE, include_refunds=False, refresh_payable_projections=refresh,
    )
    assert (changed.orders, changed.staff_obligations, changed.installments) == (1, 1, 1)
    assert [params for _, params in cursor.writes] == [
        (_CLIENT_DUE, "mutable"), (60, _CLIENT_DUE, "mutable", "client"), (_CLIENT_DUE, _CASE),
    ]
    closed = SyncCursor(closed=True)
    assert accounting_due_date.sync_unpaid_case_due_dates(
        closed, _CASE, include_refunds=False, refresh_payable_projections=refresh,
    ) == accounting_due_date.DueDateChanges()
    assert closed.writes == []


def test_actual_ap_preflight_month_uses_same_inference(install_source, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from infrastructure.mysql import accounting_workspace_repository

    plans = (ServicePricingPlan(1, Decimal(13), _SELF_PAY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    rows = tuple({"assignment_id": 1, "work_date": _END - timedelta(days=4-i), "service_hours_override": None}
                 for i in range(5))
    install_source(plans, rows)

    class ExportConnection(Cursor):
        def cursor(self):
            return nullcontext(self)

        def execute(self, sql, params):
            if "WITH candidates AS" in sql:
                self.rows = [{
                    **source(plans), "order_status": "服務中", "effective_total": 100,
                    "identity_status": "補助市民", "end_date": _END, "staff_payment_due_date": None,
                    "obligation_due": None, "obligation_identity": "synthetic-staff-due",
                    "projection_status": None, "obligation_amount_ntd": None, "balance_ntd": None,
                    "net_paid_ntd": None, "has_payment": False, "funding_not_held": True,
                    "frozen_obligation": False, "scheme": None, "scheme_version": None,
                    "formal_schedule_published": True, "work_hours": 65,
                }]
            elif "FROM staff_obligation_installments" in sql or "FROM staff_obligations s" in sql or "FROM client_obligations " in sql:
                self.rows = []
            else:
                super().execute(sql, params)

    monkeypatch.setattr(accounting_workspace_repository, "build_accounting_workspace",
                        lambda *_a, **_k: SimpleNamespace(query=lambda _case: None))
    from infrastructure.mysql.accounts_payable_preflight_repository import load_export_preflight
    assert load_export_preflight(ExportConnection(True), _CLIENT_DUE).needs_refresh_count == 1
    assert load_export_preflight(ExportConnection(True), _SUBSIDY_DUE).needs_refresh_count == 0
    install_source(plans, rows, corrupt=True)
    result = load_export_preflight(ExportConnection(True), _CLIENT_DUE)
    assert result.needs_refresh_count == 0
    assert [row.case_no for row in result.blocked_settlement_cases] == [_CASE]


def test_formal_duration_override_uses_actual_financial_day_not_planned_hours(install_source):
    plans = (ServicePricingPlan(1, Decimal(9), _SUBSIDY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    rows = tuple({"assignment_id": 1, "work_date": _END - timedelta(days=4-i),
                  "service_hours_override": 8 if i == 0 else None} for i in range(5))
    install_source(plans, rows)
    assert accounting_due_date._formal_staff_date(Cursor(True), source(plans), _END) == _SUBSIDY_DUE
    assert accounting_due_date._formal_staff_date(Cursor(False), source(plans, formal=False), _END) == _CLIENT_DUE


def test_legacy_single_plan_does_not_infer_new_ordered_behavior(install_source):
    plans = (ServicePricingPlan(5, Decimal(8), _SUBSIDY),)
    install_source(())
    order = {**source(plans), "pricing_override_event_id": None}
    assert accounting_due_date._formal_staff_date(object(), order, _END) == _SUBSIDY_DUE



def test_pre_service_empty_generation_receipt_is_not_formal_financial_service(install_source):
    plans = (ServicePricingPlan(1, Decimal(13), _SELF_PAY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    install_source(plans)

    class EmptyGeneration(Cursor):
        def __init__(self, missing_published_days=False):
            super().__init__(True)
            self.missing_published_days = missing_published_days

        def execute(self, sql, params):
            super().execute(sql, params)
            if "FROM scheduling_aggregates" in sql:
                assert "JSON_TYPE(JSON_EXTRACT(receipt.result_snapshot,'$.assignment_ids'))='OBJECT'" in sql
                assert "JSON_LENGTH(JSON_EXTRACT(receipt.result_snapshot,'$.assignment_ids'))=0" in sql
                self.rows[0].update(has_work_days=False, requires_formal_days=self.missing_published_days)

    planned = source(plans, formal=False)
    assert accounting_due_date._formal_staff_date(EmptyGeneration(), planned, _END) == _CLIENT_DUE
    with pytest.raises(SettlementReviewRequired):
        accounting_due_date._formal_staff_date(EmptyGeneration(True), planned, _END)


@pytest.mark.parametrize("daily_cap,expected", [(8, _SUBSIDY_DUE), (4, _CLIENT_DUE)])
def test_verified_split_funding_date_uses_original_cap(install_source, monkeypatch, daily_cap, expected):
    from dataclasses import replace
    from domains.orders.financial_service_slices import FinancialServiceSlice
    entitlement = replace(_SUBSIDY, daily_subsidy_hours=Decimal(daily_cap))
    plans = (ServicePricingPlan(1, Decimal(8), entitlement),)
    slices = tuple(FinancialServiceSlice("assignment:1", _END, Decimal(8), Decimal(offset),
        Decimal(4), _END + timedelta(days=index), 1 + index,
        f"assignment:{1 + index}", 1 + index, False, 1)
        for index, offset in enumerate((0, 4)))
    install_source(plans, slices=slices)
    monkeypatch.setattr(pricing, "load_case_pricing", lambda *_a, **_k: entitlement)
    def invalid_legacy(*_a, **_k):
        raise AssertionError("verified ledger must not use legacy physical dates")
    monkeypatch.setattr(schedule, "load_ordered_effective_service_hours", invalid_legacy)
    monkeypatch.setattr(schedule, "load_payroll_service_dates", invalid_legacy)
    # Actual completion date unchanged for this test; original 8h cap determines
    # whether funding uses customer or government month after split+handover.
    assert accounting_due_date._formal_staff_date(Cursor(True), source(plans), _END) == expected
