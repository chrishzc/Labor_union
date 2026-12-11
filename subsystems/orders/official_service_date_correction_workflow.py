"""Auditable correction of effective, already performed service dates."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo
from typing import Callable, Literal, Protocol

from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
from domains.payroll.installments import PayrollInstallment, payroll_installments
from domains.payroll.tiered_rates import funding_due_date
from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.orders.terms_workflow import SchedulingReplacementCommand
from subsystems.payroll.terms_impact import (
    PayrollTermsImpactCandidate,
    build_payroll_handover_impact,
    projected_staff_payment_due_date,
    staff_terms_has_payout_evidence,
)


@dataclass(frozen=True, slots=True)
class OfficialAssignmentDates:
    assignment_id: int
    staff_id: int
    sequence: int
    status: str
    service_dates: tuple[date, ...]
    staff_name: str = ""
    double_pay_dates: tuple[date, ...] = ()
    service_hours_overrides: tuple[tuple[date, int], ...] = ()


MonetaryBlocker = Literal[
    "payroll_adjustments", "subsidy_return",
    "source_rate_snapshot_missing_or_ambiguous", "floor_fee",
]


class OfficialDateMonetaryImpactBlocked(ValueError):
    def __init__(self, blockers: tuple[MonetaryBlocker, ...]) -> None:
        super().__init__("official_date_monetary_impact_unsupported")
        self.blockers = blockers


class OfficialDateOccupancyConflict(ValueError):
    def __init__(self, staff_name: str, day: date) -> None:
        super().__init__("official_date_occupancy_conflict")
        self.staff_name = staff_name
        self.day = day


@dataclass(frozen=True, slots=True)
class OfficialDateHistoryRecord:
    event_id: int
    event_type: Literal["original_completion", "service_date_corrected"]
    recorded_at: datetime
    actor: str
    before_dates: tuple[date, ...]
    after_dates: tuple[date, ...]
    reason: str | None = None
    completion_instant: datetime | None = None


@dataclass(frozen=True, slots=True)
class OfficialDateFacts:
    case_no: str
    order_version: int
    order_status: str
    actual_start_date: date | None
    actual_end_date: date | None
    service_data_locked: bool
    service_days: int
    hours_per_day: float
    scheduling_version: int
    generation_id: int
    generation_number: int
    assignments: tuple[OfficialAssignmentDates, ...]
    monetary_change_blocker: bool = False
    client_finance_version: int | None = None
    payroll_version: int | None = None
    monetary_blockers: tuple[MonetaryBlocker, ...] = ()
    history: tuple[OfficialDateHistoryRecord, ...] = ()
    accounting_frozen: bool = False


@dataclass(frozen=True, slots=True)
class OfficialDateSelection:
    assignment_id: int
    service_dates: tuple[date, ...]


@dataclass(frozen=True, slots=True)
class OfficialDatePreview:
    facts: OfficialDateFacts
    selections: tuple[OfficialDateSelection, ...]
    fingerprint: PreviewFingerprint
    finance_impact: str = "no_op"
    payroll_impact: str = "no_op"

    @property
    def accounting_freeze_reminder(self) -> str | None:
        return ACCOUNTING_FREEZE_REMINDER if self.facts.accounting_frozen else None


@dataclass(frozen=True, slots=True)
class OfficialDateReceipt:
    case_no: str
    order_version: int
    scheduling_version: int
    generation_id: int
    effective_dates: tuple[OfficialDateSelection, ...]
    preview_fingerprint: PreviewFingerprint
    funding_review_pending: bool = False
    accounting_freeze_reminder: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class SubstituteRequestLink:
    request_id: int
    expected_version: int


@dataclass(frozen=True, slots=True)
class ServiceAttributionChange:
    source_assignment_id: int
    staff_id: int
    service_dates: tuple[date, ...]
    evidence: str
    replacement_dates: tuple[date, ...] = ()
    scope: Literal["served", "upcoming"] = "served"
    moves: tuple[AttributionDayMove, ...] = ()
    substitute: SubstituteRequestLink | None = None

    @property
    def target_staff_ids(self) -> set[int]:
        return {move.staff_id for move in self.moves} if self.moves else {self.staff_id}

    @property
    def source_assignment_ids(self) -> set[int]:
        return {move.source_assignment_id for move in self.moves} if self.moves else {self.source_assignment_id}

    def selection_payload(self):
        if self.moves:
            payload = {
                "moves": tuple(
                    (move.source_assignment_id, move.source_date.isoformat(), move.staff_id,
                     move.replacement_date.isoformat(), move.target_assignment_id)
                    for move in self.moves
                ),
                "scope": self.scope,
            }
            if self.substitute is not None:
                payload["substitute"] = (self.substitute.request_id, self.substitute.expected_version)
            return payload
        return {
            "source_assignment_id": self.source_assignment_id,
            "staff_id": self.staff_id, "dates": tuple(day.isoformat() for day in self.service_dates),
            **({"replacement_dates": tuple(day.isoformat() for day in self.replacement_dates), "scope": self.scope}
               if self.replacement_dates or self.scope != "served" else {}),
        }


@dataclass(frozen=True, slots=True)
class AttributionDayMove:
    source_assignment_id: int
    staff_id: int
    source_date: date
    replacement_date: date
    target_assignment_id: int | None = None


@dataclass(frozen=True, slots=True)
class ServiceAttributionPreview:
    facts: OfficialDateFacts
    scheduling: SchedulingGenerationCandidate
    payroll: PayrollTermsImpactCandidate
    fingerprint: PreviewFingerprint
    evidence: str
    manual_amounts: tuple[tuple[str, int, int, int], ...] = ()
    funding: tuple[tuple[int, str, int, int | None, int | None], ...] = ()
    funding_review_staff: tuple[int, ...] = ()
    funding_review_roots: tuple[str, ...] = ()
    accounting_freeze_reminder: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class AttributionFundingSource:
    identity: str
    staff_id: int
    assignment_id: int | None
    kind: str
    amount: int
    settled: int | None
    due_date: date | None
    previous_recovery: int = 0


@dataclass(frozen=True, slots=True)
class AttributionFundingFacts:
    sources: tuple[AttributionFundingSource, ...] = ()
    pending_staff: tuple[int, ...] = ()
    pending_event_id: int | None = None
    paid_amount_controls: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AttributionFundingChange:
    assignment_id: int
    subsidy_ntd: int


@dataclass(frozen=True, slots=True)
class AttributionFundingPlan:
    identity: str
    staff_id: int
    installments: tuple[PayrollInstallment, ...]
    revised: tuple[tuple[str, int, int], ...]
    recovery: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class AttributionFundingReview:
    facts: OfficialDateFacts
    accounting: AttributionFundingFacts
    payroll: PayrollTermsImpactCandidate
    manual_amounts: tuple[tuple[str, int, int, int], ...]
    fingerprint: PreviewFingerprint
    plan: tuple[AttributionFundingPlan, ...] = ()
    evidence: str = ""


def _attribution_family(status: str) -> str:
    return "orders_completed_service_attribution" if status == "訂單完成" else "orders_service_attribution"


class OfficialDateRepository(Protocol):
    def load(self, case_no: str, *, lock: bool = False) -> OfficialDateFacts: ...
    def load_history(self, case_no: str) -> tuple[OfficialDateHistoryRecord, ...]: ...
    def validate_availability(self, candidate: SchedulingGenerationCandidate, *, lock: bool) -> None: ...
    def replay(self, key: str, command_fingerprint: str, *, lock: bool = False) -> OfficialDateReceipt | None: ...
    def replace_and_record(self, command: SchedulingReplacementCommand, preview: OfficialDatePreview) -> OfficialDateReceipt: ...
    def load_attribution(self, case_no: str, change: ServiceAttributionChange, *, lock: bool): ...
    def replay_attribution(self, key: str, command_fingerprint: str, *, lock: bool = False) -> OfficialDateReceipt | None: ...
    def persist_attribution(self, command: SchedulingReplacementCommand, preview: ServiceAttributionPreview) -> OfficialDateReceipt: ...
    def load_funding_review(self, case_no: str, *, lock: bool): ...
    def replay_funding_review(self, case_no: str, key: str, digest: str, *, lock: bool = False) -> bool: ...
    def persist_funding_review(self, review: AttributionFundingReview, *, actor: ActorContext, key: IdempotencyKey,
                               correlation: CorrelationId, digest: str) -> None: ...


class UnitOfWork(Protocol):
    def __enter__(self) -> "UnitOfWork": ...
    def __exit__(self, exception_type, exception, traceback) -> bool: ...
    def commit(self) -> None: ...


class OfficialServiceDateCorrectionWorkflow:
    def __init__(self, repository: OfficialDateRepository, unit_of_work: Callable[[], UnitOfWork]) -> None:
        self._repository = repository
        self._unit_of_work = unit_of_work

    def query(self, case_no: str) -> OfficialDateFacts:
        return replace(self._repository.load(case_no), history=self._repository.load_history(case_no))

    def preview_attribution(self, case_no: str, change: ServiceAttributionChange) -> ServiceAttributionPreview:
        self._require_current_attribution(change)
        return self._prepare_attribution(case_no, change, lock=False)

    def apply_attribution(self, case_no: str, change: ServiceAttributionChange, *,
                          expected_order_version: int, expected_scheduling_version: int,
                          preview_fingerprint: str, actor: str, reason: str,
                          idempotency_key: str, correlation_id: str,
                          adopt_calculated_amounts: bool = False) -> OfficialDateReceipt:
        command_fingerprint = fingerprint_payload({
            "case_no": case_no, **change.selection_payload(),
            **({"adopt_calculated_amounts": True} if adopt_calculated_amounts else {}),
            "evidence": change.evidence.strip(), "reason": reason.strip(), "actor": actor,
            "order_version": expected_order_version, "scheduling_version": expected_scheduling_version,
            "preview": preview_fingerprint,
        })
        replay = self._repository.replay_attribution(idempotency_key, command_fingerprint.value)
        if replay is not None:
            return replay
        with self._unit_of_work() as unit_of_work:
            if change.substitute is not None:
                # Keep the old request identity available for completed receipt readback.
                replay = self._repository.replay_attribution(idempotency_key, command_fingerprint.value, lock=True)
                if replay is not None:
                    return replay
                self._require_current_attribution(change)
            facts, terms, payable_versions, manual_amounts, funding = self._repository.load_attribution(case_no, change, lock=True)
            replay = self._repository.replay_attribution(idempotency_key, command_fingerprint.value, lock=True)
            if replay is not None:
                return replay
            if (facts.order_version, facts.scheduling_version) != (expected_order_version, expected_scheduling_version):
                raise ValueError("official_date_version_conflict")
            preview = _attribution_preview(facts, terms, payable_versions, change, manual_amounts, funding)
            if preview.fingerprint.value != preview_fingerprint:
                raise ValueError("official_date_preview_stale")
            if preview.manual_amounts and not preview.funding_review_staff and not adopt_calculated_amounts:
                raise ValueError("service_attribution_manual_amount_confirmation_required")
            self._repository.validate_availability(preview.scheduling, lock=True)
            command = SchedulingReplacementCommand(
                preview.scheduling, _attribution_family(facts.order_status), facts.order_version,
                command_fingerprint, preview.fingerprint, IdempotencyKey(idempotency_key),
                ActorContext(actor), reason.strip(), CorrelationId(correlation_id),
                preserve_leave_occupancy=True,
            )
            receipt = self._repository.persist_attribution(command, preview)
            unit_of_work.commit()
            return receipt

    def _prepare_attribution(self, case_no, change, *, lock):
        facts, terms, payable_versions, manual_amounts, funding = self._repository.load_attribution(case_no, change, lock=lock)
        preview = _attribution_preview(facts, terms, payable_versions, change, manual_amounts, funding)
        self._repository.validate_availability(preview.scheduling, lock=lock)
        return preview

    @staticmethod
    def _require_current_attribution(change: ServiceAttributionChange) -> None:
        if change.substitute is not None:
            raise ValueError("service_attribution_substitute_request_retired")

    def query_funding_review(self, case_no: str):
        loaded = self._repository.load_funding_review(case_no, lock=False)
        return _funding_review(*loaded) if loaded is not None else None

    def preview_funding_review(self, case_no: str, selections: tuple[AttributionFundingChange, ...], evidence: str):
        loaded = self._repository.load_funding_review(case_no, lock=False)
        if loaded is None:
            raise ValueError("service_attribution_funding_review_conflict")
        return _funding_review(*loaded, selections=selections, evidence=evidence)

    def apply_funding_review(self, case_no: str, selections: tuple[AttributionFundingChange, ...],
                             evidence: str, preview_fingerprint: str, *, actor: str, key: str, correlation: str):
        digest = fingerprint_payload({"case": case_no, "selections": _funding_selections(selections),
            "evidence": evidence.strip(), "preview": preview_fingerprint, "actor": actor}).value
        if self._repository.replay_funding_review(case_no, key, digest):
            return
        with self._unit_of_work() as unit_of_work:
            loaded = self._repository.load_funding_review(case_no, lock=True)
            if self._repository.replay_funding_review(case_no, key, digest, lock=True):
                return
            if loaded is None:
                raise ValueError("service_attribution_funding_review_conflict")
            review = _funding_review(*loaded, selections=selections, evidence=evidence)
            if review.fingerprint.value != preview_fingerprint:
                raise ValueError("official_date_preview_stale")
            self._repository.persist_funding_review(review, actor=ActorContext(actor), key=IdempotencyKey(key),
                correlation=CorrelationId(correlation), digest=digest)
            unit_of_work.commit()

    def preview(self, case_no: str, selections: tuple[OfficialDateSelection, ...]) -> OfficialDatePreview:
        facts = self._repository.load(case_no)
        preview = _preview(facts, selections)
        self._repository.validate_availability(_candidate(preview), lock=False)
        return preview

    def apply(self, case_no: str, selections: tuple[OfficialDateSelection, ...], *,
              expected_order_version: int, expected_scheduling_version: int,
              preview_fingerprint: str, actor: str, reason: str,
              idempotency_key: str, correlation_id: str) -> OfficialDateReceipt:
        command_fingerprint = fingerprint_payload({
            "case_no": case_no,
            "selections": _selection_payload(selections),
            "expected_order_version": expected_order_version,
            "expected_scheduling_version": expected_scheduling_version,
            "preview_fingerprint": preview_fingerprint,
            "actor": actor,
            "reason": reason.strip(),
        })
        replay = self._repository.replay(idempotency_key, command_fingerprint.value)
        if replay is not None:
            return replay
        with self._unit_of_work() as unit_of_work:
            facts = self._repository.load(case_no, lock=True)
            replay = self._repository.replay(idempotency_key, command_fingerprint.value, lock=True)
            if replay is not None:
                return replay
            if (facts.order_version, facts.scheduling_version) != (
                expected_order_version, expected_scheduling_version
            ):
                raise ValueError("official_date_version_conflict")
            preview = _preview(facts, selections)
            if preview.fingerprint.value != preview_fingerprint:
                raise ValueError("official_date_preview_stale")
            candidate = _candidate(preview)
            self._repository.validate_availability(candidate, lock=True)
            command = SchedulingReplacementCommand(
                candidate=candidate,
                command_family="orders_official_service_date_correction",
                expected_order_version=facts.order_version,
                command_fingerprint=command_fingerprint,
                preview_fingerprint=preview.fingerprint,
                idempotency_key=IdempotencyKey(idempotency_key),
                actor=ActorContext(actor),
                reason=reason.strip(),
                correlation_id=CorrelationId(correlation_id),
            )
            receipt = self._repository.replace_and_record(command, preview)
            unit_of_work.commit()
            return receipt


def _service_hours_for_dates(dates, overrides, default_hours) -> float | int:
    return sum(overrides.get(day, default_hours) for day in dates)


def _official_service_day_count(facts: OfficialDateFacts) -> int:
    days = tuple(day for item in facts.assignments for day in item.service_dates)
    if len(days) != len(set(days)):
        raise ValueError("official_date_schedule_incomplete")
    if any(item.service_hours_overrides for item in facts.assignments):
        actual = sum(Decimal(str(_service_hours_for_dates(
            item.service_dates, dict(item.service_hours_overrides), facts.hours_per_day,
        ))) for item in facts.assignments)
        if actual != Decimal(str(facts.hours_per_day)) * facts.service_days:
            raise ValueError("official_date_schedule_incomplete")
        return len(days)
    if len(days) != facts.service_days:
        raise ValueError("official_date_schedule_incomplete")
    return facts.service_days


def _moved_service_hours(source: OfficialAssignmentDates, new_dates: tuple[date, ...]):
    shared = set(source.service_dates) & set(new_dates)
    replace_days = dict(zip(sorted(set(source.service_dates) - shared), sorted(set(new_dates) - shared), strict=True))
    return tuple(sorted((replace_days.get(day, day), hours) for day, hours in source.service_hours_overrides))


def _attribution_preview(facts, terms, payable_versions, change, manual_amounts=(), funding=AttributionFundingFacts()):
    if facts.order_status not in {"訂單成立", "服務中", "訂單完成"} or facts.actual_start_date is None:
        raise ValueError("service_attribution_status_blocked")
    if not change.evidence.strip():
        raise ValueError("service_attribution_evidence_required")
    if facts.service_data_locked and facts.order_status != "訂單完成":
        raise ValueError("service_attribution_status_blocked")
    official_days = tuple(day for item in facts.assignments for day in item.service_dates)
    day_count = _official_service_day_count(facts)
    if "source_rate_snapshot_missing_or_ambiguous" in facts.monetary_blockers:
        raise ValueError("service_attribution_source_rate_required")
    selected = tuple(move.source_date for move in change.moves) if change.moves else change.service_dates
    if not selected or tuple(sorted(set(selected))) != selected:
        raise ValueError("official_date_dates_not_canonical")
    replacement = tuple(move.replacement_date for move in change.moves) if change.moves else change.replacement_dates or selected
    if len(replacement) != len(selected):
        raise ValueError("official_date_service_days_changed")
    if len(set(replacement)) != len(replacement):
        raise ValueError("official_date_dates_not_canonical")
    today = datetime.now(ZoneInfo("Asia/Taipei")).date()
    changed_dates = (*selected, *replacement)
    if change.scope == "upcoming":
        if facts.order_status == "訂單完成" or any(day < today for day in changed_dates):
            raise ValueError("service_attribution_upcoming_date_blocked")
    elif (facts.order_status == "訂單成立" or any(day > today for day in changed_dates)
          or (facts.order_status == "服務中" and any(day == today for day in changed_dates))):
        raise ValueError("service_attribution_unperformed_date_blocked")
    by_id = {item.assignment_id: item for item in facts.assignments}
    if change.moves:
        day_moves = change.moves
    else:
        source = by_id.get(change.source_assignment_id)
        candidates = [item for item in facts.assignments if item.staff_id == change.staff_id]
        if source and source.staff_id == change.staff_id:
            target_id = source.assignment_id
        elif len(candidates) > 1:
            raise ValueError("service_attribution_target_assignment_ambiguous")
        else:
            target_id = candidates[0].assignment_id if candidates else None
        day_moves = tuple(AttributionDayMove(change.source_assignment_id, change.staff_id, old, new, target_id)
                          for old, new in zip(selected, replacement))
    resulting_dates = (set(official_days) - set(selected)) | set(replacement)
    if len(resulting_dates) != day_count:
        raise ValueError("official_date_service_days_changed")
    if change.scope == "upcoming" and facts.order_status == "服務中" and min(resulting_dates) != min(official_days):
        raise ValueError("official_date_actual_start_change_unsupported")
    if terms.payroll is None:
        raise ValueError("service_attribution_payroll_required")
    segment_days = {(item.assignment_id, item.staff_id): set(item.service_dates) for item in facts.assignments}
    original_hours = {day: hours for item in facts.assignments for day, hours in item.service_hours_overrides}
    overrides = {day: hours for day, hours in original_hours.items() if day not in selected}
    overrides.update({move.replacement_date: original_hours[move.source_date] for move in day_moves
                      if move.source_date in original_hours})
    affected = set(funding.pending_staff)
    changed = False
    for move in day_moves:
        source = by_id.get(move.source_assignment_id)
        target = by_id.get(move.target_assignment_id)
        if source is None or move.source_date not in source.service_dates:
            raise ValueError("service_attribution_assignment_conflict")
        if move.target_assignment_id is not None and (target is None or target.staff_id != move.staff_id):
            raise ValueError("service_attribution_assignment_conflict")
        if target is None and any(item.staff_id == move.staff_id for item in facts.assignments):
            raise ValueError("service_attribution_target_assignment_ambiguous")
        changed |= source != target or move.source_date != move.replacement_date
        affected.update((source.staff_id, move.staff_id))
        segment_days[(source.assignment_id, source.staff_id)].remove(move.source_date)
    if not changed:
        raise ValueError("official_date_no_change")
    for move in day_moves:
        segment_days.setdefault((move.target_assignment_id, move.staff_id), set()).add(move.replacement_date)
    segments = [(assignment_id, staff_id, tuple(sorted(days)))
                for (assignment_id, staff_id), days in segment_days.items() if days]
    if change.moves and len(segments) > max(4, len(facts.assignments)):
        raise ValueError("service_attribution_assignment_limit")
    removed_dates = set(selected) - set(replacement)
    added_dates = set(replacement) - set(selected)
    enabled_holidays = frozenset(getattr(terms.payroll, "double_pay_dates", ()))
    flagged = {day for item in facts.assignments for day in item.double_pay_dates}
    effective_flags = (flagged - removed_dates) | (added_dates & enabled_holidays)
    assignments = tuple(
        AssignmentCandidate(
            f"service-attribution:{facts.case_no}:{facts.scheduling_version + 1}:{index}",
            assignment_id, staff_id, index, days[0], days[-1], days,
            _service_hours_for_dates(days, overrides, facts.hours_per_day),
            double_pay_dates=tuple(day for day in days if day in effective_flags),
            service_hours_overrides=tuple((day, overrides[day]) for day in days if day in overrides),
        )
        for index, (assignment_id, staff_id, days) in enumerate(
            sorted(segments, key=lambda item: (item[2][0], item[1])), start=1,
        )
    )
    scheduling = SchedulingGenerationCandidate(
        facts.case_no, facts.generation_number + 1, facts.scheduling_version,
        facts.scheduling_version + 1, tuple(item.assignment_id for item in facts.assignments),
        assignments, (),
    )
    dates_changed = set(official_days) != set(resulting_dates)
    tiered_staff = {item.staff_id for item in terms.payroll.source_terms if item.tiered}
    manual_split = any(item.kind != "unsplit" and item.staff_id not in tiered_staff for item in funding.sources)
    accounting_freeze_reminder = (
        ACCOUNTING_FREEZE_REMINDER
        if bool(getattr(terms, "accounting_frozen", False)) or manual_split
        else None
    )
    review_staff = ()
    review_roots = ()
    payroll_facts = _payroll_facts_with_recalculated_due_date(
        terms.payroll, max(official_days), max(resulting_dates),
        order_terms=terms.order.terms, service_day_count=len(set(resulting_dates)),
    )
    payroll = build_payroll_handover_impact(
        payroll_facts, scheduling, terms.order.terms,
        f"service-attribution:{facts.case_no}:{facts.scheduling_version + 1}",
        funding_staff=frozenset(review_staff),
    )
    if payroll.blockers and accounting_freeze_reminder is None:
        raise ValueError(payroll.blockers[0])
    payroll = _scope_attribution_payroll(payroll, affected)
    replaced = {item.obligation_identity for item in payroll.actions if item.action.value == "close_unpaid"}
    manual_amounts = (
        () if accounting_freeze_reminder is not None
        else tuple(item for item in manual_amounts if item[0] in replaced)
    )
    funding_rows = (
        () if accounting_freeze_reminder is not None
        else _funding_preview(funding.sources, payroll, affected, max(resulting_dates), bool(review_staff))
    )
    fingerprint = fingerprint_payload({
        "case": facts.case_no, "status": facts.order_status, "order": facts.order_version,
        "scheduling": facts.scheduling_version, "generation": facts.generation_id,
        "client_finance": facts.client_finance_version, "staff_payables": payable_versions,
        "payroll": payroll.fingerprint.value,
        **(change.selection_payload() if change.moves else {
            "source": change.source_assignment_id,
            "staff": change.staff_id, "dates": tuple(day.isoformat() for day in selected),
            **({"replacement_dates": tuple(day.isoformat() for day in replacement), "scope": change.scope}
               if change.replacement_dates or change.scope != "served" else {}),
        }),
        "evidence": change.evidence.strip(),
        **({"accounting_freeze_reminder": accounting_freeze_reminder}
           if accounting_freeze_reminder is not None else {}),
        **({"manual_amounts": manual_amounts} if manual_amounts else {}),
        **({"funding": funding_rows} if funding_rows else {}),
        **({"funding_review": (funding.pending_event_id, review_staff, review_roots)} if review_staff else {}),
    })
    return ServiceAttributionPreview(
        facts, scheduling, payroll, fingerprint, change.evidence.strip(),
        manual_amounts, funding_rows, review_staff, review_roots,
        accounting_freeze_reminder=accounting_freeze_reminder,
    )


def _payroll_facts_with_recalculated_due_date(
    payroll_facts, old_service_end, new_service_end, *, order_terms=None, service_day_count=None,
):
    """Carry the proven funding offset or project the first unpaid due date."""
    payroll_facts = replace(payroll_facts, project_due_dates=False) if payroll_facts.project_due_dates else payroll_facts
    if staff_terms_has_payout_evidence(payroll_facts):
        return payroll_facts
    current = payroll_facts.staff_payment_due_date
    reference = current
    if reference is None:
        candidates = {
            item.due_date for item in payroll_facts.existing_obligations
            if item.obligation_kind == "service_pay" and item.due_date is not None
        }
        # Do not override an independently set off-cycle date, including
        # when another obligation already has a standard schedule.
        if any(item.day != 15 for item in candidates):
            return payroll_facts
        reference = candidates.pop() if len(candidates) == 1 else None
    if reference is None:
        recalculated = projected_staff_payment_due_date(
            new_service_end,
            identity_status=payroll_facts.identity_status,
            subsidy_hour_cap=payroll_facts.subsidy_hour_cap,
            service_days=service_day_count if service_day_count is not None else getattr(order_terms, "service_days", None),
            hours_per_day=getattr(order_terms, "service_hours_per_day", None),
            floor_fee=order_terms.floor_fee.amount if order_terms is not None else None,
        )
    else:
        offset = (reference.year - old_service_end.year) * 12 + reference.month - old_service_end.month
        if reference.day != 15 or offset not in (1, 2):
            return payroll_facts
        recalculated = funding_due_date(new_service_end, directly_subsidized=offset == 2)
    if recalculated == current:
        return payroll_facts
    return replace(payroll_facts, staff_payment_due_date=recalculated)


def _funding_preview(funding, payroll, affected_staff, last_day, pending):
    before = {}
    for source in funding:
        key = (source.staff_id, source.kind)
        previous_amount, previous_settled = before.get(key, (0, 0))
        before[key] = (previous_amount + source.amount, None if source.settled is None or previous_settled is None
                       else previous_settled + source.settled)
    after = {}
    for item in payroll.payroll.assignments:
        if item.staff_id not in affected_staff:
            continue
        if item.tiered_pricing:
            for part in payroll_installments(item, last_day):
                key = (item.staff_id, part.funding_kind)
                after[key] = after.get(key, 0) + part.amount
        else:
            kind = "client" if (item.staff_id, "client") in before else "unsplit"
            key = (item.staff_id, kind)
            after[key] = after.get(key, 0) + item.total_payable.amount
    return tuple((*key, *before.get(key, (0, 0)), None if pending else after.get(key, 0))
                 for key in sorted(before.keys() | after.keys()))


def _funding_selections(selections):
    return tuple(sorted((item.assignment_id, item.subsidy_ntd) for item in selections))


def _funding_review(facts, terms, versions, manual_amounts, accounting, *, selections=None, evidence=""):
    staff = frozenset(accounting.pending_staff)
    assignments = tuple(AssignmentCandidate(
        str(item.assignment_id), item.assignment_id, item.staff_id, item.sequence,
        item.service_dates[0], item.service_dates[-1], item.service_dates,
        _service_hours_for_dates(item.service_dates, dict(item.service_hours_overrides), facts.hours_per_day),
        double_pay_dates=item.double_pay_dates, service_hours_overrides=item.service_hours_overrides,
    ) for item in facts.assignments)
    scheduling = SchedulingGenerationCandidate(facts.case_no, facts.generation_number, facts.scheduling_version,
                                               facts.scheduling_version, (), assignments, ())
    change_id = f"service-attribution-funding:{facts.case_no}:{accounting.pending_event_id}"
    payroll = build_payroll_handover_impact(terms.payroll, scheduling, terms.order.terms, change_id, funding_staff=staff)
    fingerprint = fingerprint_payload({
        "pending_event": accounting.pending_event_id, "generation": facts.generation_id, "order": facts.order_version,
        "payroll": payroll.fingerprint.value, "staff_payables": versions, "manual_amounts": manual_amounts,
        "sources": tuple((s.identity, s.kind, s.amount, s.settled, s.due_date.isoformat() if s.due_date else None,
                          s.previous_recovery) for s in accounting.sources),
        "selection": _funding_selections(selections or ()), "evidence": evidence.strip(),
    })
    if selections is None:
        return AttributionFundingReview(facts, accounting, payroll, manual_amounts, fingerprint)
    if not evidence.strip():
        raise ValueError("service_attribution_funding_evidence_required")
    if any(s.settled is None or (s.kind == "unsplit" and s.settled) for s in accounting.sources):
        raise ValueError("service_attribution_funding_payment_evidence_required")
    if accounting.paid_amount_controls:
        raise ValueError("service_attribution_funding_amount_control_required")
    amounts = {str(item.assignment_id): item.subsidy_ntd for item in selections}
    totals = {item.assignment_identity: item.total_payable.amount for item in payroll.payroll.assignments
              if item.staff_id in staff}
    subsidy = sum(item.amount for item in accounting.sources if item.kind == "subsidy")
    if (len(amounts) != len(selections) or amounts.keys() != totals.keys() or sum(amounts.values()) != subsidy
            or any(not 0 <= amount <= totals[key] for key, amount in amounts.items())):
        raise ValueError("service_attribution_funding_amount_invalid")
    by_root = {}
    by_assignment = {}
    for item in accounting.sources:
        by_root.setdefault(item.identity, {})[item.kind] = item
        by_assignment.setdefault(item.assignment_id, {})[item.kind] = item
    last_day = max(day for item in facts.assignments for day in item.service_dates)
    plan = []
    gross = {}
    for item in payroll.frozen_settlements:
        if item.staff_id not in staff:
            continue
        key = item.candidate_assignment_key
        split = _funding_plan(item.obligation_identity, item.staff_id, totals.get(key, 0), amounts.get(key, 0),
                              by_root.get(item.obligation_identity, {}), last_day, None)
        plan.append(split)
        gross[item.obligation_identity] = sum(p.amount for p in split.installments)
    for action in payroll.actions:
        if action.staff_id in staff and action.action.value == "establish" and action.amount.amount > 0:
            original = by_assignment.get(action.source_assignment_id, {}) if action.source_assignment_id else {}
            plan.append(_funding_plan(action.obligation_identity, action.staff_id, action.amount.amount,
                amounts[action.candidate_assignment_key], original, last_day, action.due_date, carry_paid=False))
    payroll = build_payroll_handover_impact(terms.payroll, scheduling, terms.order.terms, change_id,
                                            funding_staff=staff, settlement_amounts=gross)
    payroll = _scope_attribution_payroll(payroll, staff)
    return AttributionFundingReview(facts, accounting, payroll, manual_amounts, fingerprint, tuple(plan), evidence.strip())


def _scope_attribution_payroll(payroll, staff):
    return replace(payroll, actions=tuple(a for a in payroll.actions if a.staff_id in staff),
                   frozen_settlements=tuple(s for s in payroll.frozen_settlements if s.staff_id in staff))


def _funding_plan(identity, staff_id, total, subsidy, original, last_day, due_date, *, carry_paid=True):
    installments = []
    revised = []
    recovery = []
    for kind, amount in (("client", total - subsidy), ("subsidy", subsidy)):
        source = original.get(kind)
        settled = source.settled if source and carry_paid else 0
        excess = max(0, settled - amount)
        previous = source.previous_recovery if source and carry_paid else 0
        if excess < previous:
            raise ValueError("service_attribution_funding_recovery_review_required")
        if excess > previous:
            recovery.append((kind, excess - previous))
        due = source.due_date if source else (
            due_date if kind == "client" and due_date else funding_due_date(last_day, directly_subsidized=kind == "subsidy")
        )
        # Keep the paid amount on its original source. The excess has its own recovery.
        installments.append(PayrollInstallment(kind, max(amount, settled), due))
        revised.append((kind, amount, settled))
    return AttributionFundingPlan(identity, staff_id, tuple(installments), tuple(revised), tuple(recovery))


def _preview(facts: OfficialDateFacts, selections: tuple[OfficialDateSelection, ...]) -> OfficialDatePreview:
    if facts.order_status != "訂單完成" or not facts.assignments:
        raise ValueError("official_date_completed_assignment_required")
    if facts.monetary_change_blocker:
        raise OfficialDateMonetaryImpactBlocked(facts.monetary_blockers)
    source = {item.assignment_id: item for item in facts.assignments}
    if len(source) != len(facts.assignments) or len(selections) != len(source):
        raise ValueError("official_date_assignment_allocation_invalid")
    selected = {item.assignment_id: item for item in selections}
    if set(selected) != set(source) or len(selected) != len(selections):
        raise ValueError("official_date_assignment_allocation_invalid")
    all_dates = []
    for assignment_id, selection in selected.items():
        dates = selection.service_dates
        if not dates or dates != tuple(sorted(set(dates))):
            raise ValueError("official_date_dates_not_canonical")
        if len(dates) != len(source[assignment_id].service_dates):
            raise ValueError("official_date_service_days_changed")
        all_dates.extend(dates)
    day_count = _official_service_day_count(facts)
    if len(set(all_dates)) != day_count or len(all_dates) != day_count:
        raise ValueError("official_date_service_days_changed")
    if facts.actual_start_date is None or min(all_dates) != min(
        day for item in facts.assignments for day in item.service_dates
    ):
        raise ValueError("official_date_actual_start_change_unsupported")
    if max(all_dates) > datetime.now(ZoneInfo("Asia/Taipei")).date():
        raise ValueError("official_date_future_completed_service_blocked")
    ordered = tuple(selected[item.assignment_id] for item in facts.assignments)
    if all(item.service_dates == selected[item.assignment_id].service_dates for item in facts.assignments):
        raise ValueError("official_date_no_change")
    return OfficialDatePreview(facts, ordered, fingerprint_payload({
        "case_no": facts.case_no,
        "order_version": facts.order_version,
        "scheduling_version": facts.scheduling_version,
        "generation_id": facts.generation_id,
        "source": _selection_payload(tuple(OfficialDateSelection(a.assignment_id, a.service_dates) for a in facts.assignments)),
        "proposed": _selection_payload(ordered),
        **({"effective_service_hours": tuple(
            (item.assignment_id, tuple((day.isoformat(), hours) for day, hours in item.service_hours_overrides))
            for item in facts.assignments
        )} if any(item.service_hours_overrides for item in facts.assignments) else {}),
        "service_data_locked": facts.service_data_locked,
        "actual_end_date": facts.actual_end_date.isoformat() if facts.actual_end_date else None,
        "monetary_change_blocker": facts.monetary_change_blocker,
        "client_finance_version": facts.client_finance_version,
        "payroll_version": facts.payroll_version,
        **({"accounting_frozen": True} if facts.accounting_frozen else {}),
    }))


def _candidate(preview: OfficialDatePreview) -> SchedulingGenerationCandidate:
    facts = preview.facts
    selected = {item.assignment_id: item.service_dates for item in preview.selections}
    return SchedulingGenerationCandidate(
        case_no=facts.case_no,
        generation_number=facts.generation_number + 1,
        expected_aggregate_version=facts.scheduling_version,
        resulting_aggregate_version=facts.scheduling_version + 1,
        cancelled_assignment_ids=tuple(a.assignment_id for a in facts.assignments),
        assignments=tuple(AssignmentCandidate(
            candidate_key=f"official-date-correction:{facts.case_no}:{facts.scheduling_version + 1}:{a.assignment_id}",
            source_assignment_id=a.assignment_id,
            staff_id=a.staff_id,
            sequence=a.sequence,
            assigned_start_date=selected[a.assignment_id][0],
            assigned_end_date=selected[a.assignment_id][-1],
            service_dates=selected[a.assignment_id],
            actual_hours=_service_hours_for_dates(a.service_dates, dict(a.service_hours_overrides), facts.hours_per_day),
            service_hours_overrides=_moved_service_hours(a, selected[a.assignment_id]),
        ) for a in facts.assignments),
        buffers=(),
    )


def _selection_payload(selections: tuple[OfficialDateSelection, ...]) -> list[dict[str, object]]:
    return [{"assignment_id": item.assignment_id, "service_dates": [day.isoformat() for day in item.service_dates]} for item in selections]
