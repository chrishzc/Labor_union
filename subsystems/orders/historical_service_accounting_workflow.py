"""
File: historical_service_accounting_workflow.py
Description: 保存歷史訂單實際服務天數與帳務比較結果。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Callable, Protocol

from domains.client_finance.historical_obligation_calculation import (
    HistoricalClientObligationCandidate,
    build_historical_client_obligation_candidate,
)
from domains.orders.historical_service_accounting import (
    HistoricalActualServiceDaysCandidate,
    HistoricalActualServiceDaysInput,
    HistoricalAssignmentServiceFact,
    HistoricalOrderActualStartDateChange,
    HistoricalServiceAssignmentFacts,
    build_historical_actual_service_days_candidate,
    validate_historical_order_actual_start_date,
)
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.orders.terms import ServiceTimeTerms
from domains.payroll.calculation import (
    AssignmentRateSnapshot,
    PayrollAdjustment,
    PayrollTerms,
)
from domains.payroll.historical_calculation import (
    HistoricalAssignmentServiceFacts,
    HistoricalCasePayrollCandidate,
    build_historical_case_payroll_candidate,
)
from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
from shared_kernel.clock import BusinessClock, SystemBusinessClock
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.money import MoneyNTD
from shared_kernel.ports import UnitOfWork
from subsystems.staff_payables.case_accounting_query import StaffFundingPortion
from shared_kernel.validation import require_canonical_text, require_nonnegative_integer
from domains.payroll.installments import (
    allocate_historical_subsidy, allocate_primary_staff_subsidy, confirmed_subsidy_installments,
)
from subsystems.payroll.terms_impact import (
    HistoricalPayrollAllocation, HistoricalPayrollAssignment, PayrollTermsImpactCandidate, PayrollTermsSourceFacts,
    build_historical_payroll_attribution_impact,
)
from subsystems.client_finance.pricing_configuration import HistoricalRepricingPlan

if TYPE_CHECKING:
    from subsystems.payroll.historical_baseline_obligation_sync import HistoricalFundingSchedule


@dataclass(frozen=True, slots=True)
class HistoricalServiceAccountingAssignmentFacts:
    assignment_identity: str
    staff_id: int
    staff_name: str
    rate_snapshot: AssignmentRateSnapshot
    effective_adjustment: MoneyNTD
    actual_service_days: int | None = None
    actual_service_hours: Decimal | None = None
    service_fact: HistoricalAssignmentServiceFact | None = None
    adopted_start_date: date | None = None
    adopted_end_date: date | None = None

    def __post_init__(self) -> None:
        require_canonical_text(self.assignment_identity, "assignment identity", 191)
        require_canonical_text(self.staff_name, "staff name", 100)
        if self.rate_snapshot.assignment_identity != self.assignment_identity:
            raise ValueError("historical_actual_service_days_assignment_mismatch")
        if not isinstance(self.effective_adjustment, MoneyNTD):
            raise TypeError("payroll adjustment must be MoneyNTD")


@dataclass(frozen=True, slots=True)
class HistoricalServiceAccountingBaseline:
    event_id: int
    total_actual_service_days: int
    total_actual_service_hours: Decimal
    historical_floor_fee_ntd: int
    client_obligation_amount_ntd: int
    staff_obligation_amount_ntd: int


HISTORICAL_COMPLETED_SCHEDULE_FAMILY = "orders_historical_completed_schedule"
HISTORICAL_ORDER_ACTUAL_START_FAMILY = "historical_completed_order_actual_start/v1"


@dataclass(frozen=True, slots=True)
class HistoricalStaffServiceDates:
    staff_id: int
    service_dates: tuple[date, ...]

    def payload(self) -> dict[str, object]:
        return {"staff_id": self.staff_id, "service_dates": [day.isoformat() for day in self.service_dates]}


@dataclass(frozen=True, slots=True)
class HistoricalFormalScheduleFacts:
    start_date: date | None
    end_date: date | None
    service_time: ServiceTimeTerms | None
    aggregate_version: int
    generation_number: int
    current_assignment_ids: tuple[tuple[int, int], ...]
    current_dates: tuple[HistoricalStaffServiceDates, ...]
    can_replace: bool

    @property
    def period(self) -> tuple[date, date] | None:
        if self.start_date is None or self.end_date is None or self.start_date > self.end_date:
            return None
        return self.start_date, self.end_date


@dataclass(frozen=True, slots=True)
class HistoricalServiceAccountingFacts:
    case_no: str
    lifecycle_status: OrderLifecycleStatus
    lifecycle_version: int
    adoption_receipt_id: int
    adoption_source_identity: str
    historical_day_revision: int
    client_finance_version: int
    payroll_version: int
    contracted_service_days: int
    service_hours_per_day: Decimal | int
    contractual_floor_fee: MoneyNTD
    client_identity_status: str
    assignments: tuple[HistoricalServiceAccountingAssignmentFacts, ...]
    client_policy_version: str
    client_hourly_rate: MoneyNTD
    completed_on: date
    staff_payment_due_date: date | None
    attribution_adopted: bool = False
    accounting_pending: tuple[str, ...] = ()
    service_baseline: HistoricalServiceAccountingBaseline | None = None
    partial_service_facts_version: int | None = None
    formal_schedule: HistoricalFormalScheduleFacts | None = None
    order_actual_start_date: date | None = None

    def __post_init__(self) -> None:
        if isinstance(self.service_hours_per_day, float):
            raise TypeError("service hours per day must use Decimal or int")
        require_canonical_text(self.case_no, "case number", 50)
        require_canonical_text(
            self.adoption_source_identity, "historical adoption source identity", 191
        )
        require_canonical_text(
            self.client_policy_version, "client payment policy version", 100
        )
        if not isinstance(self.client_hourly_rate, MoneyNTD):
            raise TypeError("client hourly rate must be MoneyNTD")
        if self.client_hourly_rate.amount <= 0:
            raise ValueError("client hourly rate must be positive")
        if not isinstance(self.completed_on, date):
            raise TypeError("completed_on must be a date")
        if self.staff_payment_due_date is not None and not isinstance(
            self.staff_payment_due_date, date
        ):
            raise TypeError("staff_payment_due_date must be a date")
        for value, field in (
            (self.lifecycle_version, "lifecycle version"),
            (self.historical_day_revision, "historical day revision"),
            (self.client_finance_version, "client finance version"),
            (self.payroll_version, "payroll version"),
        ):
            require_nonnegative_integer(value, field)
        if self.adoption_receipt_id <= 0:
            raise ValueError("historical_accounting_obligation_binding_invalid")
        identities = tuple(item.assignment_identity for item in self.assignments)
        if not identities or identities != tuple(sorted(set(identities))):
            raise ValueError("historical_actual_service_days_assignment_mismatch")

    @property
    def can_correct_order_actual_start_date(self) -> bool:
        return self.lifecycle_status is OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED and not (
            self.formal_schedule and self.formal_schedule.current_dates
        )


@dataclass(frozen=True, slots=True)
class HistoricalOrderActualStartDateFacts:
    case_no: str
    lifecycle_status: OrderLifecycleStatus
    lifecycle_version: int
    adoption_receipt_id: int
    actual_start_date: date | None
    completed_on: date | None
    has_formal_schedule: bool
    historical_day_revision: int
    client_finance_version: int
    payroll_version: int


@dataclass(frozen=True, slots=True)
class ConfirmHistoricalServiceDaysIntent:
    case_no: str
    caregivers: tuple[HistoricalActualServiceDaysInput, ...]
    service_facts: tuple[HistoricalAssignmentServiceFact, ...] = ()

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", 50)


@dataclass(frozen=True, slots=True)
class HistoricalAttributionIntent:
    case_no: str
    days_by_staff: tuple[tuple[int, int], ...]
    evidence: str
    service_facts: tuple[HistoricalAssignmentServiceFact, ...] = ()
    service_dates_by_staff: tuple[HistoricalStaffServiceDates, ...] | None = None
    order_actual_start_date: date | None = None


@dataclass(frozen=True, slots=True)
class HistoricalAttributionPreview:
    comparison: HistoricalServiceAccountingCandidate | HistoricalServiceFactsCorrectionCandidate | HistoricalOrderActualStartDateFacts
    payroll: PayrollTermsImpactCandidate | None
    fingerprint: PreviewFingerprint
    reopen: bool
    manual_amounts: tuple[tuple[str, int, int, int], ...] = ()
    funding: tuple[tuple[int, str, int, int, date | None], ...] = ()
    original_funding: tuple[tuple[int, str, int, int, date | None], ...] = ()
    accounting_pending: tuple[str, ...] = ()
    volume_repricing: HistoricalRepricingPlan | None = None
    formal_schedule: SchedulingGenerationCandidate | None = None
    order_actual_start_date_change: HistoricalOrderActualStartDateChange | None = None


@dataclass(frozen=True, slots=True)
class HistoricalServiceAccountingCandidate:
    facts: HistoricalServiceAccountingFacts
    service_days: HistoricalActualServiceDaysCandidate
    payroll: HistoricalCasePayrollCandidate
    client_finance: HistoricalClientObligationCandidate
    fingerprint: PreviewFingerprint
    volume_repricing: HistoricalRepricingPlan | None = None


@dataclass(frozen=True, slots=True)
class HistoricalServiceFactsCorrectionCandidate:
    facts: HistoricalServiceAccountingFacts
    service_facts: tuple[HistoricalAssignmentServiceFact, ...]
    fingerprint: PreviewFingerprint


@dataclass(frozen=True, slots=True)
class ApplyHistoricalServiceAccounting:
    intent: ConfirmHistoricalServiceDaysIntent
    expected_lifecycle_version: int
    expected_historical_day_revision: int
    expected_client_finance_version: int
    expected_payroll_version: int
    preview_fingerprint: PreviewFingerprint
    idempotency_key: IdempotencyKey
    actor: ActorContext
    reason: str
    correlation_id: CorrelationId

    def __post_init__(self) -> None:
        require_canonical_text(self.reason, "reason", 500, allow_empty=True)


@dataclass(frozen=True, slots=True)
class HistoricalServiceAccountingReceipt:
    case_no: str
    resulting_historical_day_revision: int
    resulting_client_finance_version: int
    resulting_payroll_version: int
    total_actual_service_days: int | None
    client_obligation_amount_ntd: int | None
    staff_obligation_amount_ntd: int | None
    preview_fingerprint: PreviewFingerprint
    replayed: bool = False
    accounting_pending: tuple[str, ...] = ()
    order_actual_start_date: date | None = None


@dataclass(frozen=True, slots=True)
class StoredHistoricalServiceAccountingReceipt:
    command_fingerprint: PreviewFingerprint
    receipt: HistoricalServiceAccountingReceipt


class HistoricalServiceAccountingError(Exception):
    def __init__(self, error: TypedError) -> None:
        self.error = error
        super().__init__(error.code)


class HistoricalServiceAccountingRepository(Protocol):
    def load(
        self, case_no: str, *, for_update: bool
    ) -> HistoricalServiceAccountingFacts: ...

    def lock_attribution_order(self, case_no: str) -> None: ...

    def lock_formal_schedule_for_apply(self, case_no: str) -> None: ...

    def load_order_actual_start_date(
        self, case_no: str, *, for_update: bool,
    ) -> HistoricalOrderActualStartDateFacts: ...

    def load_attribution(
        self, case_no: str, staff_ids: tuple[int, ...], *, for_update: bool,
        initial_completed_on: date | None = None,
    ) -> tuple[
        HistoricalServiceAccountingFacts, PayrollTermsSourceFacts, int, dict[int, str],
        tuple[tuple[int, int], ...], tuple[tuple[str, int, int, int], ...],
        tuple[tuple[int, StaffFundingPortion], ...], tuple[str, ...], HistoricalFundingSchedule | None,
    ]: ...

    def persist_attribution(
        self, intent: HistoricalAttributionIntent, preview: HistoricalAttributionPreview,
        command: PreviewFingerprint, *, actor: ActorContext, reason: str,
        key: IdempotencyKey, correlation: CorrelationId,
    ) -> HistoricalServiceAccountingReceipt: ...

    def validate_formal_schedule(
        self, schedule: SchedulingGenerationCandidate, facts: HistoricalFormalScheduleFacts, *, for_update: bool,
    ) -> None: ...

    def price_initial_historical_attribution(
        self, comparison: HistoricalServiceAccountingCandidate, completed_on: date, *, for_update: bool,
    ) -> tuple[HistoricalServiceAccountingCandidate, HistoricalFundingSchedule]: ...

    def preview_service_volume(
        self, case_no: str, before: dict[str, Decimal], after: dict[str, Decimal], *, for_update: bool,
    ) -> HistoricalRepricingPlan: ...

    def preview_day_count_repricing(
        self,
        facts: HistoricalServiceAccountingFacts,
        candidate: HistoricalServiceAccountingCandidate,
        *,
        for_update: bool,
    ) -> HistoricalRepricingPlan | None: ...

    def find_receipt(
        self, key: IdempotencyKey
    ) -> StoredHistoricalServiceAccountingReceipt | None: ...

    def persist(
        self,
        request: ApplyHistoricalServiceAccounting,
        candidate: HistoricalServiceAccountingCandidate,
    ) -> HistoricalServiceAccountingReceipt: ...


class HistoricalServiceAccountingWorkflow:
    def __init__(
        self,
        repository: HistoricalServiceAccountingRepository,
        unit_of_work_factory: Callable[[], UnitOfWork],
        *,
        clock: BusinessClock = SystemBusinessClock(),
    ) -> None:
        self._repository = repository
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock

    def query(self, case_no: str) -> HistoricalServiceAccountingFacts:
        require_canonical_text(case_no, "case number", 50)
        return self._repository.load(case_no, for_update=False)

    def preview_attribution(self, intent: HistoricalAttributionIntent, *, lock: bool = False) -> HistoricalAttributionPreview:
        require_canonical_text(intent.evidence, "service evidence", 500)
        if intent.order_actual_start_date is not None:
            return self._preview_order_actual_start_date(intent, intent.order_actual_start_date, lock=lock)
        if intent.service_facts:
            if intent.service_dates_by_staff is not None:
                raise ValueError("historical_formal_schedule_service_facts_separate")
            return self._preview_completed_service_facts(intent, lock=lock)
        days = dict(intent.days_by_staff)
        minimum_caregivers = 1 if intent.service_dates_by_staff is not None else 2
        if len(days) != len(intent.days_by_staff) or len(days) < minimum_caregivers or any(
            staff_id <= 0 or count <= 0 for staff_id, count in intent.days_by_staff
        ):
            raise ValueError("historical_attribution_days_invalid")
        single_calendar = len(days) == 1 and intent.service_dates_by_staff is not None
        initial_completed_on = max(
            (day for row in (intent.service_dates_by_staff or ()) for day in row.service_dates), default=None,
        )
        attribution = self._repository.load_attribution(
            intent.case_no, tuple(sorted(days)), for_update=lock, initial_completed_on=initial_completed_on,
        )
        facts, source, current_days, people, payable_versions, manual_amounts, previous_funding, pending, replacement_split = attribution
        if "historical_attribution_funding_review_required" in pending and intent.service_dates_by_staff is None:
            raise ValueError("historical_attribution_funding_review_required")
        schedule_facts = facts.formal_schedule
        if intent.service_dates_by_staff is None and schedule_facts and schedule_facts.current_dates:
            confirmed_days = {item.staff_id: len(item.service_dates) for item in schedule_facts.current_dates}
            if days != confirmed_days:
                raise ValueError("historical_formal_schedule_dates_required")
        if sum(days.values()) != current_days:
            raise ValueError("historical_attribution_total_days_changed")
        existing = {item.staff_id: item for item in facts.assignments}
        if len(existing) != len(facts.assignments) or set(existing) - days.keys():
            raise ValueError("historical_attribution_assignment_coverage_required")
        assignments = []
        for staff_id in sorted(days):
            if staff_id in existing:
                assignments.append(existing[staff_id])
                continue
            policy = source.case_policy
            if policy is None or policy.hourly_rate is None or policy.tiered is not None:
                raise ValueError("historical_attribution_rate_review_required")
            identity = f"new-staff:{staff_id}"
            assignments.append(HistoricalServiceAccountingAssignmentFacts(
                identity, staff_id, people[staff_id],
                AssignmentRateSnapshot(identity, policy.policy_version, policy.policy_kind, policy.hourly_rate),
                MoneyNTD(0),
            ))
        proposed = replace(facts, assignments=tuple(sorted(assignments, key=lambda item: item.assignment_identity)))
        service_intent = ConfirmHistoricalServiceDaysIntent(intent.case_no, tuple(
            HistoricalActualServiceDaysInput(item.assignment_identity, item.staff_id, days[item.staff_id])
            for item in proposed.assignments
        ), intent.service_facts)
        comparison = _candidate(proposed, service_intent, attribution=True)
        schedule = None
        start_date_change = None
        schedule_payload = {}
        if intent.service_dates_by_staff is not None:
            schedule = _formal_schedule_candidate(comparison, intent.service_dates_by_staff, today=self._clock.today())
            assert schedule_facts is not None
            self._repository.validate_formal_schedule(schedule, schedule_facts, for_update=lock)
            start_date_change = HistoricalOrderActualStartDateChange(
                facts.order_actual_start_date, min(item.service_dates[0] for item in schedule.assignments),
            )
            schedule_payload = {"formal_schedule": {
                "version": schedule.expected_aggregate_version,
                "generation": schedule.generation_number,
                "clock": schedule_facts.service_time.canonical_payload() if schedule_facts.service_time else None,
                "prior_actual_start": facts.order_actual_start_date.isoformat() if facts.order_actual_start_date else None,
                "prior_actual_end": facts.completed_on.isoformat() if facts.completed_on else None,
                "dates": [item.payload() for item in _canonical_schedule_dates(intent.service_dates_by_staff)],
            }}
        formal_payroll = getattr(self._repository, "preview_formal_schedule_payroll", None)
        if (schedule is not None and facts.lifecycle_status is OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED
                and formal_payroll is not None):
            comparison, protected_differences, detail_fingerprint = formal_payroll(comparison, schedule, for_update=lock)
            return HistoricalAttributionPreview(
                comparison, None, fingerprint_payload({
                    "comparison": comparison.fingerprint.value, "staff_payables": payable_versions,
                    "payroll_version": source.payroll_version, "detail_payroll": detail_fingerprint,
                    "pending": protected_differences, "evidence": intent.evidence, **schedule_payload,
                }), False, accounting_pending=protected_differences,
                formal_schedule=schedule, order_actual_start_date_change=start_date_change,
            )
        initial_funding_rows: list[tuple[int, str, int, int, date | None]] = []
        initial_accounting_payload: dict[str, object] = {}
        if not pending and (not source.existing_obligations or replacement_split is not None):
            completed_on = (max(item.service_dates[-1] for item in schedule.assignments)
                            if schedule is not None else facts.completed_on)
            if completed_on is None:
                raise ValueError("historical_attribution_funding_review_required")
            comparison, initial_funding = self._repository.price_initial_historical_attribution(
                comparison, completed_on, for_update=lock,
            )
            if replacement_split is not None and (
                not initial_funding.portions or initial_funding.pending_reason is not None
            ):
                pending = ("historical_attribution_funding_review_required",)
            initial_accounting_payload["initial_accounting"] = {
                "completed_on": completed_on.isoformat(),
                "due_date": initial_funding.due_date.isoformat() if initial_funding.due_date else None,
                "pending_reason": initial_funding.pending_reason,
            }
            if pending or initial_funding.due_date is None or initial_funding.pending_reason == "historical_payroll_funding_conflict":
                pending = ("historical_attribution_funding_review_required",)
            else:
                source = replace(source, staff_payment_due_date=initial_funding.due_date)
                if single_calendar:
                    staff_id = next(iter(days))
                    initial_funding_rows.extend((staff_id, part.funding_kind, part.amount, 0, part.due_date)
                                                for part in initial_funding.portions)
                elif initial_funding.portions:
                    people = comparison.payroll.assignments
                    try:
                        subsidy = allocate_primary_staff_subsidy(
                            sum(part.amount for part in initial_funding.portions if part.funding_kind == "subsidy"),
                            {person.staff_id: (_decimal_hours(person.actual_hours), days[person.staff_id]) for person in people},
                            {person.staff_id: person.total_payable.amount for person in people},
                        )
                    except ValueError:
                        pending = ("historical_attribution_funding_review_required",)
                    else:
                        for person in people:
                            total = person.total_payable.amount
                            if total <= 0:
                                continue
                            for part in confirmed_subsidy_installments(
                                total, subsidy[person.staff_id], initial_funding.due_date, completed_on,
                            ):
                                initial_funding_rows.append((person.staff_id, part.funding_kind, part.amount, 0, part.due_date))
        if pending:
            if schedule is None and "historical_attribution_funding_review_required" in pending:
                raise ValueError("historical_attribution_funding_review_required")
            return HistoricalAttributionPreview(
                comparison, None, fingerprint_payload({
                    "comparison": comparison.fingerprint.value, "pending": pending,
                    "staff_payables": payable_versions, "evidence": intent.evidence,
                    **initial_accounting_payload, **schedule_payload,
                }), facts.lifecycle_status is OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
                accounting_pending=pending, formal_schedule=schedule, order_actual_start_date_change=start_date_change,
            )
        payroll_candidate = comparison.payroll
        payroll_assignments = proposed.assignments
        keys = {item.assignment_identity: f"historical:{facts.historical_day_revision + 1}:{item.staff_id}"
                for item in proposed.assignments}
        impact = build_historical_payroll_attribution_impact(
            source, HistoricalPayrollAllocation(intent.case_no, tuple(
                HistoricalPayrollAssignment(keys[item.assignment_identity],
                    int(item.assignment_identity.removeprefix("assignment:")) if item.staff_id in existing else None)
                for item in payroll_assignments
            )), replace(payroll_candidate, assignments=tuple(
                replace(item, assignment_identity=keys[item.assignment_identity]) for item in payroll_candidate.assignments
            )), tuple(replace(item.rate_snapshot, assignment_identity=keys[item.assignment_identity])
                       for item in payroll_assignments),
            PayrollTerms(facts.contracted_service_days, _decimal_hours(facts.service_hours_per_day), facts.contractual_floor_fee),
            f"historical-attribution:{intent.case_no}:{facts.historical_day_revision + 1}",
        )
        reopen = facts.lifecycle_status is OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED and (
            any(item.action.value == "establish" and item.amount.amount > 0 for item in impact.actions)
            or any(item.recovery_increase.amount > 0 or item.revised_entitlement.amount > item.paid_net_amount.amount
                   for item in impact.frozen_settlements)
        )
        funding = initial_funding_rows
        original_funding: list[tuple[int, str, int, int, date | None]] = []
        for staff_id, portion in previous_funding:
            settled_ntd = portion.settled_ntd
            if settled_ntd is None:
                raise ValueError("historical_attribution_source_payout_conflict")
            original_funding.append(
                (staff_id, portion.funding_kind, portion.amount_ntd, settled_ntd, portion.due_date)
            )
        if previous_funding:
            subsidy = allocate_historical_subsidy(
                sum(portion.amount_ntd for _, portion in previous_funding if portion.funding_kind == "subsidy"), days,
            )
            paid = {(staff_id, kind): settled for staff_id, kind, _, settled, _ in original_funding}
            due_dates = {(staff_id, portion.funding_kind): portion.due_date for staff_id, portion in previous_funding}
            for item in payroll_candidate.assignments:
                for portion in confirmed_subsidy_installments(
                    item.total_payable.amount, subsidy[item.staff_id], source.staff_payment_due_date, facts.completed_on,
                ):
                    pair = item.staff_id, portion.funding_kind
                    already_paid = paid.get(pair, 0)
                    if already_paid > portion.amount:
                        raise ValueError("historical_attribution_source_payout_conflict")
                    funding.append((*pair, portion.amount, already_paid, due_dates.get(pair, portion.due_date)))
        return HistoricalAttributionPreview(comparison, impact, fingerprint_payload({
            "comparison": comparison.fingerprint.value, "payroll": impact.fingerprint.value,
            "staff_payables": payable_versions, "manual_amounts": manual_amounts, "evidence": intent.evidence,
            "funding": tuple((*row[:-1], row[-1].isoformat() if row[-1] else None) for row in funding),
            "original_funding": tuple((*row[:-1], row[-1].isoformat() if row[-1] else None) for row in original_funding),
            **initial_accounting_payload, **schedule_payload,
        }), reopen, manual_amounts, tuple(funding), tuple(original_funding),
            (), formal_schedule=schedule, order_actual_start_date_change=start_date_change)

    def _preview_order_actual_start_date(
        self, intent: HistoricalAttributionIntent, proposed: date, *, lock: bool,
    ) -> HistoricalAttributionPreview:
        if intent.days_by_staff or intent.service_facts or intent.service_dates_by_staff is not None:
            raise ValueError("historical_order_actual_start_date_separate")
        facts = self._repository.load_order_actual_start_date(intent.case_no, for_update=lock)
        try:
            validate_historical_order_actual_start_date(
                proposed, status=facts.lifecycle_status, has_formal_schedule=facts.has_formal_schedule,
                completed_on=facts.completed_on, today=self._clock.today(),
            )
        except ValueError as error:
            if lock:
                raise ValueError("historical_attribution_preview_stale") from error
            raise
        change = HistoricalOrderActualStartDateChange(facts.actual_start_date, proposed)
        fingerprint = fingerprint_payload({
            "case_no": facts.case_no, "lifecycle_version": facts.lifecycle_version,
            "adoption_receipt_id": facts.adoption_receipt_id,
            "completed_on": facts.completed_on.isoformat() if facts.completed_on is not None else None,
            "order_actual_start_date_change": change.payload(), "evidence": intent.evidence,
        })
        return HistoricalAttributionPreview(facts, None, fingerprint, False, order_actual_start_date_change=change)

    def _preview_completed_service_facts(
        self, intent: HistoricalAttributionIntent, *, lock: bool,
    ) -> HistoricalAttributionPreview:
        facts = self._repository.load(intent.case_no, for_update=lock)
        if facts.lifecycle_status is not OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED:
            raise ValueError("historical_completed_service_correction_status_invalid")
        days = dict(intent.days_by_staff)
        existing = {item.staff_id: item for item in facts.assignments}
        identities = {item.assignment_identity: item.staff_id for item in facts.assignments}
        if (len(days) != len(intent.days_by_staff) or set(days) - set(existing)
                or len({item.assignment_identity for item in intent.service_facts}) != len(intent.service_facts)
                or any(identities.get(item.assignment_identity) != item.staff_id for item in intent.service_facts)):
            raise ValueError("historical_completed_service_assignment_mismatch")
        if any(count != existing[staff_id].actual_service_days for staff_id, count in days.items()):
            raise ValueError("historical_completed_service_days_must_be_preserved")
        if facts.formal_schedule and facts.formal_schedule.current_dates:
            dates = {item.staff_id: item.service_dates for item in facts.formal_schedule.current_dates}
            for item in intent.service_facts:
                if item.staff_id in dates:
                    _require_formal_schedule_compatible_fact(
                        item, dates[item.staff_id], facts.formal_schedule.service_time,
                        _decimal_hours(facts.service_hours_per_day),
                    )
        if any(item.actual_service_days is None or item.actual_service_hours is None for item in facts.assignments):
            return self._preview_partial_service_facts(facts, intent, lock=lock)
        comparison = _candidate(facts, ConfirmHistoricalServiceDaysIntent(
            intent.case_no, tuple(HistoricalActualServiceDaysInput(
                item.assignment_identity, item.staff_id, item.actual_service_days) for item in facts.assignments
                if item.actual_service_days is not None),
            intent.service_facts,
        ), attribution=True)
        plan = self._repository.preview_service_volume(
            intent.case_no,
            {item.assignment_identity: item.actual_service_hours for item in facts.assignments
             if item.actual_service_hours is not None},
            {item.assignment_identity: item.actual_service_hours for item in comparison.service_days.allocations},
            for_update=lock,
        )
        return HistoricalAttributionPreview(
            comparison, None, fingerprint_payload({
                "comparison": comparison.fingerprint.value, "financial_plan": plan.fingerprint,
                "evidence": intent.evidence,
            }), False, accounting_pending=plan.pending, volume_repricing=plan,
        )

    def _preview_partial_service_facts(
        self, facts: HistoricalServiceAccountingFacts, intent: HistoricalAttributionIntent, *, lock: bool,
    ) -> HistoricalAttributionPreview:
        selected = {item.assignment_identity: item for item in intent.service_facts}
        periods_by_identity = {item.assignment_identity: item.service_fact for item in facts.assignments
                               if item.service_fact is not None}
        periods_by_identity.update(selected)
        periods = tuple(periods_by_identity[item.assignment_identity] for item in facts.assignments
                        if item.assignment_identity in periods_by_identity)
        before = {item.assignment_identity: item.actual_service_hours for item in facts.assignments
                  if item.actual_service_hours is not None}
        after = dict(before)
        for item in facts.assignments:
            if item.assignment_identity not in selected:
                continue
            if item.actual_service_days is None:
                after.pop(item.assignment_identity, None)
            else:
                after[item.assignment_identity] = selected[item.assignment_identity].service_hours_per_day * item.actual_service_days
        plan = self._repository.preview_service_volume(facts.case_no, before, after, for_update=lock)
        missing = tuple("historical_completed_service_volume_unresolved:" + item.assignment_identity
                        for item in facts.assignments
                        if item.actual_service_days is None or item.assignment_identity not in after)
        pending = tuple(dict.fromkeys((*plan.pending, *missing)))
        plan = replace(plan, pending=pending)
        comparison = HistoricalServiceFactsCorrectionCandidate(facts, periods, fingerprint_payload({
            "case_no": facts.case_no, "lifecycle_version": facts.lifecycle_version,
            "historical_day_revision": facts.historical_day_revision,
            "baseline": asdict(facts.service_baseline) if facts.service_baseline else None,
            "partial_service_facts_version": facts.partial_service_facts_version,
            "client_finance_version": facts.client_finance_version,
            "payroll_version": facts.payroll_version,
            "assignments": tuple((item.assignment_identity, item.staff_id, item.actual_service_days,
                                  str(item.actual_service_hours) if item.actual_service_hours is not None else None)
                                 for item in facts.assignments),
            "service_facts": tuple(item.canonical_payload() for item in periods),
        }))
        return HistoricalAttributionPreview(comparison, None, fingerprint_payload({
            "comparison": comparison.fingerprint.value, "financial_plan": plan.fingerprint,
            "evidence": intent.evidence, "pending": pending,
        }), False, accounting_pending=pending, volume_repricing=plan)

    def apply_attribution(
        self, intent: HistoricalAttributionIntent, fingerprint: PreviewFingerprint, *,
        actor: ActorContext, reason: str, key: IdempotencyKey, correlation: CorrelationId,
        adopt_calculated_amounts: bool = False,
    ) -> HistoricalServiceAccountingReceipt:
        require_canonical_text(reason, "reason", 500, allow_empty=True)
        command = fingerprint_payload({
            "kind": "historical-service-attribution", "case_no": intent.case_no,
            "days": tuple(sorted(intent.days_by_staff)), "evidence": intent.evidence,
            "preview": fingerprint.value, "reason": reason, "actor": actor.actor_id,
            "adopt_calculated_amounts": adopt_calculated_amounts,
            "service_facts": tuple(item.canonical_payload() for item in intent.service_facts),
            **({"formal_schedule_dates": [item.payload() for item in _canonical_schedule_dates(intent.service_dates_by_staff)]}
               if intent.service_dates_by_staff is not None else {}),
            **({"order_actual_start_date": intent.order_actual_start_date.isoformat()}
               if intent.order_actual_start_date is not None else {}),
        })
        with self._unit_of_work_factory() as unit:
            self._repository.lock_attribution_order(intent.case_no)
            previous = self._repository.find_receipt(key)
            if previous is not None:
                if previous.command_fingerprint != command:
                    raise ValueError("historical_attribution_idempotency_conflict")
                return _replayed(previous.receipt)
            if intent.service_dates_by_staff is not None:
                self._repository.lock_formal_schedule_for_apply(intent.case_no)
            preview = self.preview_attribution(intent, lock=True)
            if preview.fingerprint != fingerprint:
                raise ValueError("historical_attribution_preview_stale")
            if preview.manual_amounts and not adopt_calculated_amounts:
                raise ValueError("historical_attribution_manual_confirmation_required")
            receipt = self._repository.persist_attribution(
                intent, preview, command, actor=actor, reason=reason, key=key, correlation=correlation,
            )
            unit.commit()
            return receipt

    def _attach_repricing(
        self, candidate: HistoricalServiceAccountingCandidate, *, for_update: bool,
    ) -> HistoricalServiceAccountingCandidate:
        plan = self._repository.preview_day_count_repricing(
            candidate.facts, candidate, for_update=for_update,
        )
        if plan is None:
            return candidate
        return replace(
            candidate,
            volume_repricing=plan,
            fingerprint=fingerprint_payload({
                "candidate": candidate.fingerprint.value,
                "volume_repricing": plan.fingerprint,
            }),
        )

    def preview(
        self, intent: ConfirmHistoricalServiceDaysIntent
    ) -> HistoricalServiceAccountingCandidate:
        return self._attach_repricing(
            _candidate(self._repository.load(intent.case_no, for_update=False), intent),
            for_update=False,
        )

    def apply(
        self, request: ApplyHistoricalServiceAccounting
    ) -> HistoricalServiceAccountingReceipt:
        with self._unit_of_work_factory() as unit:
            receipt = self.apply_in_current_unit_of_work(request)
            unit.commit()
            return receipt

    def apply_in_current_unit_of_work(
        self, request: ApplyHistoricalServiceAccounting
    ) -> HistoricalServiceAccountingReceipt:
        command_fingerprint = _command_fingerprint(request)
        stored = self._repository.find_receipt(request.idempotency_key)
        if stored is not None:
            if stored.command_fingerprint != command_fingerprint:
                raise _error(
                    request,
                    ErrorCategory.IDEMPOTENCY_MISMATCH,
                    "idempotency_conflict",
                )
            return _replayed(stored.receipt)
        facts = self._repository.load(request.intent.case_no, for_update=True)
        candidate = self._attach_repricing(_candidate(facts, request.intent), for_update=True)
        if (
            facts.lifecycle_version != request.expected_lifecycle_version
            or facts.historical_day_revision
            != request.expected_historical_day_revision
            or facts.client_finance_version
            != request.expected_client_finance_version
            or facts.payroll_version != request.expected_payroll_version
            or candidate.fingerprint != request.preview_fingerprint
        ):
            raise _error(
                request,
                ErrorCategory.CONFLICT,
                "historical_actual_service_days_candidate_stale",
                facts.lifecycle_version,
            )
        return self._repository.persist(request, candidate)

def _canonical_schedule_dates(
    rows: tuple[HistoricalStaffServiceDates, ...],
) -> tuple[HistoricalStaffServiceDates, ...]:
    return tuple(sorted(
        (replace(item, service_dates=tuple(sorted(item.service_dates))) for item in rows),
        key=lambda item: item.staff_id,
    ))


def _require_formal_schedule_compatible_fact(
    fact: HistoricalAssignmentServiceFact, dates: tuple[date, ...],
    service_time: ServiceTimeTerms | None, hours_per_day: Decimal, *, check_date_range: bool = True,
) -> None:
    if (
        ServiceTimeTerms(fact.service_start_time, fact.service_end_time, fact.service_end_day_offset) != service_time
        or fact.service_hours_per_day != hours_per_day
    ):
        raise ValueError("historical_formal_schedule_service_time_conflict")
    if check_date_range and (dates[0] < fact.actual_start_date or dates[-1] > fact.actual_end_date):
        raise ValueError("historical_formal_schedule_dates_outside_period")


def _formal_schedule_candidate(
    comparison: HistoricalServiceAccountingCandidate, rows: tuple[HistoricalStaffServiceDates, ...], *, today: date,
) -> SchedulingGenerationCandidate:
    facts = comparison.facts
    schedule = facts.formal_schedule
    if facts.lifecycle_status is not OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED:
        raise ValueError("historical_formal_schedule_status_blocked")
    if schedule is None or schedule.period is None:
        raise ValueError("historical_formal_schedule_period_missing")
    if not schedule.can_replace:
        raise ValueError("historical_formal_schedule_generation_conflict")
    start_date, _ = schedule.period
    if schedule.service_time is None or schedule.service_time.service_interval(start_date) is None:
        raise ValueError("historical_formal_schedule_service_time_missing")
    canonical = _canonical_schedule_dates(rows)
    all_dates = tuple(day for item in canonical for day in item.service_dates)
    if len(all_dates) != len(set(all_dates)):
        raise ValueError("historical_formal_schedule_duplicate_date")
    by_staff = {item.staff_id: item for item in comparison.service_days.allocations}
    staff_ids = tuple(item.staff_id for item in canonical)
    if staff_ids != tuple(sorted(by_staff)) or any(
        len(item.service_dates) != by_staff[item.staff_id].actual_service_days for item in canonical
    ):
        raise ValueError("historical_formal_schedule_assignment_mismatch")
    if any(day > today for day in all_dates):
        raise ValueError("historical_formal_schedule_future_date")
    source_by_staff = dict(schedule.current_assignment_ids)
    single_service_fact = by_staff[canonical[0].staff_id].service_fact if len(canonical) == 1 else None
    hours_per_day = (
        single_service_fact.service_hours_per_day if single_service_fact is not None
        else _decimal_hours(facts.service_hours_per_day)
    )
    generation_number = schedule.generation_number + 1
    assignments = []
    for sequence, item in enumerate(canonical, 1):
        dates = item.service_dates
        allocation = by_staff[item.staff_id]
        if allocation.actual_service_hours != hours_per_day * len(dates):
            raise ValueError("historical_formal_schedule_service_time_conflict")
        if allocation.service_fact:
            _require_formal_schedule_compatible_fact(
                allocation.service_fact, dates, schedule.service_time, hours_per_day, check_date_range=False,
            )
        assignments.append(AssignmentCandidate(
            f"historical-completed-schedule:{facts.case_no}:{generation_number}:{item.staff_id}",
            source_by_staff.get(item.staff_id), item.staff_id,
            sequence, dates[0], dates[-1], dates, float(allocation.actual_service_hours),
        ))
    return SchedulingGenerationCandidate(
        facts.case_no, generation_number, schedule.aggregate_version, schedule.aggregate_version + 1,
        tuple(sorted(source_by_staff.values())), tuple(assignments), (),
    )


def _candidate(
    facts: HistoricalServiceAccountingFacts,
    intent: ConfirmHistoricalServiceDaysIntent,
    *, attribution: bool = False,
) -> HistoricalServiceAccountingCandidate:
    if intent.case_no != facts.case_no:
        raise ValueError("historical_actual_service_days_assignment_mismatch")
    if facts.attribution_adopted and not attribution:
        raise ValueError("historical_attribution_formal_workflow_required")
    allowed = {OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED}
    if attribution:
        allowed.update({OrderLifecycleStatus.HISTORICAL_IN_SERVICE,
                        OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED})
    if intent.service_facts and facts.lifecycle_status is not OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED:
        raise ValueError("historical_completed_service_correction_status_invalid")
    if facts.lifecycle_status not in allowed:
        raise ValueError("historical_order_lifecycle_transition_invalid")
    days_by_identity = {item.assignment_identity: item.actual_service_days for item in intent.caregivers}
    service_facts: list[HistoricalAssignmentServiceFact] = []
    for item in facts.assignments:
        service_fact = next(
            (value for value in intent.service_facts if value.assignment_identity == item.assignment_identity),
            item.service_fact,
        )
        if service_fact is not None:
            service_facts.append(service_fact)
    service_days = build_historical_actual_service_days_candidate(
        case_no=facts.case_no,
        assignments=tuple(
            HistoricalServiceAssignmentFacts(item.assignment_identity, item.staff_id)
            for item in facts.assignments
        ),
        inputs=intent.caregivers,
        contracted_service_days=facts.contracted_service_days,
        service_hours_per_day=_decimal_hours(facts.service_hours_per_day),
        contractual_floor_fee_ntd=facts.contractual_floor_fee.amount,
        service_facts=tuple(service_facts),
        adopted_service_hours=tuple(
            (item.assignment_identity, item.actual_service_hours)
            for item in facts.assignments
            if item.actual_service_hours is not None
            and days_by_identity.get(item.assignment_identity) == item.actual_service_days
        ),
    )
    payroll = build_historical_case_payroll_candidate(
        tuple(
            HistoricalAssignmentServiceFacts(
                item.assignment_identity,
                item.staff_id,
                next(
                    allocation.actual_service_days
                    for allocation in service_days.allocations
                    if allocation.assignment_identity == item.assignment_identity
                ),
                next(allocation.actual_service_hours for allocation in service_days.allocations
                     if allocation.assignment_identity == item.assignment_identity),
            )
            for item in facts.assignments
        ),
        tuple(item.rate_snapshot for item in facts.assignments),
        PayrollTerms(
            facts.contracted_service_days,
            _decimal_hours(facts.service_hours_per_day),
            facts.contractual_floor_fee,
        ),
        tuple(
            PayrollAdjustment(item.assignment_identity, item.effective_adjustment)
            for item in facts.assignments
            if not item.effective_adjustment.is_zero
        ),
    )
    client_finance = build_historical_client_obligation_candidate(
        identity_status=facts.client_identity_status,
        client_policy_version=facts.client_policy_version,
        client_hourly_rate=facts.client_hourly_rate,
        actual_service_days=service_days.total_actual_service_days,
        service_hours_per_day=_decimal_hours(facts.service_hours_per_day),
        historical_floor_fee=MoneyNTD(service_days.historical_floor_fee_ntd),
        actual_service_hours=service_days.total_actual_service_hours,
    )
    payload = {
        "case_no": facts.case_no,
        "lifecycle_status": facts.lifecycle_status.value,
        "lifecycle_version": facts.lifecycle_version,
        "adoption_receipt_id": facts.adoption_receipt_id,
        "adoption_source_identity": facts.adoption_source_identity,
        "historical_day_revision": facts.historical_day_revision,
        "client_finance_version": facts.client_finance_version,
        "payroll_version": facts.payroll_version,
        "service_days_fingerprint": service_days.fingerprint.value,
        "payroll_fingerprint": payroll.fingerprint.value,
        "client_finance_fingerprint": client_finance.fingerprint.value,
        "staff_payment_due_date": facts.staff_payment_due_date.isoformat() if facts.staff_payment_due_date else None,
    }
    return HistoricalServiceAccountingCandidate(
        facts,
        service_days,
        payroll,
        client_finance,
        fingerprint_payload(payload),
    )


def _decimal_hours(value: Decimal | float | int) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _command_fingerprint(
    request: ApplyHistoricalServiceAccounting,
) -> PreviewFingerprint:
    return fingerprint_payload(
        {
            "case_no": request.intent.case_no,
            "caregivers": tuple(
                {
                    "assignment_identity": item.assignment_identity,
                    "staff_id": item.staff_id,
                    "actual_service_days": item.actual_service_days,
                }
                for item in request.intent.caregivers
            ),
            "expected_versions": (
                request.expected_lifecycle_version,
                request.expected_historical_day_revision,
                request.expected_client_finance_version,
                request.expected_payroll_version,
            ),
            "service_facts": tuple(item.canonical_payload() for item in request.intent.service_facts),
            "preview_fingerprint": request.preview_fingerprint.value,
            "idempotency_key": request.idempotency_key.value,
            "actor": request.actor.actor_id,
            "reason": request.reason,
        }
    )


def _replayed(
    receipt: HistoricalServiceAccountingReceipt,
) -> HistoricalServiceAccountingReceipt:
    return replace(receipt, replayed=True)


def _error(
    request: ApplyHistoricalServiceAccounting, category: ErrorCategory,
    code: str, current_version: int | None = None,
) -> HistoricalServiceAccountingError:
    from shared_kernel.identities import ExpectedVersion

    return HistoricalServiceAccountingError(
        TypedError(
            category,
            code,
            "歷史訂單服務天數與帳務無法安全套用。",
            request.correlation_id,
            domain_blockers=(code,) if category is ErrorCategory.DOMAIN_BLOCKED else (),
            current_version=(
                None if current_version is None else ExpectedVersion(current_version)
            ),
        )
    )


__all__ = [name for name in globals() if name.startswith("Historical") or name.startswith("Apply") or name.startswith("Confirm") or name.startswith("Stored")]
