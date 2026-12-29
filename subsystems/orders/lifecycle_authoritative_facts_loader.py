"""Load locked Orders facts before one lifecycle transition is decided."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from domains.orders.terms import ServiceTimeTerms
from subsystems.orders.lifecycle_authoritative_facts import (
    CANONICAL_LIFECYCLE_TRIGGERS,
    CANONICAL_ORDER_STATUSES,
)

_TAIPEI = ZoneInfo("Asia/Taipei")
_ACTIVE_ASSIGNMENT_STATUSES = frozenset({"active", "planned", "completed"})


@dataclass(frozen=True)
class ClientDepositLifecycleFacts:
    reconciled: bool
    settlement_identity: str | None
    settlement_date: date | None
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class OrderedCompletionVolume:
    expected_hours: Decimal
    effective_hours: Mapping[date, Decimal]
    mixed_daily_hours: bool


OrderedCompletionReader = Callable[..., OrderedCompletionVolume | None]


def _mapping(value: object, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field} must be a mapping")
    return value


def _required_text(value: object, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not allow_empty) or value != value.strip():
        raise ValueError(f"{field} must be a non-empty canonical string")
    return value


def _nonnegative_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer")
    return value


def _optional_date(value: object, field: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if not isinstance(value, date):
        raise TypeError(f"{field} must be a date or None")
    return value


def _optional_time(value: object, field: str) -> time | None:
    if value is None:
        return None
    if isinstance(value, timedelta):
        seconds = int(value.total_seconds())
        if seconds < 0 or seconds >= 86_400:
            raise ValueError(f"{field} must be a same-day MySQL TIME")
        return time(seconds // 3600, seconds % 3600 // 60, seconds % 60)
    if not isinstance(value, time):
        raise TypeError(f"{field} must be a time or None")
    return value


def _taipei_instant(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise TypeError("evaluation_at must be a timezone-aware datetime")
    return value.astimezone(_TAIPEI)


def _reload_locked_order(cursor: Any, envelope: object, case_no: str) -> Mapping[str, Any]:
    cursor.execute("SELECT case_no, status, lifecycle_version, service_days, service_hours_per_day, cancel_reason, actual_start_date, actual_end_date, service_start_time, service_end_time, service_end_day_offset, pricing_override_event_id FROM orders WHERE case_no = %s FOR UPDATE", (case_no,))
    row = cursor.fetchone()
    if row is None:
        raise ValueError("locked order no longer exists")
    order = _mapping(row, "locked order")
    if order.get("case_no") != case_no:
        raise ValueError("locked order identity differs from command envelope")
    if order.get("lifecycle_version") != getattr(envelope, "lifecycle_version", None):
        raise ValueError("locked order lifecycle_version drifted")
    return order


def _canonical_control_rows(cursor: Any, case_no: str) -> list[Mapping[str, Any]]:
    cursor.execute("SELECT control_type, control_key, scope, state, current_event_id, release_policy, expires_at_utc, confirmed_start_date, deposit_settlement_identity_hash, reason, changed_by FROM order_lifecycle_control_state WHERE case_no = %s ORDER BY control_type, control_key FOR UPDATE", (case_no,))
    rows = cursor.fetchall()
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        raise TypeError("control state rows must be a sequence")
    return [_mapping(row, f"control_rows[{index}]") for index, row in enumerate(rows)]


def _load_deposit_ledger(cursor: Any, case_no: str) -> tuple[bool, str | None, date | None, list[str]]:
    cursor.execute(
        "SELECT settlement_state,settlement_identity,updated_at "
        "FROM client_deposit_settlement_projection "
        "WHERE case_no=%s FOR UPDATE",
        (case_no,),
    )
    row = cursor.fetchone()
    if row is None:
        return False, None, None, ["enter_service.deposit_settlement_missing"]
    projection = _mapping(row, "deposit settlement projection")
    state = projection.get("settlement_state")
    identity = projection.get("settlement_identity")
    if state == "unsettled" and identity is None:
        return False, None, None, []
    if state != "settled" or not isinstance(identity, str) or len(identity) != 64:
        return False, None, None, ["enter_service.deposit_settlement_inconsistent"]
    settlement_date = _optional_date(projection.get("updated_at"), "deposit settlement updated_at")
    if settlement_date is None:
        return False, None, None, ["enter_service.deposit_settlement_inconsistent"]
    return True, identity, settlement_date, []


def _control_facts(rows: list[Mapping[str, Any]], *, current_status: str, actual_start_date: date | None, deposit_reconciled: bool, settlement_identity: str | None, settlement_date: date | None, fallback_cancel_reason: object = None) -> tuple[bool, str | None, bool, dict[str, list[str]]]:
    cancellation, reason, reconfirmed = current_status in {"訂單取消", "成立後未服務"}, None, False
    blockers: dict[str, list[str]] = {"enter_service": [], "auto_complete": []}
    for row in rows:
        control_type, state = row.get("control_type"), row.get("state")
        if state != "active":
            continue
        scope = row.get("scope")
        if scope in blockers:
            blockers[scope].append(f"{scope}.{row.get('control_key')}_active")
        if control_type == "cancellation":
            cancellation, reason = True, _required_text(row.get("reason"), "cancellation reason", allow_empty=True)
        if control_type == "actual_start_reconfirmation":
            required = row.get("confirmed_start_date")
            reconfirmed = actual_start_date is not None and deposit_reconciled and settlement_identity is not None and settlement_date is not None and required == actual_start_date
    if cancellation:
        if reason is None:
            reason = fallback_cancel_reason.strip() if isinstance(fallback_cancel_reason, str) else ""
        blockers["enter_service"].append("enter_service.order_cancelled")
    return cancellation, reason, reconfirmed, blockers


def load_effective_completion_facts(
    cursor: Any,
    order: Mapping[str, Any],
    *,
    lock: bool,
    ordered_volume_reader: OrderedCompletionReader | None = None,
) -> tuple[int | None, tuple[date, ...], datetime | None, list[str], list[str]]:
    """Shared exact completion root for locked canonical reads and discovery."""
    case_no = str(order["case_no"])
    service_day_count = _nonnegative_int(order.get("service_days"), "service_days")
    if service_day_count < 1:
        raise ValueError("service_days must be positive")
    daily_hours = order.get("service_hours_per_day")
    daily_hours = Decimal(str(daily_hours)) if daily_hours is not None else None
    actual_end_date = _optional_date(order.get("actual_end_date"), "actual_end_date")
    generation_id = _read_effective_generation_id(cursor, case_no, lock=lock)
    if generation_id is None:
        blockers = ["auto_complete.effective_generation_missing"]
        completion, time_blockers = _completion_instant(actual_end_date, order, final_day_is_coordinated=False)
        return None, (), completion, blockers, time_blockers
    assignments = _read_effective_assignments(cursor, generation_id, lock=lock)
    schedules = _read_effective_service_schedules(cursor, case_no, generation_id, lock=lock)
    dates = _official_dates(schedules)
    final_day = max(dates, default=None)
    final_day_is_coordinated = final_day is not None and any(
        row.get("service_hours_override") is not None
        and _optional_date(row.get("work_date"), "official service date") == final_day
        for row in schedules
    )
    volume = (
        ordered_volume_reader(cursor, order, generation_id, lock=lock)
        if ordered_volume_reader is not None and order.get("pricing_override_event_id") is not None
        else None
    )
    blockers = _completion_root_blockers(
        assignments, schedules, service_day_count, daily_hours, actual_end_date, volume=volume,
    )
    completion, time_blockers = _completion_instant(
        actual_end_date, order, final_day_is_coordinated=final_day_is_coordinated,
        final_day_nominal_hours=(volume.effective_hours.get(final_day)
                                 if volume and volume.mixed_daily_hours and final_day else None),
    )
    return generation_id, dates, completion, blockers, time_blockers


def _read_effective_generation_id(cursor: Any, case_no: str, *, lock: bool) -> int | None:
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT effective_generation_id FROM scheduling_aggregates "
        "WHERE case_no=%s" + suffix,
        (case_no,),
    )
    aggregate = cursor.fetchone()
    if aggregate is None:
        return None
    generation_value = _mapping(aggregate, "scheduling aggregate").get(
        "effective_generation_id"
    )
    if generation_value is None:
        return None
    if isinstance(generation_value, bool) or not isinstance(generation_value, int):
        raise ValueError("effective scheduling generation identity is invalid")
    cursor.execute(
        "SELECT id FROM scheduling_generations "
        "WHERE id=%s AND case_no=%s AND status='effective' "
        "AND effective_marker=1" + suffix,
        (generation_value, case_no),
    )
    generation = cursor.fetchone()
    if generation is None:
        return None
    return int(_mapping(generation, "effective scheduling generation")["id"])


def _read_effective_assignments(cursor: Any, generation_id: int, *, lock: bool) -> tuple[Mapping[str, Any], ...]:
    cursor.execute(
        "SELECT id,status FROM case_staff_assignments "
        "WHERE generation_id=%s ORDER BY id" + (" FOR UPDATE" if lock else ""),
        (generation_id,),
    )
    rows = cursor.fetchall()
    if not isinstance(rows, Sequence):
        raise TypeError("effective assignment rows must be a sequence")
    return tuple(_mapping(row, f"effective_assignment[{index}]") for index, row in enumerate(rows))


def _read_effective_service_schedules(
    cursor: Any,
    case_no: str,
    generation_id: int,
    *,
    lock: bool,
) -> tuple[Mapping[str, Any], ...]:
    cursor.execute(
        "SELECT id,assignment_id,work_date,service_hours_override FROM staff_schedule "
        "WHERE case_no=%s AND generation_id=%s AND effective_marker=1 "
        "AND is_work_day=1 ORDER BY work_date,id" + (" FOR UPDATE" if lock else ""),
        (case_no, generation_id),
    )
    rows = cursor.fetchall()
    if not isinstance(rows, Sequence):
        raise TypeError("effective service schedule rows must be a sequence")
    return tuple(_mapping(row, f"effective_service_schedule[{index}]") for index, row in enumerate(rows))


def _official_dates(schedules: tuple[Mapping[str, Any], ...]) -> tuple[date, ...]:
    return tuple(_optional_date(row.get("work_date"), "official service date") for row in schedules if row.get("work_date") is not None)


def _completion_root_blockers(
    assignments: tuple[Mapping[str, Any], ...],
    schedules: tuple[Mapping[str, Any], ...],
    service_day_count: int,
    daily_hours: Decimal | None,
    actual_end_date: date | None,
    *,
    volume: OrderedCompletionVolume | None = None,
) -> list[str]:
    assignment_ids = {row.get("id") for row in assignments}
    dates = _official_dates(schedules)
    blockers: list[str] = []
    if not assignments or any(row.get("status") not in _ACTIVE_ASSIGNMENT_STATUSES for row in assignments):
        blockers.append("auto_complete.effective_assignment_facts_inconsistent")
    if not schedules:
        blockers.append("auto_complete.official_service_days_missing")
    if any(row.get("assignment_id") not in assignment_ids for row in schedules):
        blockers.append("auto_complete.official_service_owner_inconsistent")
    if len(dates) != len(set(dates)):
        blockers.append("auto_complete.official_service_days_duplicated")
    overrides = tuple(row.get("service_hours_override") for row in schedules)
    if volume is not None:
        if (
            set(volume.effective_hours) != set(dates)
            or volume.expected_hours <= 0
            or any(hours is not None and hours not in (4, 8) for hours in overrides)
            or any(not hours.is_finite() or hours <= 0 for hours in volume.effective_hours.values())
            or sum(volume.effective_hours.values(), Decimal(0)) != volume.expected_hours
        ):
            blockers.append("auto_complete.official_service_hours_mismatch")
    elif any(hours is not None for hours in overrides):
        if (
            daily_hours is None or daily_hours <= 0
            or any(hours is not None and hours not in (4, 8) for hours in overrides)
            or sum(daily_hours if hours is None else hours for hours in overrides)
            != service_day_count * daily_hours
        ):
            blockers.append("auto_complete.official_service_hours_mismatch")
    elif len(dates) != service_day_count:
        blockers.append("auto_complete.official_service_day_count_mismatch")
    if dates and actual_end_date != max(dates):
        blockers.append("auto_complete.actual_end_date_drift")
    return blockers


def _completion_instant(
    actual_end_date: date | None,
    order: Mapping[str, Any],
    *,
    final_day_is_coordinated: bool,
    final_day_nominal_hours: Decimal | None = None,
) -> tuple[datetime | None, list[str]]:
    if actual_end_date is None:
        return None, ["auto_complete.actual_end_date_missing"]
    if final_day_is_coordinated:
        return datetime.combine(actual_end_date, time.max, _TAIPEI), []
    start = _optional_time(order.get("service_start_time"), "service_start_time")
    end = _optional_time(order.get("service_end_time"), "service_end_time")
    offset = order.get("service_end_day_offset")
    if start is None and end is None and offset is None:
        return datetime.combine(actual_end_date, time.max, _TAIPEI), []
    if start is None or end is None or offset not in {0, 1}:
        return None, ["auto_complete.service_time_terms_incomplete"]
    if final_day_nominal_hours is not None:
        return ServiceTimeTerms(start, end, offset).for_daily_hours(final_day_nominal_hours).completion_instant(actual_end_date), []
    return datetime.combine(actual_end_date + timedelta(days=offset), end, _TAIPEI), []


def load_order_lifecycle_authoritative_facts(cursor: Any, command_envelope: object, trigger_event: str, evaluation_at: datetime, manual_correction_target: str | None = None, deposit_facts: ClientDepositLifecycleFacts | None = None, *, ordered_volume_reader: OrderedCompletionReader | None = None) -> dict[str, Any]:
    """Read the lock-held root facts; this function never commits or mutates."""
    if not callable(getattr(cursor, "execute", None)):
        raise TypeError("cursor must provide execute()")
    if getattr(command_envelope, "cursor", None) is not cursor:
        raise ValueError("command envelope belongs to another cursor")
    case_no = _required_text(getattr(command_envelope, "case_no", None), "case_no")
    if trigger_event not in CANONICAL_LIFECYCLE_TRIGGERS:
        raise ValueError("trigger_event is not canonical")
    if manual_correction_target is not None and (trigger_event != "manual_correction" or manual_correction_target not in CANONICAL_ORDER_STATUSES):
        raise ValueError("manual_correction_target requires a typed correction command")
    if trigger_event == "manual_correction" and manual_correction_target is None:
        raise ValueError("manual correction requires a canonical target")
    order = _reload_locked_order(cursor, command_envelope, case_no); status = order.get("status")
    if status not in CANONICAL_ORDER_STATUSES: raise ValueError("command envelope current_status is not canonical")
    evaluation = _taipei_instant(evaluation_at); actual_start = _optional_date(order.get("actual_start_date"), "actual_start_date"); actual_end = _optional_date(order.get("actual_end_date"), "actual_end_date")
    controls = _canonical_control_rows(cursor, case_no)
    deposit = deposit_facts or ClientDepositLifecycleFacts(*_load_deposit_ledger(cursor, case_no))
    generation_id, official_dates, completion, completion_blockers, time_blockers = load_effective_completion_facts(
        cursor, order, lock=True, ordered_volume_reader=ordered_volume_reader,
    )
    cancellation, reason, reconfirmed, blockers = _control_facts(controls, current_status=status, actual_start_date=actual_start, deposit_reconciled=deposit.reconciled, settlement_identity=deposit.settlement_identity, settlement_date=deposit.settlement_date, fallback_cancel_reason=order.get("cancel_reason"))
    blockers["enter_service"].extend(deposit.blockers); blockers["auto_complete"].extend(completion_blockers + time_blockers)
    unique_official_dates = tuple(sorted(set(official_dates)))
    facts = {"cancellation":cancellation,"cancellation_reason":reason,"deposit_reconciled":deposit.reconciled,"deposit_settlement_identity":deposit.settlement_identity,"actual_start_date":actual_start.isoformat() if actual_start else None,"actual_end_date":actual_end.isoformat() if actual_end else None,"evaluation_at":evaluation.isoformat(),"completion_instant":completion.isoformat() if completion else None,"completion_facts_consistent":not completion_blockers and not time_blockers,"actual_start_reconfirmed":reconfirmed,"effective_scheduling_generation_id":generation_id,"official_service_dates":tuple(value.isoformat() for value in unique_official_dates),"transition_blockers":{key:tuple(sorted(set(value))) for key,value in blockers.items()},"manual_correction_target":manual_correction_target}
    return {"locked_order":dict(order), "authoritative_facts":facts, "existing_event":getattr(command_envelope, "existing_lifecycle_event", None)}
