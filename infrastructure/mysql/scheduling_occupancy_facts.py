"""MySQL facts shared by Scheduling availability and the locked generation writer."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import TypedDict, cast

from pymysql.cursors import DictCursor
from pymysql.err import OperationalError

from domains.orders.lifecycle import OrderLifecycleStatus
from domains.orders.service_day_quota import assign_service_day_quotas
from domains.orders.terms import ServiceTimeTerms
from domains.scheduling.assignment_plan import StaffOccupancyFact
from infrastructure.mysql.order_terms_read_model import read_service_time_terms


FORMAL_SHIFT_SOURCE_JOINS = (
    "LEFT JOIN scheduling_generations g ON g.id=s.generation_id "
    "LEFT JOIN scheduling_aggregates sa ON sa.case_no=a.case_no "
)
FORMAL_SHIFT_SOURCE_CONFIRMED_SQL = (
    "COALESCE(o.case_no IS NOT NULL AND s.case_no=a.case_no AND a.staff_id=s.staff_id "
    "AND a.generation_id=g.id AND g.case_no=a.case_no "
    "AND g.status='effective' AND g.effective_marker=1 "
    "AND sa.effective_generation_id=g.id,0)"
)


class _EffectiveOccupancyRow(TypedDict):
    source_id: int
    staff_id: int
    occupancy_date: date
    case_no: str
    actual_start_date: date | None
    service_hours_override: int | None
    source_confirmed: int
    generation_id: int | None


class CompletedOccupancyReadConflict(ValueError):
    """A concurrent transaction holds a source of formal completed occupancy."""


def _lock_suffix(lock):
    return " FOR UPDATE" if lock else ""


def load_case_service_time(cursor, case_no, *, lock):
    cursor.execute(
        "SELECT service_start_time,service_end_time,service_end_day_offset "
        "FROM orders WHERE case_no=%s" + _lock_suffix(lock),
        (case_no,),
    )
    row = cursor.fetchone()
    return read_service_time_terms(row) if row is not None else None


def load_case_service_day_quotas(cursor, case_no, *, lock):
    """Read the current plan from its immutable case-pricing event pointer."""
    cursor.execute(
        "SELECT case_no,pricing_override_event_id FROM orders WHERE case_no=%s" + _lock_suffix(lock),
        (case_no,),
    )
    row = cursor.fetchone()
    if not row or row.get("pricing_override_event_id") is None:
        return ()
    from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans
    return tuple(plan.quota for plan in load_case_ordered_service_plans(cursor, row, lock=lock))


def load_wanted_service_times(cursor, case_no, service_dates: tuple[date, ...], *, lock) -> dict[date, ServiceTimeTerms]:
    """Read requested whole-case confirmed dates, not a staff-local day subset.

    Callers already validate the proposed lock's complete current confirmation.
    A segmented plan requires exact quota/date conservation; an incomplete
    proposal is rejected rather than padded by the root scalar.
    """
    cursor.execute(
        "SELECT service_start_time,service_end_time,service_end_day_offset,case_no,pricing_override_event_id "
        "FROM orders WHERE case_no=%s" + _lock_suffix(lock),
        (case_no,),
    )
    row = cursor.fetchone()
    service_time = read_service_time_terms(row) if row is not None else None
    if service_time is None:
        raise ValueError("service_time_terms_incomplete")
    from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans
    plans = load_case_ordered_service_plans(cursor, row, lock=lock) if row.get("pricing_override_event_id") is not None else ()
    if not plans:
        return dict.fromkeys(service_dates, service_time)
    allocation = assign_service_day_quotas(tuple(plan.quota for plan in plans), service_dates)
    return {item.occurred_on: service_time.for_daily_hours(item.nominal_hours) for item in allocation}


def resolve_waiting_lock_row_times(cursor, rows, *, lock):
    """Resolve held lock occupancy using its complete persisted service days.

    Lock-day rows contain only service dates (buffer reservations are derived
    by the existing waiting lock workflow). Never allocate a filtered staff
    subset. If historic or stale lock days cannot conserve the current plan,
    retain a conservative 24h bound rather than guessing membership.
    """
    from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans

    cache = {}
    result = []
    for row in rows:
        if row.get("pricing_override_event_id") is None or row.get("active_marker", 1) != 1:
            result.append(row)
            continue
        key = (row["case_no"], row["lock_id"])
        if key not in cache:
            plans = load_case_ordered_service_plans(cursor, row, lock=lock)
            if not plans:
                cache[key] = (None, False)
            else:
                cursor.execute(
                    "SELECT lock_date FROM caregiver_availability_lock_days "
                    "WHERE lock_id=%s AND active_marker=1 ORDER BY lock_date,id" + _lock_suffix(lock),
                    (row["lock_id"],),
                )
                dates = tuple(item["lock_date"] for item in cursor.fetchall())
                try:
                    allocated = assign_service_day_quotas(tuple(plan.quota for plan in plans), dates)
                    cache[key] = ({item.occurred_on: item.nominal_hours for item in allocated}, False)
                except ValueError:
                    # No exact allocation can be proven from this historical lock.
                    cache[key] = ({}, True)
        nominal, conservative = cache[key]
        if nominal is None:
            result.append(row)
            continue
        day = row.get("occupancy_date", row.get("lock_date"))
        conservative = conservative or day not in nominal
        service_time = read_service_time_terms(row)
        result.append(dict(row, resolved_service_time=(
            service_time.for_daily_hours(24 if conservative else nominal[day])
            if service_time is not None else None
        ), resolved_service_time_conservative=conservative))
    return tuple(result)


def occupancy_service_time(row):
    if "resolved_service_time" in row:
        return row["resolved_service_time"]
    return read_service_time_terms(row)


def resolve_effective_occupancy_row_times(cursor, rows, *, lock):
    """Resolve plan membership before filtering occupancy to particular staff.

    Keep ordinary case reads unchanged; a segmented case is read as a whole
    generation through the financial ownership ledger, not the partial result.
    """
    from infrastructure.mysql.pricing_configuration_repository import (
        find_service_shortening_pricing_basis, load_case_ordered_service_plans,
    )
    from infrastructure.mysql.service_date_adjustment_repository import load_ordered_effective_service_hours

    cache = {}
    result = []
    for row in rows:
        if not row.get("source_confirmed") or row.get("pricing_override_event_id") is None:
            result.append(row)
            continue
        key = (row["case_no"], row["generation_id"])
        if key not in cache:
            plans = load_case_ordered_service_plans(cursor, row, lock=lock)
            if plans:
                shortened = find_service_shortening_pricing_basis(cursor, {
                    **row, "status": row.get("order_status"),
                }, lock=lock) is not None
                cache[key] = load_ordered_effective_service_hours(
                    cursor, row["case_no"], int(row["generation_id"]), int(row["service_days"]),
                    Decimal(str(row["service_hours_per_day"])), tuple(plan.quota for plan in plans),
                    lock=lock, confirmed_plan_shortening=shortened,
                )
            else:
                cache[key] = None
        hours = cache[key]
        if hours is None:
            result.append(row)
            continue
        day = row.get("occupancy_date", row.get("work_date"))
        if day not in hours:
            raise ValueError("ordered_occupancy_service_day_missing")
        service_time = read_service_time_terms(row)
        result.append(dict(row, resolved_service_time=(
            service_time.for_daily_hours(hours[day]) if service_time is not None else None
        )))
    return tuple(result)


def load_occupancy_snapshot(
    cursor: DictCursor,
    staff_ids: tuple[int, ...],
    case_no: str,
    *,
    lock: bool,
    actual_start_date: date | None = None,
    include_completed: bool = False,
) -> tuple[tuple[StaffOccupancyFact, ...], tuple[int, ...]]:
    if not staff_ids:
        return (), ()
    schedules = _effective_occupancy_rows(cursor, staff_ids, lock, include_completed=include_completed)
    waiting = _waiting_lock_rows(cursor, staff_ids, lock)
    facts = tuple(
        StaffOccupancyFact(
            int(row["staff_id"]), row["occupancy_date"], str(row["case_no"]),
            None if row.get("service_hours_override") is not None else occupancy_service_time(row),
            actual_start_date=row.get("actual_start_date"),
            coordinated=row.get("service_hours_override") is not None,
            source_confirmed=bool(row.get("source_confirmed")),
            generation_id=row.get("generation_id"),
            service_hours_override=row.get("service_hours_override"),
        )
        for row in schedules
    ) + tuple(
        StaffOccupancyFact(int(row["staff_id"]), row["occupancy_date"], str(row["case_no"]), occupancy_service_time(row),
                           reservation_only=True)
        for row in waiting
    ) + _unavailability_occupancy(cursor, staff_ids, lock) + _legacy_assignment_occupancy(cursor, staff_ids, lock)
    facts += tuple(
        historical_reservation_occupancy(row)
        for row in load_historical_reservation_rows(cursor, staff_ids=staff_ids, lock=lock)
    )
    lock_ids = tuple(sorted({int(row["lock_id"]) for row in waiting if str(row["case_no"]) == case_no}))
    return facts, lock_ids


def load_historical_reservation_rows(cursor, *, staff_ids=None, window_start=None, window_end=None, lock=False):
    """Read planned occupancy until cancellation or replacement of the restart generation."""
    conditions = [
        "(o.status=%s OR (o.status=%s AND restart_event.before_status=%s))",
        "o.start_date<=o.end_date",
        "pairing.staff_id IS NOT NULL",
        "pairing.resolution IN ('evidence_only','assignment_candidate','assignment_reused')",
    ]
    params = [
        OrderLifecycleStatus.HISTORICAL_UNSERVED.value,
        OrderLifecycleStatus.ESTABLISHED.value,
        OrderLifecycleStatus.HISTORICAL_UNSERVED.value,
    ]
    if staff_ids is not None:
        if not staff_ids:
            return ()
        placeholders = ",".join("%s" for _ in staff_ids)
        conditions.append(f"pairing.staff_id IN ({placeholders})")
        params.extend(staff_ids)
    if window_start is not None:
        conditions.append("o.end_date>=%s")
        params.append(window_start)
    if window_end is not None:
        conditions.append("o.start_date<=%s")
        params.append(window_end)
    cursor.execute(
        "SELECT receipt.id AS source_id,pairing.staff_id,o.case_no,o.status AS order_status,"
        "o.start_date,o.end_date,o.actual_start_date,o.actual_end_date,o.service_start_time,o.service_end_time,o.service_end_day_offset,c.name AS client_name,s.name AS staff_name "
        "FROM orders o "
        "JOIN historical_order_adoption_receipts receipt ON receipt.case_no=o.case_no AND receipt.outcome='adopted' "
        "LEFT JOIN historical_order_adoption_receipts newer ON newer.case_no=receipt.case_no "
        "AND newer.outcome='adopted' AND newer.id>receipt.id "
        "JOIN historical_order_pairing_evidence pairing ON pairing.receipt_id=receipt.id "
        "JOIN clients c ON c.id=o.client_id JOIN staff s ON s.id=pairing.staff_id "
        "LEFT JOIN scheduling_aggregates aggregate ON aggregate.case_no=o.case_no "
        "LEFT JOIN scheduling_generations generation ON generation.id=aggregate.effective_generation_id "
        "AND generation.effective_marker=1 "
        "LEFT JOIN scheduling_command_receipts restart ON restart.resulting_generation_id=generation.id "
        "AND restart.case_no=aggregate.case_no AND restart.command_family='orders_historical_precision_restart' "
        "LEFT JOIN order_lifecycle_state_events restart_event ON restart_event.case_no=aggregate.case_no "
        "AND restart_event.idempotency_key=restart.idempotency_key "
        "AND restart_event.trigger_event=restart.command_family "
        f"WHERE newer.id IS NULL AND {' AND '.join(conditions)} "
        "ORDER BY pairing.staff_id,o.start_date,o.case_no,pairing.caregiver_ordinal" + _lock_suffix(lock),
        tuple(params),
    )
    rows = cursor.fetchall()
    return tuple({(row["case_no"], row["staff_id"]): row for row in rows}.values())


def historical_reservation_occupancy(row):
    terms = read_service_time_terms(row)
    return StaffOccupancyFact(
        int(row["staff_id"]), row["start_date"], str(row["case_no"]),
        service_time=terms, all_day=terms is None, block_end=row["end_date"],
        actual_start_date=row.get("actual_start_date"),
        reservation_only=True,
    )


def _effective_occupancy_rows(
    cursor: DictCursor, staff_ids: tuple[int, ...], lock: bool, *, include_completed: bool = False,
) -> tuple[_EffectiveOccupancyRow, ...]:
    placeholders = ",".join("%s" for _ in staff_ids)
    fields = (
        "SELECT s.id AS source_id,s.staff_id,s.work_date AS occupancy_date,s.service_hours_override,s.generation_id,"
        "COALESCE(s.case_no,a.case_no,'legacy_schedule') AS case_no,"
        "o.actual_start_date,o.service_start_time,o.service_end_time,o.service_end_day_offset,"
        "o.pricing_override_event_id,o.service_days,o.service_hours_per_day,o.status AS order_status,"
        f"{FORMAL_SHIFT_SOURCE_CONFIRMED_SQL} AS source_confirmed "
    )
    active = (
        fields
        + "FROM staff_schedule s "
        "LEFT JOIN case_staff_assignments a ON a.id=s.assignment_id "
        "AND a.case_no=s.case_no AND a.staff_id=s.staff_id "
        "LEFT JOIN orders o ON o.case_no=a.case_no "
        + FORMAL_SHIFT_SOURCE_JOINS
        + f"WHERE s.staff_id IN ({placeholders}) AND s.effective_marker=1 AND s.is_work_day=1 "
        "AND (g.id IS NULL OR g.effective_marker=1) "
        "AND (a.id IS NULL OR a.status NOT IN ('cancelled','replaced','completed')) "
        "ORDER BY s.staff_id,s.work_date,s.id"
    )
    if not include_completed:
        cursor.execute(active + _lock_suffix(lock), staff_ids)
        rows = tuple(cast(Sequence[_EffectiveOccupancyRow], cursor.fetchall()))
        return resolve_effective_occupancy_row_times(cursor, rows, lock=lock)

    # The other case can hold its Orders row while waiting for this staff mutex.
    # Check completed facts with a current read and fail closed on that contention.
    completed = (
        fields
        + "FROM case_staff_assignments a FORCE INDEX (idx_assignment_staff_status) "
        "STRAIGHT_JOIN staff_schedule s ON s.assignment_id=a.id AND s.staff_id=a.staff_id "
        "AND s.effective_marker=1 AND s.is_work_day=1 "
        "STRAIGHT_JOIN orders o ON o.case_no=a.case_no "
        + FORMAL_SHIFT_SOURCE_JOINS
        + f"WHERE a.staff_id IN ({placeholders}) AND a.status='completed' "
        "AND (s.generation_id IS NULL OR g.effective_marker=1) "
        "ORDER BY s.staff_id,s.work_date,s.id"
    )
    try:
        cursor.execute(completed + (" FOR UPDATE NOWAIT" if lock else ""), staff_ids)
    except OperationalError as error:
        if error.args and error.args[0] == 3572:  # MySQL ER_LOCK_NOWAIT
            raise CompletedOccupancyReadConflict("scheduling_completed_occupancy_busy") from error
        raise
    completed_rows = tuple(cast(Sequence[_EffectiveOccupancyRow], cursor.fetchall()))
    cursor.execute(active + _lock_suffix(lock), staff_ids)
    rows = tuple(sorted(
        completed_rows + tuple(cast(Sequence[_EffectiveOccupancyRow], cursor.fetchall())),
        key=lambda row: (row["staff_id"], row["occupancy_date"], row["source_id"]),
    ))
    return resolve_effective_occupancy_row_times(cursor, rows, lock=lock)


def _legacy_assignment_occupancy(cursor, staff_ids, lock):
    return tuple(
        StaffOccupancyFact(int(row["staff_id"]), row["assigned_start_date"], str(row["case_no"]),
                           possible_end=row["assigned_end_date"], actual_start_date=row.get("actual_start_date"),
                           source_confirmed=False)
        for row in _legacy_assignment_rows(cursor, staff_ids, lock)
    )


def _legacy_assignment_rows(cursor, staff_ids, lock):
    placeholders = ",".join("%s" for _ in staff_ids)
    cursor.execute(
        "SELECT a.id,a.staff_id,a.case_no,a.assigned_start_date,a.assigned_end_date,o.case_no AS owner_case_no,o.actual_start_date "
        "FROM case_staff_assignments a LEFT JOIN orders o ON o.case_no=a.case_no "
        f"WHERE a.staff_id IN ({placeholders}) AND a.generation_id IS NULL "
        "AND a.status IN ('planned','active') "
        "AND a.assigned_start_date IS NOT NULL AND a.assigned_end_date IS NOT NULL "
        "AND NOT EXISTS(SELECT 1 FROM staff_schedule s WHERE s.assignment_id=a.id "
        "AND s.effective_marker=1 AND s.is_work_day=1) "
        "AND NOT EXISTS(SELECT 1 FROM order_lifecycle_state_events e WHERE e.case_no=a.case_no "
        "AND e.trigger_event='orders_historical_precision_restart') "
        "ORDER BY a.staff_id,a.id" + _lock_suffix(lock),
        staff_ids,
    )
    return tuple(cursor.fetchall())


def _waiting_lock_rows(cursor, staff_ids, lock):
    placeholders = ",".join("%s" for _ in staff_ids)
    cursor.execute(
        "SELECT d.id AS source_id,d.staff_id,d.lock_date AS occupancy_date,p.case_no,l.id AS lock_id,"
        "o.service_start_time,o.service_end_time,o.service_end_day_offset,o.pricing_override_event_id "
        "FROM caregiver_availability_lock_days d "
        "JOIN caregiver_availability_locks l ON l.id=d.lock_id "
        "JOIN caregiver_matching_plan_segments s ON s.id=d.segment_id "
        "JOIN caregiver_matching_plans p ON p.id=s.plan_id "
        "JOIN orders o ON o.case_no=p.case_no "
        f"WHERE d.staff_id IN ({placeholders}) "
        "AND d.active_marker=1 AND l.is_active=1 "
        "ORDER BY d.staff_id,d.lock_date,p.case_no" + _lock_suffix(lock),
        staff_ids,
    )
    return resolve_waiting_lock_row_times(cursor, tuple(cursor.fetchall()), lock=lock)


def _unavailability_occupancy(cursor, staff_ids, lock):
    return tuple(
        StaffOccupancyFact(int(row["staff_id"]), row["start_date"], "staff_unavailability",
                           all_day=True, block_end=row["end_date"])
        for row in _unavailability_rows(cursor, staff_ids, lock)
    )


def _unavailability_rows(cursor, staff_ids, lock):
    placeholders = ",".join("%s" for _ in staff_ids)
    cursor.execute(
        "SELECT id,staff_id,start_date,end_date FROM scheduling_staff_unavailability_blocks "
        f"WHERE staff_id IN ({placeholders}) AND status='effective' ORDER BY staff_id,id"
        + _lock_suffix(lock),
        staff_ids,
    )
    return tuple(cursor.fetchall())
