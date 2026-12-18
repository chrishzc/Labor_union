"""
File: order_staff_display_sql.py
Description: 訂單綁定月嫂的共用 SQL 條件、投影片段與多層回退解析器（以 o 為 orders 別名）。
"""

from __future__ import annotations

import json

HISTORICAL_ORDER_STATUSES = (
    "歷史訂單－未服務",
    "歷史訂單－服務中",
    "歷史訂單－服務完成",
    "歷史訂單－帳務完成",
)
HISTORICAL_PAIRING_BOUND_RESOLUTIONS = (
    "evidence_only",
    "assignment_candidate",
    "assignment_reused",
)

_HISTORICAL_STATUSES_SQL = ", ".join(f"'{status}'" for status in HISTORICAL_ORDER_STATUSES)
_HISTORICAL_RESOLUTIONS_SQL = ", ".join(f"'{resolution}'" for resolution in HISTORICAL_PAIRING_BOUND_RESOLUTIONS)

_EFFECTIVE_ASSIGNMENT_FROM_WHERE_SQL = """
                 FROM case_staff_assignments assignment
                 JOIN staff assigned_staff
                   ON assigned_staff.id = assignment.staff_id
                WHERE assignment.case_no = o.case_no
                  AND assignment.status NOT IN ('cancelled', 'replaced')
"""

_EFFECTIVE_ASSIGNMENT_GENERATION_MATCH_SQL = """
                  AND assignment.generation_id <=> (
                      SELECT current_schedule.effective_generation_id
                        FROM scheduling_aggregates current_schedule
                       WHERE current_schedule.case_no = o.case_no
                  )
"""

_EFFECTIVE_ASSIGNMENT_PORTABLE_GENERATION_MATCH_SQL = """
                  AND (
                      (assignment.generation_id IS NULL AND current_schedule.effective_generation_id IS NULL)
                      OR assignment.generation_id = current_schedule.effective_generation_id
                  )
"""

_LATEST_HISTORICAL_PAIRING_FROM_WHERE_SQL = f"""
                            FROM historical_order_adoption_receipts historical_receipt
                            JOIN historical_order_pairing_evidence historical_pairing
                              ON historical_pairing.receipt_id = historical_receipt.id
                            JOIN staff historical_staff
                              ON historical_staff.id = historical_pairing.staff_id
                           WHERE historical_receipt.id = (
                                 SELECT MAX(latest_historical_receipt.id)
                                   FROM historical_order_adoption_receipts latest_historical_receipt
                                  WHERE latest_historical_receipt.case_no = o.case_no
                                    AND latest_historical_receipt.outcome = 'adopted'
                           )
                             AND historical_pairing.staff_id IS NOT NULL
                             AND historical_pairing.resolution IN ({_HISTORICAL_RESOLUTIONS_SQL})
"""


def _historical_order_case_sql(subquery_sql: str) -> str:
    return f"""
           CASE
                      WHEN o.status IN ({_HISTORICAL_STATUSES_SQL}) THEN ({subquery_sql})
                      ELSE NULL
                      END
"""


_ASSIGNED_STAFF_NAMES_SQL = f"""
           (
               SELECT GROUP_CONCAT(
                          assigned_staff.name
                          ORDER BY assignment.assignment_sequence, assignment.id
                          SEPARATOR '、'
                      )
                 {_EFFECTIVE_ASSIGNMENT_FROM_WHERE_SQL}
                  AND NOT EXISTS (
                      SELECT 1 FROM case_staff_assignments earlier
                       WHERE earlier.case_no = assignment.case_no
                         AND earlier.generation_id <=> assignment.generation_id
                         AND earlier.staff_id = assignment.staff_id
                         AND earlier.status NOT IN ('cancelled', 'replaced')
                         AND (earlier.assignment_sequence, earlier.id)
                             < (assignment.assignment_sequence, assignment.id)
                  )
                 {_EFFECTIVE_ASSIGNMENT_GENERATION_MATCH_SQL}
           )
"""

_HISTORICAL_STAFF_NAMES_SQL = _historical_order_case_sql(f"""
                          SELECT GROUP_CONCAT(
                                     historical_staff.name
                                     ORDER BY historical_pairing.caregiver_ordinal
                                     SEPARATOR '、'
                                 )
                            {_LATEST_HISTORICAL_PAIRING_FROM_WHERE_SQL}
""")

# Portable JSON projections (MySQL 8 JSON_ARRAYAGG & SQLite json_group_array test harness).
# Requires `scheduling_aggregates current_schedule` to be joined on `o.case_no`.
BOUND_STAFF_ASSIGNMENTS_JSON_SQL = f"""
           (
               SELECT JSON_ARRAYAGG(
                          JSON_ARRAY(assignment.assignment_sequence, assignment.id, assigned_staff.name)
                      )
                 {_EFFECTIVE_ASSIGNMENT_FROM_WHERE_SQL}
                 {_EFFECTIVE_ASSIGNMENT_PORTABLE_GENERATION_MATCH_SQL}
           )
"""

BOUND_STAFF_HISTORICAL_JSON_SQL = _historical_order_case_sql(f"""
                          SELECT JSON_ARRAYAGG(
                                     JSON_ARRAY(
                                         historical_pairing.caregiver_ordinal,
                                         historical_pairing.id,
                                         historical_staff.name
                                     )
                                 )
                            {_LATEST_HISTORICAL_PAIRING_FROM_WHERE_SQL}
""")

_SCHEDULED_STAFF_LABELS_SQL = """
       (
           SELECT GROUP_CONCAT(
                      CONCAT(COALESCE(scheduled_staff.union_no, '未設定'), ' ',
                             COALESCE(scheduled_staff.name, '姓名未設定'))
                      ORDER BY assignment.assignment_sequence, assignment.id
                      SEPARATOR '、'
                  )
             FROM scheduling_aggregates scheduling
             JOIN case_staff_assignments assignment
               ON assignment.case_no = scheduling.case_no
              AND assignment.generation_id = scheduling.effective_generation_id
             JOIN staff scheduled_staff ON scheduled_staff.id = assignment.staff_id
            WHERE scheduling.case_no = o.case_no
              AND assignment.id = (
                  SELECT first_assignment.id
                    FROM case_staff_assignments first_assignment
                   WHERE first_assignment.case_no = assignment.case_no
                     AND first_assignment.generation_id = assignment.generation_id
                     AND first_assignment.staff_id = assignment.staff_id
                     AND first_assignment.status NOT IN ('cancelled', 'replaced')
                     AND EXISTS (
                         SELECT 1
                           FROM staff_schedule schedule
                          WHERE schedule.assignment_id = first_assignment.id
                            AND schedule.generation_id = first_assignment.generation_id
                            AND schedule.effective_marker = 1
                            AND schedule.is_work_day = 1
                     )
                   ORDER BY first_assignment.assignment_sequence, first_assignment.id
                   LIMIT 1
              )
       )
"""

RECOMMENDED_STAFF_SOURCE_SQL = """
             FROM caregiver_matching_plans plan
             JOIN caregiver_matching_plan_segments segment ON segment.plan_id = plan.id
             JOIN staff recommended_staff ON recommended_staff.id = segment.staff_id
            WHERE plan.case_no = o.case_no
              AND plan.is_active = 1
              AND plan.status IN ('proposed', 'accepted')
"""


def _recommended_staff_sql(display: str) -> str:
    return f"""
       (
           SELECT GROUP_CONCAT(
                      {display}
                      ORDER BY segment.segment_order
                      SEPARATOR '、'
                  )
             {RECOMMENDED_STAFF_SOURCE_SQL}
       )
"""


_RECOMMENDED_STAFF_NAMES_SQL = _recommended_staff_sql("recommended_staff.name")
# Use the same source precedence whether a display includes union numbers or not.
_ASSIGNED_STAFF_LABELS_SQL = _ASSIGNED_STAFF_NAMES_SQL.replace(
    "assigned_staff.name", "CONCAT(COALESCE(assigned_staff.union_no, '未設定'), ' ', COALESCE(assigned_staff.name, '姓名未設定'))",
)
_HISTORICAL_STAFF_LABELS_SQL = _HISTORICAL_STAFF_NAMES_SQL.replace(
    "historical_staff.name", "CONCAT(COALESCE(historical_staff.union_no, '未設定'), ' ', COALESCE(historical_staff.name, '姓名未設定'))",
)

STAFF_NAMES_SQL = f"COALESCE({_ASSIGNED_STAFF_NAMES_SQL}, {_HISTORICAL_STAFF_NAMES_SQL})"
STAFF_LABELS_SQL = f"COALESCE({_ASSIGNED_STAFF_LABELS_SQL}, {_HISTORICAL_STAFF_LABELS_SQL})"
SCHEDULED_STAFF_LABELS_SQL = _SCHEDULED_STAFF_LABELS_SQL
DETAIL_STAFF_NAMES_SQL = (
    f"COALESCE({_ASSIGNED_STAFF_NAMES_SQL}, {_RECOMMENDED_STAFF_NAMES_SQL}, s.name, {_HISTORICAL_STAFF_NAMES_SQL})"
)

_RECOMMENDED_STAFF_LABELS_SQL = _recommended_staff_sql(
    "CONCAT(COALESCE(recommended_staff.union_no, '未設定'), ' ', COALESCE(recommended_staff.name, '姓名未設定'))",
)
DETAIL_STAFF_LABELS_SQL = (
    f"COALESCE({_ASSIGNED_STAFF_LABELS_SQL}, {_RECOMMENDED_STAFF_LABELS_SQL}, "
    "CASE WHEN s.id IS NOT NULL THEN CONCAT(COALESCE(s.union_no, '未設定'), ' ', s.name) END, "
    f"{_HISTORICAL_STAFF_LABELS_SQL})"
)


def parse_ordered_staff_names(raw: object) -> tuple[str, ...]:
    """Parse ordered caregiver name entries (JSON triples or sequence) and deduplicate."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                raw = json.loads(text)
            except json.JSONDecodeError:
                raw = text.splitlines()
        else:
            raw = text.splitlines()
    entries: list[tuple[int, int, str]] = []
    if isinstance(raw, (list, tuple)):
        for idx, item in enumerate(raw):
            if isinstance(item, (list, tuple)) and len(item) >= 3:
                seq = int(item[0]) if item[0] is not None else 0
                row_id = int(item[1]) if item[1] is not None else idx
                name = str(item[2] or "").strip()
            else:
                seq, row_id, name = 0, idx, str(item or "").strip()
            if name:
                entries.append((seq, row_id, name))
    entries.sort(key=lambda entry: (entry[0], entry[1]))
    names: list[str] = []
    for _, _, name in entries:
        if name not in names:
            names.append(name)
    return tuple(names)


def resolve_bound_staff_names(
    assigned_raw: object,
    historical_raw: object = None,
    fallback_name: object = None,
) -> tuple[str, ...]:
    """Resolve bound caregiver names: effective schedule -> historical pairing -> orders.staff_id."""
    names = parse_ordered_staff_names(assigned_raw)
    if names:
        return names
    historical_names = parse_ordered_staff_names(historical_raw)
    if historical_names:
        return historical_names
    fallback = str(fallback_name or "").strip()
    return (fallback,) if fallback else ()
