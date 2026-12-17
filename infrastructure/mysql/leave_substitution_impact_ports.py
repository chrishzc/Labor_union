"""MySQL cross-Domain ports for leave/substitution Apply."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates
from infrastructure.mysql.client_finance_terms_writer import (
    persist_client_finance_terms_impact,
)
from infrastructure.mysql.order_lifecycle_impact_writer import (
    persist_order_lifecycle_impact,
    persist_order_lifecycle_projection,
)
from infrastructure.mysql.payroll_terms_writer import (
    persist_missing_generation_rate_snapshots,
    persist_payroll_terms_impact,
)
from infrastructure.mysql.scheduling_replacement_writer import load_effective_service_date_bounds
from shared_kernel.clock import BusinessClock
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import fingerprint_payload
from subsystems.orders.terms_workflow import (
    ClientFinanceImpactPersistenceCommand,
    LifecycleImpactPersistenceCommand,
    PayrollImpactPersistenceCommand,
    SchedulingReplacementResult,
)
from subsystems.scheduling.assignment_plan_impacts import (
    AssignmentPlanDomainImpact,
    FrozenClientFinanceAssignmentPayload,
    FrozenPayrollAssignmentPayload,
    OrdersAssignmentImpactPayload,
    build_client_finance_assignment_impact,
    build_orders_assignment_impact,
    build_payroll_assignment_impact,
)
from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanPersistenceContext
from subsystems.scheduling.leave_substitution_workflow import LeaveSubstitutionWorkflowError


class MySqlClientFinanceLeaveImpactPort:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def preview_leave_substitution(self, facts, scheduling):
        dates = tuple(day for assignment in scheduling.assignments for day in assignment.service_dates)
        facts = replace(facts, client_finance=replace(facts.client_finance,effective_start_date=min(dates)))
        return build_client_finance_assignment_impact(facts, scheduling)

    def persist_leave_substitution(self, candidate, context, scheduling_result):
        impact = _domain_impact(candidate)
        if impact.payload is None or isinstance(impact.payload, FrozenClientFinanceAssignmentPayload):
            return
        command = ClientFinanceImpactPersistenceCommand(
            candidate=impact.payload,
            idempotency_key=context.idempotency_key,
            actor=context.actor,
            reason=context.reason,
            correlation_id=context.correlation_id,
            source_event_family="leave-substitution",
            source_event_id=scheduling_result.rebuild_event_id,
        )
        with self._connection.cursor() as cursor:
            persist_client_finance_terms_impact(cursor, command)


class MySqlPayrollLeaveImpactPort:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def preview_leave_substitution(self, facts, scheduling):
        client_finance = MySqlClientFinanceLeaveImpactPort(self._connection).preview_leave_substitution(facts, scheduling)
        return build_payroll_assignment_impact(facts, scheduling, client_finance)

    def preview_handover(self, facts, scheduling):
        client_finance = build_client_finance_assignment_impact(facts, scheduling)
        return build_payroll_assignment_impact(facts, scheduling, client_finance, handover=True)

    def persist_leave_substitution(self, candidate, context, scheduling_result):
        impact = _domain_impact(candidate)
        if isinstance(impact.payload, FrozenPayrollAssignmentPayload):
            return
        generation_id = getattr(scheduling_result, "generation_id", None)
        if impact.payload is None:
            if isinstance(generation_id, int) and generation_id > 0:
                with self._connection.cursor() as cursor:
                    persist_missing_generation_rate_snapshots(cursor, generation_id)
            return
        command = PayrollImpactPersistenceCommand(
            candidate=impact.payload,
            assignment_resolution=scheduling_result.assignment_resolution,
            idempotency_key=context.idempotency_key,
            actor=context.actor,
            reason=context.reason,
            correlation_id=context.correlation_id,
            source_event_id=scheduling_result.rebuild_event_id,
            special_pay_events=impact.payload.special_pay_events,
        )
        with self._connection.cursor() as cursor:
            persist_payroll_terms_impact(cursor, command)
            if isinstance(generation_id, int) and generation_id > 0:
                persist_missing_generation_rate_snapshots(cursor, generation_id)


class MySqlOrdersLeaveImpactPort:
    def __init__(self, connection: Any, clock: BusinessClock) -> None:
        self._connection = connection
        self._clock = clock

    def preview_leave_substitution(self, facts, scheduling, client_finance):
        if facts.lifecycle.current_status in {
            OrderLifecycleStatus.CANCELLED, OrderLifecycleStatus.ESTABLISHED_UNSERVED,
        }:
            raise ValueError("leave_substitution_order_cancelled")
        start = min(day for assignment in scheduling.assignments for day in assignment.service_dates)
        impact = build_orders_assignment_impact(
            replace(facts, lifecycle=replace(facts.lifecycle,actual_start_date=start)),
            scheduling,
            client_finance,
            self._clock.now(),
        )
        return replace(impact, payload=replace(impact.payload,actual_start_date=start),
            fingerprint=fingerprint_payload({'impact':impact.fingerprint.value,'actual_start_date':str(start)}))

    def persist_leave_substitution(
        self, candidate: object, context: AssignmentPlanPersistenceContext,
        scheduling_result: object,
    ) -> None:
        if not isinstance(scheduling_result, SchedulingReplacementResult):
            raise TypeError("leave/substitution scheduling result is invalid")
        impact = _domain_impact(candidate)
        payload = _orders_payload(impact)
        command = LifecycleImpactPersistenceCommand(
            candidate=payload.lifecycle,
            expected_order_version=impact.expected_version,
            resulting_order_version=impact.resulting_version,
            client_settlement_fingerprint=payload.client_settlement_fingerprint,
            idempotency_key=context.idempotency_key,
            actor=context.actor,
            reason=context.reason,
            correlation_id=context.correlation_id,
            trigger_event="leave_substitution_applied",
            staff_payment_due_date=None,
            actual_start_date=payload.actual_start_date,
        )
        with self._connection.cursor() as cursor:
            first_day, last_day = load_effective_service_date_bounds(
                cursor, payload.lifecycle.case_no, scheduling_result.generation_id,
            )
            if first_day is None or (first_day, last_day) != (
                command.actual_start_date, payload.lifecycle.actual_end_date,
            ):
                raise LeaveSubstitutionWorkflowError(TypedError(
                    ErrorCategory.CONFLICT, "leave_substitution_schedule_projection_conflict",
                    "正式排班日期與預覽不一致，請重新讀取班表後再預覽。",
                    context.correlation_id,
                ))
            persist_order_lifecycle_impact(cursor, command)
            try:
                persist_order_lifecycle_projection(cursor, command)
                sync_unpaid_case_due_dates(
                    cursor, payload.lifecycle.case_no, completed=True,
                    projected_root_due=payload.staff_payment_due_date, actor=context.actor.actor_id,
                )
            except RuntimeError as error:
                if str(error) != "order_version_conflict":
                    raise
                raise LeaveSubstitutionWorkflowError(TypedError(
                    ErrorCategory.CONFLICT, "stale_version",
                    "訂單版本已變更，請重新讀取案件後再預覽。",
                    context.correlation_id,
                )) from error


def _domain_impact(candidate):
    if not isinstance(candidate, AssignmentPlanDomainImpact):
        raise TypeError("leave/substitution impact candidate is invalid")
    return candidate


def _orders_payload(impact):
    if not isinstance(impact.payload, OrdersAssignmentImpactPayload):
        raise TypeError("Orders leave/substitution impact payload is invalid")
    return impact.payload
