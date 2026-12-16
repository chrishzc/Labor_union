"""Read-only audit for established orders missing active formal assignments.

Usage:
    python -m scripts.audit_established_orders_without_schedule
    python -m scripts.audit_established_orders_without_schedule --json
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
from typing import Any

from infrastructure.mysql.mysql_adapter import get_connection


AUDIT_SQL = (
    "SELECT o.case_no,o.status AS order_status,o.start_date,o.end_date,o.actual_start_date,"
    "c.id AS client_id,c.name AS client_name,"
    "EXISTS("
    "SELECT 1 FROM order_lifecycle_state_events ev "
    "WHERE ev.case_no=o.case_no AND ev.trigger_event='deposit_gate_overridden'"
    ") AS has_deposit_gate_override,"
    "EXISTS("
    "SELECT 1 FROM client_payment_terms t "
    "JOIN client_payment_terms_events pe ON pe.id=t.current_event_id "
    "WHERE t.case_no=o.case_no AND pe.source_event_identity LIKE 'deposit-gate-override:%%'"
    ") AS deposit_gate_override_active,"
    "("
    "SELECT COUNT(*) FROM caregiver_availability_locks l "
    "JOIN caregiver_matching_plans p ON p.id=l.plan_id "
    "WHERE p.case_no=o.case_no AND l.status='active' AND l.is_active=1"
    ") AS active_waiting_lock_count,"
    "("
    "SELECT MAX(p.id) FROM caregiver_matching_plans p "
    "WHERE p.case_no=o.case_no AND p.is_active=1 AND p.status IN ('proposed','accepted')"
    ") AS active_plan_id "
    "FROM orders o "
    "JOIN clients c ON c.id=o.client_id "
    "WHERE o.status='訂單成立' "
    "AND NOT EXISTS ("
    "SELECT 1 FROM case_staff_assignments a "
    "WHERE a.case_no=o.case_no AND a.status NOT IN ('cancelled','replaced')"
    ") "
    "ORDER BY o.case_no"
)


def find_established_orders_without_schedule(connection: Any) -> list[dict[str, Any]]:
    """Query established orders that have zero non-cancelled formal assignments."""
    with connection.cursor() as cursor:
        cursor.execute(AUDIT_SQL)
        rows = cursor.fetchall() or ()
    return [_serialize_row(row) for row in rows]


def _serialize_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "case_no": str(row["case_no"]),
        "order_status": str(row["order_status"]),
        "start_date": row["start_date"].isoformat() if row.get("start_date") else None,
        "end_date": row["end_date"].isoformat() if row.get("end_date") else None,
        "actual_start_date": row["actual_start_date"].isoformat() if row.get("actual_start_date") else None,
        "client_id": int(row["client_id"]),
        "client_name": str(row.get("client_name") or ""),
        "has_deposit_gate_override": bool(row.get("has_deposit_gate_override")),
        "deposit_gate_override_active": bool(row.get("deposit_gate_override_active")),
        "active_waiting_lock_count": int(row.get("active_waiting_lock_count") or 0),
        "active_plan_id": int(row["active_plan_id"]) if row.get("active_plan_id") is not None else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    connection = get_connection()
    try:
        items = find_established_orders_without_schedule(connection)
    finally:
        connection.close()

    if args.json:
        print(json.dumps({"count": len(items), "items": items}, ensure_ascii=False, indent=2))
        return 0

    print(f"Found {len(items)} established orders without active case_staff_assignments:")
    for item in items:
        print(
            f"- {item['case_no']} | {item['start_date']}~{item['end_date']} | "
            f"override_event={item['has_deposit_gate_override']} | "
            f"override_active={item['deposit_gate_override_active']} | "
            f"active_locks={item['active_waiting_lock_count']} | "
            f"plan_id={item['active_plan_id']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
