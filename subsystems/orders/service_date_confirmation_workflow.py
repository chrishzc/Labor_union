"""Orders-owned Preview and Apply for confirmed planned service dates."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING, Callable, Protocol

from domains.orders.service_date_confirmation import (
    ConfirmedServiceDateCandidate,
    group_service_dates_by_calendar_week,
)
from domains.scheduling.service_date_adjustment import ServiceDay
from shared_kernel.fingerprints import PreviewFingerprint

if TYPE_CHECKING:
    from subsystems.scheduling.service_date_adjustment import ServiceDateAdjustmentWorkflow, ServiceDateAdjustmentFacts


@dataclass(frozen=True, slots=True)
class RestartSchedulingAssignmentFacts:
    source_assignment_id: int | None
    staff_id: int
    sequence: int
    service_day_count: int
    staff_name: str | None = None


@dataclass(frozen=True, slots=True)
class ServiceDateConfirmationFacts:
    case_no: str
    order_version: int
    scheduling_version: int
    contracted_service_days: int
    suggested_dates: tuple[date, ...]
    selectable_dates: tuple[date, ...]
    current_version: int | None
    current_dates: tuple[date, ...]
    restart_generation_number: int | None = None
    restart_assignments: tuple[RestartSchedulingAssignmentFacts, ...] = ()
    service_hours_per_day: float = 0
    current_confirmed_order_version: int | None = None
    effective_service_dates: tuple[date, ...] = ()
    date_adjustment: ServiceDateAdjustmentFacts | None = None
    first_schedule_basis_dates: tuple[date, ...] = ()
    first_schedule_adjusted_days: tuple[ServiceDay, ...] = ()


@dataclass(frozen=True, slots=True)
class ServiceDateConfirmationPreview:
    candidate: ConfirmedServiceDateCandidate
    current_version: int | None
    weeks: tuple[dict[str, object], ...]


@dataclass(frozen=True, slots=True)
class ServiceDateConfirmationReceipt:
    case_no: str
    confirmed_version: int
    order_version: int
    scheduling_version: int
    service_dates: tuple[date, ...]
    fingerprint: PreviewFingerprint
    matching_plan_sync: object | None = None
    accounting_freeze_reminder: str | None = None
    accounting_due_date_account_version: int | None = None


class ServiceDateConfirmationRepository(Protocol):
    def load(self, case_no: str, *, lock: bool = False) -> ServiceDateConfirmationFacts: ...
    def replay(self, idempotency_key: str, command_fingerprint: str, *, actor: str,
               reason: str, for_update: bool = False) -> ServiceDateConfirmationReceipt | None: ...
    def save(self, candidate: ConfirmedServiceDateCandidate, *, actor: str, reason: str,
             idempotency_key: str, command_fingerprint: str) -> ServiceDateConfirmationReceipt: ...


class SchedulingSnapshotInvalidationPort(Protocol):
    """Scheduling-owned invalidation using the caller's active transaction."""

    def invalidate_current_snapshot(self, case_no: str) -> None: ...
    def lock_waiting_deposit_staff(self, case_no: str) -> tuple[int, ...]: ...
    def reserve_waiting_deposit(self, case_no: str, actor: str, locked_staff_ids: tuple[int, ...]) -> None: ...


class UnitOfWork(Protocol):
    def __enter__(self) -> "UnitOfWork": ...
    def __exit__(self, exception_type, exception, traceback) -> bool: ...
    def commit(self) -> None: ...


class ServiceDateConfirmationWorkflow:
    def __init__(
        self,
        repository: ServiceDateConfirmationRepository,
        unit_of_work_factory: Callable[[], UnitOfWork],
        scheduling_snapshot_invalidation: SchedulingSnapshotInvalidationPort,
        date_adjustment: ServiceDateAdjustmentWorkflow | None = None,
    ) -> None:
        self._repository = repository
        self._unit_of_work_factory = unit_of_work_factory
        self._scheduling_snapshot_invalidation = scheduling_snapshot_invalidation
        self._date_adjustment = date_adjustment

    def query(self, case_no: str) -> ServiceDateConfirmationFacts:
        facts = self._repository.load(case_no)
        return replace(facts, date_adjustment=self._date_adjustment.query(case_no)) if self._date_adjustment else facts

    def preview(self, case_no: str, service_dates: tuple[date, ...]) -> ServiceDateConfirmationPreview:
        return self.preview_from_facts(self._repository.load(case_no), service_dates)

    @staticmethod
    def preview_from_facts(
        facts: ServiceDateConfirmationFacts, service_dates: tuple[date, ...],
    ) -> ServiceDateConfirmationPreview:
        candidate = _candidate(facts, service_dates)
        return ServiceDateConfirmationPreview(
            candidate,
            facts.current_version,
            group_service_dates_by_calendar_week(candidate.service_dates),
        )

    def apply(self, case_no: str, service_dates: tuple[date, ...], *, expected_order_version: int,
              expected_scheduling_version: int, preview_fingerprint: str, actor: str,
              reason: str, idempotency_key: str) -> ServiceDateConfirmationReceipt:
        command_fingerprint = _command_fingerprint(case_no, service_dates, expected_order_version,
                                                   expected_scheduling_version, preview_fingerprint)
        replay = self._repository.replay(
            idempotency_key,
            command_fingerprint,
            actor=actor,
            reason=reason,
        )
        if replay is not None:
            return replay
        with self._unit_of_work_factory() as unit_of_work:
            result = self.apply_in_current_unit_of_work(case_no, service_dates,
                expected_order_version=expected_order_version, expected_scheduling_version=expected_scheduling_version,
                preview_fingerprint=preview_fingerprint, actor=actor, reason=reason, idempotency_key=idempotency_key)
            unit_of_work.commit()
            return result

    def apply_in_current_unit_of_work(self, case_no, service_dates, *, expected_order_version,
              expected_scheduling_version, preview_fingerprint, actor, reason, idempotency_key,
              reserve_waiting_deposit=True):
        """Save canonical dates without finalizing the service coordinator transaction."""
        command_fingerprint = _command_fingerprint(case_no, service_dates, expected_order_version,
                                                   expected_scheduling_version, preview_fingerprint)
        locked_staff_ids = self._scheduling_snapshot_invalidation.lock_waiting_deposit_staff(case_no)
        bind = getattr(self._repository, "bind_prelocked_matching_staff", None)
        if bind is not None:
            bind(locked_staff_ids)
        facts = self._repository.load(case_no, lock=True)
        # Another identical command may have committed while this one waited
        # for the Orders lock. Read its receipt from current committed facts.
        replay = self._repository.replay(
            idempotency_key,
            command_fingerprint,
            actor=actor,
            reason=reason,
            for_update=True,
        )
        if replay is not None:
            return replay
        if (facts.order_version, facts.scheduling_version) != (
            expected_order_version,
            expected_scheduling_version,
        ):
            raise ValueError("service_date_confirmation_stale_version")
        candidate = _candidate(facts, service_dates)
        if candidate.fingerprint.value != preview_fingerprint:
            raise ValueError("service_date_confirmation_preview_stale")
        receipt = self._repository.save(
            candidate,
            actor=actor,
            reason=reason,
            idempotency_key=idempotency_key,
            command_fingerprint=command_fingerprint,
        )
        self._scheduling_snapshot_invalidation.invalidate_current_snapshot(
            candidate.case_no
        )
        if reserve_waiting_deposit:
            self._scheduling_snapshot_invalidation.reserve_waiting_deposit(candidate.case_no, actor, locked_staff_ids)
        return receipt


def _candidate(facts, service_dates):
    selected_dates = tuple(sorted(service_dates))
    selectable_dates = set(facts.selectable_dates)
    if any(value not in selectable_dates for value in selected_dates):
        raise ValueError("service_date_confirmation_date_outside_selectable_range")
    return ConfirmedServiceDateCandidate(
        facts.case_no,
        facts.order_version,
        facts.scheduling_version,
        selected_dates,
        facts.contracted_service_days,
        facts.current_version,
    )


def _command_fingerprint(case_no, dates, order_version, scheduling_version, preview_fingerprint):
    from shared_kernel.fingerprints import fingerprint_payload

    return fingerprint_payload(
        {
            "case_no": case_no,
            "service_dates": [value.isoformat() for value in dates],
            "order_version": order_version,
            "scheduling_version": scheduling_version,
            "preview_fingerprint": preview_fingerprint,
        }
    ).value
