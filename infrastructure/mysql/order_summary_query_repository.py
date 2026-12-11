"""
File: order_summary_query_repository.py
Description: 依 Orders canonical lifecycle scope 提供 bounded 摘要查詢。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from domains.orders.lifecycle import OrderLifecycleScope, OrderLifecycleStatus
from shared_kernel.performance import MAXIMUM_PAGE_SIZE

_STAFF_NAMES_SQL = """
       COALESCE(
           (
               SELECT GROUP_CONCAT(
                          assigned_staff.name
                          ORDER BY assignment.assignment_sequence
                          SEPARATOR '、'
                      )
                 FROM case_staff_assignments assignment
                 JOIN staff assigned_staff
                   ON assigned_staff.id = assignment.staff_id
                WHERE assignment.case_no = o.case_no
                  AND assignment.status <> 'cancelled'
           ),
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
       )
"""

# Both projections use the same assignment/historical precedence.
_STAFF_LABELS_SQL = _STAFF_NAMES_SQL.replace(
    "assigned_staff.name", "CONCAT(COALESCE(assigned_staff.union_no, '未設定'), ' ', COALESCE(assigned_staff.name, '姓名未設定'))",
).replace(
    "historical_staff.name", "CONCAT(COALESCE(historical_staff.union_no, '未設定'), ' ', COALESCE(historical_staff.name, '姓名未設定'))",
)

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

_RECOMMENDED_STAFF_LABELS_SQL = """
       (
           SELECT GROUP_CONCAT(
                      CONCAT(COALESCE(recommended_staff.union_no, '未設定'), ' ',
                             COALESCE(recommended_staff.name, '姓名未設定'))
                      ORDER BY segment.segment_order
                      SEPARATOR '、'
                  )
             FROM caregiver_matching_plans plan
             JOIN caregiver_matching_plan_segments segment ON segment.plan_id = plan.id
             JOIN staff recommended_staff ON recommended_staff.id = segment.staff_id
            WHERE plan.case_no = o.case_no
              AND plan.is_active = 1
              AND plan.status IN ('proposed', 'accepted')
       )
"""

_ORDER_SUMMARY_PROJECTION_SQL = f"""
SELECT o.case_no,
       c.name AS client_name,
       o.status AS order_status,
       o.start_date,
       o.end_date,
       o.actual_start_date,
       o.actual_end_date,
       CASE
           WHEN o.status IN (
               '歷史訂單－未服務',
               '歷史訂單－服務中',
               '歷史訂單－服務完成',
               '歷史訂單－帳務完成'
           ) THEN (
               SELECT MAX(historical_pairing.source_start_date)
                 FROM historical_order_adoption_receipts historical_receipt
                 JOIN historical_order_pairing_evidence historical_pairing
                   ON historical_pairing.receipt_id = historical_receipt.id
                WHERE historical_receipt.id = (
                      SELECT MAX(latest_historical_receipt.id)
                        FROM historical_order_adoption_receipts latest_historical_receipt
                       WHERE latest_historical_receipt.case_no = o.case_no
                         AND latest_historical_receipt.outcome = 'adopted'
                )
                  AND historical_pairing.caregiver_ordinal = 1
           )
           ELSE NULL
       END AS historical_source_start_date,
       CASE
           WHEN o.status IN (
               '歷史訂單－未服務',
               '歷史訂單－服務中',
               '歷史訂單－服務完成',
               '歷史訂單－帳務完成'
           ) THEN (
               SELECT MAX(historical_pairing.source_end_date)
                 FROM historical_order_adoption_receipts historical_receipt
                 JOIN historical_order_pairing_evidence historical_pairing
                   ON historical_pairing.receipt_id = historical_receipt.id
                WHERE historical_receipt.id = (
                      SELECT MAX(latest_historical_receipt.id)
                        FROM historical_order_adoption_receipts latest_historical_receipt
                       WHERE latest_historical_receipt.case_no = o.case_no
                         AND latest_historical_receipt.outcome = 'adopted'
                )
                  AND historical_pairing.caregiver_ordinal = 1
           )
           ELSE NULL
       END AS historical_source_end_date,
       c.identity_status,
       o.service_days,
       order_details.total_employer_self_pay_payable,
       {_STAFF_NAMES_SQL} AS staff_name,
       {_STAFF_LABELS_SQL} AS staff_display_label,
       {_SCHEDULED_STAFF_LABELS_SQL} AS scheduled_staff_display_label,
       {_RECOMMENDED_STAFF_LABELS_SQL} AS recommended_staff_display_label
  FROM orders o FORCE INDEX (PRIMARY)
  JOIN clients c ON c.id = o.client_id
  JOIN v_order_details order_details ON order_details.case_no = o.case_no
 WHERE o.case_no > %s
   AND (%s = 'all' OR o.status NOT IN (%s, %s))
   AND (
       %s IS NULL
       OR o.case_no LIKE CONCAT('%%', %s, '%%')
       OR o.case_no LIKE CONCAT('%%', %s, '%%')
       OR c.name LIKE CONCAT('%%', %s, '%%')
   )
"""
_ORDER_SUMMARY_PAGE_TAIL_SQL = " ORDER BY o.case_no LIMIT %s"
_ORDER_SUMMARY_PAGE_SQL = _ORDER_SUMMARY_PROJECTION_SQL + _ORDER_SUMMARY_PAGE_TAIL_SQL


class MySqlOrderSummaryQueryRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def fetch_page(
        self,
        *,
        after_case_no: str | None,
        page_size: int,
        query_text: str | None,
        lifecycle_scope: OrderLifecycleScope = OrderLifecycleScope.ALL,
        case_nos: tuple[str, ...] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        cursor_case_no = _cursor_case_no(after_case_no)
        result_limit = _result_limit(page_size)
        clean_query = re.sub(r"^(?:HC|hc)\s*", "", query_text).strip() if query_text else None
        sql = _ORDER_SUMMARY_PAGE_SQL
        if case_nos is not None:
            markers = ", ".join(("%s",) * len(case_nos))
            sql = _ORDER_SUMMARY_PROJECTION_SQL + f" AND o.case_no IN ({markers})" + _ORDER_SUMMARY_PAGE_TAIL_SQL
        with self._connection.cursor() as cursor:
            cursor.execute(
                sql,
                (
                    cursor_case_no,
                    lifecycle_scope.value,
                    OrderLifecycleStatus.COMPLETED.value,
                    OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED.value,
                    query_text,
                    query_text,
                    clean_query or query_text,
                    query_text,
                    *(case_nos or ()),
                    result_limit,
                ),
            )
            return tuple(cursor.fetchall() or ())


def _cursor_case_no(after_case_no: str | None) -> str:
    if after_case_no is None:
        return ""
    if not isinstance(after_case_no, str):
        raise TypeError("after_case_no must be a string or None")
    if not after_case_no or after_case_no.strip() != after_case_no:
        raise ValueError("after_case_no must be canonical")
    if len(after_case_no) > 50:
        raise ValueError("after_case_no exceeds database identity length")
    return after_case_no


def _result_limit(page_size: int) -> int:
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise TypeError("page_size must be an integer")
    if not 1 <= page_size <= MAXIMUM_PAGE_SIZE:
        raise ValueError("page_size is outside the bounded query policy")
    return page_size + 1


__all__ = ["MySqlOrderSummaryQueryRepository"]
