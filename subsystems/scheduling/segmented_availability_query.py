"""
File: segmented_availability_query.py
Description: 讀取媒合可用性 fresh facts，遇到來源未備妥時 fail closed，再產生候選結果。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterator, List

from domains.orders.terms import ServiceTimeTerms
from domains.scheduling.assignment_plan import (
    ShiftOccupancyConflict,
    StaffOccupancyFact,
    service_shift_may_overlap,
    shift_occupancy_conflict,
)
from domains.scheduling.matching_communication import (
    CandidateMatchingError, candidate_inquiry_period, matching_max_span_days,
)

from domains.scheduling.staff_matching_preferences import (
    region_condition,
    weekly_service_condition,
)
from domains.scheduling.waiting_deposit_lock import (
    WaitingDepositOccupancyKind,
    WaitingDepositSegment,
    project_waiting_deposit_occupancy,
)
from subsystems.scheduling.segmented_availability import (
    derive_segment_availability,
)
from subsystems.scheduling.proposed_weekly_service_projection import matching_service_date_bounds
from subsystems.scheduling.ports import (
    SegmentedAvailabilityFactsPort,
    unconfigured_connection_factory,
)


get_connection = unconfigured_connection_factory


def _as_optional_date(value: Any, field_name: str) -> date:
    """Normalize date-like input coming from caller/database boundary fields."""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        if len(value) != 10 or value[4] != "-" or value[7] != "-":
            raise ValueError(f"{field_name} must be a date")
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"{field_name} must be a date") from exc
    raise ValueError(f"{field_name} must be a date")


def _expand_assignment_days(
    assignment: Dict[str, Any],
    window_start: date,
    window_end: date,
) -> list[Dict[str, Any]]:
    assignment_id = assignment["id"]
    staff_id = assignment["staff_id"]
    start = _as_optional_date(assignment["assigned_start_date"], "case_staff_assignments.assigned_start_date")
    end = _as_optional_date(assignment["assigned_end_date"], "case_staff_assignments.assigned_end_date")

    if start > end:
        raise ValueError("case_staff_assignments.assigned_start_date cannot be after assigned_end_date")

    cursor = start
    segment_start = max(start, window_start)
    segment_end = min(end, window_end)
    if segment_start > segment_end:
        return []

    blocked: list[dict[str, Any]] = []
    while cursor <= segment_end:
        if cursor >= segment_start:
            blocked.append(
                {
                    "assignment_id": int(assignment_id),
                    "staff_id": int(staff_id),
                    "work_date": cursor.isoformat(),
                    "reason_code": "assignment",
                }
            )
        cursor = cursor + timedelta(days=1)

    return blocked


def search_segmented_caregiver_availability(
    case_no: str,
    segment_count: int,
    segment_drafts: List[dict],
    as_of: Any,
    facts_port: SegmentedAvailabilityFactsPort | None = None,
    filter_policy: dict[str, Any] | None = None,
    include_candidate_options: bool = True,
    *,
    include_occupancy_periods: bool = False,
) -> Dict[str, Any]:
    return _search_availability(
        case_no,
        segment_count,
        segment_drafts,
        as_of,
        facts_port,
        filter_policy,
        inquiry=False,
        include_candidate_options=include_candidate_options,
        include_waiting_deposit_locks=True,
        include_occupancy_periods=include_occupancy_periods,
    )


def _inquiry_confirmed_service_date_bounds(
    loaded_facts: dict[str, Any],
    order_row: dict[str, Any],
) -> tuple[date, date] | None:
    """Return min/max confirmed service dates only when they match order service_days."""
    raw_dates = loaded_facts.get("confirmed_service_dates") or ()
    service_days = order_row.get("service_days")
    if not raw_dates or isinstance(service_days, bool) or not isinstance(service_days, int) or service_days <= 0:
        return None
    try:
        parsed_dates = tuple(
            _as_optional_date(row["service_date"], "confirmed_service_date")
            for row in raw_dates
        )
        return matching_service_date_bounds(parsed_dates, service_days)
    except ValueError:
        return None


def search_candidate_inquiry_availability(
    case_no: str,
    segment_drafts: List[dict],
    as_of: Any,
    facts_port: SegmentedAvailabilityFactsPort | None = None,
    filter_policy: dict[str, Any] | None = None,
    *,
    include_waiting_deposit_locks: bool = True,
    include_assignment_dates: bool = False,
) -> Dict[str, Any]:
    """Check the inquiry window using complete saved service dates, falling back to planned order bounds."""
    return _search_availability(
        case_no,
        1,
        segment_drafts,
        as_of,
        facts_port,
        filter_policy,
        inquiry=True,
        include_candidate_options=True,
        include_waiting_deposit_locks=include_waiting_deposit_locks,
        include_assignment_dates=include_assignment_dates,
    )


def _search_availability(
    case_no,
    segment_count,
    segment_drafts,
    as_of,
    facts_port,
    filter_policy,
    *,
    inquiry,
    include_candidate_options,
    include_waiting_deposit_locks,
    include_occupancy_periods=False,
    include_assignment_dates: bool = False,
):
    """Search for segmented caregiver availability for a single case."""
    if not case_no:
        raise ValueError("case_no is required")
    if not isinstance(segment_count, int) or isinstance(segment_count, bool) or segment_count not in (1, 2, 3, 4):
        raise ValueError("segment_count must be 1, 2, 3, or 4")

    # Ensure `as_of` comes from caller and is a valid date representation.
    _as_optional_date(as_of, "as_of")

    if not isinstance(segment_drafts, list):
        raise ValueError("segment_drafts must be a list")

    if facts_port is None:
        raise RuntimeError("segmented availability facts port is not configured")
    facts = facts_port
    loaded_facts = facts.load_case_facts(case_no)
    order_row = loaded_facts["order"]
    if not order_row:
        raise ValueError("case not found")
    if order_row["status"] not in {"洽談中", "訂單成立"}:
        raise ValueError("case is not in negotiation stage")
    # Legacy filter keys remain accepted by the transport. Service preferences
    # are informational and never remove an otherwise eligible candidate.
    del filter_policy

    if inquiry and (order_row.get("start_date") is None or order_row.get("end_date") is None):
        raise CandidateMatchingError("candidate_inquiry_dates_missing")
    try:
        planned_start = _as_optional_date(order_row["start_date"], "planned_start_date")
        planned_end = _as_optional_date(order_row["end_date"], "planned_end_date")
    except ValueError as error:
        if inquiry:
            raise CandidateMatchingError("candidate_inquiry_dates_invalid") from error
        raise
    max_span_days = matching_max_span_days(order_row.get("service_days"))
    if inquiry:
        candidate_inquiry_period(planned_start, planned_end, max_span_days=max_span_days)
    if planned_start > planned_end:
        raise ValueError("planned_start_date cannot be after planned_end_date")
    official_dates: tuple[date, ...] = ()
    if inquiry:
        confirmed_bounds = _inquiry_confirmed_service_date_bounds(loaded_facts, order_row)
        if confirmed_bounds is not None:
            planned_start, planned_end = candidate_inquiry_period(*confirmed_bounds, max_span_days=max_span_days)
    elif loaded_facts.get("confirmed_service_dates"):
        official_dates = tuple(
            _as_optional_date(row["service_date"], "confirmed_service_date")
            for row in loaded_facts["confirmed_service_dates"]
        )
        planned_start, planned_end = matching_service_date_bounds(
            official_dates, int(order_row["service_days"]),
        )
    if not inquiry:
        service_days = int(order_row["service_days"])
        if service_days <= 0:
            raise ValueError("service_days must be positive")
        if (planned_end - planned_start).days + 1 > matching_max_span_days(service_days):
            raise ValueError("service period exceeds the Orders selectable range")

    candidate_rows = loaded_facts["staff_rows"]
    matching_conditions = {
        int(row["id"]): _staff_matching_conditions(row, order_row)
        for row in candidate_rows
    }
    filter_results = {
        staff_id: {key: value["status"] == "matched" for key, value in conditions.items()}
        for staff_id, conditions in matching_conditions.items()
    }
    candidate_staff_ids = [row["id"] for row in candidate_rows if row is not None and "id" in row]
    if inquiry and len(segment_drafts) == 1 and isinstance(segment_drafts[0], dict):
        draft = segment_drafts[0]
        staff_id = draft.get("staff_id")
        if staff_id is not None and staff_id not in candidate_staff_ids:
            raise CandidateMatchingError("candidate_staff_not_active")
        try:
            draft_start_value, draft_end_value = draft.get("start_date"), draft.get("end_date")
            draft_start = planned_start if draft_start_value is None else _as_optional_date(draft_start_value, "start_date")
            draft_end = planned_end if draft_end_value is None else _as_optional_date(draft_end_value, "end_date")
        except ValueError as error:
            raise CandidateMatchingError("candidate_inquiry_dates_invalid") from error
        candidate_inquiry_period(draft_start, draft_end, max_span_days=max_span_days)
    assignments = loaded_facts["assignments"]
    occupancy_periods: dict[tuple[int, str, str], set[tuple[str, str]]] = {}

    def add_period(staff_id, day, reason, start, end):
        if include_occupancy_periods:
            key = (int(staff_id), day, reason)
            occupancy_periods.setdefault(key, set()).add((start, end))

    assignment_schedule_days: list[dict[str, Any]] = []
    evidence: dict[tuple[int, str, str], list[dict[str, Any]]] = {}

    def record(item, row, interval=None):
        key = (int(item["staff_id"]), item["work_date"], item["reason_code"])
        detail = {
            "case_no": row.get("case_no"),
            "actual_start_date": _as_optional_date(row["actual_start_date"], "actual_start_date").isoformat() if row.get("actual_start_date") else None,
            "service_start_at": interval[0].isoformat() if interval else None,
            "service_end_at": interval[1].isoformat() if interval else None,
        }
        if include_assignment_dates:
            start, end = row.get("assigned_start_date"), row.get("assigned_end_date")
            if start is not None and end is not None:
                detail["assignment_start_date"] = _as_optional_date(start, "assigned_start_date").isoformat()
                detail["assignment_end_date"] = _as_optional_date(end, "assigned_end_date").isoformat()
        evidence.setdefault(key, []).append(detail)
        assignment_schedule_days.append(item)

    def span(first, last, terms=None):
        if terms:
            start = terms.service_interval(first)
            end = terms.service_interval(last)
            if start and end:
                return start[0], end[1]
        return None

    for assignment in assignments:
        if assignment.get("case_no") != case_no:
            for item in _expand_assignment_days(assignment, planned_start, planned_end):
                record({**item, "reason_code": "assignment"}, assignment)
    wanted_time = order_row.get("service_time")
    for row in loaded_facts["schedule_rows"]:
        if row.get("case_no") == case_no and row.get("source_confirmed"):
            continue
        for day, interval, conflict in _matching_shifts(row, "work_date", wanted_time, planned_start, planned_end):
            reason = "schedule" if conflict is ShiftOccupancyConflict.BLOCKING else "requires_review"
            record({
                "assignment_id": row["assignment_id"],
                "staff_id": row["staff_id"],
                "work_date": day.isoformat(),
                "reason_code": reason,
            }, row, interval)
            if include_occupancy_periods and interval is not None:
                add_period(row["staff_id"], day.isoformat(), reason, *map(_format_shift_time, interval))
        if row.get("case_no") != case_no and row.get("service_hours_override") is None:
            service_date = _as_optional_date(row["work_date"], "work_date")
            if planned_start <= service_date <= planned_end:
                fact = StaffOccupancyFact(
                    int(row["staff_id"]),
                    service_date,
                    str(row.get("case_no") or "legacy_schedule"),
                    row.get("service_time"),
                    source_confirmed=bool(row.get("source_confirmed")),
                )
                if shift_occupancy_conflict(service_date, wanted_time, fact, block_unknown_shift=True) is None:
                    interval = fact.service_time.service_interval(service_date) if fact.service_time else None
                    record({
                        "assignment_id": row["assignment_id"],
                        "staff_id": row["staff_id"],
                        "work_date": service_date.isoformat(),
                        "reason_code": "same_day_other_shift",
                    }, row, interval)
                    if include_occupancy_periods and interval is not None:
                        add_period(
                            row["staff_id"],
                            service_date.isoformat(),
                            "same_day_other_shift",
                            *map(_format_shift_time, interval),
                        )
    for row in loaded_facts["legacy_schedule_rows"]:
        if row.get("case_no") == case_no:
            continue
        for day, _, _ in _matching_shifts(row, "work_date", wanted_time, planned_start, planned_end):
            record({
                "staff_id": row["staff_id"],
                "work_date": day.isoformat(),
                "reason_code": "legacy_schedule",
            }, row)
    for row in loaded_facts["buffer_rows"]:
        assignment_schedule_days.append(
            {
                "assignment_id": row["assignment_id"],
                "staff_id": row["staff_id"],
                "work_date": _as_optional_date(
                    row["buffer_date"], "scheduling_buffer_days.buffer_date"
                ).isoformat(),
                "reason_code": "buffer",
            }
        )
    for row in loaded_facts.get("staff_unavailability_rows") or []:
        blocks = _expand_staff_unavailability_days(row, planned_start, planned_end, wanted_time)
        assignment_schedule_days.extend(blocks)
        if include_occupancy_periods and blocks:
            start = _as_optional_date(row["start_date"], "staff_unavailability.start_date")
            end = _as_optional_date(row["end_date"], "staff_unavailability.end_date") if row.get("end_date") is not None else None
            for block in blocks:
                add_period(block["staff_id"], block["work_date"], block["reason_code"],
                           start.isoformat(), end.isoformat() if end else "未定")
    for row in loaded_facts.get("historical_reservation_rows") or []:
        if row["case_no"] == case_no:
            continue
        first = _as_optional_date(row["start_date"], "historical_reservation.start_date")
        last = _as_optional_date(row["end_date"], "historical_reservation.end_date")
        terms = row.get("service_time")
        fact = StaffOccupancyFact(int(row["staff_id"]), first, row["case_no"], terms, all_day=terms is None, block_end=last)
        start = max(first - timedelta(days=1), planned_start)
        end = min(last + timedelta(days=1), planned_end)
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            if service_shift_may_overlap(day, wanted_time, fact):
                record({
                    "staff_id": fact.staff_id,
                    "work_date": day.isoformat(),
                    "reason_code": "historical_reservation",
                }, row, span(first, last, terms))
                add_period(fact.staff_id, day.isoformat(), "historical_reservation", first.isoformat(), last.isoformat())

    active_lock_days = []
    for row in loaded_facts["active_lock_rows"]:
        if row.get("case_no") == case_no or not row["active_marker"]:
            continue
        is_established = row.get("order_status") in {"訂單成立", "服務中"}
        if not include_waiting_deposit_locks and not is_established:
            continue
        for day, interval, conflict in _matching_shifts(row, "lock_date", wanted_time, planned_start, planned_end):
            if is_established:
                reason = "established_order_lock" if conflict is ShiftOccupancyConflict.BLOCKING else "requires_review"
                record({
                    "staff_id": row["staff_id"],
                    "work_date": day.isoformat(),
                    "reason_code": reason,
                }, row, interval)
                if include_occupancy_periods and interval is not None:
                    add_period(row["staff_id"], day.isoformat(), reason, *map(_format_shift_time, interval))
            else:
                active_lock_days.append({"staff_id": row["staff_id"], "lock_date": day.isoformat(), "active_marker": row["active_marker"]})
                evidence.setdefault((int(row["staff_id"]), day.isoformat(), "active_lock"), []).append({
                    "case_no": row.get("case_no"),
                    "actual_start_date": _as_optional_date(row["actual_start_date"], "actual_start_date").isoformat() if row.get("actual_start_date") else None,
                    "service_start_at": interval[0].isoformat() if interval else None,
                    "service_end_at": interval[1].isoformat() if interval else None,
                })
                if include_occupancy_periods and interval is not None:
                    add_period(row["staff_id"], day.isoformat(), "active_lock", *map(_format_shift_time, interval))
    active_lock_days.extend(
        _active_waiting_buffer_days(
            loaded_facts["waiting_buffer_rows"], planned_start, planned_end
        )
    )

    # Higher-priority negotiation evidence suppresses only the same person's
    # same-case, same-date advisory; it never removes another case's evidence.
    represented_negotiations = {
        (staff_id, detail["case_no"], day)
        for (staff_id, day, reason), details in evidence.items()
        if reason == "active_lock"
        for detail in details
    }
    for rows_key, reason in (
        ("recommended_plan_rows", "recommended_pending_deposit"),
        ("candidate_contact_rows", "candidate_contact_active"),
    ):
        for row in loaded_facts.get(rows_key, ()):
            if row["case_no"] == case_no:
                continue
            raw_confirmed = row.get("confirmed_service_dates") or ()
            confirmed_days = {
                _as_optional_date(
                    item["service_date"] if isinstance(item, dict) else item,
                    "confirmed_service_date",
                )
                for item in raw_confirmed
            }
            if reason == "candidate_contact_active" and confirmed_days:
                first, last = min(confirmed_days), max(confirmed_days)
            else:
                first = _as_optional_date(row["assigned_start_date"], "assigned_start_date")
                last = _as_optional_date(row["assigned_end_date"], "assigned_end_date")
            start, end = max(first, planned_start), min(last, planned_end)
            if start > end:
                continue
            terms = row.get("service_time")
            staff_id = int(row["staff_id"])
            for offset in range((end - start).days + 1):
                day = start + timedelta(days=offset)
                if confirmed_days and day not in confirmed_days:
                    continue
                key = (staff_id, row["case_no"], day.isoformat())
                if key in represented_negotiations:
                    continue
                represented_negotiations.add(key)
                record({"staff_id": staff_id, "work_date": key[2], "reason_code": reason},
                       row, terms.service_interval(day) if terms else None)

    if official_dates:
        demand_days = {day.isoformat() for day in official_dates}
        assignment_schedule_days = [row for row in assignment_schedule_days if row["work_date"] in demand_days]
        active_lock_days = [row for row in active_lock_days if row["lock_date"] in demand_days]

    required_service_dates = ()
    if include_candidate_options:
        required_service_dates = (
            tuple(
                planned_start + timedelta(days=offset)
                for offset in range((planned_end - planned_start).days + 1)
            )
            if inquiry
            else _required_service_dates(official_dates)
        )
    result = derive_segment_availability(
        planned_start_date=planned_start.isoformat(),
        planned_end_date=planned_end.isoformat(),
        segment_count=segment_count,
        segment_drafts=segment_drafts,
        candidate_staff_ids=candidate_staff_ids,
        assignment_schedule_days=assignment_schedule_days,
        active_lock_days=active_lock_days,
    )
    conflicts = [
        {**conflict, **detail}
        for conflict in result["conflicts"]
        for detail in evidence.get((conflict["staff_id"], conflict["work_date"], conflict["reason_code"]), ({},))
    ]
    return {
        "case_no": order_row["case_no"],
        "planned_start_date": result["validated_input"]["planned_start_date"],
        "planned_end_date": result["validated_input"]["planned_end_date"],
        "feasibility": "complete" if result["complete_combinations"] else "partial",
        "complete_combinations": result["complete_combinations"],
        "segment_candidates": result["segment_candidates"],
        "candidate_options": (
            _candidate_options(
                result["segment_candidates"],
                candidate_rows,
                required_service_dates,
                segment_drafts,
                int(order_row.get("scheduling_version") or 0),
                filter_results,
                matching_conditions=matching_conditions,
                include_unavailable=inquiry,
            )
            if include_candidate_options
            else []
        ),
        "conflicts": conflicts,
        **({"occupancy_periods": occupancy_periods} if include_occupancy_periods else {}),
    }


def _required_service_dates(official_dates: tuple[date, ...]) -> tuple[date, ...]:
    if official_dates:
        return official_dates
    # A planned interval is not an exact service-date set: it can include fixed
    # rest days, holidays, and adjusted leave.  Treating every calendar day as
    # a formal service day would let matching create a plan that cannot conserve
    # ``orders.service_days`` through contract and assignment conversion.
    raise ValueError("official_service_dates_incomplete")


def _matching_shifts(
    row: dict[str, Any],
    date_field: str,
    wanted_time: ServiceTimeTerms | None,
    first: date,
    last: date,
) -> Iterator[tuple[date, tuple[datetime, datetime] | None, ShiftOccupancyConflict]]:
    service_date = _as_optional_date(row[date_field], date_field)
    fact = StaffOccupancyFact(
        int(row["staff_id"]), service_date, str(row.get("case_no") or "legacy_schedule"),
        None if row.get("service_hours_override") is not None else row.get("service_time"),
        coordinated=row.get("service_hours_override") is not None,
        source_confirmed=bool(row.get("source_confirmed")),
    )
    interval = fact.service_time.service_interval(service_date) if fact.service_time else None
    for offset in (-1, 0, 1):
        day = service_date + timedelta(days=offset)
        if first <= day <= last and (conflict := shift_occupancy_conflict(day, wanted_time, fact, block_unknown_shift=True)) is not None:
            yield day, interval, conflict


def _format_shift_time(value: datetime) -> str:
    precision = "auto" if value.second or value.microsecond else "minutes"
    return value.replace(tzinfo=None).isoformat(sep=" ", timespec=precision)


def _expand_staff_unavailability_days(row, window_start, window_end, wanted_time=None):
    block_start = _as_optional_date(row["start_date"], "staff_unavailability.start_date")
    start = max(block_start - timedelta(days=1 if wanted_time else 0), window_start)
    raw_end = row.get("end_date")
    block_end = _as_optional_date(raw_end, "staff_unavailability.end_date") if raw_end is not None else None
    end = min(block_end or window_end, window_end)
    if start > end:
        return []
    block = StaffOccupancyFact(
        int(row["staff_id"]), block_start, "staff_unavailability", all_day=True, block_end=block_end,
    )
    results = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        conflict = shift_occupancy_conflict(day, wanted_time, block)
        if conflict is None:
            continue
        result = {"staff_id": block.staff_id, "work_date": day.isoformat(), "reason_code": "requires_review"}
        if conflict is ShiftOccupancyConflict.BLOCKING:
            result.update(availability_block_id=int(row["id"]), reason_code="staff_unavailability")
        results.append(result)
    return results


def _candidate_options(candidate_rows, staff_rows, required_service_dates, segment_drafts,
                       scheduling_version, filter_results, *, matching_conditions, include_unavailable=False):
    staff_names = {
        int(row["id"]): str(row.get("name") or "")
        for row in staff_rows
        if row and row.get("id") is not None
    }
    staff_union_numbers = {int(row['id']): row.get('union_no') for row in staff_rows if row and row.get('id') is not None}
    options = {}
    for candidate in candidate_rows:
        key = (int(candidate["segment_index"]), int(candidate["staff_id"]))
        option = options.setdefault(
            key,
            {
                "segment_index": key[0],
                "staff_id": key[1],
                "staff_name": staff_names.get(key[1], ""),
                "staff_union_no": staff_union_numbers.get(key[1]),
                "coverage_day_count": 0,
                "available_ranges": [],
                "filter_results": filter_results.get(key[1], {}),
                "matching_conditions": matching_conditions[key[1]],
            },
        )
        start_date = _as_optional_date(candidate["start_date"], "candidate.start_date")
        end_date = _as_optional_date(candidate["end_date"], "candidate.end_date")
        option["available_ranges"].append(
            {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()}
        )
    if include_unavailable:
        selected_staff = segment_drafts[0].get("staff_id") if segment_drafts else None
        for staff_id, staff_name in staff_names.items():
            if selected_staff is not None and staff_id != selected_staff:
                continue
            options.setdefault((0, staff_id), {
                "segment_index": 0, "staff_id": staff_id, "staff_name": staff_name,
                "staff_union_no": staff_union_numbers.get(staff_id),
                "coverage_day_count": 0, "available_ranges": [],
                "filter_results": filter_results.get(staff_id, {}),
                "matching_conditions": matching_conditions[staff_id],
            })
    return [_coverage_view(options[key], required_service_dates, segment_drafts,
                           scheduling_version) for key in sorted(options)]


def _filter_policy(raw):
    values = dict(raw or {})
    return {
        "schedule": bool(values.get("schedule", True)),
        "region": bool(values.get("region", True)),
        "preferred_service_days": bool(values.get("preferred_service_days", True)),
        "cooking": bool(values.get("cooking", True)),
        "daily_service_hours": bool(values.get("daily_service_hours", True)),
        "preferred_service_days_tolerance": int(
            values.get("preferred_service_days_tolerance", 0)
        ),
        "enabled_preference_keys": tuple(
            str(item) for item in values.get("enabled_preference_keys", ())
        ),
    }


def _staff_matching_conditions(staff, order):
    location = " ".join(str(order.get(key) or "").strip() for key in ("city", "address")).strip()
    conditions = {
        "region": region_condition(location, staff.get("regions") or ()),
        "preferred_service_days": weekly_service_condition(order.get("service_type"), staff.get("rest_schedule") or ()),
    }
    result = {key: {"status": condition.status, "required_value": condition.required_value,
                    "staff_values": list(condition.staff_values)} for key, condition in conditions.items()}
    # Matching can consume the address without copying a home address into every
    # candidate's display projection.
    result["region"]["required_value"] = str(order.get("city") or "").strip() or ("依案件服務地址" if location else None)
    return result


def _staff_filter_results(staff, order, policy):
    """Compatibility projection; callers must use matching_conditions for unknowns."""
    return {key: condition["status"] == "matched" for key, condition in _staff_matching_conditions(staff, order).items()}


def _passes_enabled_filters(results, policy, *, include_preferences=False):
    """Service preferences are hints, including for callers with legacy flags."""
    return True


def _coverage_view(option, required_service_dates, segment_drafts, scheduling_version):
    supported = tuple(service_date for service_date in required_service_dates
                      if any(_as_optional_date(interval["start_date"], "range.start") <= service_date <=
                             _as_optional_date(interval["end_date"], "range.end")
                             for interval in option["available_ranges"]))
    draft = segment_drafts[option["segment_index"]] if option["segment_index"] < len(segment_drafts) else {}
    segment_start = _as_optional_date(draft.get("start_date"), "segment.start") if draft.get("start_date") else required_service_dates[0]
    segment_end = _as_optional_date(draft.get("end_date"), "segment.end") if draft.get("end_date") else required_service_dates[-1]
    required_segment = tuple(day for day in required_service_dates if segment_start <= day <= segment_end)
    supported_segment = set(supported)
    uncovered = tuple(day for day in required_segment if day not in supported_segment)
    return {
        **option,
        "coverage_day_count": len(supported),
        "case_period_start": required_service_dates[0].isoformat(),
        "case_period_end": required_service_dates[-1].isoformat(),
        "required_service_dates": [day.isoformat() for day in required_service_dates],
        "supported_service_dates": [day.isoformat() for day in supported],
        "supported_ranges": _date_ranges(supported),
        "supported_day_count": len(supported),
        "required_day_count": len(required_service_dates),
        "full_case_coverage": len(supported) == len(required_service_dates),
        "selected_segment_start": segment_start.isoformat(),
        "selected_segment_end": segment_end.isoformat(),
        "full_selected_segment_coverage": not uncovered,
        "uncovered_segment_dates": [day.isoformat() for day in uncovered],
        "source_scheduling_version": scheduling_version,
    }


def _date_ranges(dates):
    if not dates:
        return []
    ranges, start, previous = [], dates[0], dates[0]
    for current in dates[1:]:
        if current == previous + timedelta(days=1):
            previous = current
            continue
        ranges.append({"start_date": start.isoformat(), "end_date": previous.isoformat(),
                       "service_day_count": (previous - start).days + 1})
        start = previous = current
    ranges.append({"start_date": start.isoformat(), "end_date": previous.isoformat(),
                   "service_day_count": (previous - start).days + 1})
    return ranges


def _active_waiting_buffer_days(rows, window_start, window_end):
    buffer_days = []
    for row in rows:
        segment = WaitingDepositSegment(
            int(row["segment_id"]),
            int(row["staff_id"]),
            _as_optional_date(
                row["assigned_start_date"],
                "matching_plan_segment.assigned_start_date",
            ),
            _as_optional_date(
                row["assigned_end_date"],
                "matching_plan_segment.assigned_end_date",
            ),
        )
        occupancy = project_waiting_deposit_occupancy((segment,))
        buffer_days.extend(
            {
                "staff_id": item.staff_id,
                "lock_date": item.occupancy_date.isoformat(),
                "active_marker": 1,
                "reason_code": "buffer",
            }
            for item in occupancy
            if item.kind is WaitingDepositOccupancyKind.BUFFER
            and window_start <= item.occupancy_date <= window_end
        )
    return buffer_days
