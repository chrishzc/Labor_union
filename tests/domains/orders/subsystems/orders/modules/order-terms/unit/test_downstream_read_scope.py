"""Issue #336: preassignment Terms reads only the downstream integrity boundary."""

from dataclasses import replace
from datetime import date, time
from types import SimpleNamespace

import pytest

from infrastructure.mysql import order_terms_read_model
from infrastructure.mysql import pricing_configuration_repository
from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
from domains.orders.terms import OrderAggregateFacts, OrderTerms, ServiceTimeTerms
from shared_kernel.clock import SystemBusinessClock
from shared_kernel.money import MoneyNTD
from subsystems.orders.terms_workflow import OrderTermsWorkflow


def test_preassignment_terms_reader_omits_full_finance_and_payroll(monkeypatch):
    calls = []
    lifecycle = object()

    monkeypatch.setattr(order_terms_read_model, "_select_generation", lambda *_: None)
    monkeypatch.setattr(order_terms_read_model, "_select_assignments", lambda *_: ())
    monkeypatch.setattr(order_terms_read_model, "_select_schedules", lambda *_: ())
    monkeypatch.setattr(
        order_terms_read_model,
        "_select_confirmed_service_dates",
        lambda *_: (None, ()),
    )
    monkeypatch.setattr(
        order_terms_read_model,
        "_validate_preassignment_downstream_state",
        lambda *_, **_kwargs: calls.append("downstream_integrity"),
    )
    monkeypatch.setattr(order_terms_read_model, "_load_lifecycle", lambda *_: lifecycle)
    monkeypatch.setattr(
        order_terms_read_model,
        "_load_client_finance",
        lambda *_: (_ for _ in ()).throw(AssertionError("full Client Finance read")),
    )
    monkeypatch.setattr(
        order_terms_read_model,
        "_load_payroll",
        lambda *_: (_ for _ in ()).throw(AssertionError("full Payroll read")),
    )
    monkeypatch.setattr(
        order_terms_read_model,
        "_facts_from_rows",
        lambda *values: values,
    )

    result = order_terms_read_model._assemble_facts(
        object(),
        {"case_no": "CASE-336"},
        {"aggregate_version": 0},
        lock=False,
        omit_preassignment_downstream=True,
    )

    assert calls == ["downstream_integrity"]
    assert result[5] is None
    assert result[6] is None
    assert result[7] is lifecycle


@pytest.mark.parametrize("lock", [False, True])
@pytest.mark.parametrize("allow,finance_present,staff_obligation,expected_error", [
    (False, True, False, "preassignment_client_finance_obligation_conflict"),
    (True, False, False, "preassignment_client_finance_obligation_conflict"),
    (True, True, True, "preassignment_payroll_obligation_conflict"),
    (True, True, False, None),
])
def test_existing_client_obligations_are_readable_only_for_scoped_payment_recalculation(
    lock, allow, finance_present, staff_obligation, expected_error,
):
    presence = {
        "client_finance_accounts": finance_present,
        "client_payment_terms": finance_present,
        "client_obligations": True,
        "payroll_case_accounts": True,
        "case_payroll_rate_policy_snapshots": True,
        "staff_obligations": staff_obligation,
    }
    class Cursor:
        def execute(self, sql, parameters):
            assert sql.startswith("SELECT ")
            assert ("FOR UPDATE" in sql) is lock
            assert parameters == ("CASE-EXISTING",)
            self.exists = presence[next(table for table in presence if f"FROM {table} " in sql)]
        def fetchone(self):
            return {} if self.exists else None
    if expected_error:
        with pytest.raises(ValueError, match=expected_error):
            order_terms_read_model._validate_preassignment_downstream_state(
                Cursor(), "CASE-EXISTING", lock, allow_client_obligations=allow,
            )
    else:
        assert order_terms_read_model._validate_preassignment_downstream_state(
            Cursor(), "CASE-EXISTING", lock, allow_client_obligations=allow,
        ) is True


@pytest.mark.parametrize('override_active', [False, True])
def test_assigned_terms_reader_keeps_full_downstream_facts(monkeypatch, override_active):
    finance = SimpleNamespace(deposit_gate_override_active=override_active)
    payroll = object()
    lifecycle = OrderLifecycleRootFacts(
        'CASE-336', OrderLifecycleStatus.ESTABLISHED, True, None, False, False, False,
    )

    monkeypatch.setattr(order_terms_read_model, "_select_generation", lambda *_: object())
    monkeypatch.setattr(order_terms_read_model, "_select_assignments", lambda *_: ({"id": 1},))
    monkeypatch.setattr(order_terms_read_model, "_select_schedules", lambda *_: ())
    monkeypatch.setattr(
        order_terms_read_model,
        "_select_confirmed_service_dates",
        lambda *_: (None, ()),
    )
    monkeypatch.setattr(order_terms_read_model, "_load_client_finance", lambda *_: finance)
    monkeypatch.setattr(order_terms_read_model, "_load_payroll", lambda *_: payroll)
    monkeypatch.setattr(order_terms_read_model, "_load_lifecycle", lambda *_: lifecycle)
    monkeypatch.setattr(order_terms_read_model, "_facts_from_rows", lambda *values: values)

    result = order_terms_read_model._assemble_facts(
        object(),
        {"case_no": "CASE-336"},
        {"aggregate_version": 1},
        lock=False,
        omit_preassignment_downstream=True,
    )

    assert result[5] is finance
    assert result[6] is payroll
    assert result[7].deposit_gate_override_active is override_active
    assert result[7].current_status is lifecycle.current_status


@pytest.mark.parametrize(
    "formal_dates,change,blocked",
    [
        (True, {"service_time": ServiceTimeTerms(time(10), time(18), 0)}, True),
        (True, {"service_hours_per_day": 7.5}, True),
        (True, {"floor_fee": MoneyNTD(100)}, False),
        (False, {"service_time": ServiceTimeTerms(time(10), time(18), 0)}, False),
        (False, {"service_hours_per_day": 7.5}, False),
    ],
)
def test_historical_terms_protect_formal_workdays_from_clock_and_hours_changes(monkeypatch, formal_dates, change, blocked):
    case_no = "HISTORICAL-FORMAL-SCHEDULE"
    work_date = date(2026, 10, 1)
    status = OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED
    current = OrderTerms(work_date, 1, 8, MoneyNTD(0), ServiceTimeTerms(time(9), time(17), 0))
    order = OrderAggregateFacts(case_no, 1, current, True, "一般市民", True, True)
    lifecycle = OrderLifecycleRootFacts(case_no, status, True, work_date, True, False, True)
    order_row = {"case_no": case_no, "status": status.value, "actual_start_date": work_date,
                 "end_date": work_date, "actual_end_date": work_date}
    schedule_rows = ({"assignment_id": 1, "work_date": work_date, "is_work_day": True},) if formal_dates else ()
    monkeypatch.setattr(order_terms_read_model, "_order_facts", lambda *_: order)
    monkeypatch.setattr(order_terms_read_model, "_select_generation", lambda *_: {"generation_number": 1})
    monkeypatch.setattr(order_terms_read_model, "_select_schedules", lambda *_: schedule_rows)
    monkeypatch.setattr(order_terms_read_model, "_load_lifecycle", lambda *_: lifecycle)
    monkeypatch.setattr(order_terms_read_model, "_registry_terms_facts", lambda *_, **__: SimpleNamespace(
        client_finance_version=None, payroll_version=None,
    ))
    monkeypatch.setattr(pricing_configuration_repository, "historical_terms_accounting_plan", lambda *_, **__: None)

    class Cursor:
        def execute(self, sql):
            assert "information_schema.columns" in sql

        def fetchone(self):
            return {"COLUMN_TYPE": "enum('歷史訂單－服務完成','歷史訂單－帳務完成')"}

    class Repository:
        def load_for_preview(self, case_no, *, proposed_terms):
            assert case_no == order.case_no
            return order_terms_read_model._assemble_facts(
                Cursor(), order_row, {"aggregate_version": 1}, lock=False,
                omit_preassignment_downstream=True, proposed_terms=proposed_terms,
            )

    workflow = OrderTermsWorkflow(Repository(), None, SystemBusinessClock())
    proposed = replace(current, **change)
    if blocked:
        with pytest.raises(ValueError, match="^historical_terms_scheduling_change_conflict$"):
            workflow.preview(case_no, proposed)
    else:
        preview = workflow.preview(case_no, proposed)
        assert preview.after == proposed
        assert preview.scheduling_replacement_required is False
