"""
File: terms_workflow.py
Description: 協調 Orders Terms 的 Query／Preview／Apply、跨域影響與原子 receipt。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, cast

from domains.client_finance.obligation_planning import (
    ClientFinanceTermsSourceFacts,
    ClientSettlementProjection,
    build_preassignment_client_finance_terms_impact,
    build_client_finance_terms_impact,
    deposit_gate_override_survives_terms_impact,
)
from domains.client_finance.reconciliation import PaymentStage
from domains.orders.lifecycle import (
    OrderLifecycleStatus,
    build_financial_correction_lifecycle_impact,
    build_preassignment_terms_lifecycle_impact,
    build_terms_lifecycle_impact,
)
from domains.orders.service_date_confirmation import ConfirmedServiceDateCandidate, AdjustedConfirmedServiceDateCandidate
from domains.orders.terms_adjusted_shortening import AdjustedShortening, build_adjusted_shortening
from domains.orders.terms import (
    OrderAggregateFacts,
    is_unique_cooking_requirement_correction,
    validate_cooking_requirement_correction,
    validate_terms_change,
)
from domains.scheduling.generation import (
    AssignmentIdentityResolution,
    EmptyAssignmentIdentityResolution,
    EffectiveAssignmentSegment,
    build_generation_candidate,
    build_preassignment_cooking_correction_candidate,
    build_preassignment_terms_candidate,
)
from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
from shared_kernel.clock import BusinessClock
from shared_kernel.errors import TypedError
from shared_kernel.errors import ErrorCategory
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import CorrelationId, ExpectedVersion
from shared_kernel.money import MoneyNTD
from shared_kernel.ports import UnitOfWork
from shared_kernel.validation import require_canonical_text
from subsystems.client_finance.pricing_configuration import HistoricalRepricingPlan, pricing_payload
from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms
from subsystems.payroll.terms_impact import (
    build_payroll_terms_impact,
    build_payroll_rate_correction_impact,
    build_payroll_early_end_impact,
    build_preassignment_payroll_noop,
    PayrollSpecialPayEventCandidate,
)


_TERMS_SOURCE_EVENT_FAMILY = "order-terms"


@dataclass(frozen=True, slots=True)
class OrderCookingRequirementCorrectionRequest:
    case_no: str
    requires_cooking: bool
    expected_order_version: ExpectedVersion
    correlation_id: CorrelationId

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", 50)
        if not isinstance(self.requires_cooking, bool):
            raise TypeError("requires cooking must be bool")
        if not isinstance(self.expected_order_version, ExpectedVersion):
            raise TypeError("expected order version must be ExpectedVersion")


@dataclass(frozen=True, slots=True)
class OrderTermsRegistryFacts:
    order: OrderAggregateFacts
    scheduling_version: int
    scheduling_generation: int
    client_finance_version: int | None
    payroll_version: int | None
    historical_accounting_pending: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OrderTermsQueryFacts:
    registry: OrderTermsRegistryFacts
    assignments: tuple[EffectiveAssignmentSegment, ...]
    confirmed_service_date_version: int | None
    confirmed_service_dates: tuple[date, ...]
    service_quantity_lock_reason: str | None = None
    actual_start_date: date | None = None
    service_mode: str | None = None
    ordered_pricing_options: tuple[CasePricingTerms, ...] = ()
    matching_plan_sync: Any | None = None
    adjusted_service_source_days: tuple[dict, ...] | None = None
    adjusted_service_source_days_required: bool = False


@dataclass(frozen=True, slots=True)
class OrderedPricingChange:
    revision: int
    entitlement: CasePricingTerms
    plans: tuple[ServicePricingPlan, ...]

    def canonical_payload(self):
        return {"revision": self.revision, "entitlement": pricing_payload(self.entitlement),
                "plans": tuple({"service_days": plan.service_days, "daily_hours": str(plan.daily_hours),
                                "terms": pricing_payload(plan.terms)} for plan in self.plans)}


@dataclass(frozen=True, slots=True)
class TermsWorkflowFacts:
    order: Any
    scheduling: Any
    planned_service_dates: tuple[Any, ...]
    planned_end_date: Any
    client_finance: Any | None
    payroll: Any | None
    lifecycle: Any
    confirmed_service_date_version: int | None = None
    confirmed_service_dates: tuple[Any, ...] = ()
    actual_end_date: date | None = None
    historical_correction: HistoricalRepricingPlan | None = None
    accounting_frozen: bool = False
    early_end_reconciliation_allowed: bool | None = None
    protected_payroll_obligation_ids: frozenset[str] = frozenset()
    prepared_order_terms: Any | None = None
    ordered_pricing_change: OrderedPricingChange | None = None
    # Proposed-date formula from the same Orders resolver as matching. None
    # means no owner facts were requested; an empty tuple means unavailable.
    preassignment_finance_service_dates: tuple[date, ...] | None = None


@dataclass(frozen=True, slots=True)
class HistoricalFinancialVersions:
    account_version: int
    payroll_version: int | None


@dataclass(frozen=True, slots=True)
class OrderTermsApplyRequest:
    case_no: str
    proposed_terms: Any
    expected_order_version: Any
    expected_scheduling_version: Any
    expected_client_finance_version: Any | None
    expected_payroll_version: Any | None
    preview_fingerprint: Any
    idempotency_key: Any | None
    actor: Any
    reason: str | None
    correlation_id: Any
    replacement_service_dates: tuple[date, ...] | None = None
    replacement_allocations: tuple[tuple[int, int], ...] = ()
    requires_formal_apply: bool = True
    floor_fee_correction: bool = False
    allow_started_service_change: bool = False
    replacement_assignment_dates: tuple[tuple[int, tuple[date, ...]], ...] = ()

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", 50)
        if self.reason is not None:
            require_canonical_text(self.reason, "terms change reason", 500, allow_empty=True)
        if self.requires_formal_apply and self.idempotency_key is None:
            raise ValueError("formal terms Apply requires idempotency key")


@dataclass(frozen=True, slots=True)
class OrderTermsPreview:
    before: Any
    after: Any
    scheduling: Any
    order_version: int
    scheduling_version: int
    scheduling_generation: int
    client_finance_version: int | None
    payroll_version: int | None
    client_finance_impact: Any | None
    payroll_impact: Any | None
    lifecycle_impact: Any
    planned_end_date: Any
    confirmed_service_date_candidate: ConfirmedServiceDateCandidate | None
    confirmed_service_date_current_version: int | None
    scheduling_replacement_required: bool
    fingerprint: Any
    requires_formal_apply: bool = True
    historical_correction: HistoricalRepricingPlan | None = None
    actual_start_date: date | None = None
    accounting_freeze_reminder: str | None = field(default=None, kw_only=True)
    early_end_accounting_reconciled: bool = False
    started_service_accounting_reconciled: bool = False
    ordered_pricing_change: OrderedPricingChange | None = None
    previous_planned_end_date: date | None = field(kw_only=True)
    adjusted_shortening: AdjustedShortening | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class OrderTermsReceipt:
    case_no: str
    order_version: int
    scheduling_version: int
    scheduling_generation: int
    client_finance_version: int | None
    payroll_version: int | None
    lifecycle_status: Any
    service_data_lock_formed: bool
    cancelled_assignment_ids: tuple[int, ...]
    created_assignment_keys: tuple[str, ...]
    official_service_day_count: int
    official_service_hours: float | int
    preview_fingerprint: Any
    accounting_freeze_reminder: str | None = field(default=None, kw_only=True)
    matching_plan_sync: Any | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class StoredTermsReceipt:
    command_fingerprint: Any
    receipt: OrderTermsReceipt


@dataclass(frozen=True, slots=True)
class SchedulingReplacementCommand:
    candidate: Any
    command_family: str
    expected_order_version: int
    command_fingerprint: Any
    preview_fingerprint: Any
    idempotency_key: Any
    actor: Any
    reason: str
    correlation_id: Any
    preserve_leave_occupancy: bool = False
    service_time: Any = None
    actual_start_date: date | None = None
    business_today: date | None = None
    carry_existing_payroll_rates: bool = False
    service_day_quotas: tuple = ()
    financial_service_slices: tuple = ()
    financial_source_fingerprint: str | None = None
    financial_floor_fee: MoneyNTD | None = None
    original_assignment_floor_fees: tuple[tuple[str, MoneyNTD], ...] = ()


@dataclass(frozen=True, slots=True)
class SchedulingReplacementResult:
    generation_id: int
    scheduling_version: int
    rebuild_event_id: int
    scheduling_receipt_id: int
    assignment_resolution: Any


@dataclass(frozen=True, slots=True)
class OrderTermsPersistenceCommand:
    case_no: str
    terms: Any
    expected_order_version: int
    resulting_order_version: int
    planned_end_date: Any
    actual_end_date: Any
    lifecycle_status: Any
    actual_start_date: date | None = None


@dataclass(frozen=True, slots=True)
class ClientFinanceImpactPersistenceCommand:
    candidate: Any
    idempotency_key: Any
    actor: Any
    reason: str
    correlation_id: Any
    source_event_family: str
    source_event_id: int | str
    completion_correction_end_date: date | None = None
    defer_refund_until_completion: bool = False
    projected_recalculation_end_date: date | None = None


@dataclass(frozen=True, slots=True)
class PayrollImpactPersistenceCommand:
    candidate: Any
    assignment_resolution: Any
    idempotency_key: Any
    actor: Any
    reason: str
    correlation_id: Any
    source_event_id: int
    special_pay_events: tuple[PayrollSpecialPayEventCandidate, ...] = ()
    reuse_existing_assignments: bool = False
    replace_unpaid_amount_controls: tuple[str, ...] = ()
    installment_staff_ids: frozenset[int] | None = None
    early_end_unpaid_only: bool = False


@dataclass(frozen=True, slots=True)
class LifecycleImpactPersistenceCommand:
    candidate: Any
    expected_order_version: int
    resulting_order_version: int
    client_settlement_fingerprint: Any
    idempotency_key: Any
    actor: Any
    reason: str
    correlation_id: Any
    trigger_event: str
    staff_payment_due_date: date | None = None
    actual_start_date: date | None = None


@dataclass(frozen=True, slots=True)
class OrderTermsReceiptPersistenceCommand:
    key: Any
    stored_receipt: StoredTermsReceipt
    terms_event_id: int
    scheduling_receipt_id: int | None
    lifecycle_event_id: int
    correlation_id: Any
    split_shortening_coverage_target: tuple[str, int, int] | None = None
    early_end_accounting_reconciled: bool = False
    early_end_split_basis: tuple[int, int, int, date, int] | None = None
    early_end_funding_review_ntd: int | None = None
    started_service_accounting_reconciled: bool = False
    started_service_refund_basis: tuple[int, int, int | None, date, str | None, int, int] | None = None
    started_service_refund_deferred: bool | None = None
    started_service_funding_review_ntd: int | None = None
    unestablished_split_funding_deferred_version: int | None = None


class CommandClaimState(StrEnum):
    CREATED = "created"
    MATCHED = "matched"
    MISMATCH = "mismatch"


class TermsWorkflowError(Exception):
    def __init__(self, error: TypedError) -> None:
        super().__init__(error.message)
        self.error = error


class OrderTermsWorkflow:
    def __init__(
        self,
        repository: Any,
        unit_of_work_factory: Any,
        clock: BusinessClock,
    ) -> None:
        self._repository = repository
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock

    def correct_cooking_requirement_in_current_uow(
        self, request: OrderCookingRequirementCorrectionRequest,
    ) -> int:
        facts = self._repository.load_cooking_requirement(request.case_no, for_update=True)
        if facts.requires_cooking is request.requires_cooking:
            return facts.version
        if facts.version != request.expected_order_version.value:
            raise _workflow_error(request, ErrorCategory.CONFLICT, "order_version_conflict",
                                  "Orders changed before the cooking correction.")
        try:
            validate_cooking_requirement_correction(facts, request.requires_cooking)
        except ValueError as error:
            raise _workflow_error(request, ErrorCategory.DOMAIN_BLOCKED, str(error),
                                  "The cooking requirement cannot be corrected.") from error
        updated = self._repository.update_cooking_requirement(
            request.case_no, request.requires_cooking, facts.version,
        )
        if not updated:
            raise _workflow_error(request, ErrorCategory.CONFLICT, "order_version_conflict",
                                  "Orders changed before the cooking correction.")
        return facts.version + 1

    def preview(self, case_no: str, proposed_terms: Any, *,
                replacement_service_dates=None, replacement_allocations=(), floor_fee_correction=False,
                allow_started_service_change=False, replacement_assignment_dates=()) -> Any:
        options = {"floor_fee_correction": True} if floor_fee_correction else {}
        if allow_started_service_change:
            options["allow_started_service_change"] = True
        if replacement_service_dates is not None:
            options["has_replacement_service_dates"] = True
        return self._build_preview(
            self._repository.load_for_preview(case_no, proposed_terms=proposed_terms, **options), proposed_terms,
            replacement_service_dates, replacement_allocations, floor_fee_correction,
            allow_started_service_change, replacement_assignment_dates,
        )

    def apply(self, request: OrderTermsApplyRequest) -> Any:
        command_fingerprint = _command_fingerprint(request) if request.requires_formal_apply else None
        staff_ids = self._repository.preflight_impacted_staff_ids(request.case_no)
        with self._unit_of_work_factory() as unit_of_work:
            receipt = self._apply_in_current_uow(
                request, command_fingerprint, staff_ids
            )
            unit_of_work.commit()
            return receipt

    def apply_in_current_uow(self, request: OrderTermsApplyRequest) -> Any:
        command_fingerprint = _command_fingerprint(request) if request.requires_formal_apply else None
        staff_ids = self._repository.preflight_impacted_staff_ids(request.case_no)
        return self._apply_in_current_uow(request, command_fingerprint, staff_ids)

    def _apply_in_current_uow(self, request, command_fingerprint, staff_ids):
        if request.requires_formal_apply:
            replay = self._claim_or_replay(request, command_fingerprint)
            if replay is not None:
                return replay
        facts = self._repository.load_for_apply(
            request.case_no, staff_ids, proposed_terms=request.proposed_terms,
            **({"floor_fee_correction": True} if request.floor_fee_correction else {}),
            **({"allow_started_service_change": True} if request.allow_started_service_change else {}),
            **({"has_replacement_service_dates": True} if request.replacement_service_dates is not None else {}),
        )
        preview = self._fresh_preview(request, facts, staff_ids)
        receipt = _build_receipt(preview)
        if preview.requires_formal_apply:
            return self._persist(request, preview, command_fingerprint, receipt)
        return self._persist_ordinary(request, preview, receipt)

    def _claim_or_replay(self, request, command_fingerprint):
        claim_state = self._repository.claim_command(request, command_fingerprint)
        if claim_state is CommandClaimState.MISMATCH:
            raise _workflow_error(
                request,
                ErrorCategory.IDEMPOTENCY_MISMATCH,
                "idempotency_mismatch",
                "Idempotency key was already used with a different command.",
            )
        stored = self._repository.find_receipt(
            request.idempotency_key,
            for_update=True,
        )
        if stored is not None:
            return _matched_receipt(request, command_fingerprint, stored)
        if claim_state is CommandClaimState.MATCHED:
            raise _workflow_error(
                request,
                ErrorCategory.INTERNAL,
                "idempotency_evidence_incomplete",
                "The command claim exists without its receipt.",
            )
        return None

    def _fresh_preview(self, request, facts, staff_ids):
        if facts.order.case_no != request.case_no:
            raise _workflow_error(
                request,
                ErrorCategory.CONFLICT,
                "order_case_mismatch",
                "The locked Orders root belongs to another case.",
            )
        _validate_locked_staff_set(request, facts, staff_ids)
        _validate_versions(request, facts)
        preview = self._build_preview(facts, request.proposed_terms,
                                      request.replacement_service_dates,
                                      request.replacement_allocations, request.floor_fee_correction,
                                      request.allow_started_service_change, request.replacement_assignment_dates)
        if preview.requires_formal_apply != request.requires_formal_apply:
            raise _workflow_error(
                request,
                ErrorCategory.CONFLICT,
                "terms_apply_mode_changed",
                "The Terms Apply mode changed after Preview.",
            )
        if preview.fingerprint != request.preview_fingerprint:
            raise _workflow_error(
                request,
                ErrorCategory.CONFLICT,
                "stale_preview",
                "The business facts changed after Preview.",
            )
        _raise_if_impacts_blocked(request, preview)
        return preview

    def _build_preview(self, facts, proposed_terms, replacement_service_dates=None,
                       replacement_allocations=(), floor_fee_correction=False,
                       allow_started_service_change=False, replacement_assignment_dates=()):
        proposed_terms = facts.prepared_order_terms or proposed_terms
        floor_fee_correction = (floor_fee_correction
            or facts.order.is_historical_in_service_floor_fee_change(proposed_terms))
        validate_terms_change(facts.order, proposed_terms, floor_fee_correction=floor_fee_correction)
        if ((facts.order.service_data_locked or facts.order.historical_service_completed) and not floor_fee_correction
                and is_unique_cooking_requirement_correction(facts.order.terms, proposed_terms)
                and (not facts.order.historical_terms_correction_available
                    or facts.order.terms.requires_cooking != proposed_terms.requires_cooking)
                and replacement_service_dates is None and not replacement_allocations
                and not replacement_assignment_dates and not allow_started_service_change):
            scheduling = build_preassignment_cooking_correction_candidate(
                replace(facts.scheduling, segments=()), facts.order.terms, proposed_terms,
            )
            lifecycle = build_financial_correction_lifecycle_impact(
                facts.lifecycle, facts.actual_end_date, self._clock.now(),
            )
            return OrderTermsPreview(
                facts.order.terms, proposed_terms, scheduling, facts.order.version,
                facts.scheduling.aggregate_version, facts.scheduling.generation_number,
                facts.client_finance.account_version if facts.client_finance else None,
                facts.payroll.payroll_version if facts.payroll else None,
                None, None, lifecycle, facts.planned_end_date, None,
                facts.confirmed_service_date_version, False,
                fingerprint_payload({'cooking': proposed_terms.canonical_payload(),
                    'order_version': facts.order.version,
                    'scheduling_version': facts.scheduling.aggregate_version}), False,
                previous_planned_end_date=facts.planned_end_date,
            )
        historical_contract = facts.order.historical_terms_correction_available and not floor_fee_correction
        if not historical_contract:
            _validate_started_service_change(
                facts, proposed_terms, replacement_service_dates, allow_started_service_change,
            )
        if replacement_assignment_dates and (not allow_started_service_change or replacement_service_dates is None):
            raise ValueError("started_service_change_scope")
        if floor_fee_correction and (replacement_service_dates is not None or replacement_allocations):
            raise ValueError("floor_fee_correction_must_only_change_fee")
        if historical_contract or facts.historical_correction is not None:
            if facts.ordered_pricing_change is not None:
                raise ValueError("historical_terms_scheduling_change_conflict")
            if not floor_fee_correction and not historical_contract:
                raise ValueError('historical_closed_service_requires_floor_fee_correction')
            if historical_contract and (replacement_service_dates is not None or replacement_allocations
                    or replacement_assignment_dates or allow_started_service_change):
                raise ValueError("historical_terms_scheduling_change_conflict")
            if historical_contract and facts.planned_service_dates and (
                proposed_terms.service_time != facts.order.terms.service_time
                or proposed_terms.service_hours_per_day != facts.order.terms.service_hours_per_day
                or proposed_terms.service_day_quotas != facts.order.terms.service_day_quotas
            ):
                raise ValueError("historical_terms_scheduling_change_conflict")
            scheduling = build_preassignment_terms_candidate(
                replace(facts.scheduling, segments=(), service_started=False),
                facts.order.terms, proposed_terms,
            )
            lifecycle = build_financial_correction_lifecycle_impact(facts.lifecycle, facts.actual_end_date, self._clock.now())
            plan = facts.historical_correction
            client_version = facts.client_finance.account_version if facts.client_finance is not None else None
            payroll_version = facts.payroll.payroll_version if facts.payroll is not None else None
            return OrderTermsPreview(facts.order.terms, proposed_terms, scheduling, facts.order.version,
                facts.scheduling.aggregate_version, facts.scheduling.generation_number, client_version, payroll_version,
                None, None, lifecycle, facts.planned_end_date, None, facts.confirmed_service_date_version, False,
                fingerprint_payload({('historical_terms_correction' if historical_contract else 'historical_floor_fee_correction'):
                    asdict(plan) if plan is not None else None, 'before': facts.order.terms.canonical_payload(),
                    'after': proposed_terms.canonical_payload(), 'order_version': facts.order.version,
                    'scheduling_version': facts.scheduling.aggregate_version}), True, plan,
                previous_planned_end_date=facts.planned_end_date)
        schedule_days = sum(
            len(segment.official_service_dates) or segment.service_day_count
            for segment in facts.scheduling.segments
        )
        contracted_days_only = (
            bool(facts.scheduling.segments)
            and replacement_service_dates is None
            and not replacement_allocations
            and not allow_started_service_change
            and not floor_fee_correction
            and proposed_terms.service_days != facts.order.terms.service_days
            and not (proposed_terms.service_day_quotas or facts.order.terms.service_day_quotas)
            and proposed_terms.planned_start_date == facts.order.terms.planned_start_date
            and proposed_terms.service_hours_per_day == facts.order.terms.service_hours_per_day
            and proposed_terms.service_time == facts.order.terms.service_time
            and proposed_terms.floor_fee == facts.order.terms.floor_fee
            and proposed_terms.requires_cooking == facts.order.terms.requires_cooking
        )
        if contracted_days_only:
            schedule_terms = replace(proposed_terms, service_days=schedule_days)
            scheduling = _scheduling_candidate(facts, schedule_terms, preserve_assignment_dates=True)
            lifecycle = replace(
                build_financial_correction_lifecycle_impact(
                    facts.lifecycle, facts.actual_end_date, self._clock.now(),
                ),
                alert_codes=("schedule_recheck_recommended",),
            )
            return replace(
                _preview_result(
                    facts, proposed_terms, scheduling, None, None, lifecycle,
                    preserve_confirmed_dates=True,
                ),
                planned_end_date=facts.planned_end_date,
            )
        reuse_schedule_on_amount_change = (
            bool(facts.scheduling.segments)
            and replacement_service_dates is None
            and not replacement_allocations
            and not allow_started_service_change
            and proposed_terms.service_days == facts.order.terms.service_days
            and proposed_terms.service_days != schedule_days
            and not (proposed_terms.service_day_quotas or facts.order.terms.service_day_quotas)
            and proposed_terms.planned_start_date == facts.order.terms.planned_start_date
            and proposed_terms.service_hours_per_day == facts.order.terms.service_hours_per_day
            and proposed_terms.service_time == facts.order.terms.service_time
        )
        effective_schedule_terms = (
            replace(proposed_terms, service_days=schedule_days)
            if reuse_schedule_on_amount_change
            else proposed_terms
        )
        replacement_start = min(facts.planned_service_dates, default=facts.lifecycle.actual_start_date)
        adjusted_shortening = None
        source_slices = getattr(facts.client_finance, "financial_service_slices", ())
        if source_slices and allow_started_service_change and replacement_service_dates is not None:
            if facts.early_end_reconciliation_allowed is not True:
                raise ValueError("pricing_service_plan_accounting_frozen")
            if getattr(facts.payroll, "financial_service_slices", ()) != source_slices:
                raise ValueError("ordered_adjusted_shortening_requires_complete_source_days")
            adjusted_shortening = build_adjusted_shortening(
                facts, effective_schedule_terms, replacement_service_dates, replacement_allocations,
                replacement_assignment_dates, source_slices,
            )
            from domains.payroll.calculation import allocate_original_floor_fee
            # The revised contract keeps its original total floor fee. Allocate
            # that total on retained financial days, never physical row count.
            floor_fees = allocate_original_floor_fee(effective_schedule_terms.floor_fee, adjusted_shortening.slices)
            adjusted_shortening = replace(adjusted_shortening, original_assignment_floor_fees=floor_fees)
            scheduling = adjusted_shortening.scheduling
            facts = replace(facts,
                client_finance=replace(facts.client_finance, financial_service_slices=adjusted_shortening.slices),
                payroll=replace(facts.payroll, financial_service_slices=adjusted_shortening.slices,
                                original_assignment_floor_fees=floor_fees),
            )
        else:
            candidate_facts = _replacement_facts(
                facts, effective_schedule_terms, replacement_service_dates, replacement_allocations,
                actual_start_date=replacement_start if allow_started_service_change else None,
                assignment_dates=replacement_assignment_dates,
            )
            scheduling = _scheduling_candidate(
                candidate_facts, effective_schedule_terms,
                preserve_assignment_dates=allow_started_service_change or reuse_schedule_on_amount_change,
            )
        change_identity = f"terms:{scheduling.case_no}:{scheduling.generation_number}"
        reuses_assignments = bool(scheduling.assignments) and (
            proposed_terms.service_time == facts.order.terms.service_time
            and proposed_terms.service_day_quotas == facts.order.terms.service_day_quotas
            and not _scheduling_replacement_required(facts.scheduling, scheduling, facts.planned_service_dates))
        actual_start = (
            min((day for assignment in scheduling.assignments for day in assignment.service_dates), default=None)
            if not reuses_assignments else None
        )
        if reuses_assignments:
            change_identity = f"terms:{facts.order.case_no}:order:{facts.order.version + 1}"
        if floor_fee_correction:
            change_identity = f"floor-fee:{facts.order.case_no}:order:{facts.order.version + 1}"
        early_end_reconciled = False
        started_service_reconciled = False
        if not facts.scheduling.segments:
            accounting_freeze_reminder = None
            change_identity = f"terms:{scheduling.case_no}:order:{facts.order.version + 1}"
            if facts.client_finance is None and facts.payroll is None:
                client_finance = None
                payroll = None
                lifecycle = build_preassignment_terms_lifecycle_impact(
                    facts.lifecycle,
                    scheduling,
                    self._clock.now(),
                )
            else:
                if (replacement_service_dates is None and facts.confirmed_service_date_version is not None
                        and proposed_terms.service_days != facts.order.terms.service_days):
                    raise ValueError("confirmed_service_dates_reconfirmation_required")
                day_shift = (proposed_terms.planned_start_date - facts.order.terms.planned_start_date).days
                finance_dates = (
                    replacement_service_dates if replacement_service_dates is not None else
                    tuple(value + timedelta(days=day_shift) for value in facts.confirmed_service_dates)
                    if facts.confirmed_service_date_version is not None else facts.preassignment_finance_service_dates
                )
                client_finance = build_preassignment_client_finance_terms_impact(
                    facts.client_finance, facts.order.terms, proposed_terms, scheduling, change_identity,
                    service_dates=finance_dates,
                )
                payroll = build_preassignment_payroll_noop(
                    facts.payroll, scheduling, proposed_terms, change_identity
                ) if facts.payroll is not None else None
                lifecycle = build_terms_lifecycle_impact(
                    replace(facts.lifecycle, deposit_gate_override_active=
                            deposit_gate_override_survives_terms_impact(
                                cast(ClientFinanceTermsSourceFacts, facts.client_finance), client_finance)),
                    proposed_terms,
                    scheduling,
                    client_finance.settlement,
                    self._clock.now(),
                ) if payroll is not None else build_preassignment_terms_lifecycle_impact(
                    facts.lifecycle, scheduling, self._clock.now(),
                )
        else:
            if facts.client_finance is None or facts.payroll is None:
                raise ValueError("assigned_terms_downstream_facts_required")
            lifecycle_facts = facts.lifecycle
            finance_facts = facts.client_finance
            if actual_start is not None:
                lifecycle_facts = replace(lifecycle_facts, actual_start_date=actual_start)
                finance_facts = replace(finance_facts, effective_start_date=actual_start)
            shorten_started = (
                allow_started_service_change
                and facts.order.terms.service_days > effective_schedule_terms.service_days
            )
            # A root closure, manual client amount or unsupported cash history is
            # authoritative even when the ordinary accounting freeze is absent.
            started_volume_change = allow_started_service_change and (
                shorten_started or _started_service_volume_changed(facts, effective_schedule_terms, scheduling)
            )
            may_reconcile = started_volume_change and facts.early_end_reconciliation_allowed is True
            if may_reconcile:
                client_finance = build_client_finance_terms_impact(
                    finance_facts, effective_schedule_terms, scheduling, change_identity,
                    settle_full_subsidy=True, settle_split_shortening=shorten_started,
                    reconcile_started_service_change=True,
                )
                if not client_finance.blockers:
                    payroll = build_payroll_early_end_impact(
                        facts.payroll, scheduling, effective_schedule_terms, change_identity,
                        protected_obligation_ids=facts.protected_payroll_obligation_ids,
                        split_subsidy_ntd=client_finance.early_end_split_subsidy_ntd,
                        full_subsidy=client_finance.early_end_full_subsidy,
                        prior_unestablished_funding_deferred=finance_facts.unestablished_split_funding_deferred,
                        reuse_existing_assignments=reuses_assignments,
                    )
                    started_service_reconciled = True
                    early_end_reconciled = shorten_started
                    accounting_freeze_reminder = (
                        "已保留受保護帳務；未收期款、未付月嫂薪資及補助依本次服務量變更重算，退款依正式完工時刻結算。"
                        if facts.accounting_frozen or facts.protected_payroll_obligation_ids else None
                    )
                    if "staff_funding_review_required" in payroll.blockers:
                        accounting_freeze_reminder = (
                            "補助分攤缺乏可核對的計算依據，請先核對後再調整服務條件；未變更帳務。"
                        )
                    elif payroll.early_end_funding_review_required:
                        accounting_freeze_reminder = (
                            "已重算可安全調整的未結帳務；受保護月嫂款項的補助分攤仍有差額，"
                            "請人工核對，不改已付或人工金額。"
                        )
                    settlement = client_finance.settlement
                else:
                    # Unsupported downstream history remains protected.
                    client_finance = payroll = None
                    accounting_freeze_reminder = ACCOUNTING_FREEZE_REMINDER
                    settlement = _frozen_client_settlement(finance_facts)
                lifecycle = build_terms_lifecycle_impact(
                    lifecycle_facts, _adjusted_completion_terms(effective_schedule_terms, adjusted_shortening), scheduling,
                    settlement, self._clock.now(),
                    coordinated_final_day=_adjusted_final_day_is_coordinated(adjusted_shortening),
                )
            elif (facts.accounting_frozen or
                  (started_volume_change and facts.early_end_reconciliation_allowed is False)) and not floor_fee_correction:
                client_finance = None
                payroll = None
                lifecycle = build_terms_lifecycle_impact(
                    lifecycle_facts,
                    effective_schedule_terms,
                    scheduling,
                    _frozen_client_settlement(finance_facts),
                    self._clock.now(),
                )
                accounting_freeze_reminder = ACCOUNTING_FREEZE_REMINDER
            else:
                client_finance = build_client_finance_terms_impact(
                    finance_facts, effective_schedule_terms, scheduling, change_identity
                )
                payroll_builder = build_payroll_rate_correction_impact if reuses_assignments else build_payroll_terms_impact
                payroll = payroll_builder(
                    facts.payroll, scheduling, effective_schedule_terms, change_identity
                )
                lifecycle = build_terms_lifecycle_impact(
                    replace(lifecycle_facts, deposit_gate_override_active=
                            deposit_gate_override_survives_terms_impact(finance_facts, client_finance)),
                    effective_schedule_terms,
                    scheduling,
                    client_finance.settlement,
                    self._clock.now(),
                )
                accounting_freeze_reminder = None
        if floor_fee_correction:
            lifecycle = build_financial_correction_lifecycle_impact(
                facts.lifecycle, facts.actual_end_date, self._clock.now())
        result = _preview_result(facts, proposed_terms, scheduling, client_finance, payroll, lifecycle,
                                 replacement_service_dates,
                                 accounting_freeze_reminder=accounting_freeze_reminder,
                                 adjusted_shortening=adjusted_shortening)
        if adjusted_shortening is not None:
            result = replace(result, adjusted_shortening=adjusted_shortening,
                fingerprint=fingerprint_payload({"terms_preview": result.fingerprint.value,
                    "retained_source_before": tuple(part.canonical_payload() for part in adjusted_shortening.before_slices)}))
        if facts.ordered_pricing_change is not None:
            if accounting_freeze_reminder is not None and not started_service_reconciled:
                raise ValueError("pricing_service_plan_accounting_frozen")
            result = replace(result, requires_formal_apply=True, ordered_pricing_change=facts.ordered_pricing_change,
                             fingerprint=fingerprint_payload({"terms_preview": result.fingerprint.value,
                                 "ordered_pricing": facts.ordered_pricing_change.canonical_payload()}))
        result = replace(result, actual_start_date=actual_start, early_end_accounting_reconciled=early_end_reconciled,
                         started_service_accounting_reconciled=started_service_reconciled)
        if floor_fee_correction:
            if result.scheduling_replacement_required:
                raise ValueError("floor_fee_correction_service_facts_conflict")
            result = replace(result, planned_end_date=facts.planned_end_date,
                             requires_formal_apply=True,
                             fingerprint=fingerprint_payload({"floor_fee_correction": True,
                                 "preview": result.fingerprint.value, "before": facts.order.terms.canonical_payload(),
                                 "planned_end_date": facts.planned_end_date.isoformat() if facts.planned_end_date else None}))
        if allow_started_service_change:
            result = replace(result, requires_formal_apply=True, fingerprint=fingerprint_payload({
                "allow_started_service_change": True, "preview": result.fingerprint.value,
                **({"early_end_accounting_reconciled": True} if early_end_reconciled else
                   {"started_service_accounting_reconciled": True} if started_service_reconciled else {}),
            }))
        return result

    def _persist_ordinary(self, request, preview, receipt):
        self._repository.update_order_terms(
            OrderTermsPersistenceCommand(
                case_no=request.case_no,
                terms=preview.after,
                expected_order_version=preview.order_version,
                resulting_order_version=receipt.order_version,
                planned_end_date=preview.planned_end_date,
                actual_end_date=preview.lifecycle_impact.actual_end_date,
                lifecycle_status=preview.lifecycle_impact.after_status,
            )
        )

        return self._sync_matching_plan(request, preview, receipt)

    def _sync_matching_plan(self, request, preview, receipt):
        if (preview.before.planned_start_date == preview.after.planned_start_date
                and preview.before.service_days == preview.after.service_days
                and preview.previous_planned_end_date == preview.planned_end_date
                and preview.confirmed_service_date_candidate is None):
            return receipt
        sync = getattr(self._repository, "sync_matching_plan", None)
        if sync is None:
            return receipt
        result = sync(
            request.case_no, actor=request.actor.actor_id,
            sync_client_due_dates=not _terms_owns_finance_write(preview),
        )
        receipt = _merge_date_finance_receipt(receipt, result)
        return replace(receipt, matching_plan_sync=result)

    def _persist(self, request, preview, command_fingerprint, receipt):
        event_id = self._repository.append_terms_event(request, preview)
        if preview.historical_correction is not None:
            self._repository.persist_historical_correction(preview.historical_correction, request)
        will_persist_payroll_impact = (
            preview.payroll_impact is not None
            and _payroll_impact_mutates(preview.payroll_impact)
        )
        scheduling_receipt_id = None
        if preview.scheduling_replacement_required:
            scheduling_result = self._repository.replace_scheduling_generation(
                SchedulingReplacementCommand(
                    candidate=preview.scheduling,
                    command_family="orders_terms_rebuild",
                    expected_order_version=preview.order_version,
                    command_fingerprint=command_fingerprint,
                    preview_fingerprint=preview.fingerprint,
                    idempotency_key=request.idempotency_key,
                    actor=request.actor,
                    reason=request.reason,
                    correlation_id=request.correlation_id,
                    service_time=preview.after.service_time,
                    service_day_quotas=preview.after.service_day_quotas,
                    financial_service_slices=preview.adjusted_shortening.slices if preview.adjusted_shortening else (),
                    financial_source_fingerprint=(
                        fingerprint_payload({"financial_service_slices": tuple(part.canonical_payload() for part in preview.adjusted_shortening.before_slices)}).value
                        if preview.adjusted_shortening else None
                    ),
                    financial_floor_fee=preview.after.floor_fee if preview.adjusted_shortening else None,
                    original_assignment_floor_fees=(preview.adjusted_shortening.original_assignment_floor_fees
                                                     if preview.adjusted_shortening else ()),
                    preserve_leave_occupancy=request.allow_started_service_change,
                    actual_start_date=preview.actual_start_date,
                    carry_existing_payroll_rates=(
                        bool(preview.scheduling.assignments)
                        and (_started_service_reconciled(preview) or not will_persist_payroll_impact)
                    ),
                )
            )
            scheduling_receipt_id = scheduling_result.scheduling_receipt_id
            assignment_resolution = scheduling_result.assignment_resolution
        else:
            assignment_resolution = _existing_assignment_resolution(preview.scheduling)
        if not _started_service_reconciled(preview) and preview.ordered_pricing_change is None:
            self._persist_financial_impacts(request, preview, event_id, assignment_resolution)
        lifecycle_event_id = self._repository.persist_lifecycle_impact(
            LifecycleImpactPersistenceCommand(
                candidate=preview.lifecycle_impact,
                expected_order_version=preview.order_version,
                resulting_order_version=receipt.order_version,
                client_settlement_fingerprint=(
                    preview.client_finance_impact.settlement.fingerprint
                    if preview.client_finance_impact is not None
                    else None
                ),
                idempotency_key=request.idempotency_key,
                actor=request.actor,
                reason=request.reason,
                correlation_id=request.correlation_id,
                trigger_event="terms_changed",
                actual_start_date=preview.actual_start_date,
            )
        )
        self._repository.update_order_terms(
            OrderTermsPersistenceCommand(
                case_no=request.case_no,
                terms=preview.after,
                expected_order_version=preview.order_version,
                resulting_order_version=receipt.order_version,
                planned_end_date=preview.planned_end_date,
                actual_end_date=preview.lifecycle_impact.actual_end_date,
                lifecycle_status=preview.lifecycle_impact.after_status,
                actual_start_date=preview.actual_start_date,
            )
        )
        if preview.ordered_pricing_change is not None:
            self._repository.persist_ordered_pricing_change(request, preview, receipt.order_version)
        if preview.confirmed_service_date_candidate is not None:
            date_receipt = self._repository.replace_confirmed_service_dates(
                preview.confirmed_service_date_candidate,
                request,
                command_fingerprint,
                sync_client_due_dates=not _terms_owns_finance_write(preview),
            )
            receipt = _merge_date_finance_receipt(receipt, date_receipt)
        # The government estimate and completion refund resolve from the
        # effective order dates, so do not read the pre-shortening projection.
        if _started_service_reconciled(preview) or preview.ordered_pricing_change is not None:
            self._persist_financial_impacts(request, preview, event_id, assignment_resolution)
        receipt = self._sync_matching_plan(request, preview, receipt)
        self._repository.save_receipt(
            OrderTermsReceiptPersistenceCommand(
                key=request.idempotency_key,
                stored_receipt=StoredTermsReceipt(command_fingerprint, receipt),
                terms_event_id=event_id,
                scheduling_receipt_id=scheduling_receipt_id,
                lifecycle_event_id=lifecycle_event_id,
                correlation_id=request.correlation_id,
                split_shortening_coverage_target=getattr(
                    preview.client_finance_impact, "split_shortening_coverage_target", None,
                ),
                early_end_accounting_reconciled=preview.early_end_accounting_reconciled,
                early_end_split_basis=_early_end_split_basis(preview),
                early_end_funding_review_ntd=(
                    _started_service_funding_review(preview) if preview.early_end_accounting_reconciled else None
                ),
                started_service_accounting_reconciled=(
                    _started_service_reconciled(preview) and not preview.early_end_accounting_reconciled
                ),
                started_service_refund_basis=_started_service_refund_basis(preview),
                started_service_refund_deferred=(
                    _defer_refund_until_completion(preview, request, self._clock.now())
                    if _started_service_reconciled(preview) and not preview.early_end_accounting_reconciled else None
                ),
                started_service_funding_review_ntd=(
                    _started_service_funding_review(preview) if not preview.early_end_accounting_reconciled else None
                ),
                unestablished_split_funding_deferred_version=(
                    preview.client_finance_impact.early_end_split_scheme_version
                    if _started_service_reconciled(preview) and preview.client_finance_impact is not None
                    and preview.payroll_impact is not None and preview.payroll_impact.early_end_funding_deferred
                    else None
                ),
            )
        )
        return receipt

    def _persist_financial_impacts(self, request, preview, event_id, assignment_resolution):
        if preview.client_finance_impact is not None and _client_finance_impact_mutates(preview.client_finance_impact):
            evaluation_at = self._clock.now()
            self._repository.persist_client_finance_impact(
                ClientFinanceImpactPersistenceCommand(
                    candidate=preview.client_finance_impact,
                    idempotency_key=request.idempotency_key,
                    actor=request.actor,
                    reason=request.reason,
                    correlation_id=request.correlation_id,
                    source_event_family=_TERMS_SOURCE_EVENT_FAMILY,
                    source_event_id=event_id,
                    completion_correction_end_date=_completion_correction_end_date(preview, request, evaluation_at),
                    defer_refund_until_completion=_defer_refund_until_completion(preview, request, evaluation_at),
                    projected_recalculation_end_date=(
                        preview.lifecycle_impact.actual_end_date
                        if _started_service_reconciled(preview) and not preview.early_end_accounting_reconciled else None
                    ),
                )
            )
        if preview.payroll_impact is not None and _payroll_impact_mutates(preview.payroll_impact):
            self._repository.persist_payroll_impact(
                PayrollImpactPersistenceCommand(
                    candidate=preview.payroll_impact,
                    assignment_resolution=assignment_resolution,
                    idempotency_key=request.idempotency_key,
                    actor=request.actor,
                    reason=request.reason,
                    correlation_id=request.correlation_id,
                    source_event_id=event_id,
                    reuse_existing_assignments=(
                        not preview.scheduling_replacement_required
                    ),
                    early_end_unpaid_only=_started_service_reconciled(preview),
                )
            )

def _started_service_reconciled(preview):
    return preview.early_end_accounting_reconciled or getattr(preview, "started_service_accounting_reconciled", False)


def _started_service_funding_review(preview):
    payroll = preview.payroll_impact
    return (payroll.early_end_unallocated_subsidy_ntd
            if _started_service_reconciled(preview) and payroll is not None
            and payroll.early_end_funding_review_required else None)


def _started_service_refund_basis(preview):
    if not _started_service_reconciled(preview) or preview.early_end_accounting_reconciled:
        return None
    candidate = preview.client_finance_impact
    end = preview.lifecycle_impact.actual_end_date
    if candidate is None or end is None or candidate.started_service_scheme_version is None:
        return None
    payable = (0 if candidate.early_end_full_subsidy else candidate.early_end_split_self_pay_ntd
               if candidate.started_service_scheme == "split" else candidate.early_end_non_split_payable_ntd)
    if payable is None or (candidate.started_service_scheme == "split"
                            and candidate.early_end_split_subsidy_ntd is None):
        return None
    return (payable, sum(stage.amount.amount for stage in candidate.stage_plans),
            candidate.early_end_split_subsidy_ntd, end, candidate.started_service_scheme,
            candidate.started_service_scheme_version,
            sum(len(item.service_dates) for item in preview.scheduling.assignments))


def _adjusted_completion_terms(terms, adjustment):
    if adjustment is None:
        return terms
    last = max(part.effective_date for part in adjustment.slices)
    hours = sum((part.hours for part in adjustment.slices if part.effective_date == last), Decimal(0))
    return replace(terms, service_time=terms.service_time.for_daily_hours(hours))



def _adjusted_final_day_is_coordinated(adjustment):
    if adjustment is None:
        return False
    last = max(part.effective_date for part in adjustment.slices)
    parts = tuple(part for part in adjustment.slices if part.effective_date == last)
    # The receipt records volume, not a new agreed clock interval. Scheduling
    # treats split/merged/moved final days as coordinated until Taipei day end.
    return not (len(parts) == 1 and parts[0].source_date == last
                and parts[0].offset == 0 and parts[0].hours == parts[0].source_day_hours
                and all(last not in dict(item.service_hours_overrides)
                        for item in adjustment.scheduling.assignments))

def _started_service_volume_changed(facts, after_terms, scheduling):
    """Compare financially meaningful effective shifts, not a bare date move."""
    before_terms = facts.order.terms
    if (before_terms.service_days != after_terms.service_days
            or before_terms.service_hours_per_day != after_terms.service_hours_per_day
            or before_terms.service_day_quotas != after_terms.service_day_quotas
            or before_terms.ordered_pricing_choices != after_terms.ordered_pricing_choices):
        return True
    holidays = set(getattr(facts.client_finance, "double_pay_dates", ())) | set(getattr(facts.payroll, "double_pay_dates", ()))
    before_shifts = []
    offset = 0
    for segment in sorted(facts.scheduling.segments, key=lambda item: item.sequence):
        dates = segment.official_service_dates or facts.planned_service_dates[offset:offset+segment.service_day_count]
        offset += segment.service_day_count
        overrides = dict(segment.service_hours_overrides)
        before_shifts.extend((day, segment.staff_id, Decimal(str(overrides.get(day, before_terms.service_hours_per_day))),
                              day in holidays) for day in dates)
    after_shifts = []
    for item in scheduling.assignments:
        overrides = dict(item.service_hours_overrides)
        after_shifts.extend((day, item.staff_id, Decimal(str(overrides.get(day, after_terms.service_hours_per_day))),
                             day in holidays) for day in item.service_dates)
    # Ordered signature preserves tier cutoff and holiday placement/ownership.
    signature = lambda shifts: tuple(value[1:] for value in sorted(shifts))
    return signature(before_shifts) != signature(after_shifts)


def _early_end_split_basis(preview):
    finance = preview.client_finance_impact
    end = preview.lifecycle_impact.actual_end_date
    if (not preview.early_end_accounting_reconciled or finance is None or end is None
            or finance.early_end_split_self_pay_ntd is None
            or finance.early_end_split_subsidy_ntd is None
            or finance.early_end_split_scheme_version is None):
        return None
    return (
        finance.early_end_split_self_pay_ntd,
        finance.early_end_split_subsidy_ntd,
        sum(stage.amount.amount for stage in finance.stage_plans),
        end,
        finance.early_end_split_scheme_version,
    )


def service_quantity_lock_reason(service_started, status):
    if not service_started:
        return None
    return ("service_started" if status == OrderLifecycleStatus.IN_SERVICE
            else "service_started_replacement_blocked")


def _validate_started_service_change(facts, terms, replacement_dates, allow_change):
    current = facts.order.terms
    quantity_changed = (
        terms.service_days != current.service_days
        or terms.service_hours_per_day != current.service_hours_per_day
        or terms.service_time != current.service_time
        or terms.service_day_quotas != current.service_day_quotas
        or terms.ordered_pricing_choices != current.ordered_pricing_choices
        or replacement_dates is not None
    )
    lock_reason = service_quantity_lock_reason(facts.scheduling.service_started, facts.lifecycle.current_status)
    if allow_change:
        if (lock_reason != "service_started" or facts.lifecycle.cancellation_effective
                or facts.lifecycle.actual_start_date is None):
            raise ValueError("started_service_change_unavailable")
        if replace(terms, service_days=current.service_days, service_hours_per_day=current.service_hours_per_day,
                   service_time=current.service_time, service_day_quotas=current.service_day_quotas,
                   ordered_pricing_choices=current.ordered_pricing_choices) != current:
            raise ValueError("started_service_change_scope")
        if not quantity_changed:
            raise ValueError("started_service_change_required")
    elif lock_reason and replacement_dates is not None:
        raise ValueError("service_started_replacement_blocked")
    elif lock_reason == "service_started" and (quantity_changed or terms.planned_start_date != current.planned_start_date):
        raise ValueError("started_service_change_unlock_required")


def _replacement_facts(facts, terms, dates, allocations, *, actual_start_date=None, assignment_dates=()):
    if dates is None:
        if allocations:
            raise ValueError("confirmed_service_dates_reconfirmation_required")
        return facts
    if facts.confirmed_service_date_version is None and not facts.scheduling.segments:
        raise ValueError("preassignment_replacement_not_required")
    # The same target count is used for dates and Scheduling, before any writer runs.
    ConfirmedServiceDateCandidate(facts.order.case_no, facts.order.version,
                                 facts.scheduling.aggregate_version, dates, terms.service_days)
    anchor_date = actual_start_date or terms.planned_start_date
    if actual_start_date is not None and dates[0] != actual_start_date:
        raise ValueError("replacement_actual_start_conflict")
    segments = facts.scheduling.segments
    maximum_offset = terms.service_days + 29
    if actual_start_date is not None:
        # Match the started-service replacement calendar, including saved dates
        # beyond the default horizon. Work with offsets to avoid date overflow.
        assigned_dates = tuple(day for segment in segments for day in segment.official_service_dates)
        current_dates = assigned_dates or facts.confirmed_service_dates
        maximum_offset = max(
            terms.service_days * 4 + 30,
            (max(current_dates, default=anchor_date) - anchor_date).days,
        )
    if any(not 0 <= (d - anchor_date).days <= maximum_offset for d in dates):
        raise ValueError("replacement_service_date_outside_selectable_range")
    if segments:
        counts = dict(allocations)
        if (len(counts) != len(allocations)
                or set(counts) != {s.assignment_id for s in segments}
                or any(type(n) is not int or n <= 0 for n in counts.values())
                or sum(counts.values()) != terms.service_days):
            raise ValueError("scheduling_reallocation_required")
        dates_by_assignment = dict(assignment_dates)
        if actual_start_date is not None and (
            len(dates_by_assignment) != len(assignment_dates)
            or dates_by_assignment.keys() != counts.keys()
            or any(len(selected) != counts[key] for key, selected in dates_by_assignment.items())
            or tuple(sorted(day for selected in dates_by_assignment.values() for day in selected)) != dates
        ):
            raise ValueError("replacement_assignment_dates_invalid")
        rebuilt = []
        offset = 0
        for segment in sorted(segments, key=lambda s: s.sequence):
            count = counts[segment.assignment_id]
            segment_dates = (tuple(sorted(dates_by_assignment[segment.assignment_id]))
                             if actual_start_date is not None else dates[offset:offset + count])
            offset += count
            rebuilt.append(replace(segment, service_day_count=count,
                                   assigned_start_date=segment_dates[0],
                                   assigned_end_date=segment_dates[-1],
                                   official_service_dates=segment_dates,
                                   service_hours_overrides=tuple((day, hours) for day, hours in segment.service_hours_overrides
                                                                 if day in segment_dates)))
        segments = tuple(rebuilt)
    elif allocations:
        raise ValueError("scheduling_reallocation_required")
    # Dates already belong to the proposed start; avoid shifting them a second time.
    return replace(facts, order=replace(facts.order, terms=replace(
        facts.order.terms, planned_start_date=terms.planned_start_date)),
        scheduling=replace(facts.scheduling, segments=segments), planned_service_dates=dates)


def _scheduling_candidate(facts, proposed_terms, *, preserve_assignment_dates=False):
    if not facts.scheduling.segments:
        if is_unique_cooking_requirement_correction(
            facts.order.terms, proposed_terms
        ):
            return build_preassignment_cooking_correction_candidate(
                facts.scheduling,
                facts.order.terms,
                proposed_terms,
            )
        return build_preassignment_terms_candidate(
            facts.scheduling,
            facts.order.terms,
            proposed_terms,
        )
    day_shift = (
        proposed_terms.planned_start_date - facts.order.terms.planned_start_date
    ).days
    shifted_dates = tuple(
        value + timedelta(days=day_shift) for value in facts.planned_service_dates
    )
    shifted_segments = tuple(
        replace(
            segment,
            assigned_start_date=segment.assigned_start_date + timedelta(days=day_shift),
            assigned_end_date=segment.assigned_end_date + timedelta(days=day_shift),
            official_service_dates=tuple(
                value + timedelta(days=day_shift)
                for value in segment.official_service_dates
            ),
            service_hours_overrides=tuple((day + timedelta(days=day_shift), hours)
                                          for day, hours in segment.service_hours_overrides),
        )
        for segment in facts.scheduling.segments
    )
    return build_generation_candidate(
        replace(facts.scheduling, segments=shifted_segments),
        proposed_terms,
        shifted_dates,
        preserve_assignment_dates=preserve_assignment_dates,
    )


def _frozen_client_settlement(source: ClientFinanceTermsSourceFacts) -> ClientSettlementProjection:
    by_stage = {item.payment_stage: item for item in source.existing_obligations}
    deposit = by_stage.get(PaymentStage.DEPOSIT)
    deposit_settled = bool(
        deposit is not None
        and (
            deposit.contracted_amount.is_zero
            or (deposit.formal_history_exists and deposit.net_settled_amount.amount >= deposit.contracted_amount.amount)
        )
    )
    all_settled = (
        bool(source.existing_obligations)
        and source.open_nonstage_obligation_count == 0
        and all(
            item.contracted_amount.is_zero
            or (item.formal_history_exists and item.net_settled_amount.amount >= item.contracted_amount.amount)
            for item in source.existing_obligations
        )
    )
    return ClientSettlementProjection(
        deposit_settled,
        all_settled,
        fingerprint_payload({
            "mode": "accounting_frozen",
            "deposit_settled": deposit_settled,
            "all_formal_obligations_settled": all_settled,
        }),
    )


def _preview_result(
    facts,
    proposed_terms,
    scheduling,
    client_finance,
    payroll,
    lifecycle,
    replacement_service_dates=None,
    *,
    preserve_confirmed_dates: bool = False,
    accounting_freeze_reminder: str | None = None,
    adjusted_shortening: AdjustedShortening | None = None,
):
    planned_end_date = _planned_end_date(
        scheduling,
        facts.planned_end_date,
        facts.order.terms,
        proposed_terms,
    )
    scheduling_replacement_required = (
        bool(scheduling.assignments) and (
            proposed_terms.service_time != facts.order.terms.service_time
            or proposed_terms.service_day_quotas != facts.order.terms.service_day_quotas
        )
    ) or _scheduling_replacement_required(
        facts.scheduling,
        scheduling,
        facts.planned_service_dates,
    )
    confirmed_service_date_candidate = (
        None
        if preserve_confirmed_dates
        else _confirmed_service_date_candidate(
            facts,
            proposed_terms,
            scheduling,
            scheduling_replacement_required,
            replacement_service_dates,
            adjusted_shortening=adjusted_shortening,
        )
    )
    if replacement_service_dates is not None:
        planned_end_date = replacement_service_dates[-1]
    requires_formal_apply = _requires_formal_apply(
        scheduling_replacement_required,
        client_finance,
        payroll,
        lifecycle,
        confirmed_service_date_candidate,
    )
    return OrderTermsPreview(
        before=facts.order.terms,
        after=proposed_terms,
        scheduling=scheduling,
        order_version=facts.order.version,
        scheduling_version=facts.scheduling.aggregate_version,
        scheduling_generation=facts.scheduling.generation_number,
        client_finance_version=(
            facts.client_finance.account_version
            if facts.client_finance is not None
            else None
        ),
        payroll_version=(
            facts.payroll.payroll_version if facts.payroll is not None else None
        ),
        client_finance_impact=client_finance,
        payroll_impact=payroll,
        lifecycle_impact=lifecycle,
        planned_end_date=planned_end_date,
        previous_planned_end_date=facts.planned_end_date,
        confirmed_service_date_candidate=confirmed_service_date_candidate,
        confirmed_service_date_current_version=facts.confirmed_service_date_version,
        scheduling_replacement_required=scheduling_replacement_required,
        requires_formal_apply=requires_formal_apply,
        fingerprint=fingerprint_payload(
            _preview_fingerprint_payload(
                facts,
                proposed_terms,
                scheduling,
                client_finance,
                payroll,
                lifecycle,
                planned_end_date,
                confirmed_service_date_candidate,
                scheduling_replacement_required,
                accounting_freeze_reminder=accounting_freeze_reminder,
            )
        ),
        accounting_freeze_reminder=accounting_freeze_reminder,
    )


def _preview_fingerprint_payload(
    facts,
    proposed_terms,
    scheduling,
    client_finance,
    payroll,
    lifecycle,
    planned_end_date,
    confirmed_service_date_candidate,
    scheduling_replacement_required,
    *,
    accounting_freeze_reminder: str | None = None,
):
    payload = {
        "case_no": facts.order.case_no,
        "terms": proposed_terms.canonical_payload(),
        "order_version": facts.order.version,
        "scheduling_version": facts.scheduling.aggregate_version,
        "client_finance_version": (
            facts.client_finance.account_version
            if facts.client_finance is not None
            else None
        ),
        "payroll_version": (
            facts.payroll.payroll_version if facts.payroll is not None else None
        ),
        "scheduling": _scheduling_payload(scheduling),
        "scheduling_replacement_required": scheduling_replacement_required,
        "client_finance": (
            client_finance.fingerprint.value if client_finance is not None else None
        ),
        "payroll": payroll.fingerprint.value if payroll is not None else None,
        "lifecycle": lifecycle.fingerprint.value,
        "requires_formal_apply": _requires_formal_apply(
            scheduling_replacement_required,
            client_finance,
            payroll,
            lifecycle,
            confirmed_service_date_candidate,
        ),
        "planned_end_date": (
            planned_end_date.isoformat()
            if planned_end_date is not None
            else None
        ),
        "confirmed_service_dates": (
            None
            if confirmed_service_date_candidate is None
            else {
                "current_version": facts.confirmed_service_date_version,
                "replacement_fingerprint": confirmed_service_date_candidate.fingerprint.value,
            }
        ),
    }
    if accounting_freeze_reminder is not None:
        payload["accounting_freeze_reminder"] = accounting_freeze_reminder
    return payload


def _scheduling_payload(scheduling):
    return tuple(
        (item.candidate_key, item.staff_id, tuple(value.isoformat() for value in item.service_dates))
        for item in scheduling.assignments
    )


def _build_receipt(preview):
    assignments = preview.scheduling.assignments
    scheduling_version = (
        preview.scheduling.resulting_aggregate_version
        if preview.scheduling_replacement_required
        else preview.scheduling_version
    )
    scheduling_generation = (
        preview.scheduling.generation_number
        if preview.scheduling_replacement_required
        else preview.scheduling_generation
    )
    return OrderTermsReceipt(
        preview.scheduling.case_no,
        preview.order_version + 1,
        scheduling_version,
        scheduling_generation,
        (
            preview.client_finance_version + int(preview.historical_correction.client_changed)
            if preview.historical_correction is not None and preview.client_finance_version is not None else
            preview.client_finance_impact.resulting_account_version
            if preview.requires_formal_apply and preview.client_finance_impact is not None
            else preview.client_finance_version
        ),
        (
            preview.payroll_version + int(preview.historical_correction.payroll_changed)
            if preview.historical_correction is not None and preview.payroll_version is not None else
            preview.payroll_impact.resulting_payroll_version
            if preview.requires_formal_apply and preview.payroll_impact is not None
            else preview.payroll_version
        ),
        preview.lifecycle_impact.after_status,
        (
            preview.requires_formal_apply
            and preview.lifecycle_impact.service_data_lock_should_exist
            and not preview.lifecycle_impact.service_data_lock_was_present
        ),
        preview.scheduling.cancelled_assignment_ids if preview.scheduling_replacement_required else (),
        tuple(item.candidate_key for item in assignments) if preview.scheduling_replacement_required else (),
        sum(len(item.service_dates) for item in assignments) if preview.scheduling_replacement_required else 0,
        sum(item.actual_hours for item in assignments) if preview.scheduling_replacement_required else 0,
        preview.fingerprint,
        accounting_freeze_reminder=preview.accounting_freeze_reminder,
    )


def _requires_formal_apply(
    scheduling_replacement_required,
    client_finance,
    payroll,
    lifecycle,
    confirmed_dates,
):
    return bool(
        scheduling_replacement_required
        or confirmed_dates is not None
        or (client_finance is not None and _client_finance_impact_mutates(client_finance))
        or (payroll is not None and _payroll_impact_mutates(payroll))
        or lifecycle.after_status != lifecycle.before_status
        or lifecycle.service_data_lock_should_exist != lifecycle.service_data_lock_was_present
        or lifecycle.alert_codes
    )


def _scheduling_replacement_required(facts, candidate, planned_service_dates):
    segments = tuple(sorted(facts.segments, key=lambda item: item.sequence))
    assignments = tuple(sorted(candidate.assignments, key=lambda item: item.sequence))
    if len(segments) != len(assignments):
        return True
    offset = 0
    for segment, assignment in zip(segments, assignments, strict=True):
        current_dates = segment.official_service_dates
        if not current_dates:
            current_dates = planned_service_dates[
                offset : offset + segment.service_day_count
            ]
        offset += segment.service_day_count
        if (
            assignment.source_assignment_id != segment.assignment_id
            or assignment.staff_id != segment.staff_id
            or assignment.sequence != segment.sequence
            or assignment.assigned_start_date != segment.assigned_start_date
            or assignment.assigned_end_date != segment.assigned_end_date
            or assignment.service_dates != current_dates
        ):
            return True
    return False


def _existing_assignment_resolution(candidate):
    identities = {
        assignment.candidate_key: assignment.source_assignment_id
        for assignment in candidate.assignments
        if assignment.source_assignment_id is not None
    }
    if not identities:
        return EmptyAssignmentIdentityResolution()
    if len(identities) != len(candidate.assignments):
        raise ValueError("existing assignment identity resolution is incomplete")
    return AssignmentIdentityResolution(identities)


def _planned_end_date(
    scheduling,
    current_planned_end_date,
    current_terms,
    proposed_terms,
):
    service_dates = tuple(
        value for item in scheduling.assignments for value in item.service_dates
    )
    if service_dates:
        return max(service_dates)
    day_shift = proposed_terms.planned_start_date - current_terms.planned_start_date
    service_day_delta = proposed_terms.service_days - current_terms.service_days
    if current_planned_end_date is None:
        if day_shift.days == 0 and service_day_delta == 0:
            return None
        return proposed_terms.planned_start_date + timedelta(
            days=proposed_terms.service_days - 1
        )
    return current_planned_end_date + day_shift + timedelta(days=service_day_delta)


def _confirmed_service_date_candidate(
    facts,
    proposed_terms,
    scheduling,
    scheduling_replacement_required,
    replacement_dates=None,
    *,
    adjusted_shortening: AdjustedShortening | None = None,
):
    scheduling_version = (
        scheduling.resulting_aggregate_version
        if scheduling_replacement_required
        else facts.scheduling.aggregate_version
    )
    if adjusted_shortening is not None:
        rows = tuple(sorted((day, item.staff_id, dict(item.service_hours_overrides).get(day))
                           for item in scheduling.assignments for day in item.service_dates))
        return AdjustedConfirmedServiceDateCandidate(
            facts.order.case_no, facts.order.version + 1, scheduling_version,
            tuple(day for day, _, _ in rows), proposed_terms.service_days, facts.confirmed_service_date_version,
            adjusted_shortening.slices, rows,
        )
    if replacement_dates is not None:
        return ConfirmedServiceDateCandidate(
            case_no=facts.order.case_no,
            order_version=facts.order.version + 1,
            scheduling_version=scheduling_version,
            service_dates=replacement_dates,
            contracted_service_days=proposed_terms.service_days,
            current_confirmed_version=facts.confirmed_service_date_version,
        )
    if facts.confirmed_service_date_version is None:
        return None
    if facts.order.terms.service_days != proposed_terms.service_days:
        raise ValueError("confirmed_service_dates_reconfirmation_required")
    day_shift = (
        proposed_terms.planned_start_date - facts.order.terms.planned_start_date
    ).days
    if day_shift == 0:
        return None
    shifted_dates = tuple(
        value + timedelta(days=day_shift)
        for value in facts.confirmed_service_dates
    )
    return ConfirmedServiceDateCandidate(
        case_no=facts.order.case_no,
        order_version=facts.order.version + 1,
        scheduling_version=scheduling_version,
        service_dates=shifted_dates,
        contracted_service_days=proposed_terms.service_days,
    )


def _terms_owns_finance_write(preview):
    impact = preview.client_finance_impact
    return impact is not None and _client_finance_impact_mutates(impact)


def _merge_date_finance_receipt(receipt, date_receipt):
    if date_receipt is None:
        return receipt
    version = date_receipt.accounting_due_date_account_version
    reminder = date_receipt.accounting_freeze_reminder
    return replace(
        receipt,
        client_finance_version=version if version is not None else receipt.client_finance_version,
        accounting_freeze_reminder=receipt.accounting_freeze_reminder or reminder,
    )


def _client_finance_impact_mutates(candidate):
    return candidate.resulting_account_version != candidate.expected_account_version


def _completion_correction_end_date(preview, request, evaluation_at=None):
    """Formal service end when this Apply may reconcile the refund.

    Terms only recomputes root facts: its lifecycle impact never marks
    service completion reached, and AutoCompleteOrderService alone
    persists the completion transition. A started-service save whose
    new formal schedule still ends in the future therefore never opens
    the refund gate here. When the new schedule's lifecycle
    completion_instant has already passed at the injected business
    clock, the last formal shift has ended, so the refund reconciles
    in this Apply's transaction without transitioning the order.
    """
    lifecycle = preview.lifecycle_impact
    end = getattr(lifecycle, "actual_end_date", None)
    if end is None:
        return None
    if lifecycle.after_status in {
        OrderLifecycleStatus.COMPLETED,
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
        OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
    }:
        return end
    completion_instant = getattr(lifecycle, "completion_instant", None)
    if (
        lifecycle.after_status is OrderLifecycleStatus.IN_SERVICE
        and getattr(request, "allow_started_service_change", False)
        and completion_instant is not None
        and evaluation_at is not None
        and evaluation_at >= completion_instant
    ):
        return end
    return None


def _defer_refund_until_completion(preview, request, evaluation_at=None):
    """Started-service saves adjust amounts; refunds wait for completion."""
    return bool(
        getattr(request, "allow_started_service_change", False)
        and preview.lifecycle_impact.after_status is OrderLifecycleStatus.IN_SERVICE
        and _completion_correction_end_date(preview, request, evaluation_at) is None
    )


def _payroll_impact_mutates(candidate):
    return candidate.resulting_payroll_version != candidate.expected_payroll_version


def _validate_versions(request, facts):
    values = (
        (request.expected_order_version.value, facts.order.version, "order"),
        (request.expected_scheduling_version.value, facts.scheduling.aggregate_version, "scheduling"),
        (
            _optional_version_value(request.expected_client_finance_version),
            facts.client_finance.account_version if facts.client_finance is not None else None,
            "client_finance",
        ),
        (
            _optional_version_value(request.expected_payroll_version),
            facts.payroll.payroll_version if facts.payroll is not None else None,
            "payroll",
        ),
    )
    for expected, current, domain in values:
        if expected == current:
            continue
        code = "client_finance_candidate_stale" if domain == "client_finance" else f"{domain}_version_conflict"
        raise _workflow_error(request, ErrorCategory.CONFLICT, code, f"The {domain} version changed before Apply.")


def _optional_version_value(value):
    return value.value if value is not None else None


def _validate_locked_staff_set(request, facts, staff_ids):
    current = {segment.staff_id for segment in facts.scheduling.segments}
    if current.issubset(set(staff_ids)):
        return
    raise _workflow_error(request, ErrorCategory.CONFLICT, "scheduling_lock_set_stale", "The impacted caregiver set expanded after preflight.")


def _raise_if_impacts_blocked(request, preview):
    blockers = tuple(sorted(
        set(preview.client_finance_impact.blockers if preview.client_finance_impact is not None else ())
        | set(preview.payroll_impact.blockers if preview.payroll_impact is not None else ())
    ))
    if not blockers:
        return
    raise _workflow_error(request, ErrorCategory.DOMAIN_BLOCKED, "terms_impact_blocked", "A downstream Domain blocked the Terms change.")


def _command_fingerprint(request):
    return fingerprint_payload({
        "case_no": request.case_no,
        "terms": request.proposed_terms.canonical_payload(),
        "order_version": request.expected_order_version.value,
        "scheduling_version": request.expected_scheduling_version.value,
        "client_finance_version": _optional_version_value(request.expected_client_finance_version),
        "payroll_version": _optional_version_value(request.expected_payroll_version),
        "preview_fingerprint": request.preview_fingerprint.value,
        "actor": request.actor.actor_id,
        "reason": request.reason,
        **({"floor_fee_correction": True} if request.floor_fee_correction else {}),
        **({"allow_started_service_change": True} if request.allow_started_service_change else {}),
        **({"replacement_assignment_dates": [
            (assignment_id, [day.isoformat() for day in dates])
            for assignment_id, dates in request.replacement_assignment_dates
        ]} if request.replacement_assignment_dates else {}),
        **({"replacement_service_dates": ([d.isoformat() for d in request.replacement_service_dates]
                                             if request.replacement_service_dates is not None else None),
            "replacement_allocations": request.replacement_allocations}
           if request.replacement_service_dates is not None or request.replacement_allocations else {}),
    })


def _matched_receipt(request, command_fingerprint, stored):
    if stored.receipt.case_no != request.case_no:
        raise _workflow_error(
            request,
            ErrorCategory.CONFLICT,
            "receipt_case_mismatch",
            "The stored receipt belongs to another case.",
        )
    if stored.command_fingerprint == command_fingerprint:
        return stored.receipt
    raise _workflow_error(request, ErrorCategory.IDEMPOTENCY_MISMATCH, "idempotency_mismatch", "Idempotency key was already used with a different command.")


def _workflow_error(request, category, code, message):
    return TermsWorkflowError(TypedError(category, code, message, request.correlation_id))
