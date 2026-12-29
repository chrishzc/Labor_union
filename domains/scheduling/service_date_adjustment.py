"""Scheduling's service-day merge, split and restoration rules."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from domains.orders.service_day_quota import ServiceDayQuota, assign_service_day_quotas


@dataclass(frozen=True, slots=True)
class ServiceDay:
    service_date: date
    staff_id: int | None
    hours_override: Literal[4, 8] | None

    def hours(self, contracted_daily_hours: Decimal) -> Decimal:
        return contracted_daily_hours if self.hours_override is None else Decimal(self.hours_override)


@dataclass(frozen=True, slots=True)
class AdjustmentTarget:
    service_date: date
    staff_id: int


@dataclass(frozen=True, slots=True)
class ServiceDateAdjustment:
    removed: tuple[ServiceDay, ...]
    inserted: tuple[ServiceDay, ...]
    days: tuple[ServiceDay, ...]
    total_hours: Decimal


def plan_service_date_adjustment(
    days: tuple[ServiceDay, ...],
    contracted_daily_hours: Decimal,
    source_dates: tuple[date, ...],
    targets: tuple[AdjustmentTarget, ...],
    *,
    reverse: ServiceDateAdjustment | None = None,
    nominal_hours_by_date: Mapping[date, Decimal] | None = None,
    service_day_quotas: tuple[ServiceDayQuota, ...] = (),
    plan_indices_by_date: Mapping[date, tuple[int, ...]] | None = None,
    confirmed_shortening: bool = False,
) -> ServiceDateAdjustment:
    def hours(day: ServiceDay) -> Decimal:
        if day.hours_override is not None:
            return Decimal(day.hours_override)
        if nominal_hours_by_date is not None:
            try:
                return nominal_hours_by_date[day.service_date]
            except KeyError as error:
                raise ValueError("service_date_adjustment_hours_conflict") from error
        return contracted_daily_hours

    current = {day.service_date: day for day in days}
    if len(current) != len(days):
        raise ValueError("service_date_adjustment_ownership_conflict")
    if len(set(source_dates)) != len(source_dates) or any(day not in current for day in source_dates):
        raise ValueError("service_date_adjustment_stale_source")
    if reverse is not None:
        if (targets or not source_dates
                or not set(source_dates).issubset(day.service_date for day in reverse.inserted)
                or any(current.get(day.service_date) != day for day in reverse.inserted)):
            raise ValueError("service_date_adjustment_stale_pair")
        removed, inserted = reverse.inserted, reverse.removed
    else:
        removed = tuple(current[day] for day in sorted(source_dates))
        source_hours = tuple(hours(day) for day in removed)
        if source_hours == (4, 4) and len(targets) == 1:
            replacement_hours = 8
        elif source_hours == (8,) and len(targets) == 2:
            replacement_hours = 4
        else:
            raise ValueError("service_date_adjustment_invalid_hours_or_day_count")
        inserted = tuple(
            ServiceDay(target.service_date, target.staff_id, replacement_hours)
            for target in sorted(targets, key=lambda target: target.service_date)
        )
    for day in removed:
        del current[day.service_date]
    for day in inserted:
        if day.service_date in current:
            raise ValueError("service_date_adjustment_ownership_conflict")
        current[day.service_date] = day
    total = sum((hours(day) for day in current.values()), Decimal(0))
    before = sum((hours(day) for day in days), Decimal(0))
    if total != before:
        raise ValueError("service_date_adjustment_hours_conflict")
    changed = ServiceDateAdjustment(removed, inserted, tuple(current[key] for key in sorted(current)), total)
    # Exact restoration of old receipts is exempt from the new mutation rule.
    # Previously permitted adjustments must still be undoable.
    if service_day_quotas and reverse is None:
        indices = plan_indices_by_date
        if indices is None:
            indices = {row.occurred_on: (row.quota_index,) for row in assign_service_day_quotas(
                service_day_quotas, tuple(sorted(day.service_date for day in days)),
                confirmed_shortening=confirmed_shortening,
            )}
        _validate_ordered_plan_change(changed, hours, service_day_quotas, indices, confirmed_shortening)
    return changed


def _validate_ordered_plan_change(
    change: ServiceDateAdjustment, hours: Callable[[ServiceDay], Decimal],
    quotas: tuple[ServiceDayQuota, ...], indices: Mapping[date, tuple[int, ...]],
    confirmed_shortening: bool,
) -> None:
    source_indices = {index for day in change.removed for index in indices.get(day.service_date, ())}
    if any(not indices.get(day.service_date) for day in change.removed):
        raise ValueError("service_date_adjustment_plan_boundary_shift_not_allowed")
    if len(source_indices) != 1:
        if len(change.removed) == 2:
            raise ValueError("service_date_adjustment_cross_plan_merge_not_allowed")
        raise ValueError("service_date_adjustment_plan_boundary_shift_not_allowed")
    preserved = {day.service_date: indices.get(day.service_date, ()) for day in change.days}
    target_index = next(iter(source_indices))
    for day in change.inserted:
        preserved[day.service_date] = (target_index,)
    # Compare every row with its financial source, not just the total or the
    # adjusted dates. A single day straddling a quota is rejected by the owner.
    from domains.orders.service_day_quota import assign_service_day_quotas_by_hours

    try:
        allocated = assign_service_day_quotas_by_hours(
            quotas, tuple((day.service_date, hours(day)) for day in change.days),
            confirmed_shortening=confirmed_shortening,
        )
    except ValueError as error:
        raise ValueError("service_date_adjustment_plan_boundary_shift_not_allowed") from error
    if any(preserved[row.occurred_on] != (row.quota_index,) for row in allocated):
        raise ValueError("service_date_adjustment_plan_boundary_shift_not_allowed")
