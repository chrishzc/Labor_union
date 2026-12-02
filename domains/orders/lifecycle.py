"""
File: domains/orders/lifecycle.py
Description: 定義訂單生命週期與查詢範圍，待補件案件不得自動進入服務或帳務狀態。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from enum import StrEnum

from domains.client_finance.obligation_planning import (
    ClientSettlementProjection,
)
from domains.orders.terms import OrderTerms
from domains.scheduling.generation import SchedulingGenerationCandidate
from shared_kernel.clock import TAIPEI_TIME_ZONE
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.validation import require_canonical_text

_CASE_NUMBER_MAXIMUM_LENGTH = 50


class OrderLifecycleStatus(StrEnum):
    PENDING_COMPLETION = "待補件"
    DISCUSSION = "洽談中"
    ESTABLISHED = "訂單成立"
    IN_SERVICE = "服務中"
    COMPLETED = "訂單完成"
    CANCELLED = "訂單取消"
    ESTABLISHED_UNSERVED = "成立後未服務"
    HISTORICAL_UNSERVED = "歷史訂單－未服務"
    HISTORICAL_IN_SERVICE = "歷史訂單－服務中"
    HISTORICAL_SERVICE_COMPLETED = "歷史訂單－服務完成"
    HISTORICAL_ACCOUNTING_COMPLETED = "歷史訂單－帳務完成"


@dataclass(frozen=True, slots=True)
class OrderEstablishmentEvidence:
    lifecycle_event_ids: tuple[int, ...] = ()
    historical_adoption_ids: tuple[int, ...] = ()
    current_owner_status: OrderLifecycleStatus | None = None

    def __post_init__(self) -> None:
        for values in (self.lifecycle_event_ids, self.historical_adoption_ids):
            if not isinstance(values, tuple) or any(type(value) is not int or value < 1 for value in values):
                raise ValueError("order_establishment_evidence_invalid")
            if values != tuple(sorted(set(values))):
                raise ValueError("order_establishment_evidence_invalid")
        if self.current_owner_status is not None and not isinstance(self.current_owner_status, OrderLifecycleStatus):
            raise TypeError("establishment current owner status must be typed")

    @property
    def established(self) -> bool:
        return bool(self.lifecycle_event_ids or self.historical_adoption_ids) or self.current_owner_status in {
            OrderLifecycleStatus.ESTABLISHED,
            OrderLifecycleStatus.IN_SERVICE,
            OrderLifecycleStatus.COMPLETED,
        }


def zero_service_terminal_status(evidence: OrderEstablishmentEvidence) -> OrderLifecycleStatus:
    if not isinstance(evidence, OrderEstablishmentEvidence):
        raise TypeError("zero-service termination requires establishment evidence")
    return OrderLifecycleStatus.ESTABLISHED_UNSERVED if evidence.established else OrderLifecycleStatus.CANCELLED


class OrderLifecycleScope(StrEnum):
    ALL = "all"
    UNFINISHED = "unfinished"


def project_historical_service_completion_status(
    current_status: OrderLifecycleStatus,
    *,
    actual_end_date: date | None,
    business_date: date,
) -> OrderLifecycleStatus:
    """Advance the historical service branch once its source end date is past."""

    if actual_end_date is not None and type(actual_end_date) is not date:
        raise TypeError("historical actual end date is invalid")
    if type(business_date) is not date:
        raise TypeError("historical completion business date is invalid")
    if current_status is not OrderLifecycleStatus.HISTORICAL_IN_SERVICE:
        raise ValueError("historical_order_lifecycle_transition_invalid")
    if actual_end_date is None:
        raise ValueError("historical_service_end_date_missing")
    if actual_end_date >= business_date:
        raise ValueError("historical_service_completion_not_due")
    return OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED


def project_historical_accounting_completion_status(
    current_status: OrderLifecycleStatus,
    *,
    client_settled: bool,
    all_staff_settled: bool,
    service_day_counts_complete: bool,
) -> OrderLifecycleStatus:
    """Project the historical terminal branch from owner settlement facts."""

    if any(
        type(value) is not bool
        for value in (client_settled, all_staff_settled, service_day_counts_complete)
    ):
        raise TypeError("historical accounting completion facts must be boolean")
    if current_status is OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED:
        return current_status
    if current_status is not OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED:
        raise ValueError("historical_order_lifecycle_transition_invalid")
    if client_settled and all_staff_settled and service_day_counts_complete:
        return OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED
    return current_status


@dataclass(frozen=True, slots=True)
class OrderLifecycleRootFacts:
    case_no: str
    current_status: OrderLifecycleStatus
    contract_completed: bool
    actual_start_date: date | None
    actual_start_reconfirmed: bool
    cancellation_effective: bool
    service_data_locked: bool
    historical_precision_restarted: bool = False
    deposit_gate_override_active: bool = False
    establishment_evidence: OrderEstablishmentEvidence | None = None

    def __post_init__(self) -> None:
        require_canonical_text(
            self.case_no,
            "case number",
            _CASE_NUMBER_MAXIMUM_LENGTH,
        )
        _validate_boolean_roots(self)
        if self.actual_start_date is not None:
            _require_date(self.actual_start_date, "actual start date")


@dataclass(frozen=True, slots=True)
class LifecycleImpactCandidate:
    case_no: str
    before_status: OrderLifecycleStatus
    after_status: OrderLifecycleStatus
    actual_end_date: date | None
    completion_instant: datetime | None
    business_date: date
    service_completion_reached: bool
    service_data_lock_was_present: bool
    service_data_lock_should_exist: bool
    alert_codes: tuple[str, ...]
    fingerprint: PreviewFingerprint


def build_financial_correction_lifecycle_impact(
    root_facts: OrderLifecycleRootFacts, actual_end_date: date | None, evaluation_at: datetime,
) -> LifecycleImpactCandidate:
    """A fee correction preserves the completed service and lifecycle roots."""
    return _candidate(root_facts, None, actual_end_date, None, evaluation_at.date(),
                      False, root_facts.current_status, ())


def build_terms_lifecycle_impact(
    root_facts: OrderLifecycleRootFacts,
    order_terms: OrderTerms,
    scheduling: SchedulingGenerationCandidate,
    client_settlement: ClientSettlementProjection,
    evaluation_at: datetime,
    *,
    effective_service_end: date | None = None,
    coordinated_final_day: bool = False,
) -> LifecycleImpactCandidate:
    _validate_inputs(root_facts, scheduling, evaluation_at)
    actual_end_date = effective_service_end or _actual_end_date(scheduling)
    completion_instant = (
        datetime.combine(actual_end_date, time.max, TAIPEI_TIME_ZONE)
        if coordinated_final_day and actual_end_date is not None
        else order_terms.service_time.completion_instant(actual_end_date)
        if actual_end_date is not None
        else None
    )
    # Terms、actual-start 與 Scheduling impact workflow 只可重算根事實；
    # 即使 completion instant 已到，也必須由 AutoCompleteOrderService 這個
    # 唯一 owner command 另行持久化完成事件。
    completion_reached = False
    after_status = _lifecycle_status(
        root_facts,
        client_settlement,
        completion_reached,
        evaluation_at,
        has_formal_schedule=bool(scheduling.assignments),
    )
    alerts = _alert_codes(root_facts, client_settlement, evaluation_at)
    return _candidate(
        root_facts,
        client_settlement,
        actual_end_date,
        completion_instant,
        evaluation_at.date(),
        completion_reached,
        after_status,
        alerts,
    )


def build_preassignment_terms_lifecycle_impact(
    root_facts: OrderLifecycleRootFacts,
    scheduling: SchedulingGenerationCandidate,
    evaluation_at: datetime,
) -> LifecycleImpactCandidate:
    """Preserve lifecycle when a Terms edit has no scheduled or financial impact."""

    _validate_inputs(root_facts, scheduling, evaluation_at)
    if scheduling.assignments:
        raise ValueError("preassignment_lifecycle_scheduling_conflict")
    payload = {
        "before_status": root_facts.current_status.value,
        "after_status": root_facts.current_status.value,
        "actual_end_date": None,
        "completion_instant": None,
        "service_completion_reached": False,
        "service_data_lock_should_exist": root_facts.service_data_locked,
        "client_settlement_fingerprint": None,
        "alert_codes": (),
    }
    return LifecycleImpactCandidate(
        root_facts.case_no,
        root_facts.current_status,
        root_facts.current_status,
        None,
        None,
        evaluation_at.date(),
        False,
        root_facts.service_data_locked,
        root_facts.service_data_locked,
        (),
        fingerprint_payload(payload),
    )


def build_historical_restart_arrangement_lifecycle_impact(
    root_facts: OrderLifecycleRootFacts,
    order_terms: OrderTerms,
    scheduling: SchedulingGenerationCandidate,
    evaluation_at: datetime,
    *,
    effective_service_end: date | None = None,
    coordinated_final_day: bool = False,
) -> LifecycleImpactCandidate:
    """Resume restarted service only when its formal arrangement is created."""
    _validate_inputs(root_facts, scheduling, evaluation_at)
    if (
        not root_facts.historical_precision_restarted
        or root_facts.current_status not in {
            OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.IN_SERVICE,
        }
        or root_facts.cancellation_effective
        or root_facts.service_data_locked
    ):
        raise ValueError("historical_arrangement_lifecycle_blocked")
    actual_end_date = effective_service_end or _actual_end_date(scheduling)
    completion_instant = (
        datetime.combine(actual_end_date, time.max, TAIPEI_TIME_ZONE)
        if coordinated_final_day and actual_end_date is not None
        else order_terms.service_time.completion_instant(actual_end_date)
        if actual_end_date is not None else None
    )
    # Restart provenance exempts the deposit/contract gate.  No settlement fact
    # is invented, and AutoComplete remains the sole completion command.
    return _candidate(
        root_facts, None, actual_end_date, completion_instant,
        evaluation_at.date(), False,
        _lifecycle_status(
            root_facts,
            None,
            False,
            evaluation_at,
            has_formal_schedule=bool(scheduling.assignments),
        ),
        _alert_codes(root_facts, None, evaluation_at),
    )


def _validate_inputs(root_facts, scheduling, evaluation_at):
    if root_facts.case_no != scheduling.case_no:
        raise ValueError("Orders and Scheduling case numbers must match")
    if evaluation_at.tzinfo is None:
        raise ValueError("lifecycle evaluation time must be timezone-aware")


def _actual_end_date(scheduling):
    service_dates = tuple(
        value
        for assignment in scheduling.assignments
        for value in assignment.service_dates
    )
    return max(service_dates) if service_dates else None


def _service_completion_reached(
    root_facts,
    order_terms,
    scheduling,
    completion_instant,
    evaluation_at,
):
    if completion_instant is None:
        return False
    official_day_count = sum(
        len(item.service_dates) for item in scheduling.assignments
    )
    return (
        root_facts.actual_start_date is not None
        and root_facts.actual_start_reconfirmed
        and official_day_count == order_terms.service_days
        and evaluation_at >= completion_instant
    )


def _lifecycle_status(
    root_facts,
    client_settlement,
    completion_reached,
    evaluation_at,
    *,
    has_formal_schedule: bool = True,
):
    if root_facts.current_status is OrderLifecycleStatus.ESTABLISHED_UNSERVED:
        return root_facts.current_status
    if root_facts.current_status in {
        OrderLifecycleStatus.HISTORICAL_UNSERVED,
        OrderLifecycleStatus.HISTORICAL_IN_SERVICE,
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
        OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
    }:
        return root_facts.current_status
    if root_facts.current_status is OrderLifecycleStatus.PENDING_COMPLETION:
        return OrderLifecycleStatus.PENDING_COMPLETION
    if root_facts.current_status is OrderLifecycleStatus.COMPLETED:
        return OrderLifecycleStatus.COMPLETED
    if root_facts.cancellation_effective and not completion_reached:
        return OrderLifecycleStatus.CANCELLED
    if completion_reached:
        return OrderLifecycleStatus.COMPLETED
    if _service_should_be_active(
        root_facts,
        client_settlement,
        evaluation_at,
        has_formal_schedule=has_formal_schedule,
    ):
        return OrderLifecycleStatus.IN_SERVICE
    if root_facts.current_status is OrderLifecycleStatus.IN_SERVICE:
        return OrderLifecycleStatus.IN_SERVICE
    if (
        root_facts.historical_precision_restarted
        and root_facts.current_status is OrderLifecycleStatus.ESTABLISHED
    ):
        return OrderLifecycleStatus.ESTABLISHED
    if _deposit_gate_satisfied(root_facts, client_settlement):
        return OrderLifecycleStatus.ESTABLISHED
    return OrderLifecycleStatus.DISCUSSION


def _service_should_be_active(
    root_facts,
    client_settlement,
    evaluation_at,
    *,
    has_formal_schedule: bool = True,
):
    established_or_establishing = (
        root_facts.current_status is OrderLifecycleStatus.ESTABLISHED
        or _deposit_gate_satisfied(root_facts, client_settlement)
    )
    return (
        has_formal_schedule
        and established_or_establishing
        and root_facts.actual_start_date is not None
        and root_facts.actual_start_date <= evaluation_at.date()
    )


def _alert_codes(root_facts, client_settlement, evaluation_at):
    if root_facts.actual_start_date is None:
        return ()
    if root_facts.actual_start_date > evaluation_at.date():
        return ()
    if (
        root_facts.current_status is OrderLifecycleStatus.ESTABLISHED
        or root_facts.historical_precision_restarted
    ):
        return ()
    if not _deposit_gate_satisfied(root_facts, client_settlement):
        return ("enter_service.deposit_required_before_service",)
    return ()


def _deposit_gate_satisfied(root_facts, client_settlement):
    return root_facts.deposit_gate_override_active or (
        client_settlement is not None and client_settlement.deposit_settled
    )


def _candidate(
    root_facts,
    client_settlement,
    actual_end_date,
    completion_instant,
    business_date,
    completion_reached,
    after_status,
    alerts,
):
    service_lock = (
        root_facts.service_data_locked
        or completion_reached
    )
    payload = {
        "before_status": root_facts.current_status.value,
        "after_status": after_status.value,
        "actual_end_date": actual_end_date.isoformat() if actual_end_date else None,
        "completion_instant": (
            completion_instant.isoformat() if completion_instant else None
        ),
        "service_completion_reached": completion_reached,
        "service_data_lock_should_exist": service_lock,
        "client_settlement_fingerprint": (
            client_settlement.fingerprint.value if client_settlement is not None else None
        ),
        "deposit_gate_override_active": root_facts.deposit_gate_override_active,
        "alert_codes": alerts,
    }
    return LifecycleImpactCandidate(
        root_facts.case_no,
        root_facts.current_status,
        after_status,
        actual_end_date,
        completion_instant,
        business_date,
        completion_reached,
        root_facts.service_data_locked,
        service_lock,
        alerts,
        fingerprint_payload(payload),
    )


def _validate_boolean_roots(root_facts):
    values = (
        root_facts.contract_completed,
        root_facts.actual_start_reconfirmed,
        root_facts.cancellation_effective,
        root_facts.service_data_locked,
        root_facts.historical_precision_restarted,
        root_facts.deposit_gate_override_active,
    )
    if any(not isinstance(value, bool) for value in values):
        raise TypeError("lifecycle boolean root is invalid")


def _require_date(value, field_name):
    if not isinstance(value, date):
        raise TypeError(f"{field_name} must be a date")
