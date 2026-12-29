"""
File: leave_substitution_workflow.py
Description: 編排請假代班 Preview、跨域單一交易 Apply、linked request與immutable receipt。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from enum import Enum
from typing import Callable, Mapping, Protocol

from domains.orders.financial_service_slices import FinancialServiceSlice
from domains.scheduling.leave_substitution import LeaveSubstitutionBatchIntent, LeaveSubstitutionCandidate, LeaveSubstitutionDomainError, LeaveSubstitutionFacts, LeaveSubstitutionIssue, build_leave_substitution_candidate
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.ports import UnitOfWork
from shared_kernel.money import MoneyNTD
from shared_kernel.clock import BusinessClock, SystemBusinessClock
from shared_kernel.validation import require_canonical_text
from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanPersistenceContext, AssignmentPlanWorkflowFacts, VersionedImpactCandidate
from subsystems.scheduling.holiday_calendar_query import (
    HolidayCalendarFacts,
    HolidayCalendarUnavailable,
    SchedulingHolidayQuery,
)

_CASE_NUMBER_MAXIMUM_LENGTH = 50
_REASON_MAXIMUM_LENGTH = 500


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionWorkflowFacts:
    impact_facts: AssignmentPlanWorkflowFacts | None
    official_schedules: tuple
    preview_blockers: tuple[str, ...] = ()
    scheduling_facts: LeaveSubstitutionFacts | None = None
    fixed_rest_weekdays: tuple[int, ...] = ()
    approved_holiday_work_dates: tuple[date, ...] = ()
    ordered_adjustments_require_restore: bool = False
    financial_service_slices: tuple[FinancialServiceSlice, ...] = ()
    financial_protection_blocker: str | None = None
    original_assignment_floor_fees: tuple[tuple[str, MoneyNTD], ...] = ()

    @property
    def leave_facts(self) -> LeaveSubstitutionFacts:
        if self.scheduling_facts is not None:
            return self.scheduling_facts
        if self.impact_facts is None:
            raise ValueError("leave_preview_facts_missing")
        return LeaveSubstitutionFacts(
            self.impact_facts.assignment_plan,
            self.official_schedules,
            self.impact_facts.lifecycle.service_data_locked,
            self.fixed_rest_weekdays,
            self.approved_holiday_work_dates,
            ordered_adjustments_require_restore=self.ordered_adjustments_require_restore,
            financial_service_slices=self.financial_service_slices,
            preserve_financial_payee=bool(self.financial_service_slices and self.impact_facts.accounting_frozen),
        )


@dataclass(frozen=True, slots=True)
class LinkedLeaveRequestIntent:
    request_id: int
    expected_version: int
    service_dates: tuple[date, ...] = ()


@dataclass(frozen=True, slots=True)
class LinkedLeaveRequestResult:
    request_id: int
    expected_version: int
    resolved_version: int | None
    status: str
    receipt_key: str | None
    notification_intent: str
    staff_id: int


class LinkedLeaveRequestResolutionError(ValueError):
    pass


class LeaveLinkedRequestResolver(Protocol):
    def preview(
        self,
        intent: LinkedLeaveRequestIntent | None,
    ) -> LinkedLeaveRequestResult | None: ...

    def lock_for_apply(
        self,
        intent: LinkedLeaveRequestIntent | None,
    ) -> LinkedLeaveRequestResult | None: ...

    def resolve_and_enqueue(
        self,
        locked: LinkedLeaveRequestResult | None,
        *,
        receipt_key: str,
        idempotency_key: IdempotencyKey,
        correlation_id: CorrelationId,
    ) -> LinkedLeaveRequestResult | None: ...


class _NoLinkedRequestResolver:
    def preview(self, intent):
        if intent is not None:
            raise LinkedLeaveRequestResolutionError("leave_request_resolver_unavailable")
        return None

    def lock_for_apply(self, intent):
        if intent is not None:
            raise LinkedLeaveRequestResolutionError("leave_request_resolver_unavailable")
        return None

    def resolve_and_enqueue(self, locked, **_kwargs):
        if locked is not None:
            raise LinkedLeaveRequestResolutionError("leave_request_resolver_unavailable")
        return None


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionPreviewRequest:
    case_no: str
    intent: LeaveSubstitutionBatchIntent
    correlation_id: CorrelationId
    linked_request: LinkedLeaveRequestIntent | None = None

    def __post_init__(self) -> None:
        _validate_case_number(self.case_no)
        if self.intent.handover_date is not None and self.linked_request is not None:
            raise ValueError("handover_linked_leave_not_supported")


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionApplyRequest:
    case_no: str; intent: LeaveSubstitutionBatchIntent; expected_order_version: ExpectedVersion; expected_scheduling_version: ExpectedVersion
    expected_client_finance_version: ExpectedVersion; expected_payroll_version: ExpectedVersion; preview_fingerprint: PreviewFingerprint
    idempotency_key: IdempotencyKey; actor: ActorContext; reason: str; correlation_id: CorrelationId
    linked_request: LinkedLeaveRequestIntent | None = None

    def __post_init__(self) -> None:
        _validate_case_number(self.case_no)
        require_canonical_text(self.reason, "leave/substitution reason", _REASON_MAXIMUM_LENGTH, allow_empty=True)
        # Empty reason stays empty (stripped); the persistence writer supplies
        # its own display label for the NOT NULL change_reason column.
        object.__setattr__(self, "reason", self.reason.strip())
        if self.intent.handover_date is not None and self.linked_request is not None:
            raise ValueError("handover_linked_leave_not_supported")


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionPersistenceContext(AssignmentPlanPersistenceContext):
    handover_date: date | None = None
    expected_scheduling_version: int = field(kw_only=True)
    service_day_quotas: tuple = ()


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionPreview:
    candidate: LeaveSubstitutionCandidate; client_finance_impact: VersionedImpactCandidate; payroll_impact: VersionedImpactCandidate; orders_impact: VersionedImpactCandidate
    order_version: int; scheduling_version: int; client_finance_version: int; payroll_version: int; fingerprint: PreviewFingerprint
    calendar_candidate: "LeaveCalendarCandidate"; apply_readiness: "LeaveApplyReadiness"
    linked_request: LinkedLeaveRequestResult | None
    accounting: object | None = None


@dataclass(frozen=True, slots=True)
class LeaveCalendarDay:
    calendar_date: str; before_kind: str; after_kind: str; change_kind: str
    before_staff_id: int | None; after_staff_id: int | None


@dataclass(frozen=True, slots=True)
class LeaveCalendarCandidate:
    before_service_day_count: int; after_service_day_count: int
    before_service_start_date: str | None; before_service_end_date: str | None
    after_service_start_date: str | None; after_service_end_date: str | None
    contracted_service_day_count: int; deferred_day_count: int; substitute_day_count: int; leave_day_count: int
    holiday_rest_day_count: int; fixed_rest_day_count: int; holiday_version: str; holiday_rows: tuple[tuple[str, str], ...]
    conservation_status: str; day_cells: tuple[LeaveCalendarDay, ...]


@dataclass(frozen=True, slots=True)
class LeaveApplyReadiness:
    status: str; blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BlockedLeaveImpact:
    expected_version: int
    resulting_version: int
    fingerprint: PreviewFingerprint
    blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LeaveSubstitutionReceipt:
    batch_key: str; case_no: str; order_version: int; scheduling_generation: int; scheduling_version: int
    client_finance_version: int; payroll_version: int; outcome_event_ids: tuple[int, ...]; preview_fingerprint: PreviewFingerprint
    linked_request: LinkedLeaveRequestResult | None = None


@dataclass(frozen=True, slots=True)
class LeaveBatchHeaderEvidence:
    batch_key: str; case_no: str; command_fingerprint: PreviewFingerprint; preview_fingerprint: PreviewFingerprint
    item_count: int; actor: str; reason: str; request_fingerprint: PreviewFingerprint
    request_snapshot: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class LeaveOutcomeEvidence:
    outcome_event_id: int; item_index: int; original_assignment_id: int; original_schedule_id: int
    work_date: str; resolution_type: str; result_fingerprint: PreviewFingerprint


@dataclass(frozen=True, slots=True)
class StoredLeaveSubstitutionReceipt:
    command_fingerprint: PreviewFingerprint
    receipt: LeaveSubstitutionReceipt
    result_snapshot: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class LeaveApplyEvidence:
    facts: LeaveSubstitutionWorkflowFacts | None; claim_state: "CommandClaimState"; header: LeaveBatchHeaderEvidence | None
    outcomes: tuple[LeaveOutcomeEvidence, ...]; receipt: StoredLeaveSubstitutionReceipt | None


class CommandClaimState(Enum):
    CREATED = "created"; MATCHED = "matched"; MISMATCH = "mismatch"


class LeaveSubstitutionRepository(Protocol):
    def load_for_preview(self, case_no: str, intent: LeaveSubstitutionBatchIntent) -> LeaveSubstitutionWorkflowFacts: ...
    def preflight_impacted_staff_ids(self, case_no: str, intent: LeaveSubstitutionBatchIntent) -> tuple[int, ...]: ...
    def load_replay_evidence(self, request: LeaveSubstitutionApplyRequest, command_fingerprint: PreviewFingerprint) -> LeaveApplyEvidence | None: ...
    def load_for_apply(
        self,
        request: LeaveSubstitutionApplyRequest,
        preflight_staff_ids: tuple[int, ...],
        command_fingerprint: PreviewFingerprint,
        after_command_lock: Callable[[int], LinkedLeaveRequestResult | None],
    ) -> tuple[LeaveApplyEvidence, LinkedLeaveRequestResult | None]: ...
    def replace_scheduling_generation(self, candidate, context: AssignmentPlanPersistenceContext) -> object: ...
    def append_batch_outcomes(self, request, preview, command_fingerprint, scheduling_result) -> tuple[int, ...]: ...
    def save_receipt(self, stored: StoredLeaveSubstitutionReceipt, scheduling_result: object, context: AssignmentPlanPersistenceContext) -> None: ...


class LeaveClientFinanceImpactPort(Protocol):
    def preview_leave_substitution(self, facts: AssignmentPlanWorkflowFacts, scheduling) -> VersionedImpactCandidate: ...
    def persist_leave_substitution(self, candidate: VersionedImpactCandidate, context: AssignmentPlanPersistenceContext, scheduling_result: object) -> None: ...


class LeavePayrollImpactPort(LeaveClientFinanceImpactPort, Protocol): pass


class LeaveOrdersImpactPort(Protocol):
    def preview_leave_substitution(self, facts: AssignmentPlanWorkflowFacts, scheduling, client_finance: VersionedImpactCandidate) -> VersionedImpactCandidate: ...
    def persist_leave_substitution(self, candidate: VersionedImpactCandidate, context: AssignmentPlanPersistenceContext, scheduling_result: object) -> None: ...


class LeaveSubstitutionWorkflowError(Exception):
    def __init__(self, error: TypedError) -> None:
        super().__init__(error.message); self.error = error


class LeaveSubstitutionWorkflow:
    def __init__(self, repository: LeaveSubstitutionRepository, client_finance_port: LeaveClientFinanceImpactPort, payroll_port: LeavePayrollImpactPort, orders_port: LeaveOrdersImpactPort, holiday_query: SchedulingHolidayQuery, unit_of_work_factory: Callable[[], UnitOfWork], linked_request_resolver: LeaveLinkedRequestResolver | None = None, clock: BusinessClock | None = None) -> None:
        self._repository = repository; self._client_finance_port = client_finance_port; self._payroll_port = payroll_port; self._orders_port = orders_port; self._holiday_query = holiday_query; self._unit_of_work_factory = unit_of_work_factory
        self._linked_request_resolver = linked_request_resolver or _NoLinkedRequestResolver()
        self._clock = clock or SystemBusinessClock()

    def preview(self, request: LeaveSubstitutionPreviewRequest) -> LeaveSubstitutionPreview:
        self._require_current_request(request)
        facts = self._repository.load_for_preview(request.case_no, request.intent)
        linked = _resolve_linked_preview(self._linked_request_resolver, request)
        _validate_linked_staff_relation(request, facts, linked)
        return self._build_preview(facts, request.intent, request.correlation_id, linked, lock_holidays=False)

    def apply(self, request: LeaveSubstitutionApplyRequest) -> LeaveSubstitutionReceipt:
        try: return self._apply_transaction(request)
        except LeaveSubstitutionWorkflowError: raise
        except ValueError as exception:
            if str(exception) in {"staff_payables_correction_stale", "staff_overpayment_recovery_stale"}:
                raise _workflow_error(request.correlation_id, ErrorCategory.CONFLICT, str(exception),
                    "付款或追償資料已變更，請重新查詢最新資料後再儲存。") from exception
            raise _workflow_error(request.correlation_id, ErrorCategory.DOMAIN_BLOCKED,
                "handover_accounting_integrity_blocked" if request.intent.handover_date else "leave_substitution_integrity_blocked",
                "帳務或服務資料無法一致銜接，這次變更未完成；請核對本案帳務後重新查詢。") from exception
        except Exception as exception:
            if _mysql_error_code(exception) in {1205, 1213}:
                raise
            raise _workflow_error(request.correlation_id, ErrorCategory.INTERNAL, "transaction_failed", "代班儲存或確認回應失敗，結果尚未確認；請按「再次確認變更結果」以同一筆操作查核，避免另開重複操作。") from exception

    def apply_in_current_unit_of_work(self, request):
        """Borrow the service-start transaction while preserving the canonical writer."""
        return self._replay_or_apply(request, _command_fingerprint(request))

    def _apply_transaction(self, request):
        command_fingerprint = _command_fingerprint(request)
        with self._unit_of_work_factory() as unit_of_work:
            receipt = self._replay_or_apply(request, command_fingerprint)
            unit_of_work.commit()
            return receipt

    def _replay_or_apply(self, request, command_fingerprint):
        try:
            replay_evidence = self._repository.load_replay_evidence(
                request,
                command_fingerprint,
            )
        except RuntimeError as error:
            _raise_replay_repository_error(request, error)
        if replay_evidence is not None:
            _raise_if_claim_mismatched(request, replay_evidence.claim_state)
            return _validate_replay_evidence(
                request,
                command_fingerprint,
                replay_evidence.claim_state,
                replay_evidence,
            )
        self._require_current_request(request)
        preflight = _canonical_staff_ids(
            self._repository.preflight_impacted_staff_ids(
                request.case_no,
                request.intent,
            )
        )
        try:
            evidence, linked = self._repository.load_for_apply(
                request,
                preflight,
                command_fingerprint,
                lambda original_staff_id: _resolve_and_validate_linked_apply(
                    self._linked_request_resolver, request, original_staff_id
                ),
            )
        except RuntimeError as error:
            _raise_replay_repository_error(request, error)
        except ValueError as error:
            if str(error) != "assignment_not_found":
                raise
            raise _workflow_error(request.correlation_id, ErrorCategory.CONFLICT, "stale_assignment",
                "原服務指派已變更或不再有效；請按「重新查詢最新資料」，核對最新指派與請假待辦後重新預覽。") from error
        _raise_if_claim_mismatched(request, evidence.claim_state)
        replay = _validate_replay_evidence(request, command_fingerprint, evidence.claim_state, evidence)
        if replay is not None:
            return replay
        if evidence.facts is None:
            _raise_replay_integrity(request, "fresh command facts are missing")
        return self._apply_fresh(request, command_fingerprint, preflight, evidence.facts, linked)

    @staticmethod
    def _require_current_request(request):
        if request.linked_request is not None:
            raise _workflow_error(request.correlation_id, ErrorCategory.CONFLICT,
                                  "legacy_leave_coordination_retired", "請從原案件的多月嫂排班調整。")

    def _apply_fresh(self, request, command_fingerprint, preflight, facts, linked):
        _validate_linked_staff_relation(request, facts, linked)
        _validate_locked_staff_set(request, facts, preflight); _validate_expected_versions(request, facts.leave_facts)
        preview = self._build_preview(facts, request.intent, request.correlation_id, linked, lock_holidays=True); _validate_preview_fingerprint(request, preview)
        _raise_if_impacts_blocked(request.correlation_id, preview.client_finance_impact, preview.payroll_impact, preview.orders_impact)
        return self._persist(request, preview, command_fingerprint, linked,
                             service_day_quotas=facts.leave_facts.assignment_plan.service_day_quotas)

    def _build_preview(self, facts, intent, correlation_id, linked_request, *, lock_holidays):
        facts = replace(facts, scheduling_facts=replace(
            facts.leave_facts, business_date=self._clock.today(),
        ))
        try:
            holiday_facts = _query_holiday_facts(
                facts.leave_facts,
                intent,
                self._holiday_query,
                lock_holidays,
            )
        except HolidayCalendarUnavailable as error:
            raise _workflow_error(
                correlation_id,
                ErrorCategory.UNAVAILABLE,
                "holiday_calendar_unavailable",
                "The canonical holiday calendar is unavailable.",
            ) from error
        candidate = _build_domain_candidate(
            facts,
            intent,
            correlation_id,
            tuple(item.holiday_date for item in holiday_facts.holidays),
        )
        calendar_candidate = _calendar_candidate(
            facts.leave_facts,
            candidate,
            holiday_facts,
            handover=intent.handover_date is not None,
        )
        # Financial slices carry the original pricing date/cap. Only the
        # lawful owner-changing candidate, never a new physical day count,
        # determines which unprotected payee receives a source slice.
        if candidate.financial_service_slices and facts.impact_facts is not None:
            enabled = {row.holiday_date for row in holiday_facts.holidays if row.is_double_pay_default}
            slices = tuple(replace(row, double_pay=row.effective_date in enabled)
                           for row in candidate.financial_service_slices)
            fees = facts.original_assignment_floor_fees
            if not fees and facts.impact_facts.order_terms.floor_fee.is_zero:
                fees = tuple((identity, MoneyNTD(0)) for identity in
                             sorted({row.source_assignment_identity for row in slices}))
            ids = {row.source_assignment_identity for row in slices}
            if (len(dict(fees)) != len(fees) or set(dict(fees)) != ids
                    or tuple(sorted(fees, key=lambda row: row[0])) != fees
                    or any(value.amount < 0 for _, value in fees)
                    or sum(value.amount for _, value in fees) > facts.impact_facts.order_terms.floor_fee.amount):
                raise _workflow_error(correlation_id, ErrorCategory.CONFLICT,
                                      "leave_financial_floor_fee_lineage_invalid",
                                      "原服務日樓層費分配缺乏有效依據，請重新核對帳務資料。")
            candidate = replace(candidate, financial_service_slices=slices,
                                original_assignment_floor_fees=fees,
                                fingerprint=fingerprint_payload({
                                    "leave": candidate.fingerprint.value,
                                    "financial_service_slices": [row.canonical_payload() for row in slices],
                                    "original_assignment_floor_fees": [(identity, value.amount) for identity, value in fees],
                                }))
        client_finance, payroll, orders = self._build_impacts(facts, candidate, correlation_id, intent)
        result = _preview_result(facts.leave_facts, candidate, client_finance, payroll, orders, calendar_candidate, linked_request)
        if intent.handover_date is not None and facts.impact_facts is not None:
            from subsystems.scheduling.service_handover_accounting import build_handover_accounting
            result = replace(result, accounting=build_handover_accounting(
                facts.impact_facts, candidate.scheduling, payroll, client_finance,
                official_schedules=facts.leave_facts.official_schedules,
                financial_service_slices=facts.leave_facts.financial_service_slices,
                original_assignment_floor_fees=candidate.original_assignment_floor_fees,
            ))
        return result

    def _build_impacts(self, facts, candidate, correlation_id, intent):
        if facts.financial_protection_blocker is not None:
            blocked = _blocked_impact(facts.financial_protection_blocker)
            return blocked, blocked, blocked
        if facts.impact_facts is None:
            blocked = tuple(_blocked_impact(code) for code in facts.preview_blockers)
            return blocked[0], blocked[0], blocked[0]
        impact_facts = facts.impact_facts
        if candidate.financial_service_slices:
            slices = candidate.financial_service_slices
            impact_facts = replace(impact_facts,
                client_finance=replace(impact_facts.client_finance,
                                       financial_service_slices=slices, allocate_by_hours=False),
                payroll=replace(impact_facts.payroll,
                                financial_service_slices=slices, allocate_by_hours=False,
                                original_assignment_floor_fees=candidate.original_assignment_floor_fees))
        client_finance = _preview_impact(
            lambda: self._client_finance_port.preview_leave_substitution(
                impact_facts,
                candidate.scheduling,
            )
        )
        payroll = _preview_impact(
            lambda: (self._payroll_port.preview_handover if intent.handover_date is not None
                     else self._payroll_port.preview_leave_substitution)(
                impact_facts,
                candidate.scheduling,
            )
        )
        orders = _preview_impact(
            lambda: self._orders_port.preview_leave_substitution(
                impact_facts,
                candidate.scheduling,
                client_finance,
            )
        )
        return client_finance, payroll, orders

    def _persist(self, request, preview, command_fingerprint, linked, *, service_day_quotas=()):
        context = LeaveSubstitutionPersistenceContext(
            idempotency_key=request.idempotency_key,
            actor=request.actor,
            reason=request.reason,
            correlation_id=request.correlation_id,
            preview_fingerprint=preview.fingerprint,
            command_fingerprint=command_fingerprint,
            expected_order_version=preview.order_version,
            waiting_lock_ids=(),
            expected_client_finance_version=preview.client_finance_version,
            expected_payroll_version=preview.payroll_version,
            handover_date=request.intent.handover_date,
            expected_scheduling_version=preview.scheduling_version,
            service_day_quotas=service_day_quotas,
        )
        scheduling_result = self._repository.replace_scheduling_generation(preview.candidate.scheduling, context)
        event_ids = self._repository.append_batch_outcomes(request, preview, command_fingerprint, scheduling_result)
        # Receipt and monetary writers share one unit of work. A slice-backed
        # write must make its canonical lineage available to the government
        # and payroll readback they invoke before commit. Any later failure
        # rolls back the claim, schedule, outcome and receipt together.
        if preview.candidate.financial_service_slices:
            linked_result = _resolve_and_enqueue_linked(self._linked_request_resolver, request, linked)
            receipt = _build_receipt(request, preview, event_ids, linked_result)
            self._repository.save_receipt(
                StoredLeaveSubstitutionReceipt(command_fingerprint, receipt, _receipt_snapshot(receipt)),
                scheduling_result, context,
            )
        self._client_finance_port.persist_leave_substitution(preview.client_finance_impact, context, scheduling_result)
        self._payroll_port.persist_leave_substitution(preview.payroll_impact, context, scheduling_result)
        self._orders_port.persist_leave_substitution(preview.orders_impact, context, scheduling_result)
        if preview.candidate.financial_service_slices:
            return receipt
        linked_result = _resolve_and_enqueue_linked(
            self._linked_request_resolver,
            request,
            linked,
        )
        receipt = _build_receipt(request, preview, event_ids, linked_result)
        result_snapshot = _receipt_snapshot(receipt)
        self._repository.save_receipt(StoredLeaveSubstitutionReceipt(command_fingerprint, receipt, result_snapshot), scheduling_result, context)
        return receipt


def _build_domain_candidate(facts, intent, correlation_id, holiday_rest_dates=()):
    try: return build_leave_substitution_candidate(facts.leave_facts, intent, holiday_rest_dates)
    except LeaveSubstitutionDomainError as exception: raise _domain_workflow_error(correlation_id, exception) from exception
def _preview_result(facts, candidate, client_finance, payroll, orders, calendar_candidate, linked_request):
    blockers = tuple(sorted(set(item for impact in (client_finance, payroll, orders) for item in impact.blockers)))
    linked_fingerprint = _linked_result_payload(linked_request)
    return LeaveSubstitutionPreview(candidate, client_finance, payroll, orders, facts.assignment_plan.order_version, facts.assignment_plan.scheduling_version, facts.assignment_plan.client_finance_version, facts.assignment_plan.payroll_version, fingerprint_payload({"leave":candidate.fingerprint.value,"client_finance":client_finance.fingerprint.value,"payroll":payroll.fingerprint.value,"orders":orders.fingerprint.value,"holiday_version":calendar_candidate.holiday_version,"linked_request":linked_fingerprint}), calendar_candidate, LeaveApplyReadiness("blocked" if blockers else "ready", blockers), linked_request)


def _blocked_impact(blocker):
    return BlockedLeaveImpact(
        0,
        0,
        fingerprint_payload({"leave_preview_blocker": blocker}),
        (blocker,),
    )


def _calendar_candidate(facts, candidate, holiday_facts, *, handover=False):
    before = {item.work_date: item.staff_id for item in facts.official_schedules}
    after = {service_date: assignment.staff_id for assignment in candidate.scheduling.assignments for service_date in assignment.service_dates}
    outcomes = {item.original_work_date: item for item in candidate.outcomes}
    cells = []
    for calendar_date in sorted(set(before) | set(after)):
        outcome = outcomes.get(calendar_date)
        change = "unchanged"
        if outcome is not None:
            change = "substitute" if outcome.resolution_type.value == "substitute" else "deferred_from"
        elif calendar_date not in before:
            change = "deferred_to"
        cells.append(LeaveCalendarDay(calendar_date.isoformat(), "service" if calendar_date in before else "none", "service" if calendar_date in after else "none", change, before.get(calendar_date), after.get(calendar_date)))
    service_dates = tuple(sorted(set(before) | set(after)))
    holidays = tuple(
        item
        for item in holiday_facts.holidays
        if min(service_dates) <= item.holiday_date <= max(service_dates)
        and item.holiday_date not in facts.approved_holiday_work_dates
    )
    fixed_rest_days = tuple(
        value
        for value in _inclusive_calendar_dates(min(service_dates), max(service_dates))
        if value.weekday() in facts.fixed_rest_weekdays
        and value not in facts.approved_holiday_work_dates
    )
    outcomes_by_type = tuple(item.resolution_type.value for item in candidate.outcomes)
    return LeaveCalendarCandidate(
        len(before),
        len(after),
        _calendar_boundary(before, min),
        _calendar_boundary(before, max),
        _calendar_boundary(after, min),
        _calendar_boundary(after, max),
        facts.assignment_plan.contracted_service_days,
        outcomes_by_type.count("defer_following_assignments"),
        outcomes_by_type.count("substitute"),
        0 if handover else len(candidate.outcomes),
        len(holidays),
        len(fixed_rest_days),
        holiday_facts.holiday_version,
        tuple((item.holiday_date.isoformat(), item.holiday_name) for item in holidays),
        "conserved" if len(before) == len(after) else "failed",
        tuple(cells),
    )


def _query_holiday_facts(facts, intent, holiday_query, lock_holidays):
    service_dates = tuple(item.work_date for item in facts.official_schedules)
    if not service_dates:
        raise HolidayCalendarUnavailable("service dates are missing")
    service_horizon = facts.assignment_plan.contracted_service_days + len(intent.items)
    replacement_dates = tuple(
        item.replacement_work_date
        for item in intent.items
        if item.replacement_work_date is not None
    )
    policy_dates = service_dates + replacement_dates
    replacement_horizon = max(replacement_dates) if replacement_dates else max(service_dates)
    return holiday_query.query(
        min(policy_dates),
        max(
            max(service_dates) + timedelta(days=service_horizon),
            replacement_horizon,
        ),
        lock=lock_holidays,
    )


def _calendar_boundary(service_days, reducer):
    return None if not service_days else reducer(service_days).isoformat()


def _inclusive_calendar_dates(start_date, end_date):
    return tuple(
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
    )


def _preview_impact(build_impact):
    try:
        return build_impact()
    except ValueError as exception:
        code = str(exception) or "leave_substitution_impact_invalid"
        return BlockedLeaveImpact(
            0,
            0,
            fingerprint_payload({"blocked_impact": code}),
            (code,),
        )
def _build_receipt(request, preview, event_ids, linked_request):
    scheduling = preview.candidate.scheduling; return LeaveSubstitutionReceipt(request.idempotency_key.value, request.case_no, preview.orders_impact.resulting_version, scheduling.generation_number, scheduling.resulting_aggregate_version, preview.client_finance_impact.resulting_version, preview.payroll_impact.resulting_version, event_ids, preview.fingerprint, linked_request)
def _validate_replay_evidence(request, command_fingerprint, claim, evidence):
    parts = (evidence.header is not None, evidence.receipt is not None)
    if claim is CommandClaimState.CREATED:
        if any(parts) or evidence.outcomes: _raise_replay_integrity(request, "batch evidence exists without its claim")
        return None
    if not all(parts): _raise_replay_integrity(request, "batch replay evidence is incomplete")
    _validate_header_identity(request, command_fingerprint, evidence.header); _validate_outcome_evidence(request, evidence.header, evidence.outcomes); _validate_receipt_outcomes(request, evidence)
    if dict(evidence.receipt.result_snapshot) != _receipt_snapshot(evidence.receipt.receipt): _raise_replay_integrity(request, "receipt result snapshot is invalid")
    if evidence.receipt.command_fingerprint != command_fingerprint: raise _workflow_error(request.correlation_id, ErrorCategory.IDEMPOTENCY_MISMATCH, "batch_key_request_identity_conflict", "Batch key was already used with a different request identity.")
    return evidence.receipt.receipt
def _validate_header_identity(request, command_fingerprint, header):
    expected_snapshot = _request_snapshot(request)
    if dict(header.request_snapshot) != expected_snapshot or header.request_fingerprint != fingerprint_payload(expected_snapshot):
        _raise_replay_integrity(request, "batch request snapshot is invalid")
    matches = (header.batch_key == request.idempotency_key.value and header.case_no == request.case_no and header.command_fingerprint == command_fingerprint and header.preview_fingerprint == request.preview_fingerprint and header.item_count == len(request.intent.items) and header.actor == request.actor.actor_id and header.reason == request.reason)
    if not matches: raise _workflow_error(request.correlation_id, ErrorCategory.IDEMPOTENCY_MISMATCH, "batch_key_request_identity_conflict", "Batch key was already used with different request, actor, or reason.")
def _validate_outcome_evidence(request, header, outcomes):
    if len(outcomes) != header.item_count: _raise_replay_integrity(request, "batch outcome count is invalid")
    if tuple(item.item_index for item in outcomes) != tuple(range(header.item_count)): _raise_replay_integrity(request, "batch outcome ordinals are invalid")
    for item, outcome in zip(request.intent.items, outcomes):
        if not _outcome_identity_matches(request, item, outcome): _raise_replay_integrity(request, "batch outcome lineage is invalid")
def _validate_receipt_outcomes(request, evidence):
    if evidence.receipt.receipt.outcome_event_ids != tuple(item.outcome_event_id for item in evidence.outcomes): _raise_replay_integrity(request, "receipt outcome lineage is invalid")
def _outcome_identity_matches(request, item, outcome): return outcome.original_assignment_id == request.intent.original_assignment_id and outcome.original_schedule_id == item.original_schedule_id and outcome.work_date == item.work_date.isoformat() and outcome.resolution_type == item.resolution_type.value
def _validate_locked_staff_set(request, facts, preflight):
    fresh = {item.staff_id for item in facts.leave_facts.assignment_plan.effective_assignments}; fresh.update(item.substitute_staff_id for item in request.intent.items if item.substitute_staff_id is not None)
    if tuple(sorted(fresh)) != preflight: raise _workflow_error(request.correlation_id, ErrorCategory.CONFLICT, "scheduling_lock_set_stale", "Impacted caregiver set changed after preflight.")
def _validate_expected_versions(request, facts):
    plan = facts.assignment_plan; expected = (request.expected_order_version.value,request.expected_scheduling_version.value,request.expected_client_finance_version.value,request.expected_payroll_version.value); current = (plan.order_version,plan.scheduling_version,plan.client_finance_version,plan.payroll_version)
    if expected != current: raise _workflow_error(request.correlation_id, ErrorCategory.CONFLICT, "stale_version", "案件、排班或金額資料已由其他操作更新；請按「重新查詢最新資料」，核對後重新檢查代班影響。")
def _validate_preview_fingerprint(request, preview):
    if request.preview_fingerprint != preview.fingerprint: raise _workflow_error(request.correlation_id, ErrorCategory.CONFLICT, "stale_preview", "代班預覽依據已變更；請按「重新查詢最新資料」，核對後重新檢查代班影響。")
def _raise_if_impacts_blocked(correlation_id, *impacts):
    blockers = tuple(item for impact in impacts for item in impact.blockers)
    if blockers: raise LeaveSubstitutionWorkflowError(TypedError(ErrorCategory.DOMAIN_BLOCKED, "leave_substitution_domain_blocked", "Leave/substitution requires human review before Apply.", correlation_id, domain_blockers=tuple(sorted(set(blockers)))))
def _raise_if_claim_mismatched(request, claim):
    if claim is CommandClaimState.MISMATCH: raise _workflow_error(request.correlation_id, ErrorCategory.IDEMPOTENCY_MISMATCH, "batch_key_request_identity_conflict", "此操作識別已用於不同的代班內容；請先重新整理指派並核對已儲存結果，需改內容時重新預覽。")
def _raise_replay_integrity(request, message): raise _workflow_error(request.correlation_id, ErrorCategory.DOMAIN_BLOCKED, "invalid_batch_replay_snapshot", message)
def _command_fingerprint(request): return fingerprint_payload({"family":"scheduling-leave-substitution","batch_key":request.idempotency_key.value,"case_no":request.case_no,"request_fingerprint":_request_fingerprint(request).value,"expected_versions":{"order":request.expected_order_version.value,"scheduling":request.expected_scheduling_version.value,"client_finance":request.expected_client_finance_version.value,"payroll":request.expected_payroll_version.value},"preview_fingerprint":request.preview_fingerprint.value,"actor":request.actor.actor_id,"reason":request.reason})
def leave_request_fingerprint(intent): return fingerprint_payload({**_handover_identity(intent),"original_assignment_id":intent.original_assignment_id,"items":tuple({"original_schedule_id":item.original_schedule_id,"work_date":item.work_date.isoformat(),"resolution_type":item.resolution_type.value,"substitute_staff_id":item.substitute_staff_id,"is_double_pay":item.is_double_pay,"replacement_work_date":None if item.replacement_work_date is None else item.replacement_work_date.isoformat()} for item in intent.items)})
def _request_fingerprint(request): return fingerprint_payload(_request_snapshot(request))
def _request_snapshot(request): return {**_handover_identity(request.intent),"case_no":request.case_no,"original_assignment_id":request.intent.original_assignment_id,"items":[{"original_schedule_id":item.original_schedule_id,"work_date":item.work_date.isoformat(),"resolution_type":item.resolution_type.value,"substitute_staff_id":item.substitute_staff_id,"is_double_pay":item.is_double_pay,"replacement_work_date":None if item.replacement_work_date is None else item.replacement_work_date.isoformat()} for item in request.intent.items],"linked_request":None if request.linked_request is None else {"request_id":request.linked_request.request_id,"expected_version":request.linked_request.expected_version}}
def _handover_identity(intent):
    return {"handover_date": intent.handover_date.isoformat()} if intent.handover_date else {}
def _receipt_snapshot(receipt): return {"batch_key":receipt.batch_key,"case_no":receipt.case_no,"order_version":receipt.order_version,"scheduling_generation":receipt.scheduling_generation,"scheduling_version":receipt.scheduling_version,"client_finance_version":receipt.client_finance_version,"payroll_version":receipt.payroll_version,"outcome_event_ids":list(receipt.outcome_event_ids),"preview_fingerprint":receipt.preview_fingerprint.value,"linked_request":_linked_result_payload(receipt.linked_request)}
def _linked_result_payload(result): return None if result is None else {"request_id":result.request_id,"expected_version":result.expected_version,"resolved_version":result.resolved_version,"status":result.status,"receipt_key":result.receipt_key,"notification_intent":result.notification_intent,"staff_id":result.staff_id}
def _resolve_linked_preview(resolver, request):
    try: return resolver.preview(_linked_selection(request))
    except LinkedLeaveRequestResolutionError as error: raise _linked_workflow_error(request.correlation_id, error) from error
def _resolve_linked_apply(resolver, request):
    try: return resolver.lock_for_apply(_linked_selection(request))
    except LinkedLeaveRequestResolutionError as error: raise _linked_workflow_error(request.correlation_id, error) from error

def _linked_selection(request):
    return None if request.linked_request is None else replace(
        request.linked_request, service_dates=tuple(item.work_date for item in request.intent.items),
    )
def _resolve_and_validate_linked_apply(resolver, request, original_staff_id):
    linked = _resolve_linked_apply(resolver, request)
    if linked is not None and linked.staff_id != original_staff_id:
        raise _workflow_error(request.correlation_id, ErrorCategory.CONFLICT, "leave_request_staff_mismatch", "Linked leave request does not belong to the original assignment staff.")
    return linked
def _resolve_and_enqueue_linked(resolver, request, linked):
    try: return resolver.resolve_and_enqueue(linked, receipt_key=request.idempotency_key.value, idempotency_key=request.idempotency_key, correlation_id=request.correlation_id)
    except LinkedLeaveRequestResolutionError as error: raise _linked_workflow_error(request.correlation_id, error) from error
def _validate_linked_staff_relation(request, facts, linked):
    if linked is None: return
    original = next((item for item in facts.leave_facts.assignment_plan.effective_assignments if item.assignment_id == request.intent.original_assignment_id), None)
    if original is None or original.staff_id != linked.staff_id: raise _workflow_error(request.correlation_id, ErrorCategory.CONFLICT, "leave_request_staff_mismatch", "Linked leave request does not belong to the original assignment staff.")
def _linked_workflow_error(correlation_id, error):
    code = str(error) or "leave_request_invalid"
    category = ErrorCategory.NOT_FOUND if code == "leave_request_not_found" else ErrorCategory.IDEMPOTENCY_MISMATCH if "idempotency" in code else ErrorCategory.DOMAIN_BLOCKED if code == "leave_request_not_resolvable" else ErrorCategory.CONFLICT
    messages = {
        "leave_request_stale": "請假待辦已由其他操作更新；請按「重新查詢最新資料」，並在收件匣切換狀態核對最新處理結果。",
        "leave_request_not_resolvable": "這筆請假待辦目前不是已受理處理中，無法再套用代班；請重新整理收件匣並核對待辦狀態。",
        "leave_request_dates_outside_window": "選取的服務日不在這筆請假申請期間內；請在「請假之服務日」改選申請期間內的日期，再重新檢查代班影響。",
        "leave_request_dates_missing": "這筆請假申請缺少完整起迄日期；請重新讀取請假待辦並核對申請期間。",
    }
    return _workflow_error(correlation_id, category, code, messages.get(code, "Linked leave request rejected the leave/substitution command."))
def _mysql_error_code(error):
    arguments = getattr(error, "args", ())
    return arguments[0] if arguments and isinstance(arguments[0], int) else 0
def _raise_replay_repository_error(request, error):
    if str(error) == "invalid_batch_replay_snapshot":
        _raise_replay_integrity(request, "batch replay snapshot is invalid")
    raise error
def _domain_workflow_error(correlation_id, exception):
    code = str(exception)
    handover_messages = {
        "handover_service_not_started": "本案尚未開始服務，請由原案件辦理服務前更換月嫂。",
        "handover_date_in_past": "交接日期不能早於今天，請重新查詢本案服務日期。",
        "handover_remaining_service_missing": "交接日之後沒有這位原月嫂的正式服務日。",
        "handover_remaining_service_changed": "剩餘服務日期已變更，請重新查詢最新資料後再儲存。",
        "handover_requires_one_successor": "請指定同一位接任月嫂承接這次剩餘服務。",
        "handover_must_preserve_service_terms": "換人必須保留原服務日期與時數。",
    }
    if code == "leave_ordered_date_adjustment_requires_restore":
        return _workflow_error(correlation_id, ErrorCategory.DOMAIN_BLOCKED, code,
            "本案分段服務仍有未復原或無法核對的服務日期合併／分裂紀錄。請先由服務日期確認處使用原配對還原正常班表，再重新預覽換人或延期；原班表與帳務未變更。")
    if code in handover_messages:
        return _workflow_error(correlation_id,
            ErrorCategory.CONFLICT if code == "handover_remaining_service_changed" else ErrorCategory.VALIDATION,
            code, handover_messages[code])
    categories = {LeaveSubstitutionIssue.INVALID_INTENT:ErrorCategory.VALIDATION,LeaveSubstitutionIssue.ASSIGNMENT_NOT_FOUND:ErrorCategory.NOT_FOUND}; return _workflow_error(correlation_id,categories.get(exception.issue,ErrorCategory.DOMAIN_BLOCKED),exception.issue.value,str(exception))
def _impact_workflow_error(correlation_id, exception):
    code = str(exception) or "leave_substitution_impact_invalid"; return LeaveSubstitutionWorkflowError(TypedError(ErrorCategory.DOMAIN_BLOCKED,code,"A dependent Domain rejected the leave/substitution impact.",correlation_id,domain_blockers=(code,)))
def _workflow_error(correlation_id, category, code, message): return LeaveSubstitutionWorkflowError(TypedError(category,code,message,correlation_id))
def _validate_case_number(case_no): require_canonical_text(case_no,"case number",_CASE_NUMBER_MAXIMUM_LENGTH)
def _canonical_staff_ids(staff_ids):
    canonical = tuple(sorted(set(staff_ids)))
    if canonical != staff_ids or not canonical: raise ValueError("scheduling impacted staff ids must be canonical")
    if any(isinstance(value,bool) or not isinstance(value,int) or value <= 0 for value in canonical): raise ValueError("scheduling impacted staff ids must be positive integers")
    return canonical
