"""Read-only ordered-duration projection for formal schedule readers."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from domains.orders.service_day_quota import ServiceDayQuota
from infrastructure.mysql.pricing_configuration_repository import (
    find_service_shortening_pricing_basis, load_case_ordered_service_plans,
)
from infrastructure.mysql.service_date_adjustment_repository import load_ordered_effective_service_hours


def load_ordered_formal_hours(
    cursor, order_row, generation_id: int | None,
    *, quotas: tuple[ServiceDayQuota, ...] | None = None,
) -> dict[date, Decimal] | None:
    """Read the full effective generation before any staff/week projection.

    Only callers with current formal generation evidence may supply a generation.
    Single-plan and legacy records retain their original scalar read paths.
    """
    if generation_id is None or order_row.get("pricing_override_event_id") is None:
        return None
    if quotas is None:
        quotas = tuple(plan.quota for plan in load_case_ordered_service_plans(cursor, order_row))
    if not quotas:
        return None
    return load_ordered_effective_service_hours(
        cursor, order_row["case_no"], int(generation_id), int(order_row["service_days"]),
        Decimal(str(order_row["service_hours_per_day"])), quotas, lock=False,
        confirmed_plan_shortening=find_service_shortening_pricing_basis(cursor, order_row) is not None,
    )
