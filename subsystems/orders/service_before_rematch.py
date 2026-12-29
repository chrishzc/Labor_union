"""Coordinate same-case service-before rematching in one owner transaction."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Literal, Protocol

from domains.orders.lifecycle import OrderLifecycleStatus
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.ports import UnitOfWork


@dataclass(frozen=True, slots=True)
class RematchOrdersState:
    case_no: str
    order_status: OrderLifecycleStatus
    order_version: int
    scheduling_generation_id: int | None
    scheduling_version: int | None
    scheduling_scope: tuple[object, ...]
    signing_scope: tuple[object, ...]
    signed_document_count: int
    require_unsigned: bool = False

    def fingerprint(self) -> PreviewFingerprint:
        return fingerprint_payload({
            "case_no": self.case_no,
            "order_status": self.order_status.value,
            "order_version": self.order_version,
            "scheduling_generation_id": self.scheduling_generation_id,
            "scheduling_version": self.scheduling_version,
            "scheduling_scope": self.scheduling_scope,
            "signing_scope": self.signing_scope,
            **({"require_unsigned": True} if self.require_unsigned else {}),
        })


@dataclass(frozen=True, slots=True)
class RematchApply:
    case_no: str
    expected_order_version: int
    preview_fingerprint: PreviewFingerprint
    idempotency_key: IdempotencyKey
    actor: ActorContext
    correlation_id: CorrelationId
    require_unsigned: bool = False

    def fingerprint(self) -> PreviewFingerprint:
        return fingerprint_payload({
            "case_no": self.case_no,
            "expected_order_version": self.expected_order_version,
            "preview_fingerprint": self.preview_fingerprint.value,
            "actor": self.actor.actor_id,
            **({"require_unsigned": True} if self.require_unsigned else {}),
        })


@dataclass(frozen=True, slots=True)
class RematchReceipt:
    case_no: str
    operation_key: IdempotencyKey
    event_id: int
    command_fingerprint: PreviewFingerprint
    file_cleanup: Literal["complete", "pending", "failed"]


class ServiceBeforeRematchError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ServiceBeforeRematchRepository(Protocol):
    def lock_case(self, case_no: str) -> None: ...

    def load(self, case_no: str, *, lock: bool, require_unsigned: bool = False) -> RematchOrdersState | None: ...

    def find_receipt(
        self, case_no: str, key: IdempotencyKey, *, lock: bool
    ) -> RematchReceipt | None: ...

    def persist(
        self,
        command: RematchApply,
        state: RematchOrdersState,
        command_fingerprint: PreviewFingerprint,
        business_date: date,
    ) -> RematchReceipt: ...


class ServiceBeforeRematch:
    def __init__(
        self,
        repository: ServiceBeforeRematchRepository,
        unit_of_work: Callable[[], UnitOfWork],
        today: Callable[[], date],
    ) -> None:
        self._repository = repository
        self._unit_of_work = unit_of_work
        self._today = today

    def preview(self, case_no: str, *, require_unsigned: bool = False) -> RematchOrdersState:
        return self._load_eligible(case_no, lock=False, require_unsigned=require_unsigned)

    def _load_eligible(self, case_no: str, *, lock: bool, require_unsigned: bool) -> RematchOrdersState:
        state = _eligible(
            self._repository.load(case_no, lock=lock, require_unsigned=True)
            if require_unsigned else self._repository.load(case_no, lock=lock)
        )
        if state.require_unsigned != require_unsigned:
            raise ServiceBeforeRematchError("service_before_rematch_stale")
        return state

    def apply(self, command: RematchApply) -> tuple[RematchReceipt, bool]:
        fingerprint = command.fingerprint()
        with self._unit_of_work() as transaction:
            self._repository.lock_case(command.case_no)
            existing = self._repository.find_receipt(command.case_no, command.idempotency_key, lock=True)
            if existing is not None:
                if existing.command_fingerprint != fingerprint:
                    raise ServiceBeforeRematchError("service_before_rematch_idempotency_conflict")
                return existing, True
            eligible = self._load_eligible(command.case_no, lock=True, require_unsigned=command.require_unsigned)
            if (
                eligible.order_version != command.expected_order_version
                or eligible.fingerprint() != command.preview_fingerprint
            ):
                raise ServiceBeforeRematchError("service_before_rematch_stale")
            receipt = self._repository.persist(command, eligible, fingerprint, self._today())
            transaction.commit()
        return receipt, False

    def result(self, case_no: str, key: IdempotencyKey) -> RematchReceipt:
        receipt = self._repository.find_receipt(case_no, key, lock=False)
        if receipt is None:
            raise ServiceBeforeRematchError("service_before_rematch_receipt_unknown")
        return receipt


def _eligible(state: RematchOrdersState | None) -> RematchOrdersState:
    if state is None:
        raise ServiceBeforeRematchError("service_before_rematch_case_not_found")
    if state.order_status is OrderLifecycleStatus.IN_SERVICE:
        raise ServiceBeforeRematchError("service_before_rematch_in_service")
    if state.order_status not in {
        OrderLifecycleStatus.PENDING_COMPLETION,
        OrderLifecycleStatus.DISCUSSION,
        OrderLifecycleStatus.ESTABLISHED,
    }:
        raise ServiceBeforeRematchError("service_before_rematch_case_closed")
    return state
