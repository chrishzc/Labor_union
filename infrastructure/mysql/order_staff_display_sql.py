"""Shared read-only caregiver name projections for an order aliased as o."""

_ASSIGNED_STAFF_NAMES_SQL = """
           (
               SELECT GROUP_CONCAT(
                          assigned_staff.name
                          ORDER BY assignment.assignment_sequence, assignment.id
                          SEPARATOR '、'
                      )
                 FROM case_staff_assignments assignment
                 JOIN staff assigned_staff
                   ON assigned_staff.id = assignment.staff_id
                WHERE assignment.case_no = o.case_no
                  AND assignment.status NOT IN ('cancelled', 'replaced')
                  AND NOT EXISTS (
                      SELECT 1 FROM case_staff_assignments earlier
                       WHERE earlier.case_no = assignment.case_no
                         AND earlier.generation_id <=> assignment.generation_id
                         AND earlier.staff_id = assignment.staff_id
                         AND earlier.status NOT IN ('cancelled', 'replaced')
                         AND (earlier.assignment_sequence, earlier.id)
                             < (assignment.assignment_sequence, assignment.id)
                  )
                  AND assignment.generation_id <=> (
                      SELECT current_schedule.effective_generation_id
                        FROM scheduling_aggregates current_schedule
                       WHERE current_schedule.case_no = o.case_no
                  )
           )
"""

_HISTORICAL_STAFF_NAMES_SQL = """
           CASE
                      WHEN o.status IN (
                          '歷史訂單－未服務',
                          '歷史訂單－服務中',
                          '歷史訂單－服務完成',
                          '歷史訂單－帳務完成'
                      ) THEN (
                          SELECT GROUP_CONCAT(
                                     historical_staff.name
                                     ORDER BY historical_pairing.caregiver_ordinal
                                     SEPARATOR '、'
                                 )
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
                             AND historical_pairing.resolution IN (
                                 'evidence_only', 'assignment_candidate', 'assignment_reused'
                             )
                      )
                      ELSE NULL
                      END
"""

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
