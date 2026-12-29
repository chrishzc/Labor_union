"""MySQL adapter for the intentional one-order detail projection."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from infrastructure.mysql.order_staff_display_sql import DETAIL_STAFF_LABELS_SQL, DETAIL_STAFF_NAMES_SQL


_ORDER_DETAIL_SQL = f"""
SELECT o.case_no, o.client_id, o.staff_id, c.name AS client_name,
       {DETAIL_STAFF_NAMES_SQL} AS staff_name, {DETAIL_STAFF_LABELS_SQL} AS staff_display_label, o.status AS order_status, c.identity_status,
       o.cancel_reason, binding.group_id AS line_group_id, o.contract_identity,
       o.actual_start_date,
       o.actual_end_date, o.deposit_date, o.start_date, o.end_date,
       o.service_days, o.service_hours_per_day, o.deposit_service_days,
       o.floor_fee, o.custom_rest_dates, o.pricing_override_event_id
  FROM orders o
  JOIN clients c ON c.id = o.client_id
  LEFT JOIN staff s ON s.id = o.staff_id
  LEFT JOIN line_order_group_bindings binding ON binding.case_no = o.case_no
 WHERE o.case_no = %s
"""


class MySqlOrderDetailQueryRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def fetch_by_case_no(self, case_no: str):
        with self._connection.cursor() as cursor:
            cursor.execute(_ORDER_DETAIL_SQL, (case_no,))
            row = cursor.fetchone()
            if row is None:
                return None
            # Retain the bound pricing event as the only quota authority. The
            # detail projection exposes volume, never event IDs or rate data.
            from infrastructure.mysql.pricing_configuration_repository import (
                find_service_shortening_pricing_basis, load_case_ordered_service_plans,
            )
            plans = load_case_ordered_service_plans(cursor, row)
            detail = dict(row)
            detail.pop("pricing_override_event_id", None)
            if plans:
                quotas = tuple(plan.quota for plan in plans)
                remaining = row["service_days"]
                if (
                    type(remaining) is int
                    and 0 < remaining < sum(quota.service_days for quota in quotas)
                    and find_service_shortening_pricing_basis(cursor, {
                        **row, "status": row["order_status"],
                    }) is not None
                ):
                    # Read-only agreed-volume presentation. Existing shortening
                    # receipts authorize the retained ordered prefix; the bound
                    # rate/quantity event itself remains immutable.
                    prefix = []
                    for quota in quotas:
                        if remaining <= 0:
                            break
                        days = min(quota.service_days, remaining)
                        prefix.append(replace(quota, service_days=days))
                        remaining -= days
                    quotas = tuple(prefix)
                # If no authoritative shortening exists, keep the original
                # bound volume so consumers can distinguish it from current days.
                detail["service_day_quotas"] = quotas
            return detail


__all__ = ["MySqlOrderDetailQueryRepository"]
