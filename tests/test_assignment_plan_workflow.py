from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

from domains.scheduling.assignment_plan import (
    AssignmentPlanFacts,
    AssignmentPlanIntent,
    AssignmentPlanSegmentIntent,
)
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from subsystems.scheduling.assignment_plan_workflow import (
    AssignmentPlanApplyEvidence,
    AssignmentPlanApplyRequest,
    AssignmentPlanPreviewRequest,
    AssignmentPlanReceipt,
    AssignmentPlanWorkflow,
    AssignmentPlanWorkflowFacts,
    CommandClaimState,
    StoredAssignmentPlanReceipt,
    _command_fingerprint,
)


@dataclass(frozen=True)
class _Impact:
    expected_version: int
    resulting_version: int
    fingerprint: object
    blockers: tuple[str, ...] = ()


class _PreviewPort:
    def __init__(self, impact: _Impact) -> None:
        self.impact = impact
        self.preview_calls = 0

    def preview_assignment_plan(self, *_args):
        self.preview_calls += 1
        return self.impact

    def persist_assignment_plan(self, *_args):
        raise AssertionError("replay must not persist")


class _ReplayRepository:
    def __init__(self, facts, stored) -> None:
        self.facts = facts
        self.stored = stored

    def load_for_query(self, case_no):
        return self.facts

    def load_for_preview(self, case_no, intent):
        return self.facts

    def preflight_impacted_staff_ids(self, case_no, intent):
        return (1,)

    def load_for_apply(self, request, preflight, fingerprint):
        return AssignmentPlanApplyEvidence(self.facts, CommandClaimState.MATCHED, self.stored)


class _UnitOfWork:
    def __init__(self) -> None:
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def commit(self):
        self.committed = True


def _facts() -> AssignmentPlanWorkflowFacts:
    assignment = AssignmentPlanFacts(
        "CASE-1", 3, 4, 2, 5, 6, 1, 8, False
    )
    return AssignmentPlanWorkflowFacts(assignment, object(), object(), object(), object())


def _intent() -> AssignmentPlanIntent:
    service_date = date(2026, 8, 3)
    return AssignmentPlanIntent(
        (AssignmentPlanSegmentIntent(1, service_date, service_date, (service_date,)),)
    )


def _ports():
    return tuple(
        _PreviewPort(_Impact(version, version + 1, fingerprint_payload({"port": name})))
        for name, version in (("client", 5), ("payroll", 6), ("orders", 3))
    )


def test_assignment_plan_workflow_is_readable_source_without_bytecode_bridge():
    source = Path("subsystems/scheduling/assignment_plan_workflow.py").read_text(encoding="utf-8")
    assert "load_preserved_module" not in source
    assert "_bytecode_bridge" not in source


def test_preview_combines_domain_and_downstream_fingerprints():
    client, payroll, orders = _ports()
    workflow = AssignmentPlanWorkflow(_ReplayRepository(_facts(), None), client, payroll, orders, _UnitOfWork)

    preview = workflow.preview(AssignmentPlanPreviewRequest("CASE-1", _intent(), CorrelationId("preview-1")))

    assert preview.order_version == 3
    assert preview.candidate.scheduling.case_no == "CASE-1"
    assert len(preview.fingerprint.value) == 64
    assert (client.preview_calls, payroll.preview_calls, orders.preview_calls) == (1, 1, 1)


def test_apply_returns_matching_idempotent_receipt_without_repersisting():
    receipt = AssignmentPlanReceipt("CASE-1", 4, 3, 5, 6, 7, (), ("assignment:1",), fingerprint_payload({"preview": 1}))
    request = AssignmentPlanApplyRequest(
        "CASE-1", _intent(), ExpectedVersion(3), ExpectedVersion(4), ExpectedVersion(5), ExpectedVersion(6), receipt.preview_fingerprint,
        IdempotencyKey("assignment-plan-replay-1"), ActorContext("admin"), "replay", CorrelationId("apply-1"),
    )
    stored = StoredAssignmentPlanReceipt(_command_fingerprint(request), receipt)
    client, payroll, orders = _ports()
    repository = _ReplayRepository(_facts(), stored)
    unit_of_work = _UnitOfWork()
    workflow = AssignmentPlanWorkflow(repository, client, payroll, orders, lambda: unit_of_work)

    result = workflow.apply(request)

    assert result == receipt
    assert unit_of_work.committed is True


def test_assignment_plan_frozen_skips_downstream_ports_and_preserves_zero_versions_and_due_date():
    from dataclasses import replace
    from decimal import Decimal
    from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts, ClientPaymentTerms
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from domains.payroll.calculation import PayrollPolicyKind
    from domains.payroll.tiered_rates import TieredPayrollRate
    from infrastructure.mysql.assignment_plan_impact_ports import (
        MySqlClientFinanceAssignmentImpactPort,
        MySqlPayrollAssignmentImpactPort,
    )
    from infrastructure.mysql.assignment_plan_repository import _receipt_values, _stored_receipt
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from shared_kernel.clock import TAIPEI_TIME_ZONE
    from shared_kernel.money import MoneyNTD
    from subsystems.payroll.terms_impact import CasePayrollPolicyTerms, PayrollTermsSourceFacts
    from subsystems.scheduling.assignment_plan_impacts import (
        FrozenClientFinanceAssignmentPayload, FrozenPayrollAssignmentPayload,
        build_client_finance_assignment_impact,
        build_orders_assignment_impact,
        build_payroll_assignment_impact,
    )
    from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanPersistenceContext
    from datetime import datetime, time

    service_day = date(2026, 8, 3)
    due_day = date(2026, 9, 15)
    assignment = AssignmentPlanFacts("CASE-1", 3, 4, 2, 0, 0, 1, 8, False)
    shift = ServiceTimeTerms(time(9, 0), time(17, 0), 0)
    pricing = CasePricingTerms("一般市民", IdentityRule.CITIZEN, Decimal(40), HourlyRates(300, 300), HourlyRates(300, 300))
    terms = OrderTerms(date(2026, 8, 1), 1, 8, MoneyNTD(0), shift)
    client_finance = ClientFinanceTermsSourceFacts(
        "CASE-1", 0, ClientPaymentTerms(5, MoneyNTD(300), date(2026, 7, 15), date(2026, 8, 1), date(2026, 8, 1)),
        (), (), identity_status="一般市民", pricing=pricing,
    )
    payroll = PayrollTermsSourceFacts(
        "CASE-1", 0, (), (), due_day,
        CasePayrollPolicyTerms("formal-pricing-v1", PayrollPolicyKind.CITIZEN, MoneyNTD(300),
                               TieredPayrollRate(300, 300, Decimal(40), True)),
    )
    lifecycle = OrderLifecycleRootFacts("CASE-1", OrderLifecycleStatus.ESTABLISHED, True, None, False, True, False)
    frozen_facts = AssignmentPlanWorkflowFacts(assignment, terms, client_finance, payroll, lifecycle, accounting_frozen=True)

    candidate = build_client_finance_assignment_impact(frozen_facts, type("S", (), {"case_no": "CASE-1", "generation_number": 3})())
    assert candidate.expected_version == 0 and candidate.resulting_version == 0
    assert isinstance(candidate.payload, FrozenClientFinanceAssignmentPayload)

    payroll_cand = build_payroll_assignment_impact(frozen_facts, type("S", (), {"case_no": "CASE-1", "generation_number": 3})(), candidate)
    assert payroll_cand.expected_version == 0 and payroll_cand.resulting_version == 0
    assert isinstance(payroll_cand.payload, FrozenPayrollAssignmentPayload)

    # No-op MySQL impact ports must not touch connection when frozen
    class ExplodingConnection:
        def cursor(self):
            raise AssertionError("frozen port must not query or mutate MySQL")
    MySqlClientFinanceAssignmentImpactPort(ExplodingConnection()).persist_assignment_plan(candidate, object(), object())
    MySqlPayrollAssignmentImpactPort(ExplodingConnection()).persist_assignment_plan(payroll_cand, object(), object())

    orders_cand = build_orders_assignment_impact(
        frozen_facts,
        type("S", (), {"case_no": "CASE-1", "generation_number": 3, "assignments": (type("A", (), {"service_dates": (service_day,), "actual_hours": 8.0})(),)})(),
        candidate,
        datetime(2026, 8, 1, 12, tzinfo=TAIPEI_TIME_ZONE),
    )
    assert orders_cand.payload.staff_payment_due_date == due_day

    from infrastructure.mysql.order_terms_read_model import _load_payroll_version
    from types import SimpleNamespace

    def read_locked_version(statement, params):
        assert statement.endswith(" FOR UPDATE")
        assert params == ("CASE-1",)

    cursor = SimpleNamespace(execute=read_locked_version, fetchone=lambda: {"aggregate_version": 0})
    unchanged_payroll = _load_payroll_version(cursor, "CASE-1", staff_payment_due_date=due_day, lock=True)
    frozen_schedule_only = replace(frozen_facts, payroll=unchanged_payroll)
    schedule = SimpleNamespace(case_no="CASE-1", generation_number=3,
                               assignments=(SimpleNamespace(service_dates=(service_day,), actual_hours=8.0),))
    orders_with_unchanged_payroll = build_orders_assignment_impact(
        frozen_schedule_only, schedule, candidate, datetime(2026, 8, 1, 12, tzinfo=TAIPEI_TIME_ZONE),
    )
    assert orders_with_unchanged_payroll == orders_cand

    # Verify _receipt_values + _stored_receipt round-trip with expected=resulting=0
    receipt = AssignmentPlanReceipt("CASE-1", 4, 3, 5, 0, 0, (), ("assignment:1",), fingerprint_payload({"p": 1}), accounting_freeze_reminder=ACCOUNTING_FREEZE_REMINDER)
    context = AssignmentPlanPersistenceContext(
        IdempotencyKey("k1"), ActorContext("admin"), "r", CorrelationId("c1"),
        receipt.preview_fingerprint, fingerprint_payload({"cmd": 1}), 3, (),
        expected_client_finance_version=0, expected_payroll_version=0,
    )
    vals = _receipt_values(IdempotencyKey("k1"), StoredAssignmentPlanReceipt(context.command_fingerprint, receipt), type("SR", (), {"scheduling_receipt_id": 11})(), context)
    assert vals[9:13] == (0, 0, 0, 0)
    replayed = _stored_receipt({
        "command_fingerprint": vals[1],
        "preview_fingerprint": vals[2],
        "case_no": "CASE-1",
        "resulting_order_version": 4,
        "resulting_generation_number": 3,
        "resulting_scheduling_version": 5,
        "expected_client_finance_version": vals[9],
        "resulting_client_finance_version": vals[10],
        "expected_payroll_version": vals[11],
        "resulting_payroll_version": vals[12],
        "cancelled_assignment_ids": vals[14],
        "created_assignment_keys": vals[15],
    })
    assert replayed.receipt == receipt
    assert replayed.receipt.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
