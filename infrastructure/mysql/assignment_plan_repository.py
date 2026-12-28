"""
File: assignment_plan_repository.py
Description: 排班計畫 MySQL repository，於讀取最新事實時保護退休人員不得新增或重排服務。
"""

from __future__ import annotations

from infrastructure.mysql.scheduling_occupancy_facts import (
    CompletedOccupancyReadConflict,
    _lock_suffix,
    load_occupancy_snapshot,
)

from collections.abc import Mapping
from datetime import date
from dataclasses import replace
import json
from typing import Any

from domains.orders.lifecycle import OrderLifecycleStatus
from domains.scheduling.assignment_plan import (
    AssignmentPlanDomainError,
    AssignmentPlanFacts,
    AssignmentPlanIntent,
    AssignmentPlanSegmentIntent,
    EffectiveAssignmentFact,
    StaffOccupancyFact,
)
from domains.scheduling.commitment_execution import (
    CommitmentExecutionMismatch,
    CommitmentServiceDay,
    ExecutionServiceDay,
    require_exact_commitment_execution,
)
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import CorrelationId, IdempotencyKey
from subsystems.orders.terms_workflow import SchedulingReplacementCommand, TermsWorkflowFacts
from subsystems.scheduling.assignment_plan_workflow import (
    AssignmentPlanApplyEvidence,
    AssignmentPlanApplyRequest,
    AssignmentPlanPersistenceContext,
    AssignmentPlanReceipt,
    AssignmentPlanWorkflowError,
    AssignmentPlanWorkflowFacts,
    AssignmentPlanQuerySnapshot,
    AssignmentPlanQueryAssignment,
    AssignmentPlanQueryResult,
    CommandClaimState,
    StoredAssignmentPlanReceipt,
)

from .order_terms_read_model import (
    load_locked_facts,
    lock_terms_facts_for_apply,
    load_preview_facts,
    preflight_staff_ids,
    select_order,
    select_scheduling_aggregate,
    _select_generation,
    _select_assignments,
    select_current_assignments,
    _select_schedules,
    _service_dates_by_assignment,
    _service_started,
)
from .scheduling_replacement_writer import persist_scheduling_replacement
from .service_date_adjustment_repository import load_first_schedule_dates


_COMMAND_FAMILY = "scheduling_assignment_plan"


def _completed_occupancy_conflict(correlation_id: CorrelationId) -> AssignmentPlanWorkflowError:
    return AssignmentPlanWorkflowError(TypedError(
        ErrorCategory.CONFLICT,
        "stale_preview",
        "同一位月嫂的其他班表正在異動，請重新預覽。",
        correlation_id,
    ))



def _require_schedule_confirmation_gate(
    cursor,
    case_no: str,
    intent: AssignmentPlanIntent,
    *,
    lock: bool = False,
    execution_reader=None,
) -> None:
    _, days = (execution_reader or _current_confirmed_execution)(cursor, case_no, None, lock=lock)
    expected = {(day.staff_id, day.service_date) for day in days}
    actual = {(segment.staff_id, day) for segment in intent.segments for day in segment.official_service_dates}
    if actual != expected or sum(len(s.official_service_dates) for s in intent.segments) != len(expected):
        raise ValueError("service_start_execution_mismatch")


def _matching_schedule_segments(cursor, snapshot_id, intent):
    requested = {
        (
            segment.staff_id,
            segment.assigned_start_date,
            segment.assigned_end_date,
        )
        for segment in intent.segments
    }
    if not requested:
        return None
    cursor.execute(
        "SELECT r.segment_id,p.staff_id,p.assigned_start_date,p.assigned_end_date,r.payload_snapshot,o.actual_start_date "
        "FROM matching_schedule_recipient_snapshots r "
        "JOIN caregiver_matching_plan_segments p ON p.id=r.segment_id "
        "JOIN caregiver_matching_plans plan ON plan.id=p.plan_id JOIN orders o ON o.case_no=plan.case_no "
        "WHERE r.parent_snapshot_id=%s AND r.audience_type='caregiver'",
        (snapshot_id,),
    )
    rows = cursor.fetchall()
    if len(rows) == len(intent.segments) == 1:
        row, target = rows[0], intent.segments[0]
        payload = json.loads(row['payload_snapshot']) if isinstance(row['payload_snapshot'], str) else row['payload_snapshot']
        dates = tuple(date.fromisoformat(value) for week in payload['weeks'] for value in week['service_dates'])
        if dates and row['staff_id'] == target.staff_id and dates == target.official_service_dates and target.assigned_start_date == (row['actual_start_date'] or dates[0]) and target.assigned_end_date == dates[-1]:
            return (row['segment_id'],)
        return None
    segment_by_identity = {
        (row["staff_id"], row["assigned_start_date"], row["assigned_end_date"]): row["segment_id"]
        for row in rows
    }
    if not requested.issubset(segment_by_identity):
        return None
    return tuple(segment_by_identity[identity] for identity in requested)


def _confirmed_schedule_recipients(cursor, snapshot_id, segment_ids):
    placeholders = ",".join("%s" for _ in segment_ids)
    cursor.execute(
        "SELECT COUNT(*) total,"
        "SUM(CASE WHEN latest.confirmation_value IN ('confirmed','manually_confirmed') THEN 1 ELSE 0 END) confirmed "
        "FROM matching_schedule_recipient_snapshots r "
        "LEFT JOIN matching_schedule_confirmation_events latest "
        "ON latest.id=(SELECT e.id FROM matching_schedule_confirmation_events e "
        "WHERE e.recipient_snapshot_id=r.id ORDER BY e.occurred_at_utc DESC,e.id DESC LIMIT 1) "
        "WHERE r.parent_snapshot_id=%s AND (r.audience_type='customer' OR r.segment_id IN ("
        + placeholders
        + "))",
        (snapshot_id, *segment_ids),
    )
    counts = cursor.fetchone() or {}
    expected_count = len(segment_ids) + 1
    return (
        int(counts.get("total") or 0) == expected_count
        and int(counts.get("confirmed") or 0) == expected_count
    )


def _require_retired_staff_assignment_preservation(cursor, source, intent, *, lock):
    staff_ids = tuple(sorted({segment.staff_id for segment in intent.segments}))
    if not staff_ids:
        return
    placeholders = ",".join("%s" for _ in staff_ids)
    cursor.execute(
        "SELECT s.id,s.status,COALESCE(l.lifecycle_state,'active') AS lifecycle_state "
        "FROM staff s LEFT JOIN staff_lifecycle_states l ON l.staff_id=s.id "
        f"WHERE s.id IN ({placeholders})" + _lock_suffix(lock),
        staff_ids,
    )
    states = {int(row["id"]): row for row in cursor.fetchall()}
    existing = _effective_assignments(source)
    for segment in intent.segments:
        state = states.get(segment.staff_id)
        if state is None or state["status"] != "active":
            raise ValueError("staff_lifecycle_state_unsupported")
        if state["lifecycle_state"] != "retired":
            continue
        preserved = any(
            assignment.staff_id == segment.staff_id
            and assignment.assigned_start_date == segment.assigned_start_date
            and assignment.assigned_end_date == segment.assigned_end_date
            and assignment.official_service_dates == segment.official_service_dates
            for assignment in existing
        )
        if not preserved:
            raise ValueError("staff_retired_new_assignment_forbidden")


class MySqlAssignmentPlanRepository:
    def __init__(self, connection: Any, *, office_execution=None, automatic_first_schedule: bool = False) -> None:
        self._connection = connection
        self._office_execution = office_execution
        self._automatic_first_schedule = automatic_first_schedule

    def _require_automatic_source(self, cursor: Any, case_no: str, intent: AssignmentPlanIntent, *, lock: bool,
                                  correlation_id: CorrelationId,
                                  queued_identity: tuple[IdempotencyKey, PreviewFingerprint] | None = None) -> None:
        from infrastructure.mysql.automatic_service_arrangement_repository import require_automatic_first_schedule_intent

        try:
            require_automatic_first_schedule_intent(
                self._connection, cursor, case_no, intent, lock=lock, queued_identity=queued_identity,
            )
        except ValueError as error:
            code = str(error)
            raise AssignmentPlanWorkflowError(TypedError(
                ErrorCategory.CONFLICT if code in {'automatic_first_schedule_source_changed', 'automatic_first_schedule_already_effective'} else ErrorCategory.DOMAIN_BLOCKED,
                code, '無法依原案件資料自動建立首份班表，請核對訂金、人力及服務日期。', correlation_id,
                domain_blockers=(code,),
            )) from error

    def load_for_query(self, case_no: str) -> AssignmentPlanQueryResult:
        # Query reports existing roots; downstream mutation readiness belongs to Preview.
        with self._connection.cursor() as cursor:
            order = select_order(cursor, case_no, lock=False)
            aggregate = select_scheduling_aggregate(cursor, case_no, lock=False)
            generation = _select_generation(cursor, aggregate, lock=False)
            rows = select_current_assignments(cursor, case_no, generation["id"] if generation else None)
            dates = _service_dates_by_assignment(_select_schedules(cursor, generation, lock=False))
            if dates and order.get("status") in {
                OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED, OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
            }:
                rows = tuple(row for row in rows if int(row["id"]) in dates)
            cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s", (case_no,))
            finance = cursor.fetchone()
            cursor.execute("SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s", (case_no,))
            payroll = cursor.fetchone()
        assignments = tuple(AssignmentPlanQueryAssignment(
            assignment_id=int(row["id"]), staff_id=int(row["staff_id"]), sequence=int(row["assignment_sequence"]),
            assigned_start_date=row["assigned_start_date"], assigned_end_date=row["assigned_end_date"],
            official_service_dates=dates.get(int(row["id"]), ()),
        ) for row in rows)
        return AssignmentPlanQueryResult(AssignmentPlanQuerySnapshot(
            case_no=case_no, order_version=int(order["lifecycle_version"]), scheduling_version=int(aggregate["aggregate_version"]),
            scheduling_generation=int(generation["generation_number"]) if generation else 0,
            client_finance_version=int(finance["aggregate_version"]) if finance else None,
            payroll_version=int(payroll["aggregate_version"]) if payroll else None,
            contracted_service_days=int(order["service_days"]),
            service_hours_per_day=float(order["service_hours_per_day"]) if order["service_hours_per_day"] is not None else None,
            service_started=_service_started(order["actual_start_date"], assignments, order["status"]), effective_assignments=assignments,
        ))

    def load_current_assignments(
        self,
        case_no: str,
        *,
        staff_ids: tuple[int, ...] = (),
        for_update: bool = False,
    ) -> AssignmentPlanFacts:
        """Read incumbent facts without creating an Assignment command claim."""

        with self._connection.cursor() as cursor:
            current_staff_ids = preflight_staff_ids(cursor, case_no)
            selected_staff_ids = staff_ids or current_staff_ids
            if not set(current_staff_ids).issubset(selected_staff_ids):
                raise ValueError("assignment_lock_set_expanded")
            source = (
                load_locked_facts(cursor, case_no, selected_staff_ids)
                if for_update
                else load_preview_facts(cursor, case_no)
            )
            occupancy, waiting_lock_ids = load_occupancy_snapshot(
                cursor,
                selected_staff_ids,
                case_no,
                lock=for_update,
            )
        return build_assignment_plan_workflow_facts(
            source, occupancy, waiting_lock_ids
        ).assignment_plan

    def load_for_preview(
        self,
        case_no: str,
        intent: AssignmentPlanIntent,
    ) -> AssignmentPlanWorkflowFacts:
        with self._connection.cursor() as cursor:
            if self._automatic_first_schedule:
                self._require_automatic_source(cursor, case_no, intent, lock=False,
                                               correlation_id=CorrelationId('automatic-first-schedule-preview'))
            else:
                _require_schedule_confirmation_gate(cursor, case_no, intent, execution_reader=self._office_execution)
            source = load_preview_facts(cursor, case_no, office_first_schedule=True) if self._office_execution or self._automatic_first_schedule else load_preview_facts(cursor, case_no)
            _require_retired_staff_assignment_preservation(
                cursor, source, intent, lock=False
            )
            case_staff_ids = preflight_staff_ids(cursor, case_no)
            staff_ids = tuple(
                sorted(
                    set(impacted_staff_ids_from_source(source, intent) + case_staff_ids)
                )
            )
            occupancy, lock_ids = load_occupancy_snapshot(
                cursor,
                staff_ids,
                case_no,
                lock=False,
                actual_start_date=min((day for item in intent.segments for day in item.official_service_dates), default=None),
                include_completed=True,
            )
            facts = self._execution_facts(cursor, source, occupancy, lock_ids, lock=False)
            if self._needs_precontract_commitment(
                has_effective_assignments=bool(facts.assignment_plan.effective_assignments)
            ):
                _require_exact_commitment_days(cursor, case_no, tuple(
                    ExecutionServiceDay(segment.staff_id, service_date)
                    for segment in intent.segments for service_date in segment.official_service_dates
                ), lock_ids, lock=False, execution_reader=self._office_execution,
                    office_preview=self._office_execution is not None)
        return facts

    def preflight_impacted_staff_ids(
        self,
        case_no: str,
        intent: AssignmentPlanIntent,
    ) -> tuple[int, ...]:
        with self._connection.cursor() as cursor:
            current = preflight_staff_ids(cursor, case_no)
        proposed = tuple(segment.staff_id for segment in intent.segments)
        return tuple(sorted(set(current + proposed)))

    # Kept cohesive because Apply must preserve one deterministic lock sequence.
    def load_for_apply(
        self,
        request: AssignmentPlanApplyRequest,
        preflight_staff_ids: tuple[int, ...],
        command_fingerprint: PreviewFingerprint,
    ) -> AssignmentPlanApplyEvidence:
        with self._connection.cursor() as cursor:
            ensure_scheduling_aggregate(cursor, request.case_no)
            # The original claim and receipt commit together under this case's
            # scheduling lock. A replay must not require today's business facts.
            cursor.execute(_RECEIPT_SELECT_SQL, (request.idempotency_key.value,))
            receipt_row = cursor.fetchone()
            if receipt_row is not None and str(receipt_row["case_no"]) == request.case_no:
                claim = _locked_claim(cursor, request.idempotency_key)
                return AssignmentPlanApplyEvidence(
                    None, _claim_state(request, command_fingerprint, claim), _stored_receipt(receipt_row),
                )
            if not self._automatic_first_schedule:
                _require_schedule_confirmation_gate(
                    cursor, request.case_no, request.intent, lock=True, execution_reader=self._office_execution,
                )
            assemble = lock_terms_facts_for_apply(
                cursor,
                request.case_no,
                preflight_staff_ids,
                office_first_schedule=bool(self._office_execution or self._automatic_first_schedule),
            )
            claim_state = _claim_command(cursor, request, command_fingerprint)
            stored_receipt = _locked_receipt(cursor, request.idempotency_key)
            if claim_state is not CommandClaimState.CREATED or stored_receipt is not None:
                return AssignmentPlanApplyEvidence(None, claim_state, stored_receipt)
            source = assemble()
            if self._automatic_first_schedule:
                self._require_automatic_source(cursor, request.case_no, request.intent, lock=True,
                                               correlation_id=request.correlation_id,
                                               queued_identity=(request.idempotency_key, request.preview_fingerprint))
            _require_retired_staff_assignment_preservation(cursor, source, request.intent, lock=True)
            try:
                occupancy, waiting_lock_ids = load_occupancy_snapshot(
                    cursor,
                    preflight_staff_ids,
                    request.case_no,
                    lock=True,
                    actual_start_date=min(
                        (day for item in request.intent.segments for day in item.official_service_dates), default=None,
                    ),
                    include_completed=True,
                )
            except CompletedOccupancyReadConflict as error:
                raise _completed_occupancy_conflict(request.correlation_id) from error
            facts = self._execution_facts(cursor, source, occupancy, waiting_lock_ids, lock=True)
        return AssignmentPlanApplyEvidence(facts, claim_state, None)

    def _execution_facts(
        self, cursor: Any, source: TermsWorkflowFacts, occupancy: tuple[StaffOccupancyFact, ...],
        waiting_lock_ids: tuple[int, ...], *, lock: bool,
    ) -> AssignmentPlanWorkflowFacts:
        facts = build_assignment_plan_workflow_facts(source, occupancy, waiting_lock_ids)
        plan = replace(facts.assignment_plan, explicit_service_start_result=not self._automatic_first_schedule,
                       automatic_first_schedule=self._automatic_first_schedule)
        if self._office_execution is not None or self._automatic_first_schedule:
            assignments = self.load_for_query(plan.case_no).assignment_plan.effective_assignments
            if not self._automatic_first_schedule and any(row.official_service_dates for row in assignments):
                raise ValueError("office_schedule_not_pending_blocked")
            plan = replace(plan, office_schedule=True, effective_assignments=tuple(
                EffectiveAssignmentFact(row.assignment_id, row.staff_id, row.sequence) for row in assignments
            ))
        adjusted_days = ()
        if not any(item.official_service_dates for item in plan.effective_assignments):
            _, adjusted_days = load_first_schedule_dates(cursor, plan.case_no, lock=lock)
        accounting_frozen = False
        if plan.effective_assignments:
            from infrastructure.mysql.accounting_freeze import is_case_accounting_intervened

            accounting_frozen = is_case_accounting_intervened(cursor, plan.case_no, lock=lock)
        return replace(
            facts,
            assignment_plan=plan,
            first_schedule_adjusted_days=adjusted_days,
            accounting_frozen=accounting_frozen,
        )

    def claim_command(
        self,
        request: AssignmentPlanApplyRequest,
        command_fingerprint: PreviewFingerprint,
    ) -> CommandClaimState:
        with self._connection.cursor() as cursor:
            created = _insert_claim(cursor, request, command_fingerprint)
            if created:
                return CommandClaimState.CREATED
            row = _locked_claim(cursor, request.idempotency_key)
        return _claim_state(request, command_fingerprint, row)

    def find_receipt(
        self,
        key: IdempotencyKey,
        *,
        for_update: bool,
    ) -> StoredAssignmentPlanReceipt | None:
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL + suffix, (key.value,))
            row = cursor.fetchone()
        return None if row is None else _stored_receipt(row)

    def _needs_precontract_commitment(self, *, has_effective_assignments: bool) -> bool:
        return not self._automatic_first_schedule and (
            self._office_execution is not None or not has_effective_assignments
        )

    def replace_scheduling_generation(
        self,
        candidate,
        context: AssignmentPlanPersistenceContext,
    ):
        command = SchedulingReplacementCommand(
            candidate=candidate,
            command_family=_COMMAND_FAMILY,
            expected_order_version=context.expected_order_version,
            command_fingerprint=context.command_fingerprint,
            preview_fingerprint=context.preview_fingerprint,
            idempotency_key=context.idempotency_key,
            actor=context.actor,
            reason=context.reason,
            correlation_id=context.correlation_id,
            actual_start_date=min((day for item in candidate.assignments for day in item.service_dates), default=None),
        )
        with self._connection.cursor() as cursor:
            commitment_id = None
            if self._automatic_first_schedule:
                intent = AssignmentPlanIntent(tuple(
                    AssignmentPlanSegmentIntent(assignment.staff_id, assignment.assigned_start_date,
                                                assignment.assigned_end_date, assignment.service_dates)
                    for assignment in candidate.assignments
                ), office_day_allocation=True)
                self._require_automatic_source(cursor, candidate.case_no, intent, lock=True,
                                               correlation_id=context.correlation_id,
                                               queued_identity=(context.idempotency_key, context.preview_fingerprint))
            elif self._needs_precontract_commitment(
                has_effective_assignments=bool(candidate.cancelled_assignment_ids)
            ):
                commitment_id = _require_exact_commitment_execution(
                    cursor, command.candidate, context.waiting_lock_ids, execution_reader=self._office_execution,
                )
            try:
                result = persist_scheduling_replacement(cursor, command)
            except CompletedOccupancyReadConflict as error:
                raise _completed_occupancy_conflict(context.correlation_id) from error
            except AssignmentPlanDomainError as error:
                raise AssignmentPlanWorkflowError(TypedError(
                    ErrorCategory.DOMAIN_BLOCKED,
                    error.issue.value,
                    str(error),
                    context.correlation_id,
                    domain_blockers=(error.issue.value,),
                )) from error
            _convert_waiting_locks(cursor, command, result, context)
            if commitment_id is not None:
                _append_commitment_conversion(
                    cursor, command, result, context, commitment_id, execution_reader=self._office_execution
                )
            return result

    def save_receipt(
        self,
        key: IdempotencyKey,
        stored: StoredAssignmentPlanReceipt,
        scheduling_result: object,
        context: AssignmentPlanPersistenceContext,
    ) -> None:
        values = _receipt_values(key, stored, scheduling_result, context)
        with self._connection.cursor() as cursor:
            cursor.execute(_RECEIPT_INSERT_SQL, values)


def build_assignment_plan_workflow_facts(
    source,
    occupancy,
    waiting_lock_ids,
) -> AssignmentPlanWorkflowFacts:
    return AssignmentPlanWorkflowFacts(
        assignment_plan=_assignment_facts(
            source,
            occupancy,
            waiting_lock_ids,
        ),
        order_terms=source.order.terms,
        client_finance=source.client_finance,
        payroll=source.payroll,
        lifecycle=source.lifecycle,
    )


def ensure_scheduling_aggregate(cursor, case_no: str) -> None:
    cursor.execute(
        "INSERT INTO scheduling_aggregates "
        "(case_no,aggregate_version,generation_counter) "
        "VALUES (%s,0,0) ON DUPLICATE KEY UPDATE case_no=VALUES(case_no)",
        (case_no,),
    )


def _assignment_facts(source, occupancy, waiting_lock_ids) -> AssignmentPlanFacts:
    return AssignmentPlanFacts(
        case_no=source.order.case_no,
        order_version=source.order.version,
        scheduling_version=source.scheduling.aggregate_version,
        scheduling_generation=source.scheduling.generation_number,
        client_finance_version=source.client_finance.account_version,
        payroll_version=source.payroll.payroll_version,
        contracted_service_days=source.order.terms.service_days,
        service_hours_per_day=source.order.terms.service_hours_per_day,
        service_started=source.scheduling.service_started,
        effective_assignments=_effective_assignments(source),
        external_occupancy=occupancy,
        current_waiting_lock_ids=waiting_lock_ids,
        service_time=source.order.terms.service_time,
        service_day_quotas=source.order.terms.service_day_quotas,
    )


def _effective_assignments(source) -> tuple[EffectiveAssignmentFact, ...]:
    result = []
    offset = 0
    for segment in sorted(source.scheduling.segments, key=lambda item: item.sequence):
        end = offset + segment.service_day_count
        service_dates = (
            segment.official_service_dates
            or source.planned_service_dates[offset:end]
        )
        result.append(_effective_assignment(segment, service_dates))
        offset = end
    return tuple(result)


def _effective_assignment(segment, service_dates):
    return EffectiveAssignmentFact(
        assignment_id=segment.assignment_id,
        staff_id=segment.staff_id,
        sequence=segment.sequence,
        assigned_start_date=None if segment.date_adjusted and not service_dates else segment.assigned_start_date,
        assigned_end_date=None if segment.date_adjusted and not service_dates else segment.assigned_end_date,
        official_service_dates=service_dates,
        service_hours_overrides=segment.service_hours_overrides,
    )


def impacted_staff_ids_from_source(source, intent) -> tuple[int, ...]:
    current = tuple(item.staff_id for item in source.scheduling.segments)
    proposed = tuple(item.staff_id for item in intent.segments)
    return tuple(sorted(set(current + proposed)))


def _convert_waiting_locks(cursor, command, result, context) -> None:
    for lock_id in context.waiting_lock_ids:
        _convert_waiting_lock_days(cursor, lock_id, command)
        _convert_waiting_lock_header(cursor, lock_id, command)
        _append_waiting_lock_conversion(cursor, lock_id, command, result)


def _require_exact_commitment_execution(cursor, candidate, lock_ids, *, execution_reader=None) -> int:
    days = tuple(
        ExecutionServiceDay(assignment.staff_id, service_date)
        for assignment in candidate.assignments for service_date in assignment.service_dates
    )
    return _require_exact_commitment_days(cursor, candidate.case_no, days, lock_ids, lock=True, execution_reader=execution_reader)


def _require_exact_commitment_days(cursor, case_no, execution_days, lock_ids, *, lock,
                                   execution_reader=None, office_preview=False) -> int:
    suffix = ' FOR UPDATE' if lock else ''
    cursor.execute(
        "SELECT commitment.id,commitment.matching_plan_id,event.id AS terminal_event_id "
        "FROM precontract_service_commitments commitment "
        "LEFT JOIN precontract_service_commitment_events event "
        "ON event.commitment_id=commitment.id "
        "WHERE commitment.case_no=%s" + suffix,
        (case_no,),
    )
    commitment = cursor.fetchone()
    if commitment is None or commitment["terminal_event_id"] is not None:
        raise CommitmentExecutionMismatch("commitment_not_effective")
    commitment_id = int(commitment["id"])
    cursor.execute(
        "SELECT staff_id,service_date FROM precontract_service_commitment_days "
        "WHERE commitment_id=%s ORDER BY staff_id,service_date" + suffix,
        (commitment_id,),
    )
    commitment_days = tuple(
        CommitmentServiceDay(int(row["staff_id"]), row["service_date"])
        for row in cursor.fetchall()
    )
    lock_plan_ids = _locked_waiting_lock_plan_ids(cursor, lock_ids, lock=lock)
    proof, confirmed_days = (execution_reader or _current_confirmed_execution)(
        cursor, case_no, int(commitment["matching_plan_id"]), lock=lock
    )
    verification = (
        int(commitment["matching_plan_id"]),
        lock_plan_ids,
        commitment_days,
        execution_days,
    )
    options = dict(
        confirmed_days=confirmed_days,
        authorized_substitutions=tuple(proof["substitutions"].items()),
        service_start_plan_id=int(commitment["matching_plan_id"]),
    )
    office_reallocation = bool(proof.get("office_reallocation_reason"))
    try:
        require_exact_commitment_execution(*verification, **options, office_reallocation=office_reallocation)
    except CommitmentExecutionMismatch:
        if not (office_preview or proof.get("office_command_key")) or office_reallocation:
            raise
        require_exact_commitment_execution(*verification, **options, office_reallocation=True)
    return commitment_id


def _current_confirmed_execution(cursor, case_no, plan_id, *, lock):
    from infrastructure.mysql.service_start_arrangement import current_service_start_execution
    return current_service_start_execution(cursor, case_no, plan_id, lock=lock)


def _locked_waiting_lock_plan_ids(cursor, lock_ids, *, lock=True) -> tuple[int, ...]:
    if not lock_ids:
        return ()
    placeholders = ",".join("%s" for _ in lock_ids)
    cursor.execute(
        "SELECT plan_id FROM caregiver_availability_locks "
        f"WHERE id IN ({placeholders}) AND status='active' AND is_active=1 "
        "ORDER BY id" + (' FOR UPDATE' if lock else ''),
        lock_ids,
    )
    return tuple(int(row["plan_id"]) for row in cursor.fetchall())


def _append_commitment_conversion(cursor, command, result, context, commitment_id, *, execution_reader=None) -> None:
    assignment_ids = tuple(
        sorted(result.assignment_resolution.assignment_id_by_candidate_key.values())
    )
    payload = {
        "assignment_ids": assignment_ids,
        "case_no": command.candidate.case_no,
        "generation_id": result.generation_id,
        "preview_fingerprint": context.preview_fingerprint.value,
    }
    cursor.execute("SELECT matching_plan_id FROM precontract_service_commitments WHERE id=%s", (commitment_id,))
    plan = cursor.fetchone()
    snapshot, _ = (execution_reader or _current_confirmed_execution)(cursor, command.candidate.case_no, plan["matching_plan_id"], lock=True)
    if execution_reader is not None:
        payload["confirmation_source"] = "office"
        payload["office_command_key"] = snapshot["office_command_key"]
        payload["office_command_fingerprint"] = snapshot["office_command_fingerprint"]
        if snapshot.get("office_reallocation_reason"):
            payload["office_reallocation_reason"] = snapshot["office_reallocation_reason"]
    payload["service_start_response_ids"] = snapshot["service_start_response_ids"]
    payload["confirmed_service_date_version_id"] = snapshot["confirmed_version_id"]
    cursor.execute(
        "INSERT INTO precontract_service_commitment_events "
        "(commitment_id,event_type,event_key,actor,payload) "
        "VALUES (%s,'converted',%s,%s,%s)",
        (
            commitment_id,
            f"commitment-converted:{context.command_fingerprint.value}",
            command.actor.actor_id,
            _canonical_json(payload),
        ),
    )


def _convert_waiting_lock_days(cursor, lock_id, command) -> None:
    cursor.execute(
        "UPDATE caregiver_availability_lock_days "
        "SET active_marker=NULL,released_by=%s,released_at=CURRENT_TIMESTAMP "
        "WHERE lock_id=%s AND active_marker=1",
        (command.actor.actor_id, lock_id),
    )
    if cursor.rowcount < 1:
        raise RuntimeError("waiting_lock_state_conflict")


def _convert_waiting_lock_header(cursor, lock_id, command) -> None:
    cursor.execute(
        "UPDATE caregiver_availability_locks "
        "SET status='converted',is_active=NULL,released_by=%s,"
        "released_at=CURRENT_TIMESTAMP "
        "WHERE id=%s AND status='active' AND is_active=1",
        (command.actor.actor_id, lock_id),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("waiting_lock_state_conflict")


def _append_waiting_lock_conversion(cursor, lock_id, command, result) -> None:
    payload = {
        "case_no": command.candidate.case_no,
        "generation_id": result.generation_id,
        "assignment_ids": tuple(
            sorted(result.assignment_resolution.assignment_id_by_candidate_key.values())
        ),
    }
    cursor.execute(
        "INSERT INTO caregiver_availability_lock_events "
        "(lock_id,event_type,event_key,actor,reason,payload) "
        "VALUES (%s,'lock_converted',%s,%s,%s,%s)",
        (
            lock_id,
            _waiting_lock_event_key(lock_id, command.command_fingerprint.value),
            command.actor.actor_id,
            command.reason,
            _canonical_json(payload),
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("waiting_lock_event_insert_failed")


def _waiting_lock_event_key(lock_id: int, fingerprint: str) -> str:
    return f"assignment-plan:{lock_id}:{fingerprint[:48]}"


def _insert_claim(cursor, request, fingerprint) -> bool:
    cursor.execute(
        "INSERT IGNORE INTO application_command_claims "
        "(idempotency_key,command_family,aggregate_identity,"
        "command_fingerprint,correlation_id) VALUES (%s,%s,%s,%s,%s)",
        (
            request.idempotency_key.value,
            _COMMAND_FAMILY,
            request.case_no,
            fingerprint.value,
            request.correlation_id.value,
        ),
    )
    return cursor.rowcount == 1


def _claim_command(cursor, request, fingerprint):
    if _insert_claim(cursor, request, fingerprint):
        return CommandClaimState.CREATED
    row = _locked_claim(cursor, request.idempotency_key)
    return _claim_state(request, fingerprint, row)


def _locked_receipt(cursor, key):
    cursor.execute(_RECEIPT_SELECT_SQL + " FOR UPDATE", (key.value,))
    row = cursor.fetchone()
    return None if row is None else _stored_receipt(row)


def _locked_claim(cursor, key):
    cursor.execute(
        "SELECT command_family,aggregate_identity,command_fingerprint "
        "FROM application_command_claims WHERE idempotency_key=%s FOR UPDATE",
        (key.value,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise RuntimeError("idempotency_claim_missing")
    return row


def _claim_state(request, fingerprint, row) -> CommandClaimState:
    matches = (
        str(row["command_family"]) == _COMMAND_FAMILY
        and str(row["aggregate_identity"]) == request.case_no
        and str(row["command_fingerprint"]) == fingerprint.value
    )
    return CommandClaimState.MATCHED if matches else CommandClaimState.MISMATCH


def _stored_receipt(row) -> StoredAssignmentPlanReceipt:
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER

    frozen = (
        int(row["expected_client_finance_version"]) == int(row["resulting_client_finance_version"])
        and int(row["expected_payroll_version"]) == int(row["resulting_payroll_version"])
    )
    return StoredAssignmentPlanReceipt(
        PreviewFingerprint(str(row["command_fingerprint"])),
        AssignmentPlanReceipt(
            case_no=str(row["case_no"]),
            order_version=int(row["resulting_order_version"]),
            scheduling_generation=int(row["resulting_generation_number"]),
            scheduling_version=int(row["resulting_scheduling_version"]),
            client_finance_version=int(
                row["resulting_client_finance_version"]
            ),
            payroll_version=int(row["resulting_payroll_version"]),
            cancelled_assignment_ids=tuple(
                int(value)
                for value in _json_value(row["cancelled_assignment_ids"])
            ),
            created_assignment_keys=tuple(
                str(value)
                for value in _json_value(row["created_assignment_keys"])
            ),
            preview_fingerprint=PreviewFingerprint(
                str(row["preview_fingerprint"])
            ),
            accounting_freeze_reminder=ACCOUNTING_FREEZE_REMINDER if frozen else None,
        ),
    )


def _receipt_values(key, stored, scheduling_result, context):
    receipt = stored.receipt
    expected_client = (
        context.expected_client_finance_version
        if getattr(context, "expected_client_finance_version", None) is not None
        else max(0, receipt.client_finance_version - 1)
    )
    expected_payroll = (
        context.expected_payroll_version
        if getattr(context, "expected_payroll_version", None) is not None
        else max(0, receipt.payroll_version - 1)
    )
    return (
        key.value,
        stored.command_fingerprint.value,
        receipt.preview_fingerprint.value,
        receipt.case_no,
        receipt.order_version - 1,
        receipt.order_version,
        receipt.scheduling_version - 1,
        receipt.scheduling_version,
        receipt.scheduling_generation,
        expected_client,
        receipt.client_finance_version,
        expected_payroll,
        receipt.payroll_version,
        scheduling_result.scheduling_receipt_id,
        _canonical_json(receipt.cancelled_assignment_ids),
        _canonical_json(receipt.created_assignment_keys),
        context.correlation_id.value,
    )


def _json_value(value):
    if isinstance(value, str):
        return json.loads(value)
    return value


def _canonical_json(value) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
    )


_RECEIPT_SELECT_SQL = (
    "SELECT command_fingerprint,preview_fingerprint,case_no,"
    "resulting_order_version,resulting_scheduling_version,"
    "resulting_generation_number,expected_client_finance_version,"
    "resulting_client_finance_version,expected_payroll_version,"
    "resulting_payroll_version,cancelled_assignment_ids,"
    "created_assignment_keys FROM assignment_plan_apply_receipts "
    "WHERE idempotency_key=%s"
)

_RECEIPT_INSERT_SQL = (
    "INSERT INTO assignment_plan_apply_receipts "
    "(idempotency_key,command_fingerprint,preview_fingerprint,case_no,"
    "expected_order_version,resulting_order_version,"
    "expected_scheduling_version,resulting_scheduling_version,"
    "resulting_generation_number,expected_client_finance_version,"
    "resulting_client_finance_version,expected_payroll_version,"
    "resulting_payroll_version,scheduling_receipt_id,"
    "cancelled_assignment_ids,created_assignment_keys,correlation_id) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)


# Existing repository tests import these names; keep aliases during the public-helper migration.
_ensure_scheduling_aggregate = ensure_scheduling_aggregate
_occupancy_snapshot = load_occupancy_snapshot
