"""Read-only MySQL adapter for Scheduling multi-caregiver projections."""

from __future__ import annotations

from collections.abc import Mapping
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from domains.orders.service_day_quota import quota_daily_hours
from infrastructure.mysql.ordered_formal_service_query import load_ordered_formal_hours
from infrastructure.mysql.pricing_configuration_repository import (
    find_service_shortening_pricing_basis, load_case_ordered_service_plans,
)
from infrastructure.mysql.service_date_adjustment_repository import load_payroll_service_dates
from subsystems.scheduling.multi_caregiver_schedule_query import (
    AssignmentScheduleAssignment,
    AssignmentScheduleDay,
    AssignmentScheduleGuard,
    AssignmentScheduleQuery,
    CaseAssignment,
    MultiCaregiverScheduleQueryRepository,
    StaffAssignmentOption,
    build_case_assignment,
)


_SCHEDULE_ASSIGNMENT_FILTER = """
    AND (a.generation_id IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM scheduling_aggregates sa
        JOIN scheduling_command_receipts receipt ON receipt.case_no = sa.case_no
         AND receipt.resulting_generation_id = sa.effective_generation_id
        WHERE sa.case_no = a.case_no
          AND receipt.command_family = 'orders_historical_completed_schedule'
    ))
"""


class MySqlMultiCaregiverScheduleQueryRepository(MultiCaregiverScheduleQueryRepository):
    """Borrow the request connection; never close it or control its transaction."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def get_assignment_schedule(self, assignment_id: int) -> AssignmentScheduleQuery:
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT DATE(UTC_TIMESTAMP() + INTERVAL 8 HOUR) AS `current_date`")
            current_date_row = cursor.fetchone()
            database_current_date = _required_date(
                _value(current_date_row, "current_date"), "current_date"
            )
            cursor.execute(
                """SELECT a.id, a.case_no, a.staff_id, a.status,
                          a.assigned_start_date, a.assigned_end_date,
                          a.planned_hours, a.actual_hours,
                          o.service_hours_per_day,o.service_days,o.pricing_override_event_id,
                          o.status AS order_status,g.id AS effective_generation_id,
                          s.name AS staff_name, c.name AS client_name
                     FROM case_staff_assignments a
                     JOIN orders o ON o.case_no = a.case_no
                     JOIN staff s ON s.id = a.staff_id
                     JOIN clients c ON c.id = o.client_id
                     LEFT JOIN scheduling_generations g ON g.id=a.generation_id AND g.effective_marker=1
                    WHERE a.id = %s""",
                (assignment_id,),
            )
            assignment_row = cursor.fetchone()
            if assignment_row is None:
                raise ValueError("assignment does not exist")
            assignment = _assignment(assignment_row)

            cursor.execute(
                """SELECT id FROM actual_hours_adjustments
                    WHERE assignment_id = %s LIMIT 1""",
                (assignment_id,),
            )
            has_actual_hours_adjustments = bool(cursor.fetchone())
            cursor.execute(
                """SELECT id FROM staff_payments
                    WHERE assignment_id = %s AND payment_status <> 'cancelled' LIMIT 1""",
                (assignment_id,),
            )
            has_active_staff_payment = bool(cursor.fetchone())
            reasons: list[str] = []
            if assignment.status == "cancelled":
                reasons.append("cancelled_assignment")
            if has_actual_hours_adjustments:
                reasons.append("actual_hours_adjustment_exists")
            if has_active_staff_payment:
                reasons.append("active_staff_payment")

            cursor.execute(
                """SELECT id, case_no, staff_id, assignment_id, work_date,
                          is_work_day, is_double_pay, notes,service_hours_override,effective_marker
                     FROM staff_schedule
                    WHERE assignment_id = %s
                    ORDER BY work_date ASC, id ASC""",
                (assignment_id,),
            )
            day_rows = tuple(cursor.fetchall() or ())
            ordered_hours = load_ordered_formal_hours(cursor,
                dict(assignment_row, status=assignment_row.get("order_status")),
                assignment_row.get("effective_generation_id"))
            old_segmented = (assignment_row.get("effective_generation_id") is None
                             and assignment_row.get("pricing_override_event_id") is not None
                             and bool(load_case_ordered_service_plans(cursor, assignment_row)))
            if ordered_hours is not None:
                # Current segmented schedules must not count a retired source
                # day alongside the split/merge/move result.
                day_rows = tuple(row for row in day_rows if row.get("effective_marker") == 1)
            schedule_days = tuple(
                _schedule_day(row, assignment, database_current_date, ordered_hours=ordered_hours,
                              scalar_nominal_known=not old_segmented)
                for row in day_rows
            )
            if ordered_hours is not None:
                current_hours = tuple(day.service_hours for day, row in zip(schedule_days, day_rows)
                                      if day.is_work_day and row.get("effective_marker") == 1)
                assignment = replace(assignment, service_hours_per_day=_uniform_hours(current_hours),
                                     actual_hours=sum(current_hours, Decimal(0)))
        return AssignmentScheduleQuery(
            assignment=assignment,
            schedule_days=schedule_days,
            database_current_date=database_current_date,
            adjustment_guard=AssignmentScheduleGuard(
                is_cancelled=assignment.status == "cancelled",
                has_actual_hours_adjustments=has_actual_hours_adjustments,
                has_active_staff_payment=has_active_staff_payment,
                reasons=tuple(reasons),
            ),
        )

    def list_staff_assignments(self, staff_id: int) -> tuple[StaffAssignmentOption, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                f"""SELECT a.id, a.case_no, a.staff_id, a.status,
                          a.assigned_start_date, a.assigned_end_date,
                          o.status AS order_status, o.actual_start_date,
                          o.actual_end_date, s.name AS staff_name
                     FROM case_staff_assignments a
                     JOIN orders o ON o.case_no = a.case_no
                     JOIN staff s ON s.id = a.staff_id
                    WHERE a.staff_id = %s AND a.status <> 'cancelled'
                    {_SCHEDULE_ASSIGNMENT_FILTER}
                    ORDER BY a.assigned_start_date ASC, a.id ASC""",
                (staff_id,),
            )
            return tuple(_staff_option(row) for row in (cursor.fetchall() or ()))

    def list_case_assignments(self, case_no: str) -> tuple[CaseAssignment, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                f"""SELECT a.id, a.case_no, a.staff_id, a.status,
                          a.assigned_start_date, a.assigned_end_date,
                          a.original_assigned_start_date,
                          a.original_assigned_end_date,
                          a.planned_hours, a.actual_hours, o.service_days,
                          o.service_hours_per_day, s.name AS staff_name,
                          o.pricing_override_event_id,o.status AS order_status,g.id AS effective_generation_id,
                          (SELECT COUNT(*) FROM staff_schedule ss
                            WHERE ss.assignment_id = a.id AND ss.is_work_day = FALSE AND ss.effective_marker=1)
                            AS effective_rest_days,
                          (SELECT COUNT(*) FROM staff_schedule ss
                            WHERE ss.assignment_id = a.id AND ss.is_work_day = TRUE)
                            AS actual_service_days,
                          (SELECT COUNT(*) FROM staff_schedule ss
                            WHERE ss.assignment_id = a.id AND ss.is_work_day = FALSE)
                            AS rest_days,
                          (SELECT COUNT(*)
                             FROM assignment_schedule_leave_substitution_events e
                            WHERE e.substitute_assignment_id = a.id
                              AND e.resolution_type = 'substitute')
                            AS substitute_service_days,
                          (SELECT COUNT(*)
                             FROM assignment_schedule_leave_substitution_events e
                            WHERE e.original_assignment_id = a.id
                              AND e.resolution_type = 'defer_following_assignments')
                            AS deferred_leave_days,
                          (SELECT COUNT(*)
                             FROM assignment_schedule_leave_substitution_events e
                            WHERE e.original_assignment_id = a.id
                              AND e.resolution_type IN
                                  ('defer_following_assignments', 'substitute'))
                            AS leave_resolution_days
                     FROM case_staff_assignments a
                     JOIN orders o ON o.case_no = a.case_no
                     JOIN staff s ON s.id = a.staff_id
                     LEFT JOIN scheduling_generations g ON g.id=a.generation_id AND g.effective_marker=1
                    WHERE a.case_no = %s AND a.status <> 'cancelled'
                    {_SCHEDULE_ASSIGNMENT_FILTER}
                    ORDER BY a.assigned_start_date ASC, a.id ASC""",
                (case_no,),
            )
            rows = tuple(cursor.fetchall() or ())
            current = tuple(row for row in rows if row.get("effective_generation_id") is not None
                            and row["status"] in ("planned", "active", "completed"))
            if not current or current[0].get("pricing_override_event_id") is None:
                return tuple(_case_assignment(row) for row in rows)
            order = dict(current[0], status=current[0]["order_status"])
            quotas = tuple(plan.quota for plan in load_case_ordered_service_plans(cursor, order))
            if not quotas:
                return tuple(_case_assignment(row) for row in rows)

            generation_id = order["effective_generation_id"]
            service_days = int(order["service_days"])
            shortened = find_service_shortening_pricing_basis(cursor, order) is not None
            original = load_payroll_service_dates(cursor, generation_id, current, service_days,
                                                  lock=False, include_service_hours=True)
            required_by_assignment = Counter(day["assignment_id"] for day in original)
            effective_hours = load_ordered_formal_hours(cursor, order, generation_id, quotas=quotas)
            assert effective_hours is not None
            cursor.execute("SELECT assignment_id,work_date,service_hours_override FROM staff_schedule "
                           "WHERE generation_id=%s AND effective_marker=1 AND is_work_day=1 "
                           "ORDER BY work_date", (generation_id,))
            effective_by_assignment = defaultdict(list)
            for day in cursor.fetchall():
                effective_by_assignment[day["assignment_id"]].append(effective_hours[day["work_date"]])
            target_hours = sum(quota_daily_hours(quotas)[:service_days] if shortened
                               else quota_daily_hours(quotas), Decimal(0))
            current_ids = {row["id"] for row in current}
            return tuple(
                _case_assignment(row, ordered_required_days=required_by_assignment[row["id"]],
                                 ordered_daily_hours=_uniform_hours(effective_by_assignment[row["id"]]),
                                 ordered_target_hours=target_hours,
                                 ordered_actual_days=len(effective_by_assignment[row["id"]]),
                                 ordered_actual_hours=sum(effective_by_assignment[row["id"]], Decimal(0)))
                if row["id"] in current_ids else _case_assignment(row)
                for row in rows
            )


def _uniform_hours(hours) -> Decimal | None:
    values = set(hours)
    return next(iter(values)) if len(values) == 1 else None


def _assignment(row: Mapping[str, object]) -> AssignmentScheduleAssignment:
    return AssignmentScheduleAssignment(
        id=_positive(row, "id"),
        case_no=_text(row, "case_no", 50),
        staff_id=_positive(row, "staff_id"),
        status=_text(row, "status", 50),
        assigned_start_date=_required_date(row.get("assigned_start_date"), "assigned_start_date"),
        assigned_end_date=_required_date(row.get("assigned_end_date"), "assigned_end_date"),
        planned_hours=_decimal(row.get("planned_hours"), "planned_hours", nullable=True),
        actual_hours=_decimal(row.get("actual_hours"), "actual_hours", nullable=True),
        service_hours_per_day=_decimal(row.get("service_hours_per_day"), "service_hours_per_day"),
        staff_name=_text(row, "staff_name", 200),
        client_name=_text(row, "client_name", 200),
    )


def _schedule_day(
    row: Mapping[str, object],
    assignment: AssignmentScheduleAssignment,
    current_date: date,
    *, ordered_hours: Mapping[date, Decimal] | None = None,
    scalar_nominal_known: bool = True,
) -> AssignmentScheduleDay:
    if row.get("case_no") != assignment.case_no:
        raise ValueError("schedule day case does not match assignment")
    if row.get("staff_id") != assignment.staff_id:
        raise ValueError("schedule day staff does not match assignment")
    if row.get("assignment_id") != assignment.id:
        raise ValueError("schedule day does not belong to assignment")
    work_date = _required_date(row.get("work_date"), "work_date")
    is_work_day = _boolean(row, "is_work_day")
    hours = None
    if is_work_day:
        if row.get("service_hours_override") is not None:
            hours = _decimal(row["service_hours_override"], "service_hours_override")
        elif ordered_hours is not None:
            # Historical/ineffective entries are not recast using today's
            # pricing pointer. Only current formal workdays have this mapping.
            if row.get("effective_marker") == 1:
                hours = ordered_hours[work_date]
        elif scalar_nominal_known:
            hours = assignment.service_hours_per_day
    return AssignmentScheduleDay(
        id=_positive(row, "id"),
        case_no=assignment.case_no,
        staff_id=assignment.staff_id,
        assignment_id=assignment.id,
        work_date=work_date,
        is_work_day=is_work_day,
        is_double_pay=_boolean(row, "is_double_pay"),
        notes=_nullable_text(row.get("notes"), "notes", 1000),
        is_historical=work_date < current_date,
        service_hours=hours,
    )


def _staff_option(row: Mapping[str, object]) -> StaffAssignmentOption:
    return StaffAssignmentOption(
        id=_positive(row, "id"),
        case_no=_text(row, "case_no", 50),
        staff_id=_positive(row, "staff_id"),
        status=_text(row, "status", 50),
        assigned_start_date=_required_date(row.get("assigned_start_date"), "assigned_start_date"),
        assigned_end_date=_required_date(row.get("assigned_end_date"), "assigned_end_date"),
        order_status=_text(row, "order_status", 100),
        actual_start_date=_optional_date(row.get("actual_start_date"), "actual_start_date"),
        actual_end_date=_optional_date(row.get("actual_end_date"), "actual_end_date"),
        staff_name=_text(row, "staff_name", 200),
    )


def _case_assignment(
    row: Mapping[str, object], *, ordered_required_days: int | None = None,
    ordered_daily_hours: Decimal | None = None, ordered_target_hours: Decimal | None = None,
    ordered_actual_days: int | None = None, ordered_actual_hours: Decimal | None = None,
) -> CaseAssignment:
    return build_case_assignment(
        id=_positive(row, "id"),
        case_no=_text(row, "case_no", 50),
        staff_id=_positive(row, "staff_id"),
        status=_text(row, "status", 50),
        assigned_start_date=_required_date(row.get("assigned_start_date"), "assigned_start_date"),
        assigned_end_date=_required_date(row.get("assigned_end_date"), "assigned_end_date"),
        original_assigned_start_date=_optional_date(
            row.get("original_assigned_start_date"), "original_assigned_start_date"
        ),
        original_assigned_end_date=_optional_date(
            row.get("original_assigned_end_date"), "original_assigned_end_date"
        ),
        planned_hours=_decimal_or_zero(row.get("planned_hours"), "planned_hours"),
        actual_hours=(ordered_actual_hours if ordered_actual_hours is not None else
                      _decimal_or_zero(row.get("actual_hours"), "actual_hours")),
        service_days=_nonnegative_or_zero(row, "service_days"),
        service_hours_per_day=(ordered_daily_hours if ordered_required_days is not None else
                               _decimal(row.get("service_hours_per_day"), "service_hours_per_day")),
        staff_name=_text(row, "staff_name", 200),
        actual_service_days=(ordered_actual_days if ordered_actual_days is not None else
                             _nonnegative_or_zero(row, "actual_service_days")),
        rest_days=_nonnegative_or_zero(row, "effective_rest_days" if ordered_actual_days is not None else "rest_days"),
        substitute_service_days=_nonnegative_or_zero(row, "substitute_service_days"),
        deferred_leave_days=_nonnegative_or_zero(row, "deferred_leave_days"),
        leave_resolution_days=_nonnegative_or_zero(row, "leave_resolution_days"),
        ordered_required_service_days=ordered_required_days,
        ordered_target_service_hours=ordered_target_hours,
    )


def _value(row: object, field: str) -> object:
    if not isinstance(row, Mapping):
        raise ValueError(f"{field} row is invalid")
    return row.get(field, row.get(field.upper()))


def _positive(row: Mapping[str, object], field: str) -> int:
    value = row.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} is invalid")
    return value


def _nonnegative(row: Mapping[str, object], field: str) -> int:
    value = row.get(field)
    if isinstance(value, bool):
        raise ValueError(f"{field} is invalid")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} is invalid") from exc
    if result < 0:
        raise ValueError(f"{field} is invalid")
    return result


def _nonnegative_or_zero(row: Mapping[str, object], field: str) -> int:
    return 0 if row.get(field) is None else _nonnegative(row, field)


def _boolean(row: Mapping[str, object], field: str) -> bool:
    value = row.get(field)
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    raise ValueError(f"{field} is invalid")


def _text(row: Mapping[str, object], field: str, maximum: int) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError(f"{field} is invalid")
    return value.strip()


def _nullable_text(value: object, field: str, maximum: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"{field} is invalid")
    return value


def _decimal(value: object, field: str, *, nullable: bool = False) -> Decimal | None:
    if value is None and nullable:
        return None
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError(f"{field} is invalid") from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f"{field} is invalid")
    return result


def _decimal_or_zero(value: object, field: str) -> Decimal:
    result = _decimal(0 if value is None else value, field)
    assert result is not None
    return result


def _required_date(value: object, field: str) -> date:
    result = _optional_date(value, field)
    if result is None:
        raise ValueError(f"{field} is invalid")
    return result


def _optional_date(value: object, field: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"{field} is invalid") from exc


__all__ = ["MySqlMultiCaregiverScheduleQueryRepository"]
