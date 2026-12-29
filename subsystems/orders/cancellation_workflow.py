"""Canonical Orders cancellation workflow and cross-Domain transaction contract."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import Callable, Protocol

from domains.bootstrap.case_architecture import ClientPaymentTermsRootFacts
from domains.client_finance.obligation_planning import (
    ClientFinanceTermsCandidate,
    ClientFinanceTermsSourceFacts,
    ClientPaymentTerms,
    build_client_finance_cancellation_impact,
)
from domains.orders.cancellation import (
    CancellationBlocker,
    CancellationCandidate,
    CancellationCandidateError,
    CancellationOrderFacts,
    CancellationSchedulingFacts,
    ConfirmedServiceDay,
    build_cancellation_candidate,
    confirmed_cancellation_service_hours,
)
from domains.orders.lifecycle import (
    OrderEstablishmentEvidence, OrderLifecycleRootFacts, OrderLifecycleStatus,
    zero_service_terminal_status,
)
from domains.orders.terms import OrderTerms
from domains.orders.historical_unserved_correction import (
    HistoricalUnservedCorrectionIntent, HistoricalUnservedEvidence,
    historical_unserved_blockers, historical_unserved_review_codes,
)
from subsystems.orders.historical_unserved_correction import build_historical_unserved_payroll_impact
from shared_kernel.clock import BusinessClock
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from shared_kernel.ports import UnitOfWork
from shared_kernel.validation import require_canonical_text
from subsystems.orders.terms_workflow import (
    ClientFinanceImpactPersistenceCommand,
    CommandClaimState,
    PayrollImpactPersistenceCommand,
    SchedulingReplacementCommand,
    SchedulingReplacementResult,
)
from subsystems.payroll.terms_impact import (
    PayrollTermsImpactCandidate,
    PayrollTermsSourceFacts,
    build_payroll_cancellation_impact,
)

_CASE_NUMBER_MAXIMUM_LENGTH = 50
_REASON_MAXIMUM_LENGTH = 500
ORDER_CANCELLATION_SOURCE_EVENT_FAMILY = "orders_cancellation"


@dataclass(frozen=True, slots=True)
class CancellationWorkflowFacts:
    order: CancellationOrderFacts
    order_terms: OrderTerms
    scheduling: CancellationSchedulingFacts
    client_finance: ClientFinanceTermsSourceFacts | None
    payroll: PayrollTermsSourceFacts | None
    lifecycle: OrderLifecycleRootFacts
    historical_cancellation_origin: bool = False
    net_cash_received: MoneyNTD | None = None
    initial_client_payment_terms: ClientPaymentTermsRootFacts | None = None
    historical_unserved_evidence: HistoricalUnservedEvidence | None = None
    original_deposit_is_formal_zero: bool = False

    def __post_init__(self) -> None:
        if len({item.case_no for item in (self.order, self.scheduling, self.client_finance, self.payroll, self.lifecycle) if item is not None}) != 1:
            raise ValueError("cancellation_workflow_case_mismatch")
        if not isinstance(self.historical_cancellation_origin, bool):
            raise TypeError("historical cancellation origin must be bool")


@dataclass(frozen=True, slots=True)
class CancellationLifecycleImpact:
    case_no: str
    before_status: OrderLifecycleStatus
    after_status: OrderLifecycleStatus
    actual_end_date: date | None
    cancellation_effective: bool
    fingerprint: PreviewFingerprint
    establishment_evidence: OrderEstablishmentEvidence = OrderEstablishmentEvidence()


@dataclass(frozen=True, slots=True)
class OrderCancellationPreview:
    candidate: CancellationCandidate
    client_finance_impact: ClientFinanceTermsCandidate | None
    payroll_impact: PayrollTermsImpactCandidate | None
    lifecycle_impact: CancellationLifecycleImpact
    order_version: int
    scheduling_version: int | None
    client_finance_version: int | None
    payroll_version: int | None
    fingerprint: PreviewFingerprint
    initial_client_payment_terms: ClientPaymentTermsRootFacts | None = None
    historical_correction: HistoricalUnservedCorrectionIntent | None = None
    classification_only: bool = False
    existing_cancellation_control_event_id: int | None = None
    scheduling_generation: int | None = None
    standalone_assignment_ids: tuple[int, ...] = ()
    original_deposit_is_formal_zero: bool = False


@dataclass(frozen=True, slots=True)
class OrderCancellationApplyRequest:
    case_no: str
    confirmed_service_days: tuple[ConfirmedServiceDay, ...]
    expected_order_version: ExpectedVersion
    expected_scheduling_version: ExpectedVersion | None
    expected_client_finance_version: ExpectedVersion | None
    expected_payroll_version: ExpectedVersion | None
    preview_fingerprint: PreviewFingerprint
    idempotency_key: IdempotencyKey
    actor: ActorContext
    reason: str
    correlation_id: CorrelationId
    fee_ntd: int = 0
    fee_reason: str = ""
    historical_correction: HistoricalUnservedCorrectionIntent | None = None

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", _CASE_NUMBER_MAXIMUM_LENGTH)
        require_canonical_text(self.reason, "cancellation reason", _REASON_MAXIMUM_LENGTH, allow_empty=True)
        if not isinstance(self.confirmed_service_days, tuple):
            raise TypeError("confirmed service days must be a tuple")
        _validate_fee(self.fee_ntd, self.fee_reason)


@dataclass(frozen=True, slots=True)
class OrderCancellationReceipt:
    case_no: str
    order_version: int
    scheduling_version: int | None
    scheduling_generation: int | None
    client_finance_version: int | None
    payroll_version: int | None
    lifecycle_status: OrderLifecycleStatus
    actual_end_date: date | None
    official_service_day_count: int
    official_service_hours: float | int
    cancelled_assignment_ids: tuple[int, ...]
    created_assignment_keys: tuple[str, ...]
    preview_fingerprint: PreviewFingerprint


@dataclass(frozen=True, slots=True)
class StoredCancellationReceipt:
    command_fingerprint: PreviewFingerprint
    receipt: OrderCancellationReceipt


@dataclass(frozen=True, slots=True)
class CancellationOrderPersistenceCommand:
    case_no: str
    expected_order_version: int
    resulting_order_version: int
    actual_start_date: date | None
    actual_end_date: date | None
    lifecycle_status: OrderLifecycleStatus
    actor: ActorContext
    reason: str
    idempotency_key: IdempotencyKey


@dataclass(frozen=True, slots=True)
class CancellationReceiptPersistenceCommand:
    key: IdempotencyKey
    stored_receipt: StoredCancellationReceipt
    cancellation_event_id: int
    scheduling_receipt_id: int | None
    cancellation_control_event_id: int
    lifecycle_event_id: int
    correlation_id: CorrelationId


class CancellationWorkflowRepository(Protocol):
    def load_for_preview(
        self, case_no: str, requested_staff_ids: tuple[int, ...], *, allow_missing_payroll_rates: bool = False,
    ) -> CancellationWorkflowFacts: ...
    def preflight_impacted_staff_ids(self, case_no: str, requested_staff_ids: tuple[int, ...]) -> tuple[int, ...]: ...
    def load_for_apply(
        self, case_no: str, preflight_staff_ids: tuple[int, ...], requested_staff_ids: tuple[int, ...],
        *, allow_missing_payroll_rates: bool = False,
    ) -> CancellationWorkflowFacts: ...
    def find_receipt(self, key: IdempotencyKey, *, for_update: bool) -> StoredCancellationReceipt | None: ...
    def claim_command(self, request: OrderCancellationApplyRequest, command_fingerprint: PreviewFingerprint) -> CommandClaimState: ...
    def append_cancellation_event(self, request: OrderCancellationApplyRequest, preview: OrderCancellationPreview) -> int: ...
    def cancel_waiting_deposit_lock(self, request: OrderCancellationApplyRequest, cancellation_event_id: int) -> None: ...
    def replace_scheduling_generation(self, command: SchedulingReplacementCommand) -> SchedulingReplacementResult: ...
    def persist_client_finance_impact(self, command: ClientFinanceImpactPersistenceCommand) -> None: ...
    def initialize_cancellation_client_finance(self, request: OrderCancellationApplyRequest, terms: ClientPaymentTermsRootFacts, event_id: int) -> None: ...
    def persist_payroll_impact(self, command: PayrollImpactPersistenceCommand) -> None: ...
    def retire_historical_unserved_assignments(self, case_no: str, assignment_ids: tuple[int, ...]) -> None: ...
    def activate_cancellation_control(self, request: OrderCancellationApplyRequest, cancellation_event_id: int) -> int: ...
    def persist_cancellation_lifecycle(self, request: OrderCancellationApplyRequest, preview: OrderCancellationPreview, cancellation_control_event_id: int) -> int: ...
    def update_cancelled_order(self, command: CancellationOrderPersistenceCommand) -> None: ...
    def save_receipt(self, command: CancellationReceiptPersistenceCommand) -> None: ...


class CancellationWorkflowError(Exception):
    def __init__(self, error: TypedError) -> None:
        super().__init__(error.message)
        self.error = error


class OrderCancellationWorkflow:
    def __init__(self, repository: CancellationWorkflowRepository, unit_of_work_factory: Callable[[], UnitOfWork], clock: BusinessClock) -> None:
        self._repository = repository
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock

    @property
    def cancellation_date(self) -> date:
        return self._clock.today()

    def preview(self, case_no: str, confirmed_service_days: tuple[ConfirmedServiceDay, ...], fee_ntd: int = 0, fee_reason: str = "", historical_correction: HistoricalUnservedCorrectionIntent | None = None) -> OrderCancellationPreview:
        _validate_fee(fee_ntd, fee_reason)
        facts = self._repository.load_for_preview(
            case_no, _confirmed_staff_ids(confirmed_service_days),
            allow_missing_payroll_rates=historical_correction is not None and not confirmed_service_days and fee_ntd == 0,
        )
        _ensure_cancellation_allowed(
            facts,
            confirmed_service_days,
            CorrelationId(f"order-cancellation-preview:{case_no}"), historical_correction,
            fee_ntd=fee_ntd,
        )
        return self._build_preview(facts, confirmed_service_days, fee_ntd, fee_reason, historical_correction)

    def apply(self, request: OrderCancellationApplyRequest) -> OrderCancellationReceipt:
        command_fingerprint = _command_fingerprint(request)
        preflight_staff_ids = self._preflight_staff_ids(request)
        with self._unit_of_work_factory() as unit_of_work:
            claim_state = self._repository.claim_command(request, command_fingerprint)
            _raise_if_claim_mismatched(request, claim_state)
            replay = self._find_replay(request, command_fingerprint)
            if replay is not None:
                return replay
            _raise_if_claim_incomplete(request, claim_state)
            facts = self._repository.load_for_apply(
                request.case_no, preflight_staff_ids,
                _confirmed_staff_ids(request.confirmed_service_days),
                allow_missing_payroll_rates=(
                    request.historical_correction is not None
                    and not request.confirmed_service_days
                    and request.fee_ntd == 0
                ),
            )
            preview = self._fresh_preview(request, facts, preflight_staff_ids)
            receipt = _build_receipt(preview)
            self._persist(request, preview, command_fingerprint, receipt)
            unit_of_work.commit()
            return receipt

    def _preflight_staff_ids(self, request: OrderCancellationApplyRequest) -> tuple[int, ...]:
        return self._repository.preflight_impacted_staff_ids(request.case_no, _confirmed_staff_ids(request.confirmed_service_days))

    def _find_replay(self, request: OrderCancellationApplyRequest, command_fingerprint: PreviewFingerprint) -> OrderCancellationReceipt | None:
        stored = self._repository.find_receipt(request.idempotency_key, for_update=True)
        if stored is None:
            return None
        if stored.command_fingerprint == command_fingerprint:
            return stored.receipt
        raise _workflow_error(request, ErrorCategory.IDEMPOTENCY_MISMATCH, "idempotency_mismatch", "Idempotency key was already used with a different command.")

    def _fresh_preview(self, request: OrderCancellationApplyRequest, facts: CancellationWorkflowFacts, preflight_staff_ids: tuple[int, ...]) -> OrderCancellationPreview:
        _validate_locked_staff_set(request, facts, preflight_staff_ids)
        _validate_expected_versions(request, facts)
        _ensure_cancellation_allowed(
            facts, request.confirmed_service_days, request.correlation_id, request.historical_correction,
            fee_ntd=request.fee_ntd,
        )
        try:
            preview = self._build_preview(facts, request.confirmed_service_days, request.fee_ntd, request.fee_reason, request.historical_correction)
        except CancellationCandidateError as error:
            raise _candidate_workflow_error(request, error) from error
        if preview.fingerprint != request.preview_fingerprint:
            raise _workflow_error(request, ErrorCategory.CONFLICT, "stale_preview", "The business facts changed after Preview.")
        _raise_if_impacts_blocked(request, preview)
        return preview

    def _build_preview(self, facts: CancellationWorkflowFacts, confirmed_service_days: tuple[ConfirmedServiceDay, ...], fee_ntd: int, fee_reason: str, historical_correction: HistoricalUnservedCorrectionIntent | None = None) -> OrderCancellationPreview:
        evidence = facts.historical_unserved_evidence if historical_correction else None
        prior = evidence.prior_settlement if evidence is not None else None
        if prior is not None:
            fee_ntd, fee_reason = prior.fee_ntd, prior.fee_reason
        effective_order = _effective_order_facts(facts, confirmed_service_days)
        if historical_correction:
            effective_order = replace(effective_order, actual_start_date=None, service_started=False, service_data_locked=False)
        initial_terms = facts.initial_client_payment_terms if fee_ntd and facts.client_finance is None else None
        if fee_ntd and facts.client_finance is None and initial_terms is None:
            raise CancellationWorkflowError(TypedError(
                ErrorCategory.DOMAIN_BLOCKED, "cancellation_fee_finance_required",
                "Client Finance facts are required to establish a cancellation fee.",
                CorrelationId(f"order-cancellation:{facts.order.case_no}"),
                domain_blockers=("cancellation_fee_finance_required",),
            ))
        try:
            candidate = build_cancellation_candidate(effective_order, facts.scheduling, self.cancellation_date, confirmed_service_days)
            finance, payroll = _build_impacts(
                facts, candidate, fee_ntd, fee_reason, initial_terms, historical_correction, prior,
            )
            classification_only = bool(
                historical_correction and prior and prior.official_service_day_count == 0
                and prior.service_due_ntd == 0
                and (prior.finance_receipt_id is not None or facts.client_finance is None)
                and not facts.scheduling.assignments
                and not evidence.standalone_assignment_ids
                and (finance is None or not (
                    finance.actions or finance.blockers or finance.subsidy_return_plan
                    or finance.cancellation_cash_difference_requires_review
                ))
                and (payroll is None or not (payroll.actions or payroll.blockers or payroll.frozen_settlements))
            )
            if classification_only:
                finance = payroll = None
        except ValueError as error:
            if str(error) != "payroll_rate_policy_not_found":
                raise
            raise CancellationCandidateError(CancellationBlocker.PAYROLL_RATE_POLICY_NOT_FOUND) from error
        return _preview(
            facts, candidate, finance, payroll, _build_lifecycle_impact(facts, candidate, historical_correction), initial_terms,
            historical_correction, classification_only,
            prior.cancellation_control_event_id if classification_only else None,
        )

    def _persist(self, request: OrderCancellationApplyRequest, preview: OrderCancellationPreview, command_fingerprint: PreviewFingerprint, receipt: OrderCancellationReceipt) -> None:
        event_id = self._repository.append_cancellation_event(request, preview)
        self._repository.cancel_waiting_deposit_lock(request, event_id)
        scheduling = (self._repository.replace_scheduling_generation(_scheduling_command(request, preview, command_fingerprint)) if preview.candidate.scheduling is not None and not preview.classification_only else None)
        _persist_finance_and_payroll(self._repository, request, preview, event_id, scheduling)
        if preview.standalone_assignment_ids:
            self._repository.retire_historical_unserved_assignments(request.case_no, preview.standalone_assignment_ids)
        control_event_id = (
            preview.existing_cancellation_control_event_id if preview.classification_only
            else self._repository.activate_cancellation_control(request, event_id)
        )
        lifecycle_event_id = self._repository.persist_cancellation_lifecycle(request, preview, control_event_id)
        self._repository.update_cancelled_order(CancellationOrderPersistenceCommand(request.case_no, preview.order_version, receipt.order_version, preview.candidate.actual_start_date, receipt.actual_end_date, receipt.lifecycle_status, request.actor, request.reason, request.idempotency_key))
        self._repository.save_receipt(CancellationReceiptPersistenceCommand(request.idempotency_key, StoredCancellationReceipt(command_fingerprint, receipt), event_id, scheduling.scheduling_receipt_id if scheduling else None, control_event_id, lifecycle_event_id, request.correlation_id))


def _effective_order_facts(facts, confirmed_service_days):
    order = facts.order
    if order.service_started or not confirmed_service_days:
        return order
    if not facts.historical_cancellation_origin:
        return order
    if facts.lifecycle.current_status is not OrderLifecycleStatus.CANCELLED:
        return order
    actual_start_date = min(item.service_date for item in confirmed_service_days)
    return replace(
        order,
        actual_start_date=actual_start_date,
        service_started=True,
    )


def _ensure_cancellation_allowed(
    facts: CancellationWorkflowFacts,
    confirmed_service_days: tuple[ConfirmedServiceDay, ...],
    correlation_id: CorrelationId,
    historical_correction: HistoricalUnservedCorrectionIntent | None = None,
    *,
    fee_ntd: int = 0,
) -> None:
    if historical_correction is not None:
        blockers = historical_unserved_blockers(facts.historical_unserved_evidence, facts.lifecycle.current_status)
        if confirmed_service_days or fee_ntd:
            raise CancellationWorkflowError(TypedError(
                ErrorCategory.VALIDATION, "historical_unserved_correction_has_service_or_fee",
                "更正為成立後未服務時，請確認 0 天服務，並沿用原違約金。", correlation_id,
            ))
        if blockers:
            status_ineligible = blockers == ("historical_unserved_status_ineligible",)
            raise CancellationWorkflowError(TypedError(
                ErrorCategory.DOMAIN_BLOCKED if status_ineligible else ErrorCategory.CONFLICT,
                blockers[0],
                "目前訂單狀態不適用這項更正。" if status_ineligible else "既有帳務資料不一致，無法安全套用更正。",
                correlation_id, domain_blockers=tuple(sorted(set(blockers))),
            ))
        return
    full_service = False
    if confirmed_service_days:
        try:
            full_service = (
                confirmed_cancellation_service_hours(facts.order, facts.scheduling, confirmed_service_days)
                == facts.order.contracted_service_hours
            )
        except CancellationCandidateError:
            # Public nonzero cancellation is still blocked below. Historical
            # recovery validates the exact source facts in the domain builder.
            pass
    if facts.lifecycle.current_status is OrderLifecycleStatus.COMPLETED or full_service:
        raise CancellationWorkflowError(TypedError(
            ErrorCategory.DOMAIN_BLOCKED, "order_cancellation_after_full_service",
            "全部服務已完成，不能取消訂單。", correlation_id,
            domain_blockers=("order_cancellation_after_full_service",),
        ))
    historical_recovery = (
        facts.historical_cancellation_origin
        and not facts.order.service_started
        and bool(confirmed_service_days)
        and facts.lifecycle.current_status is OrderLifecycleStatus.CANCELLED
    )
    if confirmed_service_days and not historical_recovery:
        raise CancellationWorkflowError(TypedError(
            ErrorCategory.DOMAIN_BLOCKED, "order_cancellation_has_actual_service",
            "已有實際服務，請使用訂單條款修改確認保留天數及完整班表。",
            correlation_id, domain_blockers=("order_cancellation_has_actual_service",),
        ))
    if (
        facts.lifecycle.current_status in {OrderLifecycleStatus.CANCELLED, OrderLifecycleStatus.ESTABLISHED_UNSERVED}
        or facts.lifecycle.cancellation_effective
    ) and not historical_recovery:
        raise CancellationWorkflowError(
            TypedError(
                ErrorCategory.CONFLICT,
                "order_version_conflict",
                "The order is already cancelled and cannot be cancelled again.",
                correlation_id,
            )
        )


def _build_impacts(facts, candidate, fee_ntd, fee_reason, initial_terms, historical_correction=None, prior=None):
    if candidate.official_service_day_count and (facts.client_finance is None or facts.payroll is None):
        raise ValueError("cancellation_financial_roots_inconsistent")
    if candidate.scheduling is None and facts.payroll is not None and historical_correction is None:
        raise ValueError("cancellation_scheduling_facts_inconsistent")
    change_identity = f"cancellation:{candidate.fingerprint.value}"
    finance_source = facts.client_finance
    if initial_terms:
        finance_source = ClientFinanceTermsSourceFacts(
            facts.order.case_no, 0, ClientPaymentTerms(
                initial_terms.deposit_service_days, initial_terms.client_hourly_rate,
                initial_terms.deposit_due_date, initial_terms.first_payment_due_date,
                initial_terms.second_payment_due_date,
            ), (), (),
        )
    finance = build_client_finance_cancellation_impact(
        finance_source, facts.order_terms, candidate.scheduling, change_identity,
        net_cash_received=facts.net_cash_received, fee=MoneyNTD(fee_ntd),
        fee_reason=fee_reason, processed_on=candidate.cancellation_date,
        prior_balance=prior.client_balance if prior else None,
        confirmed_zero_service=historical_correction is not None,
    ) if finance_source is not None else None
    payroll = None
    if facts.payroll is not None:
        payroll = (
            build_historical_unserved_payroll_impact(facts.payroll, facts.order_terms, change_identity)
            if historical_correction is not None
            else build_payroll_cancellation_impact(facts.payroll, candidate.scheduling, facts.order_terms, change_identity)
        )
    return finance, payroll


def _confirmed_staff_ids(confirmed_service_days):
    return tuple(sorted({item.staff_id for item in confirmed_service_days}))


def _build_lifecycle_impact(facts, candidate, historical_correction=None):
    evidence = (facts.historical_unserved_evidence.establishment if facts.historical_unserved_evidence else facts.lifecycle.establishment_evidence) or OrderEstablishmentEvidence(
        current_owner_status=facts.lifecycle.current_status,
    )
    if historical_correction:
        after_status = historical_correction.resulting_status
    elif candidate.official_service_day_count == 0:
        after_status = zero_service_terminal_status(evidence)
    else:
        after_status = OrderLifecycleStatus.CANCELLED
    payload = {
        "case_no": facts.order.case_no,
        "before_status": facts.lifecycle.current_status.value,
        "after_status": after_status.value,
        "actual_start_date": candidate.actual_start_date.isoformat() if candidate.actual_start_date else None,
        "actual_end_date": candidate.actual_end_date.isoformat() if candidate.actual_end_date else None,
        "cancellation_fingerprint": candidate.fingerprint.value,
        "establishment_evidence": {
            "lifecycle_event_ids": evidence.lifecycle_event_ids,
            "historical_adoption_ids": evidence.historical_adoption_ids,
            "current_owner_status": evidence.current_owner_status.value if evidence.current_owner_status else None,
        },
    }
    return CancellationLifecycleImpact(
        facts.order.case_no, facts.lifecycle.current_status, after_status,
        candidate.actual_end_date, True, fingerprint_payload(payload), evidence,
    )


def _preview(facts, candidate, finance, payroll, lifecycle, initial_terms, historical_correction=None, classification_only=False, existing_control_id=None):
    payload = {"cancellation": candidate.fingerprint.value, "client_finance": finance.fingerprint.value if finance else None, "payroll": payroll.fingerprint.value if payroll else None, "lifecycle": lifecycle.fingerprint.value, "client_finance_version": facts.client_finance.account_version if facts.client_finance else None, "payroll_version": facts.payroll.payroll_version if facts.payroll else None}
    evidence = facts.historical_unserved_evidence if historical_correction else None
    assignment_ids = evidence.standalone_assignment_ids if evidence else ()
    if historical_correction:
        payload["historical_correction"] = {
            "reason": historical_correction.reason, "evidence_source": historical_correction.evidence_source,
            "confirmed_actual_service_day_count": historical_correction.confirmed_actual_service_day_count,
            "classification_only": classification_only,
            "existing_cancellation_control_event_id": existing_control_id,
            "standalone_assignment_ids": assignment_ids,
            "standalone_staff_ids": evidence.standalone_staff_ids if evidence else (),
            "review_codes": historical_unserved_review_codes(evidence) if evidence else (),
            "actual_service_evidence": evidence.actual_service_evidence if evidence else (),
        }
    if initial_terms:
        payload["initial_client_payment_terms"] = [
            initial_terms.policy_version, initial_terms.client_hourly_rate.amount, initial_terms.deposit_service_days,
            initial_terms.deposit_due_date.isoformat(), initial_terms.first_payment_due_date.isoformat(),
        ]
    proven_zero = (
        lifecycle.after_status is OrderLifecycleStatus.ESTABLISHED_UNSERVED
        and not historical_correction and facts.original_deposit_is_formal_zero
    )
    if proven_zero:
        payload["original_deposit_is_formal_zero"] = True
    return OrderCancellationPreview(candidate, finance, payroll, lifecycle, facts.order.order_version, facts.scheduling.aggregate_version, facts.client_finance.account_version if facts.client_finance else None, facts.payroll.payroll_version if facts.payroll else None, fingerprint_payload(payload), initial_terms, historical_correction, classification_only, existing_control_id, facts.scheduling.generation_number, assignment_ids, proven_zero)


def _scheduling_command(request, preview, command_fingerprint):
    return SchedulingReplacementCommand(preview.candidate.scheduling, "orders_cancellation_rebuild", preview.order_version, command_fingerprint, preview.fingerprint, request.idempotency_key, request.actor, request.reason, request.correlation_id)


def _persist_finance_and_payroll(repository, request, preview, event_id, scheduling):
    if preview.initial_client_payment_terms is not None:
        repository.initialize_cancellation_client_finance(request, preview.initial_client_payment_terms, event_id)
    if preview.client_finance_impact is not None:
        _persist_client_finance(repository, request, preview, event_id)
    if preview.payroll_impact is not None:
        _persist_payroll(repository, request, preview, event_id, scheduling)


def _persist_client_finance(repository, request, preview, event_id):
    repository.persist_client_finance_impact(ClientFinanceImpactPersistenceCommand(preview.client_finance_impact, request.idempotency_key, request.actor, request.reason, request.correlation_id, ORDER_CANCELLATION_SOURCE_EVENT_FAMILY, event_id))


def _persist_payroll(repository, request, preview, event_id, scheduling):
    repository.persist_payroll_impact(PayrollImpactPersistenceCommand(preview.payroll_impact, scheduling.assignment_resolution if scheduling else None, request.idempotency_key, request.actor, request.reason, request.correlation_id, event_id, reuse_existing_assignments=scheduling is None))


def _build_receipt(preview):
    scheduling = preview.candidate.scheduling if not preview.classification_only else None
    return OrderCancellationReceipt(preview.candidate.case_no, preview.order_version + 1, scheduling.resulting_aggregate_version if scheduling else preview.scheduling_version, scheduling.generation_number if scheduling else preview.scheduling_generation, preview.client_finance_impact.resulting_account_version if preview.client_finance_impact else preview.client_finance_version, preview.payroll_impact.resulting_payroll_version if preview.payroll_impact else preview.payroll_version, preview.lifecycle_impact.after_status, preview.candidate.actual_end_date, preview.candidate.official_service_day_count, preview.candidate.official_service_hours, tuple(sorted(set((scheduling.cancelled_assignment_ids if scheduling else ()) + preview.standalone_assignment_ids))), tuple(item.candidate_key for item in scheduling.assignments) if scheduling else (), preview.fingerprint)


def _validate_expected_versions(request, facts):
    for expected, current, domain in _version_comparisons(request, facts):
        if expected != current:
            raise _workflow_error(request, ErrorCategory.CONFLICT, f"{domain}_version_conflict", f"The {domain} version changed before Apply.")


def _version_comparisons(request, facts):
    return ((request.expected_order_version.value, facts.order.order_version, "order"), ((request.expected_scheduling_version.value if request.expected_scheduling_version else None), facts.scheduling.aggregate_version, "scheduling"), ((request.expected_client_finance_version.value if request.expected_client_finance_version else None), facts.client_finance.account_version if facts.client_finance else None, "client_finance"), ((request.expected_payroll_version.value if request.expected_payroll_version else None), facts.payroll.payroll_version if facts.payroll else None, "payroll"))


def _validate_locked_staff_set(request, facts, preflight_staff_ids):
    current = {item.staff_id for item in facts.scheduling.assignments}
    requested = {item.staff_id for item in request.confirmed_service_days}
    if request.historical_correction and facts.historical_unserved_evidence:
        current.update(facts.historical_unserved_evidence.standalone_staff_ids)
    if current.union(requested).issubset(set(preflight_staff_ids)):
        return
    raise _workflow_error(request, ErrorCategory.CONFLICT, "cancellation_lock_set_stale", "The impacted caregiver set expanded after preflight.")


def _raise_if_impacts_blocked(request, preview):
    blockers = tuple(sorted({blocker for impact in (preview.client_finance_impact, preview.payroll_impact) if impact is not None for blocker in impact.blockers}))
    if blockers:
        raise CancellationWorkflowError(TypedError(ErrorCategory.DOMAIN_BLOCKED, "cancellation_impact_blocked", "A downstream Domain blocked the cancellation.", request.correlation_id, domain_blockers=blockers))


def _raise_if_claim_mismatched(request, claim_state):
    if claim_state is CommandClaimState.MISMATCH:
        raise _workflow_error(request, ErrorCategory.IDEMPOTENCY_MISMATCH, "idempotency_mismatch", "Idempotency key was already used with a different command.")


def _raise_if_claim_incomplete(request, claim_state):
    if claim_state is CommandClaimState.MATCHED:
        raise _workflow_error(request, ErrorCategory.INTERNAL, "idempotency_evidence_incomplete", "The command claim exists without its receipt.")


def _command_fingerprint(request):
    payload = _command_payload(request)
    if request.historical_correction:
        payload["historical_correction"] = {
            "reason": request.historical_correction.reason,
            "evidence_source": request.historical_correction.evidence_source,
        }
    if request.fee_ntd:
        payload.update(fee_ntd=request.fee_ntd, fee_reason=request.fee_reason)
    return fingerprint_payload(payload)


def _validate_fee(amount, reason):
    if type(amount) is not int or not 0 <= amount <= 9_223_372_036_854_775_807:
        raise ValueError("cancellation_fee_invalid")
    require_canonical_text(reason, "cancellation fee reason", _REASON_MAXIMUM_LENGTH, allow_empty=True)


def _command_payload(request):
    return {"case_no": request.case_no, "confirmed_service_days": tuple({"service_date": item.service_date.isoformat(), "staff_id": item.staff_id, "reason": item.reason} for item in request.confirmed_service_days), "order_version": request.expected_order_version.value, "scheduling_version": (request.expected_scheduling_version.value if request.expected_scheduling_version else None), "client_finance_version": (request.expected_client_finance_version.value if request.expected_client_finance_version else None), "payroll_version": (request.expected_payroll_version.value if request.expected_payroll_version else None), "preview_fingerprint": request.preview_fingerprint.value, "actor": request.actor.actor_id, "reason": request.reason}


def _workflow_error(request, category, code, message):
    return CancellationWorkflowError(TypedError(category, code, message, request.correlation_id))


def _candidate_workflow_error(request, error):
    blocker = error.blocker.value
    return CancellationWorkflowError(TypedError(ErrorCategory.DOMAIN_BLOCKED, blocker, "The cancellation business facts require human correction.", request.correlation_id, domain_blockers=(blocker,)))


__all__ = [name for name in globals() if name.startswith(("OrderCancellation", "Cancellation")) or name in {"StoredCancellationReceipt"}]
