"""MySQL persistence adapter for the Actual Start outer transaction."""

from __future__ import annotations

from domains.scheduling.assignment_plan import (
    ShiftOccupancyConflict,
    collect_shift_conflicts,
)
from infrastructure.mysql.scheduling_occupancy_facts import load_case_service_time, load_occupancy_snapshot

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
import json
from typing import Any

from pymysql.err import IntegrityError

from domains.orders.actual_start import (
    ActualStartAssignmentFacts,
    ActualStartCandidateKind,
    ActualStartReconfirmationAction,
    ActualStartReconfirmationFacts,
    ActualStartReconfirmationState,
    calculate_progressive_segment_service_dates,
    calculate_service_dates,
    date_bound_manual_overrides,
)
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.orders.service_date_confirmation import ConfirmedServiceDateCandidate
from domains.scheduling.generation import SchedulingGenerationCandidate
from shared_kernel.errors import ErrorCategory, TypedError
from subsystems.orders.order_lifecycle_command_envelope import (
    lock_order_lifecycle_command_envelope,
)
from subsystems.orders.order_lifecycle_control_commands import (
    ActualStartReconfirmationConfirmedCommand,
    apply_order_lifecycle_control_command,
)
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, IdempotencyKey
from subsystems.orders.actual_start_workflow import (
    actual_start_reset_nominal_hours,
    ActualStartApplyRequest,
    ActualStartDateOnlyPersistenceCommand,
    ActualStartPersistenceCommand,
    ActualStartPreview,
    ActualStartQueryFacts,
    ActualStartReceiptPersistenceCommand,
    ActualStartRescheduleReceipt,
    ActualStartScheduleConflict,
    ActualStartServiceDateAdjustmentReset,
    ActualStartWorkflowError,
    ActualStartWorkflowContext,
    ConfirmActualStartReconfirmationCommand,
)
from subsystems.orders.terms_workflow import (
    CommandClaimState,
    LifecycleImpactPersistenceCommand,
    OrderTermsReceipt,
    SchedulingReplacementCommand,
    SchedulingReplacementResult,
    StoredTermsReceipt,
)

from .order_lifecycle_impact_writer import persist_order_lifecycle_impact
from .order_terms_read_model import (
    load_actual_start_locked_facts,
    load_actual_start_preview_facts,
    preflight_staff_ids,
)
from .scheduling_replacement_writer import (
    is_unoccurred_future_defer,
    persist_scheduling_replacement,
)
from shared_kernel.clock import SystemBusinessClock
from .scheduling_holiday_query import MySqlSchedulingHolidayQuery
from .matching_schedule_confirmation_repository import MySqlMatchingScheduleConfirmationRepository
from .service_date_adjustment_repository import (
    load_first_schedule_dates,
    load_unadjusted_service_dates,
)
from .service_date_confirmation_repository import MySqlServiceDateConfirmationRepository
from .historical_actual_start_date_planner import _canonical_service_mode
from .payroll_terms_writer import (
    load_actual_start_source_rate_snapshots,
    persist_actual_start_rate_snapshot_carry,
    persist_scheduling_assignment_rate_snapshots,
)

_COMMAND_FAMILY = "orders_actual_start"


class MySqlOrderActualStartRepository:
    def __init__(self, connection: Any, *, office_first_schedule: bool = False) -> None:
        self._connection = connection
        self._office_first_schedule = office_first_schedule

    def load_actual_start_query(
        self,
        case_no: str,
        *,
        for_update: bool,
    ) -> ActualStartQueryFacts:
        with self._connection.cursor() as cursor:
            order = _select_actual_start_order(cursor, case_no, for_update)
            # The Orders row is the date-only mutex. Formal-assignment writers
            # also lock it before reading their fresh facts, so taking a
            # Scheduling lock here would invert their canonical lock order.
            scheduling = _select_actual_start_scheduling(cursor, case_no, False)
            generation, has_assignments = _actual_start_generation_facts(
                cursor,
                case_no,
                scheduling,
                False,
            )
            if has_assignments and self._office_first_schedule:
                cursor.execute(
                    "SELECT 1 FROM staff_schedule WHERE case_no=%s AND generation_id=%s "
                    "AND effective_marker=1 AND is_work_day=1 LIMIT 1",
                    (case_no, scheduling["effective_generation_id"]),
                )
                has_assignments = cursor.fetchone() is not None
            client_finance_version = _optional_owner_version(
                cursor,
                "client_finance_accounts",
                case_no,
            )
            payroll_version = _optional_owner_version(
                cursor,
                "payroll_case_accounts",
                case_no,
            )
            historical_restarted = _historical_precision_restarted(
                cursor,
                case_no,
            )
        return ActualStartQueryFacts(
            case_no=str(order["case_no"]),
            current_actual_start_date=order["actual_start_date"],
            planned_start_date=order["start_date"],
            service_data_locked=bool(order["service_data_locked"]),
            order_version=int(order["lifecycle_version"]),
            scheduling_version=(
                int(scheduling["aggregate_version"])
                if scheduling is not None
                else None
            ),
            scheduling_generation=generation,
            client_finance_version=client_finance_version,
            payroll_version=payroll_version,
            has_formal_assignments=has_assignments,
            historical_precision_restarted=historical_restarted,
            has_confirmed_date_adjustments=bool(order.get("has_confirmed_date_adjustments")),
        )

    def save_actual_start_date_only(
        self,
        command: ActualStartDateOnlyPersistenceCommand,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _DATE_ONLY_ORDER_UPDATE_SQL,
                (
                    command.actual_start_date,
                    command.resulting_order_version,
                    command.case_no,
                    command.expected_order_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ActualStartWorkflowError(TypedError(
                    ErrorCategory.CONFLICT,
                    "order_version_conflict",
                    "The Orders root changed while saving Actual Start.",
                    command.correlation_id,
                ))

    def load_for_preview(self, case_no: str) -> ActualStartWorkflowContext:
        from infrastructure.mysql.accounting_freeze import is_case_accounting_intervened

        with self._connection.cursor() as cursor:
            shared_facts = load_actual_start_preview_facts(cursor, case_no)
            if shared_facts.scheduling.segments and is_case_accounting_intervened(cursor, case_no, lock=False):
                shared_facts = replace(shared_facts, accounting_frozen=True)
            reconfirmation = _load_reconfirmation_facts(
                cursor,
                case_no,
                lock=False,
            )
        return ActualStartWorkflowContext(shared_facts, reconfirmation)

    def preflight_impacted_staff_ids(
        self, case_no: str, extra_staff_ids: tuple[int, ...] = (),
    ) -> tuple[int, ...]:
        with self._connection.cursor() as cursor:
            base_ids = preflight_staff_ids(cursor, case_no)
        return tuple(sorted(set(base_ids) | set(extra_staff_ids)))

    def load_for_apply(
        self,
        case_no: str,
        preflight_staff_ids: tuple[int, ...],
    ) -> ActualStartWorkflowContext:
        from infrastructure.mysql.accounting_freeze import is_case_accounting_intervened

        with self._connection.cursor() as cursor:
            shared_facts = load_actual_start_locked_facts(
                cursor,
                case_no,
                preflight_staff_ids,
            )
            if shared_facts.scheduling.segments and is_case_accounting_intervened(cursor, case_no, lock=True):
                shared_facts = replace(shared_facts, accounting_frozen=True)
            reconfirmation = _load_reconfirmation_facts(
                cursor,
                case_no,
                lock=True,
            )
        return ActualStartWorkflowContext(shared_facts, reconfirmation)

    def load_date_only_adjustment_reset(
        self, facts: ActualStartQueryFacts, new_date: date, *, lock: bool,
    ) -> ActualStartServiceDateAdjustmentReset:
        suffix = " FOR UPDATE" if lock else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,o.pricing_override_event_id,o.service_days,o.service_hours_per_day,c.service_type,v.version "
                "FROM orders o JOIN clients c ON c.id=o.client_id "
                "JOIN confirmed_service_date_versions v ON v.case_no=o.case_no AND v.is_current=1 "
                "WHERE o.case_no=%s" + suffix,
                (facts.case_no,),
            )
            row = cursor.fetchone()
            if row is None:
                raise ValueError("actual_start_adjustment_reset_basis_invalid")
            original, _ = load_first_schedule_dates(cursor, facts.case_no, lock=lock)
            from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans
            quotas = tuple(plan.quota for plan in load_case_ordered_service_plans(cursor, row, lock=lock))
        total_days = int(row["service_days"])
        if total_days <= 0 or len(original) != total_days or any(day.hours_override is not None for day in original):
            raise ValueError("actual_start_adjustment_reset_basis_invalid")
        service_mode = _canonical_service_mode(row["service_type"])
        if service_mode not in {"休周六", "休周日", "週休2日", "連續服務"}:
            raise ValueError("actual_start_attendance_rules_missing")
        horizon = new_date + timedelta(days=total_days * 4 + 30)
        holidays = MySqlSchedulingHolidayQuery(self._connection).query(new_date, horizon, lock=lock)
        dates = calculate_service_dates(
            new_date, total_days, service_mode, tuple(item.holiday_date for item in holidays.holidays),
        )
        if dates[-1] > horizon:
            raise ValueError("actual_start_calendar_horizon_exceeded")
        return ActualStartServiceDateAdjustmentReset(
            dates, float(row["service_hours_per_day"]), int(row["version"]),
            tuple(day.staff_id for day in original),
            nominal_daily_hours=actual_start_reset_nominal_hours(quotas, dates),
        )

    def load_formal_adjustment_reset_basis(
        self, case_no: str, assignments: tuple[ActualStartAssignmentFacts, ...],
        *, lock: bool,
    ) -> tuple[tuple[ActualStartAssignmentFacts, ...], int | None]:
        suffix = " FOR UPDATE" if lock else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.service_days,a.effective_generation_id,v.version AS confirmed_version "
                "FROM orders o JOIN scheduling_aggregates a ON a.case_no=o.case_no "
                "LEFT JOIN confirmed_service_date_versions v ON v.case_no=o.case_no AND v.is_current=1 "
                "WHERE o.case_no=%s" + suffix,
                (case_no,),
            )
            row = cursor.fetchone()
            if row is None or row["effective_generation_id"] is None:
                raise ValueError("actual_start_adjustment_reset_basis_invalid")
            total_days = int(row["service_days"])
            source = load_unadjusted_service_dates(
                cursor, int(row["effective_generation_id"]),
                tuple(item.assignment_id for item in assignments), total_days, lock=lock,
            )
        dates_by_assignment: dict[int, list[date]] = {item.assignment_id: [] for item in assignments}
        if total_days <= 0 or len(source) != total_days or len({day["work_date"] for day in source}) != total_days:
            raise ValueError("actual_start_adjustment_reset_basis_invalid")
        for day in source:
            dates_by_assignment[int(day["assignment_id"])].append(day["work_date"])
        normal: list[ActualStartAssignmentFacts] = []
        for assignment in assignments:
            dates = tuple(dates_by_assignment[assignment.assignment_id])
            if not dates:
                raise ValueError("actual_start_adjustment_reset_basis_invalid")
            normal.append(replace(
                assignment,
                assigned_start_date=min(assignment.assigned_start_date, dates[0]),
                assigned_end_date=max(assignment.assigned_end_date, dates[-1]),
                service_dates=dates,
                service_hours_overrides=(),
                date_adjusted=True,
            ))
        confirmed_version = row["confirmed_version"]
        return tuple(normal), int(confirmed_version) if confirmed_version is not None else None

    def save_confirmed_adjustment_reset(
        self,
        case_no: str,
        reset: ActualStartServiceDateAdjustmentReset,
        *,
        order_version: int,
        scheduling_version: int,
        key: IdempotencyKey,
        actor: ActorContext,
        command_fingerprint: PreviewFingerprint,
    ) -> ActualStartServiceDateAdjustmentReset:
        candidate = ConfirmedServiceDateCandidate(
            case_no, order_version, scheduling_version, reset.service_dates,
            len(reset.service_dates), reset.confirmed_version,
        )
        confirmation_key = fingerprint_payload({
            "purpose": "actual_start_adjustment_reset",
            "idempotency_key": key.value,
        }).value
        try:
            receipt = MySqlServiceDateConfirmationRepository(self._connection).save(
                candidate, actor=actor.actor_id, reason="變更開始日並取消合併／分裂",
                idempotency_key=confirmation_key, command_fingerprint=command_fingerprint.value,
                staff_ids=reset.staff_ids,
            )
        except IntegrityError as error:
            if (_mysql_error_code(error) == 1062
                    and "uq_confirmed_service_date_receipt_key" in str(error)):
                raise ValueError("actual_start_adjustment_reset_idempotency_mismatch") from error
            raise
        MySqlMatchingScheduleConfirmationRepository(self._connection).invalidate_current_snapshot(case_no)
        return replace(reset, confirmed_version=receipt.confirmed_version)

    def calculate_progressive_service_dates(
        self,
        case_no: str,
        new_date: date,
        assignments: tuple[ActualStartAssignmentFacts, ...],
        *,
        lock: bool,
        reset_service_date_adjustments: bool = False,
        business_today: date | None = None,
        selected_service_dates: tuple[date, ...] | None = None,
    ) -> tuple[tuple[date, ...], str]:
        total_days = sum(len(item.service_dates) for item in assignments)
        if total_days <= 0:
            raise ValueError("scheduling_assignments_required")
        latest_supported_day = date.max - timedelta(days=7)
        horizon_days = total_days * 4 + 30
        available_days = (latest_supported_day - new_date).days
        if available_days < 0 or (selected_service_dates is None and horizon_days > available_days):
            raise ValueError("actual_start_calendar_horizon_exceeded")
        horizon_end = new_date + timedelta(days=min(horizon_days, available_days))
        if selected_service_dates is not None:
            if selected_service_dates[-1] > horizon_end:
                raise ValueError("actual_start_calendar_horizon_exceeded")
            horizon_end = selected_service_dates[-1]
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.service_type FROM orders o JOIN clients c ON c.id=o.client_id "
                "WHERE o.case_no=%s" + (" FOR UPDATE" if lock else ""),
                (case_no,),
            )
            row = cursor.fetchone()
            if (
                not isinstance(row, Mapping)
                or not isinstance(row.get("service_type"), str)
            ):
                raise ValueError("actual_start_attendance_rules_missing")
            service_mode = _canonical_service_mode(row["service_type"])
            if service_mode not in {"休周六", "休周日", "週休2日", "連續服務"}:
                raise ValueError("actual_start_attendance_rules_missing")
        holidays = MySqlSchedulingHolidayQuery(self._connection).query(
            new_date, horizon_end, lock=lock,
        )
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT id,version,service_day_count,service_date_fingerprint "
                "FROM confirmed_service_date_versions "
                "WHERE case_no=%s AND is_current=1" + (" FOR UPDATE" if lock else ""),
                (case_no,),
            )
            confirmed = cursor.fetchone()
            if confirmed is not None:
                cursor.execute(
                    "SELECT service_date FROM confirmed_service_date_days "
                    "WHERE confirmed_version_id=%s ORDER BY ordinal"
                    + (" FOR UPDATE" if lock else ""),
                    (confirmed["id"],),
                )
                confirmed_dates = tuple(row["service_date"] for row in cursor.fetchall())
                if (
                    len(confirmed_dates) != int(confirmed["service_day_count"])
                    or confirmed_dates != tuple(sorted(set(confirmed_dates)))
                ):
                    raise ValueError("actual_start_confirmed_dates_invalid")
            else:
                confirmed_dates = ()
            cursor.execute(
                "SELECT d.id,d.outcome_id,d.staff_id,d.occupancy_date,"
                "o.resolution_type,o.resulting_staff_id,o.resulting_service_date "
                "FROM scheduling_aggregates g "
                "JOIN scheduling_leave_occupancy_days d "
                "ON d.generation_id=g.effective_generation_id "
                "JOIN scheduling_leave_substitution_outcomes o ON o.id=d.outcome_id "
                "JOIN scheduling_leave_substitution_batches b ON b.batch_key=d.batch_key "
                "WHERE g.case_no=%s AND b.case_no=g.case_no AND d.active_marker=1 "
                "ORDER BY d.id" + (" FOR UPDATE" if lock else ""),
                (case_no,),
            )
            active_leave_rows = tuple(cursor.fetchall())
            confirmed_override_dates = confirmed_dates
            if not reset_service_date_adjustments and selected_service_dates is None:
                cursor.execute(
                    "SELECT 1 AS actual_start_generation FROM scheduling_aggregates g "
                    "JOIN scheduling_command_receipts s ON s.case_no=g.case_no "
                    "AND s.resulting_generation_id=g.effective_generation_id "
                    "WHERE g.case_no=%s AND s.command_family='orders_actual_start_rebuild' "
                    "LIMIT 1" + (" FOR UPDATE" if lock else ""),
                    (case_no,),
                )
                generation = cursor.fetchone()
                if generation and generation.get("actual_start_generation"):
                    confirmed_override_dates = tuple(sorted({
                        day for assignment in assignments for day in assignment.service_dates
                    }))
        unavailable_staff_dates = tuple(sorted({
            (int(row["staff_id"]), row["occupancy_date"])
            for row in active_leave_rows
        }))
        manual_work_staff_dates, manual_rest_staff_dates = ((), ()) if reset_service_date_adjustments or selected_service_dates is not None else date_bound_manual_overrides(
            assignments,
            service_mode,
            tuple(item.holiday_date for item in holidays.holidays),
            confirmed_override_dates,
            new_date,
            horizon_end,
        )
        dates = selected_service_dates if selected_service_dates is not None else calculate_progressive_segment_service_dates(
            new_date,
            assignments,
            service_mode,
            tuple(item.holiday_date for item in holidays.holidays),
            unavailable_staff_dates,
            manual_work_staff_dates,
            manual_rest_staff_dates,
        )
        today = business_today or SystemBusinessClock().today()
        result_staff_dates = set()
        staff_windows: dict[int, list[tuple[date, ...]]] = {}
        offset = 0
        for assignment in assignments:
            count = len(assignment.service_dates)
            assignment_dates = dates[offset:offset + count]
            result_staff_dates.update(
                (assignment.staff_id, day) for day in assignment_dates
            )
            if assignment_dates:
                staff_windows.setdefault(assignment.staff_id, []).append(assignment_dates)
            offset += count
        for row in active_leave_rows:
            staff_id = int(row["staff_id"])
            occupancy_date = row["occupancy_date"]
            if is_unoccurred_future_defer(row, today):
                in_window = any(
                    window[0] <= occupancy_date <= window[-1]
                    for window in staff_windows.get(staff_id, ())
                )
                if in_window and (staff_id, occupancy_date) in result_staff_dates:
                    raise ValueError("actual_start_leave_outcome_conflict")
                continue
            if (int(row["resulting_staff_id"]), row["resulting_service_date"]) not in result_staff_dates:
                raise ValueError("actual_start_leave_outcome_conflict")
        if dates[-1] > horizon_end:
            raise ValueError("actual_start_calendar_horizon_exceeded")
        calculation_version = fingerprint_payload({
            "service_mode": service_mode,
            "holiday_version": holidays.holiday_version,
            "confirmed_service_date_version": (
                None if confirmed is None else int(confirmed["version"])
            ),
            "confirmed_service_date_fingerprint": (
                None if confirmed is None else str(confirmed["service_date_fingerprint"])
            ),
            "confirmed_service_dates": [day.isoformat() for day in confirmed_dates],
            "manual_work_staff_dates": [
                (staff_id, day.isoformat()) for staff_id, day in manual_work_staff_dates
            ],
            "manual_rest_staff_dates": [
                (staff_id, day.isoformat()) for staff_id, day in manual_rest_staff_dates
            ],
            "active_leave_outcomes": [
                {
                    "occupancy_id": int(row["id"]),
                    "outcome_id": int(row["outcome_id"]),
                    "staff_id": int(row["staff_id"]),
                    "occupancy_date": row["occupancy_date"].isoformat(),
                    "resolution_type": row["resolution_type"],
                    "resulting_staff_id": int(row["resulting_staff_id"]),
                    "resulting_service_date": row["resulting_service_date"].isoformat(),
                }
                for row in active_leave_rows
            ],
            "horizon_start": new_date.isoformat(),
            "horizon_end": horizon_end.isoformat(),
        }).value
        return dates, calculation_version

    def validate_replacement_rate_snapshots(
        self, assignments: tuple, *, lock: bool,
    ) -> None:
        case_no = None
        if assignments and isinstance(getattr(assignments[0], "candidate_key", None), str):
            raw_key = assignments[0].candidate_key
            if ":g" in raw_key:
                case_no = raw_key.split(":g", 1)[0]
        with self._connection.cursor() as cursor:
            load_actual_start_source_rate_snapshots(
                cursor, assignments, lock=lock, case_no=case_no,
            )

    def collect_replacement_conflicts(
        self,
        candidate: SchedulingGenerationCandidate,
        *,
        actual_start_date: date,
        lock: bool,
    ) -> tuple[ActualStartScheduleConflict, ...]:
        staff_ids = tuple(sorted({item.staff_id for item in candidate.assignments}))
        if not staff_ids:
            return ()
        with self._connection.cursor() as cursor:
            placeholders = ",".join("%s" for _ in staff_ids)
            cursor.execute(
                "SELECT s.id,s.name,s.status,COALESCE(l.lifecycle_state,'active') AS lifecycle_state "
                "FROM staff s LEFT JOIN staff_lifecycle_states l ON l.staff_id=s.id "
                f"WHERE s.id IN ({placeholders}) ORDER BY s.id"
                + (" FOR UPDATE" if lock else ""),
                staff_ids,
            )
            rows = tuple(cursor.fetchall())
            staff_by_id = {int(row["id"]): row for row in rows}
            conflicts: list[ActualStartScheduleConflict] = []
            eligible_ids: list[int] = []
            for staff_id in staff_ids:
                row = staff_by_id.get(staff_id)
                if (
                    row is None
                    or row["status"] != "active"
                    or row["lifecycle_state"] == "retired"
                ):
                    staff_name = (
                        str(row["name"]).strip()
                        if row is not None and row.get("name")
                        else None
                    )
                    for assignment in candidate.assignments:
                        if assignment.staff_id != staff_id:
                            continue
                        for day in assignment.service_dates:
                            conflicts.append(
                                ActualStartScheduleConflict(
                                    date=day,
                                    staff_id=staff_id,
                                    staff_name=staff_name,
                                    conflict_type="staff_ineligible",
                                    conflict_case_no=None,
                                    message="月嫂目前狀態不可排班",
                                )
                            )
                else:
                    eligible_ids.append(staff_id)
            if eligible_ids:
                eligible_tuple = tuple(eligible_ids)
                occupied, _ = load_occupancy_snapshot(
                    cursor,
                    eligible_tuple,
                    candidate.case_no,
                    lock=lock,
                    actual_start_date=actual_start_date,
                )
                service_time = load_case_service_time(
                    cursor, candidate.case_no, lock=lock
                )
                eligible_assignments = tuple(
                    item for item in candidate.assignments if item.staff_id in eligible_tuple
                )
                for detail in collect_shift_conflicts(
                    candidate.case_no, service_time, eligible_assignments, occupied
                ):
                    row = staff_by_id.get(detail.staff_id)
                    staff_name = (
                        str(row["name"]).strip()
                        if row is not None and row.get("name")
                        else None
                    )
                    source_case_no = detail.fact.source_case_no
                    if source_case_no == "staff_unavailability":
                        conflicts.append(
                            ActualStartScheduleConflict(
                                date=detail.date,
                                staff_id=detail.staff_id,
                                staff_name=staff_name,
                                conflict_type="unavailability_block",
                                conflict_case_no=None,
                                message="月嫂已設定不可排班區塊",
                            )
                        )
                    elif detail.classification is ShiftOccupancyConflict.REQUIRES_REVIEW:
                        conflicts.append(
                            ActualStartScheduleConflict(
                                date=detail.date,
                                staff_id=detail.staff_id,
                                staff_name=staff_name,
                                conflict_type="requires_review",
                                conflict_case_no=source_case_no,
                                message=f"既有班次來源或時段待核對（{source_case_no}）",
                            )
                        )
                    else:
                        conflicts.append(
                            ActualStartScheduleConflict(
                                date=detail.date,
                                staff_id=detail.staff_id,
                                staff_name=staff_name,
                                conflict_type="case_schedule",
                                conflict_case_no=source_case_no,
                                message=f"與案件 {source_case_no} 排班衝突",
                            )
                        )
        return tuple(
            sorted(
                conflicts,
                key=lambda item: (
                    item.date,
                    item.staff_id,
                    item.conflict_type,
                    item.conflict_case_no or "",
                ),
            )
        )

    def validate_replacement_availability(
        self, candidate: SchedulingGenerationCandidate, *, actual_start_date: date,
        lock: bool,
    ) -> None:
        conflicts = self.collect_replacement_conflicts(
            candidate, actual_start_date=actual_start_date, lock=lock,
        )
        if any(item.conflict_type == "staff_ineligible" for item in conflicts):
            raise ValueError("actual_start_staff_ineligible_blocked")
        if conflicts:
            raise ValueError("actual_start_staff_schedule_conflict")

    def claim_actual_start_command(
        self,
        request: ActualStartApplyRequest,
        command_fingerprint: PreviewFingerprint,
    ) -> CommandClaimState:
        with self._connection.cursor() as cursor:
            if _insert_claim(cursor, request, command_fingerprint):
                return CommandClaimState.CREATED
            claim_row = _lock_claim(cursor, request.idempotency_key)
        return _claim_state(request, command_fingerprint, claim_row)

    def find_actual_start_receipt(
        self,
        key: IdempotencyKey,
        *,
        for_update: bool,
    ) -> StoredTermsReceipt | None:
        lock_clause = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL + lock_clause, (key.value,))
            receipt_row = cursor.fetchone()
        return None if receipt_row is None else _stored_receipt(receipt_row)

    def append_actual_start_event(
        self,
        request: ActualStartApplyRequest,
        preview: ActualStartPreview,
    ) -> int:
        with self._connection.cursor() as cursor:
            cursor.execute(_EVENT_INSERT_SQL, _event_values(request, preview))
            return int(cursor.lastrowid)

    def replace_scheduling_generation(
        self,
        command: SchedulingReplacementCommand,
    ) -> SchedulingReplacementResult:
        if command.command_family not in {
            "orders_actual_start_rebuild",
            "orders_historical_actual_start_bootstrap",
        }:
            raise ValueError("actual_start_scheduling_command_family_invalid")
        with self._connection.cursor() as cursor:
            try:
                result = persist_scheduling_replacement(cursor, command)
                if command.command_family == "orders_actual_start_rebuild":
                    persist_actual_start_rate_snapshot_carry(cursor, command, result)
                elif command.command_family == "orders_historical_actual_start_bootstrap":
                    persist_scheduling_assignment_rate_snapshots(cursor, command, result)
                return result
            except IntegrityError as error:
                if _is_effective_staff_date_conflict(error):
                    raise ActualStartWorkflowError(
                        TypedError(
                            ErrorCategory.CONFLICT,
                            "actual_start_staff_schedule_conflict",
                            "實際開工日會與月嫂既有正式排班衝突，請先改用可服務日期或完成受控調度。",
                            command.correlation_id,
                            domain_blockers=(
                                "scheduling.staff_effective_date_conflict",
                            ),
                        )
                    ) from error
                raise

    def confirm_actual_start_reconfirmation(
        self,
        command: ConfirmActualStartReconfirmationCommand,
    ) -> int:
        with self._connection.cursor() as cursor:
            _require_current_reconfirmation_matches(cursor, command)
            event = _locked_actual_start_event(cursor, command)
            envelope = lock_order_lifecycle_command_envelope(
                cursor,
                command.case_no,
                int(event["expected_order_version"]),
                command.idempotency_key.value,
            )
            result = apply_order_lifecycle_control_command(
                cursor,
                envelope,
                _control_confirmation_command(command, event),
            )
        return result.event_id

    def persist_lifecycle_impact(
        self,
        command: LifecycleImpactPersistenceCommand,
    ) -> int:
        with self._connection.cursor() as cursor:
            return persist_order_lifecycle_impact(cursor, command)

    def update_actual_start(
        self,
        command: ActualStartPersistenceCommand,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_ORDER_UPDATE_SQL, _order_update_values(command))
            if cursor.rowcount != 1:
                raise RuntimeError("order_version_conflict")

    def sync_confirmed_service_dates_after_actual_start(
        self,
        request: ActualStartApplyRequest,
        preview: ActualStartPreview,
        receipt: OrderTermsReceipt,
        command_fingerprint: PreviewFingerprint,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT version FROM confirmed_service_date_versions "
                "WHERE case_no=%s AND is_current=1 FOR UPDATE",
                (request.case_no,),
            )
            current = cursor.fetchone()
        if current is None and not request.date_staff_overrides:
            return
        day_staff = sorted(
            (day, assignment.staff_id)
            for assignment in preview.scheduling.assignments
            for day in assignment.service_dates
        )
        if not day_staff:
            return
        service_dates = tuple(day for day, _ in day_staff)
        staff_ids = tuple(staff_id for _, staff_id in day_staff)
        candidate = ConfirmedServiceDateCandidate(
            request.case_no,
            receipt.order_version,
            receipt.scheduling_version,
            service_dates,
            len(service_dates),
            int(current["version"]) if current is not None else None,
        )
        confirmation_key = fingerprint_payload({
            "purpose": "actual_start_confirmed_dates_sync",
            "idempotency_key": request.idempotency_key.value,
        }).value
        try:
            MySqlServiceDateConfirmationRepository(self._connection).save(
                candidate,
                actor=request.actor.actor_id,
                reason=request.reason or "實際開工日與排班調整同步服務日期",
                idempotency_key=confirmation_key,
                command_fingerprint=command_fingerprint.value,
                staff_ids=staff_ids,
            )
        except IntegrityError as error:
            if (
                _mysql_error_code(error) == 1062
                and "uq_confirmed_service_date_receipt_key" in str(error)
            ):
                raise ValueError("actual_start_adjustment_reset_idempotency_mismatch") from error
            raise
        MySqlMatchingScheduleConfirmationRepository(self._connection).invalidate_current_snapshot(
            request.case_no
        )

    def save_actual_start_receipt(
        self,
        command: ActualStartReceiptPersistenceCommand,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_RECEIPT_INSERT_SQL, _receipt_values(command))
            if cursor.rowcount != 1:
                raise RuntimeError("actual_start_event_not_found")

    def synchronize_accounting_after_actual_start(
        self,
        request,
        preview,
        receipt,
        event_id: int,
    ) -> None:
        if not preview.scheduling.assignments:
            return
        status_value = (
            receipt.lifecycle_status.value
            if isinstance(receipt.lifecycle_status, OrderLifecycleStatus)
            else str(receipt.lifecycle_status)
        )
        if status_value.startswith("歷史") or status_value in (
            OrderLifecycleStatus.COMPLETED.value,
            OrderLifecycleStatus.CANCELLED.value,
            OrderLifecycleStatus.ESTABLISHED_UNSERVED.value,
        ):
            return
        from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates
        from infrastructure.mysql.accounting_freeze import (
            has_root_accounting_marker,
            is_case_accounting_intervened,
            is_staff_payroll_accounting_frozen,
        )
        from infrastructure.mysql.automatic_client_accounting import synchronize_client_charges
        from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
        from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow

        with self._connection.cursor() as cursor:
            if has_root_accounting_marker(cursor, request.case_no, lock=True):
                return
            case_intervened = is_case_accounting_intervened(cursor, request.case_no, lock=True)
            if not case_intervened:
                synchronize_client_charges(
                    cursor,
                    request.case_no,
                    actor=request.actor,
                    key=IdempotencyKey(f"actual-start-finance:{request.idempotency_key.value}"),
                    correlation_id=request.correlation_id,
                    source_family="actual_start",
                    source_id=str(event_id),
                )
            staff_frozen = is_staff_payroll_accounting_frozen(cursor, request.case_no, lock=True)
            cursor.execute(
                "SELECT 1 FROM staff_obligations "
                "WHERE case_no=%s AND status<>'cancelled' AND direction='payable_to_staff' "
                "LIMIT 1 FOR UPDATE",
                (request.case_no,),
            )
            has_active_staff_obligation = cursor.fetchone() is not None
            should_sync_payroll = (not staff_frozen) and (
                not case_intervened or not has_active_staff_obligation
            )
            if should_sync_payroll:
                cursor.execute(
                    "INSERT IGNORE INTO payroll_case_accounts(case_no) VALUES(%s)",
                    (request.case_no,),
                )
        if should_sync_payroll:
            PayrollRebuildWorkflow(MySqlPayrollRebuildRepository(self._connection), None).synchronize_in_unit_of_work(
                request.case_no,
                actor=request.actor,
                key=IdempotencyKey(f"actual-start-payroll:{request.idempotency_key.value}"),
                correlation_id=request.correlation_id,
            )
        with self._connection.cursor() as cursor:
            sync_unpaid_case_due_dates(cursor, request.case_no, actor=request.actor.actor_id)


def _select_actual_start_order(cursor, case_no, for_update):
    lock_clause = " FOR UPDATE" if for_update else ""
    cursor.execute(_DATE_ONLY_ORDER_SELECT_SQL + lock_clause, (case_no,))
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("order_not_found")
    if row.get("start_date") is None:
        raise ValueError("actual_start_planned_start_missing")
    return row


def _select_actual_start_scheduling(cursor, case_no, for_update):
    lock_clause = " FOR UPDATE" if for_update else ""
    cursor.execute(_DATE_ONLY_SCHEDULING_SELECT_SQL + lock_clause, (case_no,))
    row = cursor.fetchone()
    return row if isinstance(row, Mapping) else None


def _actual_start_generation_facts(
    cursor,
    case_no,
    scheduling,
    for_update,
):
    if scheduling is None or scheduling.get("effective_generation_id") is None:
        return None, False
    lock_clause = " FOR UPDATE" if for_update else ""
    cursor.execute(
        _DATE_ONLY_GENERATION_SELECT_SQL + lock_clause,
        (scheduling["effective_generation_id"], case_no),
    )
    generation = cursor.fetchone()
    if not isinstance(generation, Mapping):
        raise ValueError("scheduling_effective_generation_invalid")
    cursor.execute(
        _DATE_ONLY_ASSIGNMENT_SELECT_SQL + lock_clause,
        (generation["id"],),
    )
    assignments = tuple(cursor.fetchall())
    return int(generation["generation_number"]), bool(assignments)


def _optional_owner_version(cursor, table, case_no):
    if table not in {"client_finance_accounts", "payroll_case_accounts"}:
        raise ValueError("unsupported actual start owner version")
    cursor.execute(
        f"SELECT aggregate_version FROM {table} WHERE case_no=%s",
        (case_no,),
    )
    row = cursor.fetchone()
    return int(row["aggregate_version"]) if isinstance(row, Mapping) else None


def _historical_precision_restarted(cursor, case_no):
    cursor.execute(
        _HISTORICAL_RESTART_SELECT_SQL,
        (case_no, OrderLifecycleStatus.ESTABLISHED.value),
    )
    return cursor.fetchone() is not None


def _insert_claim(cursor, request, command_fingerprint) -> bool:
    try:
        cursor.execute(
            "INSERT INTO application_command_claims "
            "(idempotency_key,command_family,aggregate_identity,"
            "command_fingerprint,correlation_id) VALUES (%s,%s,%s,%s,%s)",
            (
                request.idempotency_key.value,
                _COMMAND_FAMILY,
                request.case_no,
                command_fingerprint.value,
                request.correlation_id.value,
            ),
        )
    except IntegrityError as error:
        if _mysql_error_code(error) != 1062:
            raise
        return False
    return True


def _load_reconfirmation_facts(
    cursor, case_no: str, *, lock: bool
) -> ActualStartReconfirmationFacts | None:
    projection = _select_deposit_settlement_projection(cursor, case_no, lock)
    control = _select_actual_start_control(cursor, case_no, lock)
    state, required_identity = _control_reconfirmation_facts(control)
    if projection is None:
        return _facts_without_settlement_projection(
            state,
            required_identity,
        )
    deposit_settled, current_identity = _deposit_settlement_facts(projection)
    return ActualStartReconfirmationFacts(
        state=state,
        required_settlement_identity=required_identity,
        current_settlement_identity=current_identity,
        deposit_settled=deposit_settled,
    )


def _facts_without_settlement_projection(state, required_identity):
    if state is ActualStartReconfirmationState.ACTIVE:
        return None
    return ActualStartReconfirmationFacts(
        state=state,
        required_settlement_identity=required_identity,
        current_settlement_identity=None,
        deposit_settled=False,
    )


def _select_deposit_settlement_projection(cursor, case_no, lock):
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(_DEPOSIT_SETTLEMENT_SELECT_SQL + lock_clause, (case_no,))
    row = cursor.fetchone()
    if row is not None and not isinstance(row, Mapping):
        raise ValueError("deposit_settlement_projection_invalid")
    return row


def _select_actual_start_control(cursor, case_no, lock):
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(_ACTUAL_START_CONTROL_SELECT_SQL + lock_clause, (case_no,))
    row = cursor.fetchone()
    if row is not None and not isinstance(row, Mapping):
        raise ValueError("actual_start_reconfirmation_control_invalid")
    return row


def _deposit_settlement_facts(projection):
    state = str(projection["settlement_state"])
    if state not in {"settled", "unsettled"}:
        raise ValueError("deposit_settlement_state_invalid")
    identity = _optional_fingerprint(projection["settlement_identity"])
    if (state == "settled") != (identity is not None):
        raise ValueError("deposit_settlement_projection_invalid")
    return state == "settled", identity


def _control_reconfirmation_facts(control):
    if control is None:
        return ActualStartReconfirmationState.NOT_REQUIRED, None
    state = str(control["state"])
    action = str(control["action"])
    expected_action = {"active": "activate", "cleared": "clear"}.get(state)
    if action != expected_action:
        raise ValueError("actual_start_reconfirmation_control_invalid")
    if state == "active":
        payload = _json_object(control["payload_snapshot"])
        required = _required_fingerprint(
            payload.get("deposit_settlement_identity")
        )
        return ActualStartReconfirmationState.ACTIVE, required
    if state == "cleared":
        required = _required_fingerprint(
            control["deposit_settlement_identity_hash"]
        )
        return ActualStartReconfirmationState.CLEARED, required
    raise ValueError("actual_start_reconfirmation_control_invalid")


def _optional_fingerprint(value):
    if value is None:
        return None
    return _required_fingerprint(value)


def _required_fingerprint(value):
    if not isinstance(value, str):
        raise ValueError("settlement_identity_invalid")
    return PreviewFingerprint(value)


def _require_current_reconfirmation_matches(cursor, command):
    facts = _load_reconfirmation_facts(cursor, command.case_no, lock=True)
    matches = (
        facts is not None
        and facts.state is ActualStartReconfirmationState.ACTIVE
        and facts.deposit_settled
        and facts.required_settlement_identity
        == command.required_settlement_identity
        and facts.current_settlement_identity
        == command.required_settlement_identity
    )
    if not matches:
        raise RuntimeError("actual_start_reconfirmation_conflict")


def _locked_actual_start_event(cursor, command):
    cursor.execute(
        _ACTUAL_START_EVENT_LOCK_SQL,
        (
            command.actual_start_event_id,
            command.case_no,
            command.idempotency_key.value,
        ),
    )
    event = cursor.fetchone()
    if not isinstance(event, Mapping):
        raise RuntimeError("actual_start_reconfirmation_event_not_found")
    _validate_delayed_reconfirmation_event(command, event)
    return event


def _validate_delayed_reconfirmation_event(command, event):
    if (
        str(event["event_type"])
        != "reconfirmed_after_delayed_settlement"
        or event["before_actual_start_date"] is None
        or str(event["deposit_settlement_identity"])
        != command.required_settlement_identity.value
    ):
        raise RuntimeError("actual_start_reconfirmation_event_invalid")


def _control_confirmation_command(command, event):
    return ActualStartReconfirmationConfirmedCommand(
        actor=command.actor.actor_id,
        reason=command.reason,
        expected_version=int(event["expected_order_version"]),
        idempotency_key=command.idempotency_key.value,
        original_actual_start_date=event["before_actual_start_date"],
        new_actual_start_date=event["after_actual_start_date"],
        deposit_settlement_identity=(
            command.required_settlement_identity.value
        ),
        preview_request_hash=command.reconfirmation_fingerprint.value,
        assignment_apply_receipt={
            "actual_start_event_id": command.actual_start_event_id,
            "correlation_id": command.correlation_id.value,
        },
    )


def _lock_claim(cursor, key):
    cursor.execute(
        "SELECT command_family,aggregate_identity,command_fingerprint "
        "FROM application_command_claims WHERE idempotency_key=%s FOR UPDATE",
        (key.value,),
    )
    claim_row = cursor.fetchone()
    if not isinstance(claim_row, Mapping):
        raise RuntimeError("idempotency_claim_missing")
    return claim_row


def _claim_state(request, command_fingerprint, claim_row):
    expected = (_COMMAND_FAMILY, request.case_no, command_fingerprint.value)
    actual = (
        str(claim_row["command_family"]),
        str(claim_row["aggregate_identity"]),
        str(claim_row["command_fingerprint"]),
    )
    if actual == expected:
        return CommandClaimState.MATCHED
    return CommandClaimState.MISMATCH


def _event_values(request, preview):
    event_type = _event_type(preview)
    settlement_identity = _event_settlement_identity(preview)
    return (
        request.case_no,
        event_type,
        preview.before_actual_start_date,
        preview.after_actual_start_date,
        settlement_identity,
        preview.order_version,
        preview.order_version + 1,
        preview.fingerprint.value,
        request.idempotency_key.value,
        request.actor.actor_id,
        request.reason,
        request.correlation_id.value,
    )


def _event_type(preview):
    if (
        preview.reconfirmation.action
        is ActualStartReconfirmationAction.CONFIRM_ACTIVE
    ):
        return "reconfirmed_after_delayed_settlement"
    if preview.actual_start.kind is ActualStartCandidateKind.FIRST_CONFIRMATION:
        return "confirmed"
    if preview.actual_start.kind is ActualStartCandidateKind.CORRECTION:
        return "corrected"
    raise ValueError("unsupported_actual_start_event_kind")


def _event_settlement_identity(preview):
    identity = preview.reconfirmation.settlement_identity
    if (
        preview.reconfirmation.action
        is ActualStartReconfirmationAction.CONFIRM_ACTIVE
    ):
        if identity is None:
            raise ValueError("active_reconfirmation_identity_missing")
        return identity.value
    if identity is not None:
        raise ValueError("unexpected_reconfirmation_identity")
    return None


def _order_update_values(command):
    status = command.lifecycle_status
    if not isinstance(status, OrderLifecycleStatus):
        raise TypeError("lifecycle_status must be OrderLifecycleStatus")
    return (
        command.actual_start_date,
        command.actual_end_date,
        status.value,
        command.resulting_order_version,
        command.case_no,
        command.expected_order_version,
    )


# Kept cohesive so the SQL column order and receipt evidence cannot drift.
def _receipt_values(command):
    stored = command.stored_receipt
    receipt = stored.receipt
    return (
        command.key.value,
        stored.command_fingerprint.value,
        receipt.preview_fingerprint.value,
        receipt.case_no,
        command.actual_start_event_id,
        command.scheduling_receipt_id,
        command.lifecycle_event_id,
        command.control_event_id,
        receipt.order_version,
        receipt.scheduling_version,
        receipt.scheduling_generation,
        receipt.client_finance_version,
        receipt.payroll_version,
        receipt.lifecycle_status.value,
        int(receipt.service_data_lock_formed),
        command.correlation_id.value,
        _canonical_json(_receipt_payload(receipt)),
        command.actual_start_event_id,
        receipt.case_no,
    )


def _stored_receipt(row):
    payload = _json_object(row["result_snapshot"])
    _require_exact_receipt_keys(payload)
    receipt = _receipt_from_payload(payload)
    _validate_receipt_columns(row, receipt)
    return StoredTermsReceipt(
        PreviewFingerprint(str(row["command_fingerprint"])),
        receipt,
    )


# Kept cohesive so one validated snapshot creates one immutable receipt.
def _receipt_from_payload(payload: Mapping[str, Any]) -> OrderTermsReceipt:
    receipt = OrderTermsReceipt(
        case_no=_required_text(payload, "case_no"),
        order_version=_required_integer(payload, "order_version"),
        scheduling_version=_required_integer(payload, "scheduling_version"),
        scheduling_generation=_required_integer(
            payload, "scheduling_generation"
        ),
        client_finance_version=_required_integer(
            payload, "client_finance_version"
        ),
        payroll_version=_required_integer(payload, "payroll_version"),
        lifecycle_status=_lifecycle_status(payload),
        service_data_lock_formed=_required_boolean(
            payload, "service_data_lock_formed"
        ),
        cancelled_assignment_ids=_integer_tuple(
            payload, "cancelled_assignment_ids"
        ),
        created_assignment_keys=_text_tuple(
            payload, "created_assignment_keys"
        ),
        official_service_day_count=_required_integer(
            payload, "official_service_day_count"
        ),
        official_service_hours=_required_service_hours(payload, "official_service_hours"),
        preview_fingerprint=PreviewFingerprint(
            _required_text(payload, "preview_fingerprint")
        ),
        accounting_freeze_reminder=(
            payload.get("accounting_freeze_reminder")
            if isinstance(payload.get("accounting_freeze_reminder"), str)
            else None
        ),
    )
    if "service_date_adjustment_reset" not in payload:
        return receipt
    reset = _receipt_reset_from_payload(payload["service_date_adjustment_reset"])
    if (len(reset.service_dates) != receipt.official_service_day_count
            or reset.total_hours != receipt.official_service_hours):
        raise ValueError("actual_start_receipt_integrity_violation")
    return ActualStartRescheduleReceipt.with_adjustment_reset(receipt, reset)


def _receipt_reset_from_payload(payload: object) -> ActualStartServiceDateAdjustmentReset:
    required = {"service_dates", "contracted_daily_hours", "confirmed_version"}
    if not isinstance(payload, dict) or set(payload) not in (
        required, required | {"nominal_daily_hours"},
    ):
        raise ValueError("actual_start_receipt_integrity_violation")
    dates = tuple(date.fromisoformat(day) for day in _text_tuple(payload, "service_dates"))
    hours = float(_required_service_hours(payload, "contracted_daily_hours"))
    version = _required_integer(payload, "confirmed_version")
    if not dates or dates != tuple(sorted(set(dates))) or version <= 0 or hours <= 0:
        raise ValueError("actual_start_receipt_integrity_violation")
    nominal = payload.get("nominal_daily_hours")
    if "nominal_daily_hours" in payload:
        if (not isinstance(nominal, list) or len(nominal) != len(dates)
                or any(type(value) not in (int, float) or not 0 < value <= 24
                       or value % 0.5 != 0 for value in nominal)):
            raise ValueError("actual_start_receipt_integrity_violation")
    return ActualStartServiceDateAdjustmentReset(dates, hours, version,
        nominal_daily_hours=tuple(nominal or ()))


def _required_service_hours(payload: Mapping[str, Any], key: str) -> int | float:
    value = payload[key]
    if type(value) not in (int, float) or value < 0 or value % 0.5 != 0:
        raise ValueError("actual_start_receipt_integrity_violation")
    return value


def _receipt_payload(receipt):
    payload = {
        "cancelled_assignment_ids": receipt.cancelled_assignment_ids,
        "case_no": receipt.case_no,
        "client_finance_version": receipt.client_finance_version,
        "created_assignment_keys": receipt.created_assignment_keys,
        "lifecycle_status": receipt.lifecycle_status.value,
        "official_service_day_count": receipt.official_service_day_count,
        "official_service_hours": receipt.official_service_hours,
        "order_version": receipt.order_version,
        "payroll_version": receipt.payroll_version,
        "preview_fingerprint": receipt.preview_fingerprint.value,
        "scheduling_generation": receipt.scheduling_generation,
        "scheduling_version": receipt.scheduling_version,
        "service_data_lock_formed": receipt.service_data_lock_formed,
    }
    if getattr(receipt, "accounting_freeze_reminder", None) is not None:
        payload["accounting_freeze_reminder"] = receipt.accounting_freeze_reminder
    if isinstance(receipt, ActualStartRescheduleReceipt):
        reset = receipt.service_date_adjustment_reset
        assert reset.confirmed_version is not None
        payload["service_date_adjustment_reset"] = {
            "service_dates": [day.isoformat() for day in reset.service_dates],
            "contracted_daily_hours": reset.contracted_daily_hours,
            "confirmed_version": reset.confirmed_version,
            **({"nominal_daily_hours": reset.nominal_daily_hours} if reset.nominal_daily_hours else {}),
        }
    return payload


# Kept cohesive so indexed columns are compared as one integrity identity.
def _validate_receipt_columns(row, receipt):
    expected = (
        receipt.case_no,
        receipt.order_version,
        receipt.scheduling_version,
        receipt.scheduling_generation,
        receipt.client_finance_version,
        receipt.payroll_version,
        receipt.lifecycle_status.value,
        int(receipt.service_data_lock_formed),
        receipt.preview_fingerprint.value,
    )
    actual = (
        str(row["case_no"]),
        int(row["order_version"]),
        int(row["scheduling_version"]),
        int(row["scheduling_generation"]),
        int(row["client_finance_version"]),
        int(row["payroll_version"]),
        str(row["lifecycle_status"]),
        int(row["service_data_lock_formed"]),
        str(row["preview_fingerprint"]),
    )
    if actual != expected:
        raise ValueError("actual_start_receipt_integrity_violation")


def _require_exact_receipt_keys(payload):
    keys = set(payload)
    if not (_RECEIPT_PAYLOAD_KEYS <= keys and keys <= (_RECEIPT_PAYLOAD_KEYS | {"service_date_adjustment_reset", "accounting_freeze_reminder"})):
        raise ValueError("actual_start_receipt_integrity_violation")


def _required_text(payload, key):
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("actual_start_receipt_integrity_violation")
    return value


def _required_integer(payload, key):
    value = payload[key]
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("actual_start_receipt_integrity_violation")
    return value


def _required_boolean(payload, key):
    value = payload[key]
    if not isinstance(value, bool):
        raise ValueError("actual_start_receipt_integrity_violation")
    return value


def _lifecycle_status(payload):
    try:
        return OrderLifecycleStatus(_required_text(payload, "lifecycle_status"))
    except ValueError as error:
        raise ValueError("actual_start_receipt_integrity_violation") from error


def _integer_tuple(payload, key):
    values = payload[key]
    if not isinstance(values, list):
        raise ValueError("actual_start_receipt_integrity_violation")
    result = tuple(values)
    if any(not isinstance(value, int) or value <= 0 for value in result):
        raise ValueError("actual_start_receipt_integrity_violation")
    return result


def _text_tuple(payload, key):
    values = payload[key]
    if not isinstance(values, list):
        raise ValueError("actual_start_receipt_integrity_violation")
    result = tuple(values)
    if any(not isinstance(value, str) or not value.strip() for value in result):
        raise ValueError("actual_start_receipt_integrity_violation")
    return result


def _json_object(value):
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, Mapping):
        raise ValueError("actual_start receipt snapshot must be an object")
    return parsed


def _canonical_json(payload):
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _mysql_error_code(error):
    return error.args[0] if error.args and isinstance(error.args[0], int) else None


def _is_effective_staff_date_conflict(error: IntegrityError) -> bool:
    return (
        _mysql_error_code(error) == 1062
        and any(
            constraint in str(error)
            for constraint in (
                "uq_staff_schedule_effective_date",
                "scheduling_effective_occupancy.PRIMARY",
            )
        )
    )


_EVENT_INSERT_SQL = (
    "INSERT INTO order_actual_start_events "
    "(case_no,event_type,before_actual_start_date,after_actual_start_date,"
    "deposit_settlement_identity,expected_order_version,"
    "resulting_order_version,preview_fingerprint,idempotency_key,actor,"
    "reason,correlation_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)

_DATE_ONLY_ORDER_SELECT_SQL = (
    "SELECT o.case_no,o.actual_start_date,o.start_date,o.lifecycle_version,"
    "EXISTS(SELECT 1 FROM confirmed_service_date_versions v JOIN confirmed_service_date_days d "
    "ON d.confirmed_version_id=v.id WHERE v.case_no=o.case_no AND v.is_current=1 "
    "AND d.service_hours_override IS NOT NULL) AS has_confirmed_date_adjustments,"
    "EXISTS(SELECT 1 FROM order_service_data_locks service_lock "
    "WHERE service_lock.case_no=o.case_no) AS service_data_locked "
    "FROM orders o WHERE o.case_no=%s"
)

_DATE_ONLY_SCHEDULING_SELECT_SQL = (
    "SELECT aggregate_version,effective_generation_id "
    "FROM scheduling_aggregates WHERE case_no=%s"
)

_DATE_ONLY_GENERATION_SELECT_SQL = (
    "SELECT id,generation_number FROM scheduling_generations "
    "WHERE id=%s AND case_no=%s AND status='effective'"
)

_DATE_ONLY_ASSIGNMENT_SELECT_SQL = (
    "SELECT id FROM case_staff_assignments WHERE generation_id=%s "
    "AND status NOT IN ('cancelled','replaced') ORDER BY id"
)

_HISTORICAL_RESTART_SELECT_SQL = (
    "SELECT id FROM order_lifecycle_state_events "
    "WHERE case_no=%s AND trigger_event='orders_historical_precision_restart' "
    "AND after_status=%s ORDER BY id DESC LIMIT 1"
)

_DATE_ONLY_ORDER_UPDATE_SQL = (
    "UPDATE orders SET actual_start_date=%s,lifecycle_version=%s "
    "WHERE case_no=%s AND lifecycle_version=%s "
    "AND NOT EXISTS(SELECT 1 FROM order_service_data_locks service_lock "
    "WHERE service_lock.case_no=orders.case_no)"
)

_ORDER_UPDATE_SQL = (
    "UPDATE orders SET actual_start_date=%s,actual_end_date=%s,"
    "status=%s,"
    "lifecycle_version=%s WHERE case_no=%s AND lifecycle_version=%s"
)

_RECEIPT_SELECT_SQL = (
    "SELECT command_fingerprint,preview_fingerprint,case_no,order_version,"
    "scheduling_version,scheduling_generation,client_finance_version,"
    "payroll_version,lifecycle_status,service_data_lock_formed,"
    "result_snapshot FROM order_actual_start_apply_receipts "
    "WHERE idempotency_key=%s"
)

_RECEIPT_INSERT_SQL = (
    "INSERT INTO order_actual_start_apply_receipts "
    "(idempotency_key,command_fingerprint,preview_fingerprint,case_no,"
    "actual_start_event_id,scheduling_command_receipt_id,lifecycle_event_id,"
    "reconfirmation_control_event_id,order_version,scheduling_version,"
    "scheduling_generation,"
    "client_finance_version,payroll_version,lifecycle_status,"
    "actual_start_date,actual_end_date,service_data_lock_formed,"
    "correlation_id,result_snapshot) "
    "SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
    "actual_event.after_actual_start_date,orders.actual_end_date,%s,%s,%s "
    "FROM order_actual_start_events actual_event "
    "JOIN orders ON orders.case_no=actual_event.case_no "
    "WHERE actual_event.id=%s AND actual_event.case_no=%s"
)

_DEPOSIT_SETTLEMENT_SELECT_SQL = (
    "SELECT settlement_state,settlement_identity "
    "FROM client_deposit_settlement_projection WHERE case_no=%s"
)

_ACTUAL_START_CONTROL_SELECT_SQL = (
    "SELECT current_state.state,current_state.current_event_id,"
    "current_state.deposit_settlement_identity_hash,control_event.action,"
    "control_event.payload_snapshot "
    "FROM order_lifecycle_control_state current_state "
    "JOIN order_lifecycle_control_events control_event "
    "ON control_event.id=current_state.current_event_id "
    "AND control_event.case_no=current_state.case_no "
    "AND control_event.control_type=current_state.control_type "
    "AND control_event.control_key=current_state.control_key "
    "WHERE current_state.case_no=%s "
    "AND current_state.control_type='actual_start_reconfirmation' "
    "AND current_state.control_key='actual_start_reconfirmation'"
)

_ACTUAL_START_EVENT_LOCK_SQL = (
    "SELECT event_type,before_actual_start_date,after_actual_start_date,"
    "deposit_settlement_identity,expected_order_version "
    "FROM order_actual_start_events WHERE id=%s AND case_no=%s "
    "AND idempotency_key=%s FOR UPDATE"
)

_RECEIPT_PAYLOAD_KEYS = {
    "cancelled_assignment_ids",
    "case_no",
    "client_finance_version",
    "created_assignment_keys",
    "lifecycle_status",
    "official_service_day_count",
    "official_service_hours",
    "order_version",
    "payroll_version",
    "preview_fingerprint",
    "scheduling_generation",
    "scheduling_version",
    "service_data_lock_formed",
}

__all__ = ["MySqlOrderActualStartRepository"]
