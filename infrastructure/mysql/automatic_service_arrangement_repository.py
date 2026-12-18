"""Read deposit eligibility and original staffing for automatic first scheduling."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from domains.orders.actual_start import calculate_service_dates
from domains.orders.terms import canonical_service_mode
from domains.scheduling.assignment_plan import AssignmentPlanIntent, AssignmentPlanSegmentIntent
from infrastructure.mysql.contract_full_preview_repository import _special_holiday_dates
from infrastructure.mysql.order_terms_read_model import _select_confirmed_service_dates, select_order
from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import IdempotencyKey
from subsystems.scheduling.automatic_service_arrangement import AutomaticArrangementProposal, automatic_arrangement_identity
from subsystems.scheduling.holiday_calendar_query import HolidayCalendarUnavailable


_CURRENT_ROUND_RECOMMENDATION_SQL = (
    "p.id>COALESCE((SELECT CAST(JSON_UNQUOTE(JSON_EXTRACT(rematch.facts_snapshot,'$.matching_plan_id_floor')) AS UNSIGNED) "
    "FROM order_lifecycle_state_events rematch WHERE rematch.case_no=p.case_no "
    "AND rematch.trigger_event='service_before_rematch_started' ORDER BY rematch.id DESC LIMIT 1),0)"
)


@dataclass(frozen=True, slots=True)
class OriginalArrangementSegment:
    staff_id: int
    start_date: date
    end_date: date


def original_first_schedule_intent(
    start_date: date, service_days: int, service_mode: str,
    special_rest_dates: tuple[date, ...], holiday_dates: tuple[date, ...],
    segments: tuple[OriginalArrangementSegment, ...],
    *, authoritative_service_dates: tuple[date, ...] | None = None,
) -> AssignmentPlanIntent:
    """Allocate the original case calendar to its selected staffing intervals."""
    if not segments or service_days <= 0:
        raise ValueError('automatic_first_schedule_source_incomplete')
    dates = authoritative_service_dates if authoritative_service_dates is not None else calculate_service_dates(
        start_date, service_days, service_mode, holiday_dates, manual_rest_dates=special_rest_dates,
    )
    if (len(dates) != service_days or any(type(day) is not date for day in dates)
            or dates != tuple(sorted(set(dates)))):
        raise ValueError('automatic_first_schedule_source_changed')
    grouped: list[list[date]] = [[] for _ in segments]
    for day in dates:
        owners = [index for index, segment in enumerate(segments) if segment.start_date <= day <= segment.end_date]
        if len(owners) != 1:
            raise ValueError('automatic_first_schedule_staffing_coverage_invalid')
        grouped[owners[0]].append(day)
    if any(not days for days in grouped):
        raise ValueError('automatic_first_schedule_staffing_coverage_invalid')
    return AssignmentPlanIntent(tuple(
        AssignmentPlanSegmentIntent(segment.staff_id, segment.start_date, segment.end_date, tuple(days))
        for segment, days in zip(segments, grouped, strict=True)
    ), office_day_allocation=True)


def read_original_first_schedule(
    connection: Any, cursor: Any, order: Mapping[str, Any], *, lock: bool,
    expected_plan_id: int | None = None,
) -> AutomaticArrangementProposal:
    from infrastructure.mysql.client_payments_query_repository import first_schedule_deposit_satisfied

    case_no = str(order['case_no'])
    if str(order['status']) not in {'洽談中', '訂單成立'} or order['service_data_locked']:
        raise ValueError('automatic_first_schedule_case_not_pending')
    if not first_schedule_deposit_satisfied(cursor, order, lock=lock):
        return AutomaticArrangementProposal(case_no, expected_plan_id or 0, 0, False, 0, None)
    suffix = ' FOR UPDATE' if lock else ''
    cursor.execute("SELECT p.id,p.version FROM caregiver_matching_plans p WHERE p.case_no=%s "
                   "AND p.is_active=1 AND p.status='accepted' AND "
                   + _CURRENT_ROUND_RECOMMENDATION_SQL + suffix, (case_no,))
    plans = cursor.fetchall()
    if len(plans) != 1 or (expected_plan_id is not None and int(plans[0]['id']) != expected_plan_id):
        raise ValueError('automatic_first_schedule_staffing_source_invalid')
    plan_id, version = int(plans[0]['id']), int(plans[0]['version'])
    cursor.execute("SELECT staff_id,assigned_start_date,assigned_end_date FROM caregiver_matching_plan_segments "
                   "WHERE plan_id=%s ORDER BY segment_order,id" + suffix, (plan_id,))
    rows = cursor.fetchall()
    if not rows or any(type(row['assigned_start_date']) is not date or type(row['assigned_end_date']) is not date for row in rows):
        raise ValueError('automatic_first_schedule_source_incomplete')
    days = int(order['service_days'] or 0)
    actual_start = order.get('actual_start_date')
    if days <= 0 or (actual_start is not None and type(actual_start) is not date):
        raise ValueError('automatic_first_schedule_source_incomplete')
    confirmed_version, confirmed_dates = _select_confirmed_service_dates(cursor, case_no, lock)
    segments = tuple(
        OriginalArrangementSegment(int(row['staff_id']), row['assigned_start_date'], row['assigned_end_date'])
        for row in rows
    )
    if confirmed_version is not None:
        if (not confirmed_dates or (actual_start is not None and actual_start != confirmed_dates[0])):
            raise ValueError('automatic_first_schedule_source_changed')
        intent = original_first_schedule_intent(
            confirmed_dates[0], days, '連續服務', (), (), segments,
            authoritative_service_dates=confirmed_dates,
        )
        return AutomaticArrangementProposal(case_no, plan_id, version, True, 0, intent)
    start = actual_start if actual_start is not None else order['start_date']
    cursor.execute('SELECT c.service_type,o.custom_rest_dates FROM orders o '
                   'JOIN clients c ON c.case_no=o.case_no WHERE o.case_no=%s' + suffix, (case_no,))
    client = cursor.fetchone()
    mode = canonical_service_mode(client['service_type']) if client else None
    rest = _special_holiday_dates(client['custom_rest_dates']) if client else None
    if type(start) is not date or mode is None or rest is None:
        raise ValueError('automatic_first_schedule_source_incomplete')
    horizon = max(max(row['assigned_end_date'] for row in rows), start + timedelta(days=days * 4 + len(rest) + 30))
    try:
        holidays = MySqlSchedulingHolidayQuery(connection).query(start, horizon, lock=lock)
    except HolidayCalendarUnavailable as error:
        raise ValueError('automatic_first_schedule_calendar_unavailable') from error
    intent = original_first_schedule_intent(start, days, mode, rest,
        tuple(item.holiday_date for item in holidays.holidays), segments)
    if actual_start is not None and min(day for segment in intent.segments for day in segment.official_service_dates) != actual_start:
        raise ValueError('automatic_first_schedule_source_changed')
    if max(day for segment in intent.segments for day in segment.official_service_dates) > horizon:
        raise ValueError('automatic_first_schedule_calendar_horizon')
    return AutomaticArrangementProposal(case_no, plan_id, version, True, 0, intent)


def require_automatic_first_schedule_intent(
    connection: Any, cursor: Any, case_no: str, intent: AssignmentPlanIntent, *, lock: bool,
    queued_identity: tuple[IdempotencyKey, PreviewFingerprint] | None = None,
) -> None:
    order = select_order(cursor, case_no, lock=lock)
    cursor.execute('SELECT schedule.id FROM scheduling_aggregates a '
                   'JOIN staff_schedule schedule ON schedule.generation_id=a.effective_generation_id '
                   'WHERE a.case_no=%s AND schedule.is_work_day=1 LIMIT 1' + (' FOR UPDATE' if lock else ''),
                   (case_no,))
    if cursor.fetchone() is not None:
        raise ValueError('automatic_first_schedule_already_effective')
    proposal = read_original_first_schedule(connection, cursor, order, lock=lock)
    if not proposal.confirmed:
        raise ValueError('automatic_first_schedule_deposit_required')
    if queued_identity is not None:
        key, preview = queued_identity
        if automatic_arrangement_identity(proposal, preview.value) != key.value:
            raise ValueError('automatic_first_schedule_source_changed')
    if proposal.intent != intent:
        raise ValueError('automatic_first_schedule_source_changed')


class MySqlAutomaticServiceArrangementSource:
    def __init__(self, connection: Any, assignment_application: Any) -> None:
        self.connection = connection
        self.assignments = assignment_application

    def proposal(self, case_no: str, plan_id: int) -> AutomaticArrangementProposal:
        facts = self.assignments.query(case_no).assignment_plan
        dated = tuple(assignment for assignment in facts.effective_assignments if assignment.official_service_dates)
        if dated:
            if len(dated) != len(facts.effective_assignments):
                raise ValueError('effective_assignment_missing_service_days')
            return AutomaticArrangementProposal(case_no, plan_id, 0, False, len(dated), None)
        with self.connection.cursor() as cursor:
            order = select_order(cursor, case_no, lock=False)
            return read_original_first_schedule(self.connection, cursor, order, lock=False, expected_plan_id=plan_id)

    def pending(self, after_case_no: str, limit: int) -> tuple[tuple[str, int], ...]:
        if not 1 <= limit <= 200:
            raise ValueError('automatic arrangement page size is invalid')
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,MAX(p.id) AS plan_id FROM orders o "
                "JOIN caregiver_matching_plans p ON p.case_no=o.case_no AND p.is_active=1 "
                "AND p.status='accepted' AND " + _CURRENT_ROUND_RECOMMENDATION_SQL + " WHERE o.case_no>%s "
                "AND o.status IN ('洽談中','訂單成立') "
                "AND NOT EXISTS (SELECT 1 FROM order_service_data_locks lock_row WHERE lock_row.case_no=o.case_no) "
                "AND NOT EXISTS (SELECT 1 FROM scheduling_aggregates a JOIN staff_schedule schedule "
                "ON schedule.generation_id=a.effective_generation_id AND schedule.is_work_day=1 "
                "WHERE a.case_no=o.case_no) GROUP BY o.case_no ORDER BY o.case_no LIMIT %s", (after_case_no, limit))
            return tuple((str(row['case_no']), int(row['plan_id'])) for row in cursor.fetchall())

    def job_state(self, identity: str) -> tuple[str, str] | None:
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT job_id,status FROM background_jobs WHERE command_identity=%s', (identity,))
            row = cursor.fetchone()
        return None if row is None else (row['job_id'], row['status'])
