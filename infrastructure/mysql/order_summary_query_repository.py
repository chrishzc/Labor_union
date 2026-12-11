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

from infrastructure.mysql.order_staff_display_sql import (
    RECOMMENDED_STAFF_SOURCE_SQL,
    SCHEDULED_STAFF_LABELS_SQL,
    STAFF_LABELS_SQL,
    STAFF_NAMES_SQL,
)

_RECOMMENDED_STAFF_LABELS_SQL = f"""
       (
           SELECT GROUP_CONCAT(
                      CONCAT(COALESCE(recommended_staff.union_no, '未設定'), ' ',
                             COALESCE(recommended_staff.name, '姓名未設定'))
                      ORDER BY segment.segment_order
                      SEPARATOR '、'
                  )
             {RECOMMENDED_STAFF_SOURCE_SQL}
       )
"""

_FINANCE_STAFF_LABELS_SQL = f"""COALESCE(
    {STAFF_LABELS_SQL},
    {_RECOMMENDED_STAFF_LABELS_SQL},
    (SELECT CONCAT(COALESCE(person.union_no, '未設定'), ' ', COALESCE(person.name, '姓名未設定'))
       FROM staff person WHERE person.id = o.staff_id)
)"""


def _order_summary_projection_sql(staff_display_sql: str) -> str:
    return f"""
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
       {STAFF_NAMES_SQL} AS staff_name,
       {staff_display_sql} AS staff_display_label,
       {SCHEDULED_STAFF_LABELS_SQL} AS scheduled_staff_display_label,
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
"""
_ORDER_SUMMARY_PROJECTION_SQL = _order_summary_projection_sql(STAFF_LABELS_SQL)
_FINANCE_ORDER_SUMMARY_PROJECTION_SQL = _order_summary_projection_sql(_FINANCE_STAFF_LABELS_SQL)
_FINANCE_STAFF_SEARCH_SQL = f"""
       OR LOCATE(%s,{STAFF_LABELS_SQL}) > 0
       OR LOCATE(%s,{_RECOMMENDED_STAFF_LABELS_SQL}) > 0
       OR EXISTS (
           SELECT 1 FROM staff person
           WHERE (person.id = o.staff_id OR EXISTS (
               SELECT 1 FROM staff_obligations obligation
               WHERE obligation.case_no = o.case_no AND obligation.staff_id = person.id
                 AND obligation.status <> 'cancelled' AND obligation.direction = 'payable_to_staff'
           )) AND LOCATE(%s, CONCAT_WS(' ', person.union_no, person.name)) > 0
       )
"""
_CLOSE_SEARCH_SQL = "   )\n"
_ORDER_SUMMARY_PAGE_TAIL_SQL = " ORDER BY o.case_no LIMIT %s"
_ORDER_SUMMARY_PAGE_SQL = _ORDER_SUMMARY_PROJECTION_SQL + _CLOSE_SEARCH_SQL + _ORDER_SUMMARY_PAGE_TAIL_SQL


class MySqlOrderSummaryQueryRepository:
    def __init__(self, connection: Any, *, search_staff: bool = False) -> None:
        self._connection = connection
        self._search_staff = search_staff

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
        projection = _FINANCE_ORDER_SUMMARY_PROJECTION_SQL if self._search_staff else _ORDER_SUMMARY_PROJECTION_SQL
        staff_query = (query_text,) * 3 if self._search_staff and query_text else ()
        if staff_query:
            projection += _FINANCE_STAFF_SEARCH_SQL
        projection += _CLOSE_SEARCH_SQL
        sql = projection + _ORDER_SUMMARY_PAGE_TAIL_SQL
        if case_nos is not None:
            markers = ", ".join(("%s",) * len(case_nos))
            sql = projection + f" AND o.case_no IN ({markers})" + _ORDER_SUMMARY_PAGE_TAIL_SQL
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
                    *staff_query,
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
