"""Cross-Domain candidates for an Assignment Plan replacement."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from domains.client_finance.obligation_planning import (
    ClientSettlementProjection,
    build_client_finance_terms_impact,
    deposit_gate_override_survives_terms_impact,
)
from domains.client_finance.subsidy_coverage import default_subsidy_hour_cap, is_full_subsidy_case
from domains.payroll.payment_due_date import calculate_staff_payment_due_date
from domains.payroll.calculation import OfficialAssignmentServiceFacts, PayrollTerms, ordered_payroll_fully_subsidized
from domains.payroll.tiered_rates import funding_due_date
from domains.orders.lifecycle import build_terms_lifecycle_impact
from domains.scheduling.generation import SchedulingGenerationCandidate
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from subsystems.orders.terms_workflow import _frozen_client_settlement
from subsystems.payroll.terms_impact import build_payroll_cancellation_impact, build_payroll_handover_impact
from subsystems.scheduling.assignment_plan_workflow import (
    AssignmentPlanWorkflowFacts,
    VersionedImpactCandidate,
)


@dataclass(frozen=True, slots=True)
class AssignmentPlanDomainImpact(VersionedImpactCandidate):
    expected_version: int
    resulting_version: int
    fingerprint: PreviewFingerprint
    blockers: tuple[str, ...]
    payload: Any


@dataclass(frozen=True, slots=True)
class FrozenClientFinanceAssignmentPayload:
    settlement: ClientSettlementProjection


@dataclass(frozen=True, slots=True)
class FrozenPayrollAssignmentPayload:
    pass


@dataclass(frozen=True, slots=True)
class OrdersAssignmentImpactPayload:
    lifecycle: Any
    client_settlement_fingerprint: PreviewFingerprint
    staff_payment_due_date: date | None = None
    actual_start_date: date | None = None


def build_client_finance_assignment_impact(
    facts: AssignmentPlanWorkflowFacts,
    scheduling: SchedulingGenerationCandidate,
) -> AssignmentPlanDomainImpact:
    if facts.accounting_frozen:
        version = facts.assignment_plan.client_finance_version
        return AssignmentPlanDomainImpact(
            version,
            version,
            fingerprint_payload({
                "mode": "accounting_frozen",
                "case_no": scheduling.case_no,
                "version": version,
            }),
            (),
            FrozenClientFinanceAssignmentPayload(_frozen_client_settlement(facts.client_finance)),
        )
    actual_start_date = _first_formal_service_date(facts, scheduling)
    client_finance = facts.client_finance
    if actual_start_date is not None:
        client_finance = replace(client_finance, effective_start_date=actual_start_date)
    candidate = build_client_finance_terms_impact(
        client_finance,
        facts.order_terms,
        scheduling,
        _change_identity(scheduling),
    )
    return AssignmentPlanDomainImpact(
        candidate.expected_account_version,
        candidate.resulting_account_version,
        candidate.fingerprint,
        candidate.blockers,
        candidate,
    )


def build_payroll_assignment_impact(
    facts: AssignmentPlanWorkflowFacts,
    scheduling: SchedulingGenerationCandidate,
    client_finance: VersionedImpactCandidate,
    *, handover: bool = False,
) -> AssignmentPlanDomainImpact:
    if facts.accounting_frozen:
        version = facts.assignment_plan.payroll_version
        return AssignmentPlanDomainImpact(
            version,
            version,
            fingerprint_payload({
                "mode": "accounting_frozen",
                "case_no": scheduling.case_no,
                "version": version,
            }),
            (),
            FrozenPayrollAssignmentPayload(),
        )
    candidate = (build_payroll_handover_impact if handover else build_payroll_cancellation_impact)(
        replace(facts.payroll, staff_payment_due_date=_staff_payment_due_date(
            facts, scheduling, client_finance,
        )),
        scheduling,
        facts.order_terms,
        _change_identity(scheduling),
    )
    return AssignmentPlanDomainImpact(
        candidate.expected_payroll_version,
        candidate.resulting_payroll_version,
        candidate.fingerprint,
        candidate.blockers,
        candidate,
    )


def build_orders_assignment_impact(
    facts: AssignmentPlanWorkflowFacts,
    scheduling: SchedulingGenerationCandidate,
    client_finance: VersionedImpactCandidate,
    evaluation_at: datetime,
) -> AssignmentPlanDomainImpact:
    actual_start_date = _first_formal_service_date(facts, scheduling)
    adjusted_days = facts.first_schedule_adjusted_days
    effective_service_end = max((day.service_date for day in adjusted_days), default=None)
    settlement = client_finance.payload.settlement
    override_active = (
        facts.lifecycle.deposit_gate_override_active
        if facts.accounting_frozen
        else deposit_gate_override_survives_terms_impact(
            facts.client_finance, client_finance.payload,
        )
    )
    facts = replace(facts, lifecycle=replace(
        facts.lifecycle, deposit_gate_override_active=override_active,
        actual_start_date=actual_start_date or facts.lifecycle.actual_start_date,
    ), client_finance=replace(
        facts.client_finance, deposit_gate_override_active=override_active,
    ))
    payment_due_date = (
        facts.payroll.staff_payment_due_date
        if facts.accounting_frozen
        else _staff_payment_due_date(facts, scheduling, client_finance)
    )
    blockers = _assignment_plan_readiness_blockers(facts, settlement)
    lifecycle = _build_lifecycle_candidate(
        facts,
        scheduling,
        settlement,
        evaluation_at,
        blockers,
        effective_service_end=effective_service_end,
        coordinated_final_day=any(
            day.service_date == effective_service_end and day.hours_override is not None
            for day in adjusted_days
        ),
    )
    fingerprint = fingerprint_payload(
        {
            "lifecycle": None if lifecycle is None else lifecycle.fingerprint.value,
            "waiting_lock_ids": facts.assignment_plan.current_waiting_lock_ids,
            "waiting_lock_conversion_blockers": blockers,
            "staff_payment_due_date": payment_due_date.isoformat() if payment_due_date else None,
            **({"actual_start_date": actual_start_date.isoformat()} if actual_start_date else {}),
        }
    )
    version = facts.assignment_plan.order_version
    return AssignmentPlanDomainImpact(
        version,
        version + 1,
        fingerprint,
        blockers,
        OrdersAssignmentImpactPayload(
            lifecycle,
            client_finance.payload.settlement.fingerprint,
            payment_due_date,
            actual_start_date=actual_start_date,
        ),
    )


def _first_formal_service_date(
    facts: AssignmentPlanWorkflowFacts,
    scheduling: SchedulingGenerationCandidate,
) -> date | None:
    if facts.first_schedule_adjusted_days and not any(
        item.official_service_dates for item in facts.assignment_plan.effective_assignments
    ):
        return min(day.service_date for day in facts.first_schedule_adjusted_days)
    return min((day for item in scheduling.assignments for day in item.service_dates), default=None)


def _staff_payment_due_date(
    facts: AssignmentPlanWorkflowFacts,
    scheduling: SchedulingGenerationCandidate,
    client_finance: VersionedImpactCandidate,
) -> date | None:
    dates = tuple(day for item in scheduling.assignments for day in item.service_dates)
    if not dates:
        return facts.payroll.staff_payment_due_date
    service_end = max(dates)
    client_payable = sum(stage.amount.amount for stage in client_finance.payload.stage_plans)
    hours = sum((Decimal(str(item.actual_hours)) for item in scheduling.assignments), Decimal(0))
    pricing = facts.client_finance.pricing
    floor_fee = facts.order_terms.floor_fee.amount
    if facts.order_terms.service_day_quotas:
        payroll_terms = PayrollTerms(
            facts.order_terms.service_days, Decimal(str(facts.order_terms.service_hours_per_day)),
            facts.order_terms.floor_fee, ordered_pricing_plans=facts.payroll.ordered_pricing_plans,
            pricing_entitlement=facts.payroll.pricing_entitlement,
            confirmed_plan_shortening=facts.payroll.confirmed_plan_shortening,
            allocate_by_hours=facts.payroll.allocate_by_hours,
            financial_service_slices=facts.payroll.financial_service_slices,
            original_assignment_floor_fees=facts.payroll.original_assignment_floor_fees,
        )
        if tuple(plan.quota for plan in payroll_terms.ordered_pricing_plans) != facts.order_terms.service_day_quotas:
            raise ValueError("payroll_ordered_plan_terms_conflict")
        full_subsidy = ordered_payroll_fully_subsidized(payroll_terms, tuple(
            OfficialAssignmentServiceFacts(item.candidate_key, item.staff_id, item.service_dates,
                                           service_hours_overrides=item.service_hours_overrides)
            for item in scheduling.assignments
        ))
    elif pricing is not None:
        full_subsidy = pricing.is_full_subsidy(hours, floor_fee=floor_fee) is True
    else:
        identity = facts.client_finance.identity_status
        full_subsidy = is_full_subsidy_case(
            identity, hours, default_subsidy_hour_cap(identity or ""), floor_fee=floor_fee,
        )
    if full_subsidy is None:
        return funding_due_date(service_end, directly_subsidized=False)
    return calculate_staff_payment_due_date(service_end, client_payable, full_subsidy)


def _build_lifecycle_candidate(
    facts: AssignmentPlanWorkflowFacts,
    scheduling: SchedulingGenerationCandidate,
    settlement: Any,
    evaluation_at: datetime,
    blockers: tuple[str, ...],
    *,
    effective_service_end: date | None = None,
    coordinated_final_day: bool = False,
) -> Any:
    if "waiting_lock_conversion.service_time_required" in blockers:
        return None
    if "waiting_lock_conversion.deposit_required" in blockers and not facts.assignment_plan.effective_assignments:
        # A blocked first schedule is only a proposal, never an effective execution schedule.
        scheduling = replace(scheduling, assignments=())
        effective_service_end = None
    return build_terms_lifecycle_impact(
        facts.lifecycle,
        facts.order_terms,
        scheduling,
        settlement,
        evaluation_at,
        effective_service_end=effective_service_end,
        coordinated_final_day=coordinated_final_day,
    )


def _assignment_plan_readiness_blockers(
    facts: AssignmentPlanWorkflowFacts,
    settlement: Any,
) -> tuple[str, ...]:
    waiting_lock_ids = facts.assignment_plan.current_waiting_lock_ids
    first_assignment = facts.assignment_plan.office_schedule or not facts.assignment_plan.effective_assignments
    if not first_assignment and not waiting_lock_ids:
        return ()
    if (first_assignment and not waiting_lock_ids and not facts.assignment_plan.explicit_service_start_result
            and not facts.assignment_plan.automatic_first_schedule):
        return ("assignment_plan_bootstrap.waiting_lock_required",)
    blockers: list[str] = []
    if not facts.lifecycle.contract_completed and not facts.assignment_plan.automatic_first_schedule:
        blockers.append("waiting_lock_conversion.contract_required")
    if not facts.order_terms.service_time.complete:
        blockers.append("waiting_lock_conversion.service_time_required")
    if (
        not facts.assignment_plan.automatic_first_schedule
        and not settlement.deposit_settled
        and not getattr(
            facts.client_finance,
            "deposit_gate_override_active",
            False,
        )
    ):
        blockers.append("waiting_lock_conversion.deposit_required")
    return tuple(blockers)


def _change_identity(scheduling: SchedulingGenerationCandidate) -> str:
    return f"assignment-plan:{scheduling.case_no}:generation:{scheduling.generation_number}"
