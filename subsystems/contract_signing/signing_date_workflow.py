"""Workflow for reading and updating optional contract signing date and deposit due date sync."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Protocol

from domains.orders.contract_signing_date import (
    compute_deposit_due_date,
    evaluate_deposit_due_date_freeze,
)
from shared_kernel.identities import ActorContext, CorrelationId
from shared_kernel.ports import UnitOfWork
from shared_kernel.validation import require_canonical_text
from subsystems.contract_signing.external_signing_contracts import ExternalSigningTypedError


class ContractSigningDateRepository(Protocol):
    def load_facts(
        self, case_no: str, *, for_update: bool = False, check_matching_plan: bool = False
    ) -> Any: ...

    def save_signing_date(
        self,
        case_no: str,
        *,
        contract_signing_date: date | None,
        new_deposit_due_date: date | None,
        actor: ActorContext,
        correlation_id: CorrelationId,
    ) -> tuple[bool, int]: ...


@dataclass(frozen=True, slots=True)
class ContractSigningDateState:
    case_no: str
    order_status: str
    planned_start_date: date | None
    planned_end_date: date | None
    service_days: int | None
    contract_signing_date: date | None
    deposit_due_date: date | None
    deposit_due_date_frozen: bool
    deposit_freeze_reason: str | None
    deposit_settled: bool
    is_archived: bool
    deposit_line_reminder_sent: bool
    default_sync_deposit_due_date: bool
    first_payment_due_date: date | None = None


@dataclass(frozen=True, slots=True)
class ContractSigningDateUpdateResult:
    state: ContractSigningDateState
    deposit_due_date_updated: bool
    cancelled_line_reminder_count: int


def _deposit_freeze(facts: Any) -> tuple[bool, str | None]:
    return evaluate_deposit_due_date_freeze(
        order_status=facts.order_status,
        deposit_settled=facts.deposit_settled,
        deposit_allocated_amount_ntd=facts.deposit_allocated_amount_ntd,
        has_deposit_payment_history=facts.has_deposit_payment_history,
        has_deposit_manual_override=facts.has_deposit_manual_override,
        has_deposit_noncash_event=facts.has_deposit_noncash_event,
    )


def _state_from_facts(facts: Any) -> ContractSigningDateState:
    frozen, freeze_reason = _deposit_freeze(facts)
    return ContractSigningDateState(
        case_no=facts.case_no,
        order_status=facts.order_status,
        planned_start_date=facts.planned_start_date,
        planned_end_date=facts.planned_end_date,
        service_days=facts.service_days,
        contract_signing_date=facts.contract_signing_date,
        deposit_due_date=facts.deposit_due_date,
        deposit_due_date_frozen=frozen,
        deposit_freeze_reason=freeze_reason,
        deposit_settled=facts.deposit_settled,
        is_archived=facts.is_archived,
        deposit_line_reminder_sent=facts.deposit_line_reminder_sent,
        default_sync_deposit_due_date=not frozen and not facts.is_archived,
        first_payment_due_date=facts.first_payment_due_date,
    )


class ContractSigningDateWorkflow:
    def __init__(
        self,
        repository: ContractSigningDateRepository,
        unit_of_work_factory: Callable[[], UnitOfWork],
    ) -> None:
        self._repository = repository
        self._unit_of_work_factory = unit_of_work_factory

    def query(self, case_no: str) -> ContractSigningDateState:
        require_canonical_text(case_no, "case number", 50)
        facts = self._repository.load_facts(case_no, for_update=False)
        if facts is None:
            raise ExternalSigningTypedError(
                category="not_found",
                code="contract_signing_case_not_found",
                message="找不到指定案件的契約資料。",
            )
        return _state_from_facts(facts)

    def update(
        self,
        case_no: str,
        *,
        contract_signing_date: date | None,
        sync_deposit_due_date: bool,
        actor: ActorContext,
        correlation_id: CorrelationId,
    ) -> ContractSigningDateUpdateResult:
        require_canonical_text(case_no, "case number", 50)
        with self._unit_of_work_factory() as unit_of_work:
            facts = self._repository.load_facts(
                case_no, for_update=True, check_matching_plan=contract_signing_date is not None
            )
            if facts is None:
                raise ExternalSigningTypedError(
                    category="not_found",
                    code="contract_signing_case_not_found",
                    message="找不到指定案件的契約資料。",
                )
            if contract_signing_date is not None and facts.matching_plan_sync_status in {
                "stale", "manual_required", "conflict"
            }:
                raise ExternalSigningTypedError(
                    category="conflict",
                    code="contract_signing_matching_plan_stale",
                    message="媒合方案區段與訂單服務日期尚未對齊，請先對齊媒合方案後再登錄簽約日。",
                )
            frozen, _ = _deposit_freeze(facts)
            target_due_date: date | None = None
            if (
                not frozen
                and sync_deposit_due_date
                and contract_signing_date is not None
            ):
                target_due_date = compute_deposit_due_date(
                    contract_signing_date, facts.planned_start_date, facts.first_payment_due_date
                )

            due_updated, cancelled_count = self._repository.save_signing_date(
                case_no,
                contract_signing_date=contract_signing_date,
                new_deposit_due_date=target_due_date,
                actor=actor,
                correlation_id=correlation_id,
            )
            refreshed = self._repository.load_facts(case_no, for_update=False)
            if refreshed is None:
                raise RuntimeError("order missing after signing date update")
            unit_of_work.commit()
            return ContractSigningDateUpdateResult(
                state=_state_from_facts(refreshed),
                deposit_due_date_updated=due_updated,
                cancelled_line_reminder_count=cancelled_count,
            )


__all__ = [
    "ContractSigningDateState",
    "ContractSigningDateUpdateResult",
    "ContractSigningDateWorkflow",
]
