"""
File: segmented_availability_repository.py
Description: 讀取分段媒合可用性事實，僅提供 lifecycle active 人員。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from typing import Any, Callable, Protocol

from domains.orders.actual_start import calculate_service_dates
from domains.scheduling.matching_communication import (
    CandidateMatchingError, candidate_inquiry_period, matching_max_span_days,
)
from infrastructure.mysql.order_terms_read_model import read_service_time_terms
from infrastructure.mysql.replacement_matching_query import require_candidate_matching_open
from infrastructure.mysql.scheduling_occupancy_facts import (
    FORMAL_SHIFT_SOURCE_CONFIRMED_SQL,
    FORMAL_SHIFT_SOURCE_JOINS,
    load_historical_reservation_rows, occupancy_service_time, resolve_effective_occupancy_row_times,
    resolve_waiting_lock_row_times,
)
from domains.orders.terms import canonical_service_mode
from subsystems.scheduling.proposed_weekly_service_projection import inquiry_confirmed_service_date_bounds


_ACTIVE_STAFF_SQL = (
    "FROM staff s LEFT JOIN staff_lifecycle_states lifecycle ON lifecycle.staff_id=s.id "
    "WHERE s.status='active' AND COALESCE(lifecycle.lifecycle_state,'active')='active'"
)


def lock_active_candidate_staff(cursor: Any, staff_ids: list[int]) -> None:
    placeholders = ",".join("%s" for _ in staff_ids)
    cursor.execute(
        f"SELECT s.id {_ACTIVE_STAFF_SQL} AND s.id IN ({placeholders}) ORDER BY s.id FOR UPDATE",
        tuple(staff_ids),
    )
    if len(cursor.fetchall()) != len(staff_ids):
        raise CandidateMatchingError("candidate_staff_not_active")


class SegmentedAvailabilityFactsPort(Protocol):
    def load_case_facts(self, case_no: str) -> dict[str, Any]: ...

    def list_assignment_plan_case_options(
        self, after_case_no: str | None, page_size: int
    ) -> tuple[tuple[dict[str, Any], ...], str | None]: ...


class MySqlSegmentedAvailabilityFactsRepository:
    def __init__(self, connection_factory: Callable[[], Any], *, candidate_inquiry: bool = False):
        self._connection_factory = connection_factory
        self._candidate_inquiry = candidate_inquiry

    def load_case_facts(self, case_no: str) -> dict[str, Any]:
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            order = self._load_order(cursor, case_no)
            if order and self._candidate_inquiry:
                require_candidate_matching_open(cursor, case_no)
            if not order or order["status"] not in {"洽談中", "訂單成立"}:
                return {"order": order}
            return self._load_negotiation_facts(cursor, order)
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def list_assignment_plan_case_options(
        self, after_case_no: str | None, page_size: int
    ) -> tuple[tuple[dict[str, Any], ...], str | None]:
        """List only cases that have the owner facts required by Assignment Plan."""

        cursor_case_no = _case_option_cursor(after_case_no)
        result_limit = _case_option_limit(page_size)
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT o.case_no,o.status AS order_status FROM orders o "
                "WHERE o.case_no>%s AND o.status IN ('洽談中','訂單成立') "
                "AND EXISTS ("
                "SELECT 1 FROM confirmed_service_date_versions v "
                "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
                "WHERE v.case_no=o.case_no AND v.is_current=1"
                ") ORDER BY o.case_no LIMIT %s",
                (cursor_case_no, result_limit),
            )
            rows = tuple(dict(row) for row in (cursor.fetchall() or ()))
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
        items = rows[:page_size]
        next_cursor = str(items[-1]["case_no"]) if len(rows) > page_size else None
        return items, next_cursor

    def _load_order(self, cursor: Any, case_no: str) -> dict[str, Any] | None:
        cursor.execute(
            "SELECT o.case_no, o.status, o.start_date, o.end_date,o.actual_start_date,"
            "o.service_days,o.service_hours_per_day,o.requires_cooking,o.custom_rest_dates,c.city,c.address,c.service_type,"
            "o.service_start_time,o.service_end_time,o.service_end_day_offset,"
            "COALESCE(g.aggregate_version, 0) AS scheduling_version "
            "FROM orders o JOIN clients c ON c.id=o.client_id "
            "LEFT JOIN scheduling_aggregates g ON g.case_no=o.case_no "
            "WHERE o.case_no = %s",
            (case_no,),
        )
        row = cursor.fetchone()
        return {**row, "service_time": read_service_time_terms(row)} if row else None

    def _load_negotiation_facts(self, cursor: Any, order: dict[str, Any]) -> dict[str, Any]:
        # end_date is an Orders projection, never an extra intake answer.
        # A missing persisted projection must not block the initial inquiry.
        order = dict(order)
        if self._candidate_inquiry:
            if order.get("start_date") is None:
                raise CandidateMatchingError("candidate_inquiry_dates_missing")
            try:
                self._derive_planned_end(order)
                start, end = _as_date(order["start_date"]), _as_date(order["end_date"])
            except (TypeError, ValueError, IndexError, OverflowError) as error:
                if str(error) == "matching_preference_source_not_ready":
                    raise
                raise CandidateMatchingError("candidate_inquiry_dates_invalid") from error
            max_span_days = matching_max_span_days(order.get("service_days"))
            candidate_inquiry_period(start, end, max_span_days=max_span_days)
        else:
            self._derive_planned_end(order)
        confirmed_service_dates = self._load_confirmed_service_dates(cursor, order["case_no"])
        if self._candidate_inquiry:
            confirmed_bounds = inquiry_confirmed_service_date_bounds(
                confirmed_service_dates, order.get("service_days"),
            )
            if confirmed_bounds is not None:
                start, end = candidate_inquiry_period(*confirmed_bounds, max_span_days=max_span_days)
            window_start, window_end = start.isoformat(), end.isoformat()
        else:
            window_start, window_end = _availability_window(order, confirmed_service_dates)
        shift_start = (_as_date(window_start) - timedelta(days=1)).isoformat()
        shift_end = (_as_date(window_end) + timedelta(days=1)).isoformat()
        return {
            "order": dict(order),
            "confirmed_service_dates": confirmed_service_dates,
            "staff_rows": self._load_active_staff(cursor),
            "assignments": self._load_assignments(cursor, window_start, window_end),
            "schedule_rows": self._load_assignment_schedule_rows(cursor, shift_start, shift_end),
            "legacy_schedule_rows": self._load_legacy_schedule_rows(cursor, shift_start, shift_end),
            "buffer_rows": self._load_buffer_rows(cursor, window_start, window_end),
            "active_lock_rows": self._load_active_lock_rows(cursor, shift_start, shift_end),
            "recommended_plan_rows": self._load_recommended_plan_rows(cursor, order["case_no"], window_start, window_end),
            "candidate_contact_rows": self._load_candidate_contact_rows(cursor, order["case_no"], window_start, window_end),
            "waiting_buffer_rows": self._load_waiting_buffer_rows(cursor, window_start, window_end),
            "staff_unavailability_rows": self._load_staff_unavailability_rows(
                cursor, shift_start, shift_end
            ),
            "historical_reservation_rows": [
                {**row, "service_time": read_service_time_terms(row)}
                for row in load_historical_reservation_rows(cursor, window_start=shift_start, window_end=shift_end)
            ],
        }

    @staticmethod
    def _derive_planned_end(order: dict[str, Any]) -> None:
        if order.get("end_date") is not None:
            return
        mode = canonical_service_mode(order.get("service_type"))
        if mode is None:
            raise ValueError("matching_preference_source_not_ready")
        rest_dates = order.get("custom_rest_dates") or ()
        if isinstance(rest_dates, str):
            rest_dates = json.loads(rest_dates)
        holidays = tuple(sorted({_as_date(value) for value in rest_dates}))
        order["end_date"] = calculate_service_dates(
            _as_date(order["start_date"]), int(order["service_days"]), mode, holidays,
        )[-1]

    def _load_confirmed_service_dates(self, cursor: Any, case_no: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT d.service_date FROM confirmed_service_date_versions v "
            "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
            "WHERE v.case_no=%s AND v.is_current=1 ORDER BY d.ordinal",
            (case_no,),
        )
        return cursor.fetchall() or []

    def _load_active_staff(self, cursor: Any) -> list[dict[str, Any]]:
        cursor.execute(f"SELECT s.id,s.name,s.union_no {_ACTIVE_STAFF_SQL} ORDER BY s.id")
        staff_rows = cursor.fetchall() or []
        by_id = {int(row["id"]): row for row in staff_rows}
        _attach_region_rows(cursor, by_id)
        _attach_capability_rows(
            cursor, by_id, "staff_weekly_rest", "rest_type", "custom_rest_detail", "rest_schedule"
        )
        return staff_rows

    def _load_assignments(self, cursor: Any, window_start: str, window_end: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT a.id, a.case_no, a.staff_id, a.assigned_start_date, a.assigned_end_date,o.actual_start_date,o.case_no AS owner_case_no FROM case_staff_assignments a LEFT JOIN orders o ON o.case_no=a.case_no "
            "WHERE (a.status IS NULL OR a.status NOT IN ('cancelled','replaced','completed')) "
            "AND a.generation_id IS NULL "
            "AND a.assigned_start_date <= %s AND a.assigned_end_date >= %s "
            "AND NOT EXISTS (SELECT 1 FROM staff_schedule s WHERE s.assignment_id=a.id "
            "AND s.staff_id=a.staff_id AND s.effective_marker=1 AND s.is_work_day=1) "
            "AND NOT (a.generation_id IS NULL AND EXISTS ("
            "SELECT 1 FROM order_lifecycle_state_events restart "
            "WHERE restart.case_no=a.case_no "
            "AND restart.trigger_event='orders_historical_precision_restart'))",
            (window_end, window_start),
        )
        return cursor.fetchall() or []

    def _load_assignment_schedule_rows(self, cursor: Any, window_start: str, window_end: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT s.assignment_id,COALESCE(s.case_no,a.case_no) AS case_no,s.staff_id,s.work_date,o.actual_start_date,"
            "a.assigned_start_date,a.assigned_end_date,s.service_hours_override,s.generation_id,"
            "o.pricing_override_event_id,o.service_days,o.service_hours_per_day,o.status AS order_status,"
            f"{FORMAL_SHIFT_SOURCE_CONFIRMED_SQL} AS source_confirmed,"
            "o.service_start_time,o.service_end_time,o.service_end_day_offset FROM staff_schedule s "
            "LEFT JOIN case_staff_assignments a ON a.id = s.assignment_id "
            "AND a.case_no=s.case_no AND a.staff_id=s.staff_id "
            "LEFT JOIN orders o ON o.case_no=a.case_no "
            + FORMAL_SHIFT_SOURCE_JOINS
            + "WHERE s.assignment_id IS NOT NULL AND s.work_date BETWEEN %s AND %s "
            "AND s.is_work_day=1 AND s.effective_marker=1 "
            "AND (g.id IS NULL OR g.effective_marker=1) "
            "AND (a.status IS NULL OR a.status NOT IN ('cancelled','replaced','completed'))",
            (window_start, window_end),
        )
        rows = resolve_effective_occupancy_row_times(cursor, tuple(cursor.fetchall() or ()), lock=False)
        return [{**row, "service_time": occupancy_service_time(row)} for row in rows]

    def _load_legacy_schedule_rows(self, cursor: Any, window_start: str, window_end: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT staff_id, case_no, work_date FROM staff_schedule "
            "WHERE assignment_id IS NULL AND is_work_day=1 AND effective_marker=1 AND work_date BETWEEN %s AND %s",
            (window_start, window_end),
        )
        return cursor.fetchall() or []

    def _load_buffer_rows(self, cursor: Any, window_start: str, window_end: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT assignment_id, staff_id, buffer_date FROM scheduling_buffer_days "
            "WHERE status = 'active' AND active_marker = 1 AND buffer_date BETWEEN %s AND %s",
            (window_start, window_end),
        )
        return cursor.fetchall() or []

    def _load_active_lock_rows(self, cursor: Any, window_start: str, window_end: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT d.staff_id,d.lock_date,d.active_marker,p.case_no,o.status AS order_status,o.actual_start_date,"
            "o.service_start_time,o.service_end_time,o.service_end_day_offset,o.pricing_override_event_id,h.id AS lock_id FROM caregiver_availability_lock_days d "
            "INNER JOIN caregiver_availability_locks h ON h.id = d.lock_id "
            "JOIN caregiver_matching_plans p ON p.id=h.plan_id JOIN orders o ON o.case_no=p.case_no "
            "WHERE h.status = 'active' AND h.is_active = 1 AND d.lock_date BETWEEN %s AND %s",
            (window_start, window_end),
        )
        rows = resolve_waiting_lock_row_times(cursor, tuple(cursor.fetchall() or ()), lock=False)
        return [{**row, "service_time": occupancy_service_time(row)} for row in rows]

    def _load_recommended_plan_rows(
        self, cursor: Any, case_no: str, window_start: str, window_end: str,
    ) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT s.staff_id,p.case_no,s.assigned_start_date,s.assigned_end_date,"
            "o.service_start_time,o.service_end_time,o.service_end_day_offset "
            "FROM caregiver_matching_plans p JOIN caregiver_matching_plan_segments s ON s.plan_id=p.id "
            "JOIN orders o ON o.case_no=p.case_no "
            "WHERE p.is_active=1 AND p.status IN ('draft','proposed') AND o.status='洽談中' "
            "AND p.case_no<>%s AND s.assigned_start_date<=%s AND s.assigned_end_date>=%s "
            "AND NOT EXISTS (SELECT 1 FROM caregiver_availability_locks l "
            "WHERE l.plan_id=p.id AND l.status='active' AND l.is_active=1)",
            (case_no, window_end, window_start),
        )
        rows = cursor.fetchall() or ()
        confirmed_by_case = _load_confirmed_dates_by_case(
            cursor, tuple(dict.fromkeys(str(row["case_no"]) for row in rows)),
        )
        return [
            {
                **row,
                "service_time": read_service_time_terms(row),
                "confirmed_service_dates": confirmed_by_case.get(str(row["case_no"]), ()),
            }
            for row in rows
        ]

    def _load_candidate_contact_rows(
        self, cursor: Any, case_no: str, window_start: str, window_end: str,
    ) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT e.staff_id,p.case_no,"
            "COALESCE(confirmed.min_date,e.service_start_date) AS assigned_start_date,"
            "COALESCE(confirmed.max_date,e.service_end_date) AS assigned_end_date "
            "FROM caregiver_candidate_contact_entries e JOIN caregiver_candidate_contact_pools p ON p.id=e.pool_id "
            "JOIN orders o ON o.case_no=p.case_no "
            "LEFT JOIN ("
            "SELECT v.case_no,MIN(d.service_date) AS min_date,MAX(d.service_date) AS max_date "
            "FROM confirmed_service_date_versions v "
            "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
            "WHERE v.is_current=1 GROUP BY v.case_no"
            ") confirmed ON confirmed.case_no=p.case_no "
            "WHERE e.active_marker=1 AND e.status IN ('active','selected') AND o.status='洽談中' "
            "AND p.case_no<>%s "
            "AND COALESCE(confirmed.min_date,e.service_start_date)<=%s "
            "AND COALESCE(confirmed.max_date,e.service_end_date)>=%s",
            (case_no, window_end, window_start),
        )
        rows = cursor.fetchall() or ()
        confirmed_by_case = _load_confirmed_dates_by_case(
            cursor, tuple(dict.fromkeys(str(row["case_no"]) for row in rows)),
        )
        return [
            {**row, "confirmed_service_dates": confirmed_by_case.get(str(row["case_no"]), ())}
            for row in rows
        ]

    def _load_waiting_buffer_rows(self, cursor: Any, window_start: str, window_end: str) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT days.segment_id, days.staff_id, "
            "MIN(days.lock_date) AS assigned_start_date, MAX(days.lock_date) AS assigned_end_date "
            "FROM caregiver_availability_locks header "
            "JOIN caregiver_availability_lock_days days ON days.lock_id = header.id "
            "WHERE header.status = 'active' AND header.is_active = 1 AND days.active_marker = 1 "
            "GROUP BY header.id, days.segment_id, days.staff_id "
            "HAVING MAX(days.lock_date) < %s AND DATE_ADD(MAX(days.lock_date), INTERVAL 7 DAY) >= %s",
            (window_end, window_start),
        )
        return cursor.fetchall() or []

    def _load_staff_unavailability_rows(
        self, cursor: Any, window_start: str, window_end: str
    ) -> list[dict[str, Any]]:
        cursor.execute(
            "SELECT id,staff_id,start_date,end_date FROM "
            "scheduling_staff_unavailability_blocks "
            "WHERE status='effective' AND start_date<=%s "
            "AND (end_date IS NULL OR end_date>=%s)",
            (window_end, window_start),
        )
        return cursor.fetchall() or []


def _availability_window(
    order: dict[str, Any], confirmed_service_dates: list[dict[str, Any]] | None = None
) -> tuple[str, str]:
    """Cover both planned bounds and every currently confirmed service date.

    A service-date owner may shift confirmed dates outside the order's original
    planning interval. Availability and assignment conflicts must still be
    read for those dates; otherwise a valid due-shift candidate is silently
    dropped before the typed matching owner can evaluate it.
    """
    starts = [_as_date(order["start_date"]), _as_date(order["end_date"])]
    dates = [
        _as_date(row["service_date"])
        for row in confirmed_service_dates or ()
        if row.get("service_date") is not None
    ]
    bounds = starts + dates
    return min(bounds).isoformat(), max(bounds).isoformat()


def _load_confirmed_dates_by_case(
    cursor: Any, case_nos: tuple[str, ...],
) -> dict[str, tuple[date, ...]]:
    if not case_nos:
        return {}
    placeholders = ",".join("%s" for _ in case_nos)
    cursor.execute(
        "SELECT v.case_no,d.service_date FROM confirmed_service_date_versions v "
        "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
        f"WHERE v.is_current=1 AND v.case_no IN ({placeholders}) "
        "ORDER BY v.case_no,d.ordinal",
        case_nos,
    )
    grouped: dict[str, list[date]] = {}
    for row in cursor.fetchall() or ():
        if row.get("service_date") is not None:
            grouped.setdefault(str(row["case_no"]), []).append(_as_date(row["service_date"]))
    return {key: tuple(values) for key, values in grouped.items()}


def _case_option_cursor(after_case_no: str | None) -> str:
    if after_case_no is None:
        return ""
    if not isinstance(after_case_no, str):
        raise TypeError("after_case_no must be a string or None")
    if not after_case_no or after_case_no.strip() != after_case_no:
        raise ValueError("after_case_no must be canonical")
    if len(after_case_no) > 50:
        raise ValueError("after_case_no exceeds database identity length")
    return after_case_no


def _case_option_limit(page_size: int) -> int:
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise TypeError("page_size must be an integer")
    if not 1 <= page_size <= 200:
        raise ValueError("page_size is outside the bounded query policy")
    return page_size + 1


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value), "%Y-%m-%d").date()


def _attach_grouped_rows(cursor, staff_by_id, table, value_column, target_key):
    cursor.execute(f"SELECT staff_id,{value_column} FROM {table}")
    for row in cursor.fetchall() or []:
        staff = staff_by_id.get(int(row["staff_id"]))
        if staff is not None:
            staff.setdefault(target_key, []).append(str(row[value_column]))


def _attach_capability_rows(cursor, staff_by_id, table, value_column, detail_column, target_key):
    cursor.execute(f"SELECT staff_id,{value_column},{detail_column} FROM {table}")
    for row in cursor.fetchall() or []:
        staff = staff_by_id.get(int(row["staff_id"]))
        if staff is not None:
            value = str(row[value_column])
            if target_key == "service_periods":
                from domains.staff.case_preference_manual import service_period_fields
                period = service_period_fields(value)
                if period["start_time"] is not None:
                    value = f"{period['service_hours']}小時"
            staff.setdefault(target_key, []).append((value, row.get(detail_column)))


def _attach_region_rows(cursor, staff_by_id):
    cursor.execute("SELECT staff_id,region_name,custom_region_detail FROM staff_regions")
    for row in cursor.fetchall() or []:
        staff = staff_by_id.get(int(row["staff_id"]))
        if staff is None:
            continue
        region_name = str(row["region_name"])
        custom_detail = row.get("custom_region_detail")
        if region_name == "其他" and custom_detail:
            region_name = str(custom_detail)
        staff.setdefault("regions", []).append(region_name)


def _json_object(value):
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, dict):
        raise ValueError("staff_matching_preference_value_invalid")
    return parsed
