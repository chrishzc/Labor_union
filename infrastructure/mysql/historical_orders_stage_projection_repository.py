"""Historical-aware lifecycle scope for the existing Orders stage projection SQL."""

from __future__ import annotations

from collections.abc import Mapping

from domains.orders.lifecycle import OrderLifecycleScope, OrderLifecycleStatus
from infrastructure.mysql.orders_stage_projection_repository import (
    MySqlOrdersStageProjectionRepository,
    _PAGE_SQL,
    _candidate_filters,
    _cursor,
    _finalize_projection_rows,
    _limit,
)


_HISTORICAL_SCOPE = """   AND (%s = 'all' OR o.status NOT IN (%s, %s))"""
_HISTORICAL_SCOPE_REPLACEMENT = """   AND (
       %s = 'all'
       OR o.status NOT IN (%s, %s)
       OR (
           o.status = %s
           AND EXISTS (
               SELECT 1
                 FROM historical_order_adoption_receipts historical_done
                WHERE historical_done.case_no = o.case_no
                  AND historical_done.outcome = 'adopted'
           )
           AND (
               completion_fact.receipt_id IS NULL
               OR COALESCE(client_fact.client_obligation_count, 0) = 0
               OR COALESCE(client_fact.client_open_count, 0) > 0
               OR COALESCE(staff_fact.staff_obligation_count, 0) = 0
               OR COALESCE(staff_fact.staff_open_count, 0) > 0
           )
       )
   )"""

_HISTORICAL_PAGE_SQL = _PAGE_SQL.replace(
    _HISTORICAL_SCOPE,
    _HISTORICAL_SCOPE_REPLACEMENT,
)


class MySqlHistoricalAwareOrdersStageProjectionRepository(MySqlOrdersStageProjectionRepository):
    """Keep historical Step-11 work visible without redefining normal unfinished."""

    def fetch_page(
        self,
        *,
        after_case_no: str | None,
        page_size: int,
        lifecycle_scope: OrderLifecycleScope = OrderLifecycleScope.ALL,
        case_nos: tuple[str, ...] | None = None,
        lifecycle_statuses: frozenset[OrderLifecycleStatus] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        if lifecycle_scope is OrderLifecycleScope.ALL:
            return super().fetch_page(
                after_case_no=after_case_no,
                page_size=page_size,
                lifecycle_scope=lifecycle_scope,
                case_nos=case_nos,
                lifecycle_statuses=lifecycle_statuses,
            )

        # Unfinished historical work can depend on owner aggregates evaluated below.
        cursor_identity = _cursor(after_case_no)
        result_limit = _limit(page_size)
        filters, filter_parameters = _candidate_filters(case_nos, lifecycle_statuses)
        sql = _HISTORICAL_PAGE_SQL.replace(
            " WHERE o.case_no > %s\n",
            f" WHERE o.case_no > %s\n{filters}",
        )
        with self._connection.cursor() as cursor:
            cursor.execute(
                sql,
                (
                    cursor_identity,
                    *filter_parameters,
                    lifecycle_scope.value,
                    OrderLifecycleStatus.COMPLETED.value,
                    OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED.value,
                    OrderLifecycleStatus.COMPLETED.value,
                    result_limit,
                ),
            )
            return _finalize_projection_rows(self._connection, cursor.fetchall() or ())


__all__ = ["MySqlHistoricalAwareOrdersStageProjectionRepository"]
