"""
File: staff_monthly_calendar_query.py
Description: 查詢月嫂月份排班、正式占用與尚未開始服務的防撞緩衝。
"""

from typing import Dict, Any, List
from calendar import monthrange
from datetime import date, datetime, time, timedelta
import json
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.orders.terms import ServiceTimeTerms
from domains.scheduling.current_projection import StaffUnavailabilityCurrentFact
from infrastructure.mysql.scheduling_occupancy_facts import load_historical_reservation_rows
from subsystems.scheduling.ports import unconfigured_connection_factory


get_connection = unconfigured_connection_factory
from shared_kernel.clock import BusinessClock, SystemBusinessClock, TAIPEI_TIME_ZONE


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _historical_order_dates(row: dict) -> dict[str, str | None]:
    return {
        f"order_{key}": value.isoformat() if (value := _as_date(row.get(key))) else None
        for key in ("start_date", "end_date", "actual_start_date", "actual_end_date")
    }


def _coerce_bool(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    return bool(value)


def _priority_status(status: str) -> int:
    return {
        "unavailable": 4,
        "red": 3,
        "green": 2,
        "yellow": 1,
        "historical": 1,
        "historical_reservation": 1,
    }.get(status, 0)


def _append_shift(grouped_rows, item, row, service_date, month_start, month_end):
    if row.get("service_hours_override") is not None:
        if month_start <= service_date <= month_end:
            grouped_rows.setdefault(service_date.day, []).append({
                **item, "service_date": service_date.isoformat(),
                "service_hours_override": int(row["service_hours_override"]),
            })
        return
    if item["status"] in {"working", "waiting_deposit_lock", "historical_assignment"}:
        try:
            raw_start, raw_end = row.get("service_start_time"), row.get("service_end_time")
            offset = row.get("service_end_day_offset")
            terms = ServiceTimeTerms(_clock_time(raw_start), _clock_time(raw_end), offset)
            interval = terms.service_interval(service_date)
        except (TypeError, ValueError):
            interval = None
        if interval is not None:
            start, end = interval
            day = max(service_date, month_start)
            while day <= month_end:
                midnight = datetime.combine(day, time.min, tzinfo=TAIPEI_TIME_ZONE)
                if midnight >= end:
                    break
                grouped_rows.setdefault(day.day, []).append({
                    **item, "work_date": day.isoformat(), "service_date": service_date.isoformat(),
                    "starts_at": start.isoformat(), "ends_at": end.isoformat(),
                })
                day += timedelta(days=1)
            return
    if month_start <= service_date <= month_end:
        grouped_rows.setdefault(service_date.day, []).append(item)


def _clock_time(value):
    if value is None or isinstance(value, time):
        return value
    if isinstance(value, timedelta) and timedelta(0) <= value < timedelta(days=1):
        return (datetime.combine(date.min, time.min) + value).time()
    return time.fromisoformat(str(value))


def get_staff_monthly_calendar_schedule(
    staff_id: int,
    year: int,
    month: int,
    *,
    clock: BusinessClock | None = None,
    include_historical_reservations: bool = True,
) -> Dict[str, Any]:
    """
    查詢月嫂在指定年月的每日檔期排班視圖。
    關鍵約束：
    1. 輸出包含計畫要求的 days: [...] 標準陣列，內含 assignment_id、case_no、client_name、status。
    2. 同時包含相容舊版 UI 的 schedule_map。
    """
    conn = get_connection()
    days_list: List[Dict[str, Any]] = []
    grouped_rows: Dict[int, List[Dict[str, Any]]] = {}
    schedule_map: Dict[int, Dict[str, Any]] = {}
    evaluated_on = (clock or SystemBusinessClock()).now().astimezone(TAIPEI_TIME_ZONE).date()

    try:
        num_days = monthrange(year, month)[1]
        month_start = date(year, month, 1)
        month_end = date(year, month, num_days)
        service_window_start = month_start - timedelta(days=1)

        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 AS staff_exists FROM staff WHERE id = %s", (staff_id,))
            if cursor.fetchone() is None:
                raise ValueError(f"服務人員不存在：{staff_id}")

            cursor.execute("""
                SELECT
                    ss.work_date,
                    ss.is_work_day,
                    ss.is_double_pay,
                    ss.notes,
                    ss.service_hours_override,
                    ss.id AS schedule_id,
                    csa.case_no,
                    csa.staff_id,
                    csa.id AS assignment_id,
                    c.name AS client_name,
                    o.status AS order_status,
                    o.service_start_time,o.service_end_time,o.service_end_day_offset,
                    s.name AS staff_name
                FROM staff_schedule ss
                JOIN case_staff_assignments csa ON ss.assignment_id = csa.id
                JOIN scheduling_generations g ON g.id = csa.generation_id
                    AND g.status = 'effective' AND g.effective_marker = 1
                JOIN scheduling_aggregates sa ON sa.case_no = csa.case_no
                    AND sa.effective_generation_id = g.id
                JOIN orders o ON csa.case_no = o.case_no
                JOIN clients c ON o.client_id = c.id
                JOIN staff s ON csa.staff_id = s.id
                WHERE csa.staff_id = %s
                  AND ss.assignment_id IS NOT NULL
                  AND ss.effective_marker = 1
                  AND csa.status NOT IN ('cancelled', 'replaced')
                  AND ss.work_date BETWEEN %s AND %s
                ORDER BY ss.work_date, ss.id
            """, (staff_id, service_window_start, month_end))
            schedule_rows = cursor.fetchall()

            official_service_dates: set[tuple[int, date]] = set()
            for row in schedule_rows:
                work_date = _as_date(row.get("work_date"))
                if work_date is None:
                    continue
                assignment_id = row.get("assignment_id")
                if assignment_id is None:
                    # 排除 legacy 無法確認 ownership 的排班列，避免誤映到 assignment_id
                    continue

                official_service_dates.add((assignment_id, work_date))
                is_work_day = _coerce_bool(row.get("is_work_day"))
                is_double_pay = _coerce_bool(row.get("is_double_pay"))
                day = work_date.day
                item = {
                    "work_date": work_date.strftime("%Y-%m-%d"),
                    "status": "working" if is_work_day else "resting",
                    "assignment_id": assignment_id,
                    "case_no": row.get("case_no"),
                    "staff_id": row.get("staff_id", staff_id),
                    "client_name": row.get("client_name"),
                    "order_status": row.get("order_status"),
                    "staff_name": row.get("staff_name"),
                    "is_work_day": is_work_day,
                    "is_double_pay": is_double_pay,
                    "notes": row.get("notes"),
                }
                _append_shift(grouped_rows, item, row, work_date, month_start, month_end)
                if work_date < month_start:
                    continue

                day_status = "red" if is_work_day else "green"
                candidate = {
                    "status": day_status,
                    "case_no": row.get("case_no"),
                    "client_name": row.get("client_name"),
                    "is_work_day": is_work_day,
                    "is_double_pay": is_double_pay,
                    "assignment_id": assignment_id,
                }
                current = schedule_map.get(day)
                if current is None or _priority_status(day_status) > _priority_status(current["status"]) or (
                    current["status"] == day_status and current.get("assignment_id") is None and assignment_id is not None
                ):
                    schedule_map[day] = candidate

            # Completed legacy cases may retain an assignment interval without
            # assignment-owned daily schedule rows. Show that immutable history
            # without claiming its days are current service ownership.
            cursor.execute(
                """
                SELECT csa.id AS assignment_id,csa.case_no,csa.staff_id,
                       csa.assigned_start_date,csa.assigned_end_date,
                       o.start_date,o.end_date,o.actual_start_date,o.actual_end_date,
                       c.name AS client_name,o.status AS order_status,s.name AS staff_name,
                       (SELECT JSON_EXTRACT(receipt.result_snapshot,'$.historical_service_time')
                        FROM historical_order_pairing_evidence evidence
                        JOIN historical_order_adoption_receipts receipt ON receipt.id=evidence.receipt_id
                        WHERE evidence.assignment_id=csa.id AND receipt.outcome='adopted'
                        ORDER BY receipt.id DESC LIMIT 1) AS historical_service_time
                FROM case_staff_assignments csa
                JOIN orders o ON o.case_no=csa.case_no
                JOIN clients c ON c.id=o.client_id
                JOIN staff s ON s.id=csa.staff_id
                WHERE csa.staff_id=%s AND csa.status='completed'
                  AND o.status NOT IN (%s, %s)
                  AND csa.assigned_start_date<=%s AND csa.assigned_end_date>=%s
                  AND NOT EXISTS (
                    SELECT 1 FROM staff_schedule daily
                    WHERE daily.assignment_id=csa.id AND daily.is_work_day=1
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM staff_schedule daily
                    WHERE daily.generation_id=csa.generation_id AND daily.is_work_day=1
                  )
                  AND NOT EXISTS (
                    SELECT 1
                    FROM order_lifecycle_state_events restart
                    WHERE restart.case_no=csa.case_no
                      AND restart.trigger_event='orders_historical_precision_restart'
                  )
                ORDER BY csa.assigned_start_date,csa.id
                """,
                (staff_id, OrderLifecycleStatus.CANCELLED.value, OrderLifecycleStatus.ESTABLISHED_UNSERVED.value,
                 month_end, service_window_start),
            )
            for row in cursor.fetchall():
                assigned_start = _as_date(row["assigned_start_date"])
                assigned_end = _as_date(row["assigned_end_date"])
                if assigned_start is None or assigned_end is None:
                    continue
                start = max(assigned_start, service_window_start)
                end = min(assigned_end, month_end)
                raw = row.get("historical_service_time")
                evidence = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                evidence = evidence if isinstance(evidence, dict) else {}
                terms_row = {
                    "service_start_time": evidence.get("start_time"),
                    "service_end_time": evidence.get("end_time"),
                    "service_end_day_offset": evidence.get("end_day_offset"),
                }
                for offset in range((end - start).days + 1):
                    service_date = start + timedelta(days=offset)
                    if (row["assignment_id"], service_date) in official_service_dates:
                        continue
                    item = {
                        "work_date": service_date.isoformat(),
                        "status": "historical_assignment",
                        "assignment_id": row["assignment_id"],
                        "case_no": row["case_no"],
                        "staff_id": row["staff_id"],
                        "client_name": row["client_name"],
                        "order_status": row["order_status"],
                        "staff_name": row["staff_name"],
                        "is_work_day": False,
                        "is_double_pay": False,
                        "notes": "歷史指派區段",
                        **_historical_order_dates(row),
                    }
                    _append_shift(grouped_rows, item, terms_row, service_date, month_start, month_end)

            for day, items in grouped_rows.items():
                if day in schedule_map:
                    continue
                historical = next((item for item in items if item["status"] == "historical_assignment"), None)
                if historical is not None:
                    schedule_map[day] = {
                        "status": "historical",
                        "case_no": historical["case_no"],
                        "client_name": historical["client_name"],
                        "is_work_day": False,
                        "is_double_pay": False,
                        "assignment_id": historical["assignment_id"],
                    }

            cursor.execute(
                """
                SELECT
                    d.lock_date AS work_date,
                    d.staff_id,
                    d.lock_id,
                    p.id AS plan_id,
                    p.case_no,
                    c.name AS client_name,
                    o.status AS order_status,
                    o.service_start_time,o.service_end_time,o.service_end_day_offset,
                    s.name AS staff_name
                FROM caregiver_availability_lock_days d
                JOIN caregiver_availability_locks l ON l.id = d.lock_id
                JOIN caregiver_matching_plans p ON p.id = l.plan_id
                JOIN orders o ON o.case_no = p.case_no
                JOIN clients c ON c.id = o.client_id
                JOIN staff s ON s.id = d.staff_id
                WHERE d.staff_id = %s
                  AND d.active_marker = 1
                  AND l.status = 'active'
                  AND l.is_active = 1
                  AND d.lock_date BETWEEN %s AND %s
                ORDER BY d.lock_date, d.id
                """,
                (staff_id, month_start - timedelta(days=1), month_end),
            )
            lock_rows = cursor.fetchall()
            for row in lock_rows:
                work_date = _as_date(row.get("work_date"))
                if work_date is None:
                    continue
                day = work_date.day
                item = {
                    "work_date": work_date.strftime("%Y-%m-%d"),
                    "status": "waiting_deposit_lock",
                    "assignment_id": None,
                    "case_no": row.get("case_no"),
                    "staff_id": row.get("staff_id", staff_id),
                    "client_name": row.get("client_name"),
                    "order_status": row.get("order_status"),
                    "staff_name": row.get("staff_name"),
                    "is_work_day": False,
                    "is_double_pay": False,
                    "notes": "已鎖定／待成立",
                    "lock_id": row.get("lock_id"),
                    "plan_id": row.get("plan_id"),
                }
                _append_shift(grouped_rows, item, row, work_date, month_start, month_end)
                if work_date < month_start:
                    continue
                if day not in schedule_map:
                    schedule_map[day] = {
                        "status": "yellow",
                        "case_no": row.get("case_no"),
                        "client_name": row.get("client_name"),
                        "is_work_day": False,
                        "is_double_pay": False,
                        "assignment_id": None,
                        "lock_id": row.get("lock_id"),
                        "plan_id": row.get("plan_id"),
                    }

            # 補齊正式排班完工後的 7 天緩衝期
            cursor.execute(
                """
                SELECT
                    csa.id AS assignment_id,
                    csa.case_no,
                    csa.staff_id,
                    COALESCE(o.actual_start_date, csa.assigned_start_date) AS calc_start_date,
                    COALESCE(o.actual_end_date, csa.assigned_end_date) AS calc_end_date,
                    c.name AS client_name,
                    o.status AS order_status,
                    s.name AS staff_name
                FROM case_staff_assignments csa
                JOIN scheduling_generations g ON g.id = csa.generation_id
                    AND g.status = 'effective' AND g.effective_marker = 1
                JOIN scheduling_aggregates sa ON sa.case_no = csa.case_no
                    AND sa.effective_generation_id = g.id
                JOIN orders o ON csa.case_no = o.case_no
                JOIN clients c ON o.client_id = c.id
                JOIN staff s ON csa.staff_id = s.id
                WHERE csa.staff_id = %s
                  AND o.status = '訂單成立'
                  AND csa.status NOT IN ('cancelled', 'replaced')
                  AND COALESCE(o.actual_end_date, csa.assigned_end_date) IS NOT NULL
                """,
                (staff_id,)
            )
            assignment_rows = cursor.fetchall()
            for row in assignment_rows:
                start_date = _as_date(row.get("calc_start_date"))
                end_date = _as_date(row.get("calc_end_date"))
                if (
                    row.get("order_status") != "訂單成立"
                    or not start_date
                    or not end_date
                    or start_date <= evaluated_on
                ):
                    continue
                for offset in range(1, 8):
                    buffer_date = end_date + timedelta(days=offset)
                    if month_start <= buffer_date <= month_end:
                        day = buffer_date.day
                        item = {
                            "work_date": buffer_date.strftime("%Y-%m-%d"),
                            "status": "buffer",
                            "assignment_id": row.get("assignment_id"),
                            "case_no": row.get("case_no"),
                            "staff_id": row.get("staff_id", staff_id),
                            "client_name": row.get("client_name"),
                            "order_status": row.get("order_status"),
                            "staff_name": row.get("staff_name"),
                            "is_work_day": False,
                            "is_double_pay": False,
                            "notes": "已鎖定／待成立 (排班完工後7天緩衝)",
                            "lock_id": None,
                            "plan_id": None,
                        }
                        grouped_rows.setdefault(day, []).append(item)
                        if day not in schedule_map:
                            schedule_map[day] = {
                                "status": "yellow",
                                "case_no": row.get("case_no"),
                                "client_name": row.get("client_name"),
                                "is_work_day": False,
                                "is_double_pay": False,
                                "assignment_id": row.get("assignment_id"),
                                "lock_id": None,
                                "plan_id": None,
                            }

            cursor.execute(
                """
                SELECT
                    id AS unavailability_block_id,
                    staff_id,
                    block_kind,
                    start_date,
                    end_date,
                    reason
                FROM scheduling_staff_unavailability_blocks
                WHERE staff_id = %s
                  AND status = 'effective'
                  AND start_date <= %s
                  AND (end_date IS NULL OR end_date >= %s)
                ORDER BY start_date, id
                """,
                (staff_id, month_end, month_start),
            )
            for row in cursor.fetchall():
                start_date = _as_date(row["start_date"])
                end_date = (
                    None if row["end_date"] is None else _as_date(row["end_date"])
                )
                if start_date is None or (
                    row["end_date"] is not None and end_date is None
                ):
                    raise ValueError("staff unavailability date is invalid")
                fact = StaffUnavailabilityCurrentFact(
                    int(row["unavailability_block_id"]),
                    int(row["staff_id"]),
                    str(row["block_kind"]),
                    start_date,
                    end_date,
                    row["reason"] or "",
                )
                current_date = max(fact.start_date, month_start)
                final_date = min(fact.end_date or month_end, month_end)
                while current_date <= final_date:
                    day = current_date.day
                    item = {
                        "work_date": current_date.strftime("%Y-%m-%d"),
                        "status": "staff_unavailability",
                        "assignment_id": None,
                        "case_no": None,
                        "staff_id": fact.staff_id,
                        "client_name": None,
                        "order_status": None,
                        "staff_name": None,
                        "is_work_day": False,
                        "is_double_pay": False,
                        "notes": None,
                        "unavailability_block_id": fact.block_id,
                        "unavailability_kind": fact.kind,
                        "unavailability_reason": fact.reason,
                    }
                    grouped_rows.setdefault(day, []).append(item)
                    current = schedule_map.get(day)
                    if current is None or _priority_status(
                        "unavailable"
                    ) > _priority_status(current["status"]):
                        schedule_map[day] = {
                            "status": "unavailable",
                            "case_no": None,
                            "client_name": None,
                            "is_work_day": False,
                            "is_double_pay": False,
                            "assignment_id": None,
                            "unavailability_block_id": fact.block_id,
                            "unavailability_kind": fact.kind,
                            "unavailability_reason": fact.reason,
                        }
                    current_date += timedelta(days=1)

            reservations = load_historical_reservation_rows(
                cursor, staff_ids=(staff_id,), window_start=month_start, window_end=month_end,
            ) if include_historical_reservations else ()
            for reservation in reservations:
                start = max(reservation["start_date"], month_start)
                end = min(reservation["end_date"], month_end)
                for offset in range((end - start).days + 1):
                    day = start + timedelta(days=offset)
                    summary = {
                        "status": "historical_reservation",
                        "case_no": reservation["case_no"],
                        "client_name": reservation["client_name"],
                        "assignment_id": None,
                        "is_work_day": False,
                        "is_double_pay": False,
                    }
                    grouped_rows.setdefault(day.day, []).append({
                        **summary,
                        "work_date": day.isoformat(),
                        "staff_id": staff_id,
                        "staff_name": reservation["staff_name"],
                        "order_status": reservation["order_status"],
                        **_historical_order_dates(reservation),
                    })
                    schedule_map.setdefault(day.day, summary)

            for d in range(1, num_days + 1):
                cur_d = date(year, month, d)
                cur_str = cur_d.strftime("%Y-%m-%d")
                day_rows = grouped_rows.get(d, [])
                if not day_rows:
                    days_list.append({
                        "work_date": cur_str,
                        "status": "available",
                        "assignment_id": None,
                        "case_no": None,
                        "staff_id": staff_id,
                        "client_name": None,
                        "order_status": None,
                        "staff_name": None,
                        "is_work_day": False,
                        "is_double_pay": False,
                        "notes": None,
                    })
                    schedule_map[d] = {
                        "status": "white",
                        "case_no": None,
                        "client_name": None,
                        "is_work_day": False,
                        "is_double_pay": False,
                        "assignment_id": None,
                    }
                else:
                    days_list.extend(sorted(day_rows, key=lambda row: row.get("starts_at", "~")))

        return {
            "staff_id": staff_id,
            "year": year,
            "month": month,
            "days": days_list,
            "schedule_map": schedule_map,
        }
    finally:
        conn.close()
