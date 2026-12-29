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
    monkeypatch.setattr(order_terms_read_model, "_is_accounting_frozen", lambda *_: False)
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


@pytest.mark.parametrize("accounting_frozen, allowed, staff_protected, before_completion", [
    (False, None, False, False),
    (True, False, False, False),
    (False, False, False, False),  # root/manual/unsafe history independent of ordinary freeze
    (True, True, False, False),
    (True, True, True, False),
    (True, True, False, True),
])
@pytest.mark.parametrize("new_days,new_hours", [(6,8), (13,8), (11,9)])
def test_assigned_early_completion_preserves_protected_and_recalculates_mutable(
    accounting_frozen, allowed, staff_protected, before_completion, new_days, new_hours,
):
    from datetime import datetime, timedelta
    from domains.client_finance.obligation_planning import (
        ClientFinanceTermsSourceFacts,
        ClientPaymentTerms,
        ExistingClientStageObligation,
    )
    from domains.client_finance.reconciliation import PaymentStage
    from domains.payroll.calculation import PayrollPolicyKind
    from domains.scheduling.generation import (
        EffectiveAssignmentSegment,
        SchedulingGenerationFacts,
    )
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.orders.terms_workflow import OrderTermsApplyRequest, TermsWorkflowFacts
    from subsystems.payroll.terms_impact import (
        CasePayrollPolicyTerms,
        ExistingStaffObligationTermsFact,
        PayrollTermsSourceFacts,
        SourceAssignmentPayrollTerms,
        StaffObligationDirection,
        StaffObligationKind,
    )

    case_no = "CASE-FREEZE-UNIT"
    start = date(2026, 10, 1)
    original_dates = tuple(start + timedelta(days=i) for i in range(11))
    shortened_dates = tuple(start + timedelta(days=i) for i in range(new_days))
    current = OrderTerms(start, 11, 8, MoneyNTD(0), ServiceTimeTerms(time(9), time(17), 0))
    proposed = replace(current, service_days=new_days, service_hours_per_day=new_hours,
                       service_time=ServiceTimeTerms(time(9), time(9+new_hours), 0))
    facts = TermsWorkflowFacts(
        order=OrderAggregateFacts(case_no, 2, current, False, "一般市民"),
        scheduling=SchedulingGenerationFacts(
            case_no, 3, 1,
            (EffectiveAssignmentSegment(1, 7, 1, 11, start, original_dates[-1], original_dates),),
            service_started=True,
        ),
        planned_service_dates=original_dates,
        planned_end_date=original_dates[-1],
        client_finance=ClientFinanceTermsSourceFacts(
            case_no, 4,
            ClientPaymentTerms(5, MoneyNTD(300), date(2026, 9, 25), start, None),
            (),
            (
                ExistingClientStageObligation(
                    "client-dep", PaymentStage.DEPOSIT, MoneyNTD(12000), MoneyNTD(12000),
                    date(2026, 9, 25), True, MoneyNTD(12000),
                ),
                ExistingClientStageObligation(
                    "client-first", PaymentStage.FIRST, MoneyNTD(14400), MoneyNTD(0),
                    start, False, MoneyNTD(0),
                ),
            ),
            effective_start_date=start,
        ),
        payroll=PayrollTermsSourceFacts(
            case_no, 5,
            (SourceAssignmentPayrollTerms(1, 7, "p1", PayrollPolicyKind.CITIZEN, hourly_rate=MoneyNTD(300)),),
            (ExistingStaffObligationTermsFact(
                "staff-ob", 1, 7, StaffObligationKind.SERVICE_PAY,
                StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(26400), MoneyNTD(26400),
                MoneyNTD(0), False, date(2026, 11, 15),
            ),),
            date(2026, 11, 15),
            CasePayrollPolicyTerms("p1", PayrollPolicyKind.CITIZEN, MoneyNTD(300)),
        ),
        lifecycle=OrderLifecycleRootFacts(
            case_no, OrderLifecycleStatus.IN_SERVICE, True, start, True, False, False,
        ),
        confirmed_service_date_version=1,
        confirmed_service_dates=original_dates,
        accounting_frozen=accounting_frozen,
        early_end_reconciliation_allowed=allowed,
        protected_payroll_obligation_ids=frozenset({"staff-ob"}) if staff_protected else frozenset(),
    )

    calls: list[str] = []

    class FakeUow:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def commit(self): calls.append("commit")

    class FakeRepo:
        def load_for_preview(self, *_args, **_kwargs): return facts
        def preflight_impacted_staff_ids(self, _case_no): return (7,)
        def claim_command(self, *_args): return SimpleNamespace(value="created")
        def find_receipt(self, *_args, **_kwargs): return None
        def load_for_apply(self, *_args, **_kwargs): return facts
        def append_terms_event(self, *_args):
            calls.append("terms_event")
            return 10
        def replace_scheduling_generation(self, command):
            calls.append("scheduling")
            # Early-end recalculation must preserve source rate provenance
            # independently from the effective tiered amount calculation.
            assert command.carry_existing_payroll_rates is (allowed is not None)
            return SimpleNamespace(scheduling_receipt_id=20, assignment_resolution=object())
        def persist_client_finance_impact(self, command):
            calls.append("client_finance")
            if allowed is True:
                assert command.defer_refund_until_completion is before_completion
                assert command.completion_correction_end_date == (None if before_completion else shortened_dates[-1])
                assert command.projected_recalculation_end_date == (shortened_dates[-1] if new_days >= 11 else None)
        def persist_payroll_impact(self, command):
            calls.append("payroll")
            if allowed is True:
                assert command.early_end_unpaid_only
        def persist_lifecycle_impact(self, cmd):
            calls.append(f"lifecycle:{cmd.candidate.actual_end_date.isoformat()}")
            return 30
        def update_order_terms(self, cmd):
            calls.append(f"order:{cmd.terms.service_days}:{cmd.actual_end_date.isoformat()}")
        def replace_confirmed_service_dates(self, *_args, **_kwargs):
            calls.append("confirmed_dates")
        def save_receipt(self, command):
            calls.append("save_receipt")
            assert command.early_end_accounting_reconciled is (allowed is True and new_days < 11)
            assert command.started_service_accounting_reconciled is (allowed is True and new_days >= 11)
            if command.started_service_accounting_reconciled:
                assert command.started_service_refund_deferred is before_completion

    workflow = OrderTermsWorkflow(
        FakeRepo(), FakeUow, FixedBusinessClock(datetime(2026, 10, new_days if before_completion else new_days+1, 12, tzinfo=TAIPEI_TIME_ZONE)),
    )
    replacement = dict(
        replacement_service_dates=shortened_dates,
        replacement_allocations=((1, new_days),),
        replacement_assignment_dates=((1, shortened_dates),),
        allow_started_service_change=True,
    )
    preview = workflow.preview(case_no, proposed, **replacement)
    if allowed is False:
        assert preview.client_finance_impact is None
        assert preview.payroll_impact is None
        assert preview.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
    else:
        assert preview.client_finance_impact is not None
        assert preview.payroll_impact is not None
        if allowed is True:
            assert preview.early_end_accounting_reconciled is (new_days < 11)
            assert preview.started_service_accounting_reconciled
            assert sum(stage.amount.amount for stage in preview.client_finance_impact.stage_plans) == new_days*new_hours*300
            assert not preview.payroll_impact.actions if staff_protected else preview.payroll_impact.actions
            if staff_protected:
                assert preview.payroll_impact.early_end_protected_assignment_keys
        else:
            assert preview.accounting_freeze_reminder is None

    receipt = workflow.apply(OrderTermsApplyRequest(
        case_no, proposed, ExpectedVersion(2), ExpectedVersion(3), ExpectedVersion(4), ExpectedVersion(5),
        preview.fingerprint, IdempotencyKey("freeze-unit-test"), ActorContext("tester"),
        "縮短服務天數", CorrelationId("freeze-unit-corr"), **replacement,
    ))
    if allowed is False:
        assert receipt.client_finance_version == 4
        assert receipt.payroll_version == 5
        assert receipt.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
        assert "client_finance" not in calls
        assert "payroll" not in calls
        assert "scheduling" in calls
        assert f"order:{new_days}:{shortened_dates[-1].isoformat()}" in calls
    else:
        assert "client_finance" in calls
        assert "payroll" in calls
        if allowed is True:
            assert calls.index("confirmed_dates") < calls.index("client_finance")
            assert calls.index("client_finance") < calls.index("payroll")
        else:
            assert receipt.accounting_freeze_reminder is None


@pytest.mark.parametrize("holiday,override,changed", [(False,False,False),(True,False,True),(False,True,True)])
def test_started_shift_change_only_reconciles_when_payment_inputs_change(holiday, override, changed):
    from domains.scheduling.generation import AssignmentCandidate, EffectiveAssignmentSegment
    from subsystems.orders.terms_workflow import _started_service_volume_changed
    from datetime import timedelta

    start = date(2026, 10, 1)
    end = start + timedelta(days=1)
    moved = end + timedelta(days=1)
    terms = OrderTerms(start, 2, 8, MoneyNTD(0), ServiceTimeTerms(time(9), time(17), 0))
    holidays = (moved,) if holiday else ()
    facts = SimpleNamespace(order=SimpleNamespace(terms=terms),
        scheduling=SimpleNamespace(segments=(EffectiveAssignmentSegment(1,7,1,2,start,end,(start,end)),)),
        planned_service_dates=(start,end),
        client_finance=SimpleNamespace(double_pay_dates=holidays),
        payroll=SimpleNamespace(double_pay_dates=holidays))
    assignment = AssignmentCandidate("candidate",1,7,1,start,moved,(start,moved),16,
                                     service_hours_overrides=((moved,4),) if override else ())
    assert _started_service_volume_changed(facts,terms,SimpleNamespace(assignments=(assignment,))) is changed


def test_ordered_quota_switch_is_service_volume_change_and_requires_started_unlock():
    from domains.orders.service_day_quota import ServiceDayQuota
    from subsystems.orders.terms_workflow import (
        _started_service_volume_changed, _validate_started_service_change,
    )

    start = date(2027, 5, 26)
    terms = OrderTerms(start, 2, 24, MoneyNTD(0), ServiceTimeTerms(time(8), time(8), 1),
                       service_day_quotas=(ServiceDayQuota(1, 24), ServiceDayQuota(1, 8)))
    switched = replace(terms, service_day_quotas=tuple(reversed(terms.service_day_quotas)))
    facts = SimpleNamespace(
        order=SimpleNamespace(terms=terms),
        scheduling=SimpleNamespace(service_started=True, segments=()),
        lifecycle=SimpleNamespace(current_status=OrderLifecycleStatus.IN_SERVICE,
                                  cancellation_effective=False, actual_start_date=start),
        planned_service_dates=(), client_finance=None, payroll=None,
    )
    assert _started_service_volume_changed(facts, switched, SimpleNamespace(assignments=()))
    with pytest.raises(ValueError, match="started_service_change_unlock_required"):
        _validate_started_service_change(facts, switched, None, False)
    _validate_started_service_change(facts, switched, None, True)
    with pytest.raises(ValueError, match="started_service_change_scope"):
        _validate_started_service_change(
            facts, replace(switched, floor_fee=MoneyNTD(100)), None, True,
        )


def test_ordered_plan_api_and_workflow_bind_one_formal_snapshot_before_financial_writes(monkeypatch):
    from datetime import datetime
    from decimal import Decimal
    from api.routes.order_terms import OrderTermsInput
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule, PricingPolicy
    from domains.scheduling.generation import SchedulingGenerationFacts
    from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.orders.terms_workflow import (
        CommandClaimState, TermsWorkflowFacts, OrderTermsApplyRequest,
    )

    start = date(2027, 5, 26)
    case_no = "SYNTH-ORDERED-APPLY"
    social = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                              HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    citizen = CasePricingTerms("一般市民", IdentityRule.CITIZEN, Decimal(40),
                               HourlyRates(300, 300), HourlyRates(300, 300))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                                 HourlyRates(0, 350), HourlyRates(0, 320))
    policy = PricingPolicy(date(2026, 1, 1), (citizen, social, self_pay), HourlyRates(330, 330), HourlyRates(330, 330))
    proposed = OrderTermsInput.model_validate({
        "planned_start_date": str(start), "service_days": 7, "service_hours_per_day": 24,
        "requires_cooking": None, "floor_fee_ntd": 0,
        "service_time": {"start_time": "08:00:00", "end_time": "08:00:00", "end_day_offset": 1},
        "ordered_pricing_choices": [
            {"service_days": 3, "daily_hours": "24", "identity_name": "非市民"},
            {"service_days": 4, "daily_hours": "8", "identity_name": "補助市民"},
        ],
    }).to_domain()
    before = OrderTerms(start, 7, 8, MoneyNTD(0), ServiceTimeTerms(time(8), time(16), 0))
    monkeypatch.setattr(pricing_configuration_repository, "load_ordered_plan_authorities",
                        lambda *args, **kwargs: (social, policy, False))
    prepared, change = order_terms_read_model._prepare_ordered_terms(
        object(), {"pricing_revision": 4}, before, proposed, lock=False,
    )
    assert prepared.agreed_service_hours == 104
    assert change.revision == 4
    assert prepared.ordered_pricing_choices[0].client == self_pay.client
    facts = TermsWorkflowFacts(
        OrderAggregateFacts(case_no, 1, before, False, "補助市民"),
        SchedulingGenerationFacts(case_no, 0, 0, ()), (), None, None, None,
        OrderLifecycleRootFacts(case_no, OrderLifecycleStatus.DISCUSSION, False, None, False, False, False),
        prepared_order_terms=prepared, ordered_pricing_change=change,
    )
    calls = []
    class Repo:
        def load_for_preview(self, *_args, **_kwargs): return facts
        def load_for_apply(self, *_args, **_kwargs): return facts
        def preflight_impacted_staff_ids(self, _case_no): return ()
        def claim_command(self, *_args): return CommandClaimState.CREATED
        def find_receipt(self, *_args, **_kwargs): return None
        def append_terms_event(self, *_args): calls.append("terms_event"); return 1
        def persist_ordered_pricing_change(self, request, preview, resulting_order_version):
            assert preview.ordered_pricing_change == change
            assert resulting_order_version == 2
            calls.append("pricing_event")
        def persist_lifecycle_impact(self, _command): calls.append("lifecycle"); return None
        def update_order_terms(self, command):
            assert command.terms == prepared
            calls.append("orders")
        def save_receipt(self, _command): calls.append("receipt")
    class Uow:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def commit(self): calls.append("commit")
    workflow = OrderTermsWorkflow(Repo(), Uow, FixedBusinessClock(datetime(2027, 5, 1, 12, tzinfo=TAIPEI_TIME_ZONE)))
    preview = workflow.preview(case_no, proposed)
    assert preview.requires_formal_apply and preview.ordered_pricing_change == change
    receipt = workflow.apply(OrderTermsApplyRequest(
        case_no, proposed, ExpectedVersion(1), ExpectedVersion(0), None, None,
        preview.fingerprint, IdempotencyKey("ordered-test"), ActorContext("tester"), "",
        CorrelationId("ordered-correlation"),
    ))
    assert receipt.order_version == 2
    assert calls == ["terms_event", "lifecycle", "orders", "pricing_event", "receipt", "commit"]


def test_preassignment_finance_uses_shared_candidate_calendar_weekends_and_rest_days():
    """One actual formula excludes Saturday and a custom rest day before cash allocation."""
    class Calendar:
        def execute(self, sql, parameters):
            assert "c.service_type" in sql and "o.custom_rest_dates" in sql
            assert parameters == ("SYN-CALENDAR",)
        def fetchone(self):
            return {"service_type": "週休2日", "custom_rest_dates": '["2027-01-11"]'}
    proposed = SimpleNamespace(planned_start_date=date(2027,1,8), service_days=3)
    assert order_terms_read_model._load_preassignment_finance_service_dates(
        Calendar(), "SYN-CALENDAR", proposed, lock=False,
    ) == (date(2027,1,8),date(2027,1,12),date(2027,1,13))
