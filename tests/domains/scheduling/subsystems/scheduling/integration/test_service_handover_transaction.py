"""Real handover/Payroll planning with an atomic in-memory persistence boundary."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from domains.orders.terms import OrderTerms, ServiceTimeTerms
from domains.payroll.calculation import PayrollPolicyKind
from domains.scheduling.assignment_plan import AssignmentPlanFacts, EffectiveAssignmentFact
from domains.scheduling.leave_substitution import LeaveResolutionType, LeaveSubstitutionBatchIntent, LeaveSubstitutionItem, OfficialScheduleFact
from infrastructure.mysql.leave_substitution_repository import _request_snapshot as repository_snapshot
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.errors import ErrorCategory
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.payroll.terms_impact import ExistingStaffObligationTermsFact, PayrollTermsSourceFacts, SourceAssignmentPayrollTerms, StaffObligationKind, StaffObligationDirection, build_payroll_handover_impact
from subsystems.scheduling.assignment_plan_impacts import AssignmentPlanDomainImpact
from subsystems.scheduling.holiday_calendar_query import HolidayCalendarFacts
from subsystems.scheduling.leave_substitution_workflow import (
    CommandClaimState, LeaveApplyEvidence, LeaveBatchHeaderEvidence, LeaveOutcomeEvidence,
    LeaveSubstitutionApplyRequest, LeaveSubstitutionPreviewRequest, LeaveSubstitutionWorkflow,
    LeaveSubstitutionWorkflowError, LeaveSubstitutionWorkflowFacts, _request_snapshot,
)

TODAY = date(2026, 10, 21)
DAYS = tuple(TODAY + timedelta(days=offset) for offset in range(-2, 6))
INTENT = LeaveSubstitutionBatchIntent(1, tuple(LeaveSubstitutionItem(index + 10, day,
    LeaveResolutionType.SUBSTITUTE, 8) for index, day in enumerate(DAYS) if day >= TODAY), TODAY)


def source_facts(paid=2000):
    plan = AssignmentPlanFacts("HANDOVER", 1, 1, 1, 1, 1, 8, 8, True,
        (EffectiveAssignmentFact(1, 7, 1, DAYS[0], DAYS[-1], DAYS),))
    payroll = PayrollTermsSourceFacts("HANDOVER", 1,
        (SourceAssignmentPayrollTerms(1, 7, "policy-v1", PayrollPolicyKind.CITIZEN),),
        (ExistingStaffObligationTermsFact("original", 1, 7, StaffObligationKind.SERVICE_PAY,
            StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(20200), MoneyNTD(20200 - paid), MoneyNTD(paid), True, date(2026, 11, 30)),),
        date(2026, 11, 30))
    owners = SimpleNamespace(assignment_plan=plan, lifecycle=SimpleNamespace(service_data_locked=False),
        payroll=payroll, order_terms=OrderTerms(DAYS[0], 8, 8, MoneyNTD(1000), ServiceTimeTerms(None, None, None)),
        client_finance=SimpleNamespace(existing_obligations=(SimpleNamespace(contracted_amount=MoneyNTD(25000), net_settled_amount=MoneyNTD(25000)),)))
    return LeaveSubstitutionWorkflowFacts(owners, tuple(OfficialScheduleFact(index + 10, 1, 7, day) for index, day in enumerate(DAYS)))


class Repository:
    def __init__(self):
        self.facts = source_facts()
        self.state = {}
        self.fresh_reads = 0

    def load_for_preview(self, *_args):
        return self.facts

    def preflight_impacted_staff_ids(self, *_args):
        return (7, 8)

    def load_replay_evidence(self, request, command_fingerprint):
        stored = self.state.get("receipt")
        if stored is None:
            return None
        claim = CommandClaimState.MATCHED if stored.command_fingerprint == command_fingerprint else CommandClaimState.MISMATCH
        return LeaveApplyEvidence(None, claim, self.state["header"], self.state["outcomes"], stored)

    def load_for_apply(self, request, _staff_ids, _fingerprint, after_command_lock):
        self.fresh_reads += 1
        self.state["claim"] = request.idempotency_key.value
        return LeaveApplyEvidence(self.facts, CommandClaimState.CREATED, None, (), None), after_command_lock(7)

    def replace_scheduling_generation(self, candidate, context):
        self.state["generation"] = candidate
        assert context.handover_date == TODAY
        return SimpleNamespace(generation_id=2)

    def append_batch_outcomes(self, request, preview, command_fingerprint, _result):
        snapshot = repository_snapshot(request)
        self.state["header"] = LeaveBatchHeaderEvidence(request.idempotency_key.value, request.case_no,
            command_fingerprint, preview.fingerprint, len(request.intent.items), request.actor.actor_id, request.reason,
            fingerprint_payload(snapshot), snapshot)
        self.state["outcomes"] = tuple(LeaveOutcomeEvidence(index + 100, index, request.intent.original_assignment_id,
            item.original_schedule_id, item.work_date.isoformat(), item.resolution_type.value,
            fingerprint_payload({"item": index})) for index, item in enumerate(request.intent.items))
        return tuple(item.outcome_event_id for item in self.state["outcomes"])

    def save_receipt(self, stored, *_args):
        self.state["receipt"] = stored


class UnitOfWork:
    def __init__(self, repository):
        self.repository = repository
        self.commits = 0

    def __enter__(self):
        self.before = deepcopy(self.repository.state)
        self.committed = False
        return self

    def commit(self):
        self.committed = True
        self.commits += 1

    def __exit__(self, *_args):
        if not self.committed:
            self.repository.state = self.before


class FinancePort:
    def __init__(self, repository):
        self.repository = repository

    def preview_leave_substitution(self, *_args):
        return AssignmentPlanDomainImpact(1, 2, fingerprint_payload({"client": 25000}), (),
            SimpleNamespace(stage_plans=(SimpleNamespace(amount=MoneyNTD(25000)),)))

    def persist_leave_substitution(self, candidate, *_args):
        self.repository.state["client"] = candidate


class PayrollPort:
    def __init__(self, repository, fail=False):
        self.repository = repository
        self.fail = fail

    def preview_handover(self, facts, scheduling):
        candidate = build_payroll_handover_impact(facts.payroll, scheduling, facts.order_terms, "handover-1")
        return AssignmentPlanDomainImpact(1, 2, candidate.fingerprint, (), candidate)

    def persist_leave_substitution(self, candidate, *_args):
        self.repository.state["payroll"] = candidate
        self.repository.state["payables"] = candidate.payload.frozen_settlements
        self.repository.state["outbox"] = "staff_obligation_changed"
        if self.fail:
            raise ValueError("staff_payables_correction_stale")


class OrdersPort(FinancePort):
    def preview_leave_substitution(self, *_args):
        return AssignmentPlanDomainImpact(1, 2, fingerprint_payload({"orders": 2}), (), None)

    def persist_leave_substitution(self, candidate, *_args):
        self.repository.state["orders"] = candidate


def workflow(*, fail=False):
    repository = Repository()
    uow = UnitOfWork(repository)
    clock = FixedBusinessClock(datetime(2026, 10, 21, 10, tzinfo=TAIPEI_TIME_ZONE))
    holiday_query = SimpleNamespace(query=lambda *_args, **_kwargs: HolidayCalendarFacts("test-calendar", "holidays-v1", ()))
    application = LeaveSubstitutionWorkflow(repository, FinancePort(repository), PayrollPort(repository, fail),
        OrdersPort(repository), holiday_query, lambda: uow, clock=clock)
    return application, repository, uow


def command(preview):
    return LeaveSubstitutionApplyRequest("HANDOVER", INTENT, ExpectedVersion(1), ExpectedVersion(1),
        ExpectedVersion(1), ExpectedVersion(1), preview.fingerprint, IdempotencyKey("handover-1"),
        ActorContext("operator"), "", CorrelationId("handover-1"))


def test_preview_is_zero_write_and_apply_commits_all_owners_once_then_replays_before_clock_or_source_reads():
    application, repository, uow = workflow()
    preview = application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview")))
    assert repository.state == {}
    assert preview.accounting.client.difference_ntd == 0
    assert preview.calendar_candidate.leave_day_count == 0
    request = command(preview)
    assert request.reason == ""
    receipt = application.apply(request)
    assert uow.commits == 1
    assert repository.state["header"].reason == ""
    assert set(repository.state) == {"claim", "generation", "header", "outcomes", "client", "payroll", "payables", "outbox", "orders", "receipt"}
    before = deepcopy(repository.state)
    application._clock = FixedBusinessClock(datetime(2026, 10, 22, 10, tzinfo=TAIPEI_TIME_ZONE))
    assert application.apply(request) == receipt
    assert repository.fresh_reads == 1
    assert repository.state == before
    assert repository_snapshot(request) == _request_snapshot(request)
    assert repository_snapshot(request)["handover_date"] == TODAY.isoformat()


def test_payables_failure_rolls_back_schedule_finance_payroll_outbox_and_receipt_together():
    application, repository, uow = workflow(fail=True)
    preview = application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview")))
    with pytest.raises(LeaveSubstitutionWorkflowError) as caught:
        application.apply(command(preview))
    assert caught.value.error.category is ErrorCategory.CONFLICT
    assert repository.state == {}
    assert uow.commits == 0


def test_new_payout_between_query_and_apply_is_a_typed_stale_conflict_even_without_payroll_version_change():
    application, repository, uow = workflow()
    preview = application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview")))
    fresh = source_facts(paid=3000)
    repository.facts = fresh
    with pytest.raises(LeaveSubstitutionWorkflowError) as caught:
        application.apply(command(preview))
    assert caught.value.error.code == "stale_preview"
    assert repository.state == {}
    assert uow.commits == 0


def test_same_key_cannot_change_reason_or_handover_intent_after_commit():
    application, repository, uow = workflow()
    request = command(application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview"))))
    application.apply(request)
    before = deepcopy(repository.state)
    with pytest.raises(LeaveSubstitutionWorkflowError) as caught:
        application.apply(replace(request, reason="different"))
    assert caught.value.error.category is ErrorCategory.IDEMPOTENCY_MISMATCH
    assert repository.state == before
    assert uow.commits == 1


def test_http_handover_contract_exposes_owner_money_and_preserves_typed_intent():
    from api.routes.leave_substitution import _preview_payload
    from api.schemas.leave_substitution import LeaveSubstitutionPreviewBody, LeaveSubstitutionPreviewView

    application, _, _ = workflow()
    preview = application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview")))
    view = LeaveSubstitutionPreviewView.model_validate(_preview_payload(preview))
    assert view.accounting.client.difference_ntd == 0
    original = next(item for item in view.accounting.staff if item.staff_id == 7)
    assert original.after.total_ntd == 5050
    assert original.paid_net_ntd == 2000
    assert original.payable_after_ntd == 3050
    assert original.payment_due_date == date(2026, 11, 30)
    payload = {"original_assignment_id": 1, "handover_date": TODAY.isoformat(), "items": [
        {"original_schedule_id": item.original_schedule_id, "work_date": item.work_date.isoformat(),
         "resolution_type": "substitute", "substitute_staff_id": 8} for item in INTENT.items]}
    assert LeaveSubstitutionPreviewBody.model_validate(payload).to_intent() == INTENT


def test_staff_only_handover_preserves_exactly_settled_client_obligations_without_refund_or_extra_charge():
    from domains.client_finance.obligation_planning import (ClientFinanceTermsSourceFacts, ClientObligationActionKind,
        ClientPaymentTerms, ExistingClientStageObligation, build_client_finance_terms_impact)
    from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
    from domains.scheduling.leave_substitution import build_leave_substitution_candidate

    facts = source_facts()
    before_generation = SchedulingGenerationCandidate("HANDOVER", 1, 1, 2, (), (
        AssignmentCandidate("before", 1, 7, 1, DAYS[0], DAYS[-1], DAYS, 64),), ())
    finance = ClientFinanceTermsSourceFacts("HANDOVER", 1,
        ClientPaymentTerms(2, MoneyNTD(350), DAYS[0] - timedelta(days=2), DAYS[0], None), (), ())
    initial = build_client_finance_terms_impact(finance, facts.impact_facts.order_terms, before_generation, "initial")
    settled = replace(finance, existing_obligations=tuple(ExistingClientStageObligation(
        f"client:{plan.payment_stage.value}", plan.payment_stage, plan.amount, plan.amount, plan.due_date,
        plan.amount.amount > 0) for plan in initial.stage_plans))
    after_generation = build_leave_substitution_candidate(replace(facts.leave_facts, business_date=TODAY), INTENT).scheduling
    after = build_client_finance_terms_impact(settled, facts.impact_facts.order_terms, after_generation, "handover")
    assert after.blockers == ()
    assert all(action.action is ClientObligationActionKind.UNCHANGED for action in after.actions)
    assert sum(plan.amount.amount for plan in after.stage_plans) == sum(plan.amount.amount for plan in initial.stage_plans)


def test_legacy_double_pay_marker_does_not_block_handover():
    application, repository, uow = workflow()
    repository.facts = replace(repository.facts, official_schedules=tuple(
        replace(row, is_double_pay=True) if row.work_date == DAYS[0] else row
        for row in repository.facts.official_schedules))
    preview = application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview")))
    assert preview.apply_readiness.blockers == ()
    assert preview.accounting is not None
    assert uow.commits == 0


def test_handover_cannot_resolve_linked_temporary_leave_or_enqueue_its_notification():
    from pydantic import ValidationError
    from api.schemas.leave_substitution import LeaveSubstitutionPreviewBody
    from subsystems.scheduling.leave_substitution_workflow import LinkedLeaveRequestIntent

    with pytest.raises(ValidationError, match="handover_linked_leave_not_supported"):
        LeaveSubstitutionPreviewBody.model_validate({"original_assignment_id": 1, "handover_date": TODAY,
            "leave_request_id": 77, "expected_leave_request_version": 1})
    with pytest.raises(ValueError, match="handover_linked_leave_not_supported"):
        LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview"), LinkedLeaveRequestIntent(77, 1))


@pytest.mark.parametrize("reverse", (False, True))
def test_ordered_handover_preview_apply_replay_keeps_customer_and_payroll_totals(reverse):
    from decimal import Decimal
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.client_finance.obligation_planning import (
        ClientFinanceTermsSourceFacts, ClientPaymentTerms, build_client_finance_terms_impact,
    )
    from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
    from subsystems.scheduling.assignment_plan_impacts import build_client_finance_assignment_impact
    SELF = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), HourlyRates(0, 350), HourlyRates(0, 320))
    SOCIAL = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120), HourlyRates(300, 350), HourlyRates(300, 300),
                              daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(2, Decimal(13), SELF), ServicePricingPlan(6, Decimal(8), SOCIAL))
    if reverse:
        plans = tuple(reversed(plans))
    quotas = tuple(plan.quota for plan in plans)
    current = source_facts()
    owner = current.impact_facts
    terms = replace(owner.order_terms, service_hours_per_day=quotas[0].daily_hours,
                    service_day_quotas=quotas, floor_fee=MoneyNTD(0))
    finance = ClientFinanceTermsSourceFacts("HANDOVER", 1,
        ClientPaymentTerms(2, MoneyNTD(350), DAYS[0] - timedelta(days=2), DAYS[0], None), (), (),
        pricing=SOCIAL, identity_status="補助市民", ordered_pricing_plans=plans)
    before_generation = SchedulingGenerationCandidate("HANDOVER", 1, 1, 2, (), (
        AssignmentCandidate("before", 1, 7, 1, DAYS[0], DAYS[-1], DAYS, 74),), ())
    initial = build_client_finance_terms_impact(finance, terms, before_generation, "initial")
    owner.order_terms = terms
    owner.assignment_plan = replace(owner.assignment_plan, service_hours_per_day=quotas[0].daily_hours,
                                    service_day_quotas=quotas)
    owner.payroll = replace(owner.payroll, existing_obligations=(), ordered_pricing_plans=plans,
                            pricing_entitlement=SOCIAL)
    owner.client_finance = finance
    owner.accounting_frozen = False
    owner.first_schedule_adjusted_days = ()

    application, repo, uow = workflow()
    repo.facts = current
    # Test the actual finance owner, not a hard-coded preview stage.
    class FinanceOwner(FinancePort):
        def preview_leave_substitution(self, facts, scheduling):
            return build_client_finance_assignment_impact(facts, scheduling)
    application._client_finance_port = FinanceOwner(repo)
    preview = application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview")))
    assert preview.apply_readiness.blockers == ()
    assert sum(item.actual_hours for item in preview.candidate.scheduling.assignments) == 74
    assert preview.accounting.client.after_ntd == sum(item.amount.amount for item in initial.stage_plans)
    assert sum(item.before.salary_ntd for item in preview.accounting.staff) == 26 * 320 + 48 * 300
    assert sum(item.after.salary_ntd for item in preview.accounting.staff) == 26 * 320 + 48 * 300
    assert repo.state == {}
    request = command(preview)
    receipt = application.apply(request)
    assert uow.commits == 1
    before = deepcopy(repo.state)
    assert application.apply(request) == receipt
    assert repo.state == before
    assert repo.fresh_reads == 1


def test_ordered_source_requiring_restore_is_typed_and_apply_does_not_commit():
    from decimal import Decimal
    from domains.orders.service_day_quota import ServiceDayQuota
    application, repo, uow = workflow()
    preview = application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview")))
    owner = repo.facts.impact_facts
    owner.assignment_plan = replace(owner.assignment_plan, service_day_quotas=(ServiceDayQuota(8, Decimal(8)),))
    repo.facts = replace(repo.facts, ordered_adjustments_require_restore=True)
    with pytest.raises(LeaveSubstitutionWorkflowError) as caught:
        application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", INTENT, CorrelationId("preview")))
    assert caught.value.error.code == "leave_ordered_date_adjustment_requires_restore"
    assert "還原正常班表" in caught.value.error.message
    with pytest.raises(LeaveSubstitutionWorkflowError) as failed_apply:
        application.apply(command(preview))
    assert failed_apply.value.error.code == "leave_ordered_date_adjustment_requires_restore"
    assert repo.state == {}
    assert uow.commits == 0


@pytest.mark.parametrize("fail", (False, True))
@pytest.mark.parametrize("floor", (0, 405))
def test_adjusted_handover_replays_original_cap_and_preserves_paid_history_atomically(fail, floor):
    from decimal import Decimal
    from domains.orders.financial_service_slices import FinancialServiceSlice
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.client_finance.obligation_planning import ClientFinanceTermsSourceFacts, ClientPaymentTerms

    application, repository, uow = workflow(fail=fail)
    days = tuple(TODAY + timedelta(days=i) for i in (-4, -3, -2, -1, 0))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                                HourlyRates(0, 350), HourlyRates(0, 320))
    citizen = CasePricingTerms("一般市民", IdentityRule.CITIZEN, Decimal(40),
                               HourlyRates(300, 350), HourlyRates(300, 350),
                               daily_subsidy_hours=Decimal(4))
    plans = (ServicePricingPlan(2, Decimal(13), self_pay), ServicePricingPlan(2, Decimal(8), citizen))
    quotas = tuple(plan.quota for plan in plans)
    plan = AssignmentPlanFacts("HANDOVER", 1, 1, 1, 1, 1, 4, 13, True,
        (EffectiveAssignmentFact(1, 7, 1, days[0], days[-1], days),), service_day_quotas=quotas)
    payroll = replace(source_facts().impact_facts.payroll, ordered_pricing_plans=plans,
                      pricing_entitlement=citizen, existing_obligations=(replace(
                          source_facts().impact_facts.payroll.existing_obligations[0],
                          contractual_amount=MoneyNTD(13520 + floor), outstanding_amount=MoneyNTD(11520 + floor),
                      ),))
    finance = ClientFinanceTermsSourceFacts("HANDOVER", 1,
        ClientPaymentTerms(2, MoneyNTD(350), days[0] - timedelta(days=2), days[0], None), (), (),
        ordered_pricing_plans=plans, pricing=citizen)
    from dataclasses import dataclass
    @dataclass(frozen=True)
    class Owners:
        assignment_plan: object
        lifecycle: object
        payroll: object
        order_terms: object
        client_finance: object
        accounting_frozen: bool = False
    owners = Owners(plan, SimpleNamespace(service_data_locked=False), payroll,
                    OrderTerms(days[0], 4, 13, MoneyNTD(floor), ServiceTimeTerms(None, None, None),
                               service_day_quotas=quotas), finance)
    slices = tuple(FinancialServiceSlice(
        "assignment:1", days[min(i, 3)], Decimal(13 if i < 2 else 8),
        Decimal(4 if i == 4 else 0), Decimal(13 if i < 2 else 8 if i == 2 else 4),
        day, 7, "assignment:1", 7, False, 7,
    ) for i, day in enumerate(days))
    repository.facts = LeaveSubstitutionWorkflowFacts(
        owners, tuple(OfficialScheduleFact(i + 10, 1, 7, day,
                      service_hours_override=4 if i > 2 else None) for i, day in enumerate(days)),
        financial_service_slices=slices,
        original_assignment_floor_fees=(("assignment:1", MoneyNTD(floor)),),
    )
    intent = LeaveSubstitutionBatchIntent(1, (
        LeaveSubstitutionItem(14, TODAY, LeaveResolutionType.SUBSTITUTE, 8),
    ), TODAY)
    preview = application.preview(LeaveSubstitutionPreviewRequest("HANDOVER", intent, CorrelationId("preview")))
    assert repository.state == {}
    assert preview.apply_readiness.status == "ready"
    before = next(row for row in preview.accounting.staff if row.staff_id == 7)
    successor = next(row for row in preview.accounting.staff if row.staff_id == 8)
    # Original 8h B day splits into covered [0,4) and excess [4,8).
    # Handover of only the late 4h therefore moves 1,400, not 1,200.
    assert before.before.salary_ntd == 13520
    assert before.after.salary_ntd == 12120
    assert successor.after.salary_ntd == 1400
    assert before.paid_net_ntd == 2000
    assert before.before.floor_fee_ntd == floor
    # An odd original four-day allowance, not 405/42h *4:
    # 405 * (half original day / four original days) = 50.625 ->51.
    assert successor.after.floor_fee_ntd == (51 if floor else 0)
    assert before.after.floor_fee_ntd == (354 if floor else 0)
    assert preview.candidate.original_assignment_floor_fees == (("assignment:1", MoneyNTD(floor)),)
    request = replace(command(preview), intent=intent)
    if fail:
        with pytest.raises(LeaveSubstitutionWorkflowError):
            application.apply(request)
        assert repository.state == {}
        assert uow.commits == 0
        return
    receipt = application.apply(request)
    assert uow.commits == 1
    completed = deepcopy(repository.state)
    assert application.apply(request) == receipt
    assert repository.state == completed
    assert repository.fresh_reads == 1


def test_adjusted_handover_protects_manual_and_root_accounting_but_not_customer_receipts(monkeypatch):
    from infrastructure.mysql import accounting_freeze
    from infrastructure.mysql.leave_substitution_repository import _financial_slice_protection

    owners = source_facts().impact_facts
    source = SimpleNamespace(order=SimpleNamespace(case_no="HANDOVER"),
                             accounting_frozen=False, payroll=owners.payroll)
    monkeypatch.setattr(accounting_freeze, "has_root_accounting_marker", lambda *_a, **_k: False)
    monkeypatch.setattr(accounting_freeze, "has_client_manual_override", lambda *_a, **_k: False)
    assert _financial_slice_protection(None, source, ("verified-slices",), lock=True) is None
    source.payroll = replace(source.payroll, existing_obligations=(
        replace(source.payroll.existing_obligations[0], amount_manually_controlled=True),
    ))
    assert _financial_slice_protection(None, source, ("verified-slices",), lock=True) == "handover_adjustment_review_required"
    source.payroll = owners.payroll
    monkeypatch.setattr(accounting_freeze, "has_root_accounting_marker", lambda *_a, **_k: True)
    assert _financial_slice_protection(None, source, ("verified-slices",), lock=True) == "handover_historical_payment_review_required"
    source.accounting_frozen = True
    assert _financial_slice_protection(None, source, ("verified-slices",), lock=True) is None
