"""
File: terms.py
Description: 定義 Orders Terms 根事實、唯一料理需求補正與通用驗證。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from domains.client_finance.ordered_service_pricing import ServicePricingPlanChoice
from domains.orders.service_day_quota import ServiceDayQuota, assign_service_day_quotas, quota_daily_hours
from shared_kernel.money import MoneyNTD
from shared_kernel.validation import (
    require_canonical_text,
    require_positive_half_hour,
    require_positive_integer,
)

_CASE_NUMBER_MAXIMUM_LENGTH = 50
_TAIPEI = ZoneInfo("Asia/Taipei")


def canonical_service_mode(value: object) -> str | None:
    """Normalize the same Orders rest mode for planning and contract projection."""
    if value is None:
        return "連續服務"
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return "連續服務"
    canonical = {
        "無休": "連續服務", "週休1日": "休周日", "週休一日": "休周日",
        "週休二日": "週休2日", "周休二日": "週休2日",
    }.get(value, value)
    return canonical if canonical in {"休周六", "休周日", "週休2日", "連續服務"} else None


@dataclass(frozen=True, slots=True)
class ServiceTimeTerms:
    start_time: time | None
    end_time: time | None
    end_day_offset: int | None

    def __post_init__(self) -> None:
        values = (self.start_time, self.end_time, self.end_day_offset)
        if all(value is None for value in values):
            return
        if any(value is None for value in values):
            raise ValueError("service time terms must be all empty or all present")
        if self.end_day_offset not in {0, 1}:
            raise ValueError("service end day offset must be 0 or 1")
        if not isinstance(self.start_time, time) or not isinstance(self.end_time, time):
            raise TypeError("service start and end times must be time values")

    @property
    def complete(self) -> bool:
        return self.start_time is not None

    def for_daily_hours(self, daily_hours: Decimal | int | float) -> ServiceTimeTerms:
        """Derive a quota day's interval from the same confirmed start time.

        An unconfirmed start remains unconfirmed. This does not store a
        duplicate date or modify the existing date-specific override rule.
        """
        require_positive_half_hour(daily_hours, "service hours per day")
        if daily_hours > 24:
            raise ValueError("service hours per day must not exceed 24")
        if not self.complete:
            return self
        start = datetime.combine(date(2000, 1, 1), self.start_time)
        end = start + timedelta(minutes=int(Decimal(str(daily_hours)) * 60))
        return ServiceTimeTerms(self.start_time, end.time(), (end.date() - start.date()).days)

    def completion_instant(self, service_date: date) -> datetime:
        if not isinstance(service_date, date):
            raise TypeError("service date must be a date")
        if not self.complete:
            return datetime.combine(service_date, time.max, tzinfo=_TAIPEI)
        completion_date = service_date + timedelta(days=self.end_day_offset)
        return datetime.combine(completion_date, self.end_time, tzinfo=_TAIPEI)

    def service_start_instant(self, service_date: date) -> datetime:
        if not isinstance(service_date, date):
            raise TypeError("service date must be a date")
        return datetime.combine(
            service_date,
            self.start_time or time.min,
            tzinfo=_TAIPEI,
        )

    def service_interval(self, service_date: date) -> tuple[datetime, datetime] | None:
        if not self.complete:
            return None
        start = self.service_start_instant(service_date)
        end = self.completion_instant(service_date)
        return (start, end) if start < end else None

    def canonical_payload(self) -> dict[str, object]:
        return {
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "end_time": self.end_time.isoformat() if self.end_time else None,
            "end_day_offset": self.end_day_offset,
        }


@dataclass(frozen=True, slots=True)
class OrderTerms:
    planned_start_date: date
    service_days: int
    service_hours_per_day: float | int
    floor_fee: MoneyNTD
    service_time: ServiceTimeTerms
    requires_cooking: bool | None = None
    service_day_quotas: tuple[ServiceDayQuota, ...] = ()
    ordered_pricing_choices: tuple[ServicePricingPlanChoice, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.planned_start_date, date):
            raise TypeError("planned start date must be a date")
        require_positive_integer(self.service_days, "service days")
        require_positive_half_hour(
            self.service_hours_per_day,
            "service hours per day",
        )
        if not isinstance(self.floor_fee, MoneyNTD):
            raise TypeError("floor fee must be MoneyNTD")
        if not isinstance(self.service_time, ServiceTimeTerms):
            raise TypeError("service time must be ServiceTimeTerms")
        if self.requires_cooking is not None and not isinstance(
            self.requires_cooking, bool
        ):
            raise TypeError("requires cooking must be bool or None")
        if not isinstance(self.service_day_quotas, tuple) or not all(
            isinstance(quota, ServiceDayQuota) for quota in self.service_day_quotas
        ):
            raise ValueError("order_service_day_quotas_invalid")
        if not isinstance(self.ordered_pricing_choices, tuple) or not all(
            isinstance(choice, ServicePricingPlanChoice) for choice in self.ordered_pricing_choices
        ):
            raise ValueError("pricing_service_plan_choices_invalid")
        if self.ordered_pricing_choices:
            quotas = tuple(choice.quota for choice in self.ordered_pricing_choices)
            if self.service_day_quotas and quotas != self.service_day_quotas:
                raise ValueError("pricing_service_plan_days_mismatch")
            object.__setattr__(self, "service_day_quotas", quotas)
        if self.service_day_quotas:
            if sum(quota.service_days for quota in self.service_day_quotas) != self.service_days:
                raise ValueError("pricing_service_plan_days_mismatch")

    @property
    def agreed_service_hours(self) -> Decimal:
        if self.service_day_quotas:
            return sum(quota_daily_hours(self.service_day_quotas), Decimal(0))
        return Decimal(str(self.service_hours_per_day)) * self.service_days

    def nominal_hours_by_date(self, dates: tuple[date, ...]) -> dict[date, Decimal]:
        if not self.service_day_quotas:
            return dict.fromkeys(dates, Decimal(str(self.service_hours_per_day)))
        return {row.occurred_on: row.nominal_hours
                for row in assign_service_day_quotas(self.service_day_quotas, dates)}


    def canonical_payload(self) -> dict[str, object]:
        return {
            "floor_fee_ntd": self.floor_fee.amount,
            "planned_start_date": self.planned_start_date.isoformat(),
            "service_days": self.service_days,
            "service_hours_per_day": self.service_hours_per_day,
            "requires_cooking": self.requires_cooking,
            "service_time": self.service_time.canonical_payload(),
            **({"service_day_quotas": [
                {"service_days": quota.service_days, "daily_hours": str(quota.daily_hours)}
                for quota in self.service_day_quotas
            ]} if self.service_day_quotas else {}),
            **({"ordered_pricing_choices": [choice.canonical_payload()
                for choice in self.ordered_pricing_choices]} if self.ordered_pricing_choices else {}),
        }


@dataclass(frozen=True, slots=True)
class OrderAggregateFacts:
    case_no: str
    version: int
    terms: OrderTerms
    service_data_locked: bool
    client_identity_status: str
    historical_service_completed: bool = False
    historical_terms_correction_available: bool = False
    historical_service_in_progress: bool = False

    def is_historical_in_service_floor_fee_change(self, proposed_terms: OrderTerms) -> bool:
        return (
            self.historical_service_in_progress
            and self.terms.floor_fee != proposed_terms.floor_fee
            and replace(proposed_terms, floor_fee=self.terms.floor_fee) == self.terms
        )

    def __post_init__(self) -> None:
        require_canonical_text(
            self.case_no,
            "case number",
            _CASE_NUMBER_MAXIMUM_LENGTH,
        )
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise TypeError("order version must be an integer")
        if self.version < 0:
            raise ValueError("order version must be nonnegative")
        require_canonical_text(
            self.client_identity_status,
            "client identity status",
            100,
        )
        if not isinstance(self.service_data_locked, bool):
            raise TypeError("service data locked must be bool")


@dataclass(frozen=True, slots=True)
class OrderCookingRequirementFacts:
    case_no: str
    version: int
    requires_cooking: bool | None
    service_data_locked: bool

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", _CASE_NUMBER_MAXIMUM_LENGTH)
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 0:
            raise ValueError("order version must be a nonnegative integer")
        if self.requires_cooking is not None and not isinstance(self.requires_cooking, bool):
            raise TypeError("requires cooking must be bool or None")
        if not isinstance(self.service_data_locked, bool):
            raise TypeError("service data locked must be bool")


def validate_cooking_requirement_correction(
    current: OrderCookingRequirementFacts, requires_cooking: bool,
) -> None:
    if not isinstance(requires_cooking, bool):
        raise TypeError("requires cooking must be bool")
    if current.requires_cooking is not None:
        raise ValueError("cooking_requirement_already_known")


def is_unique_cooking_requirement_correction(
    current_terms: OrderTerms,
    proposed_terms: OrderTerms,
) -> bool:
    """Identify a cooking-only correction that preserves service and financial terms."""
    return (
        proposed_terms.requires_cooking is not None
        and replace(proposed_terms, requires_cooking=current_terms.requires_cooking) == current_terms
    )


def validate_terms_change(
    current: OrderAggregateFacts,
    proposed_terms: OrderTerms,
    *, floor_fee_correction: bool = False,
) -> None:
    if floor_fee_correction:
        if not (current.service_data_locked or current.historical_service_completed
                or current.historical_service_in_progress):
            raise ValueError("floor_fee_correction_requires_closed_service")
        if replace(proposed_terms, floor_fee=current.terms.floor_fee) != current.terms:
            raise ValueError("floor_fee_correction_must_only_change_fee")
        if proposed_terms.floor_fee == current.terms.floor_fee:
            raise ValueError("floor_fee_correction_requires_change")
        return
    if current.service_data_locked and not current.historical_terms_correction_available:
        if not is_unique_cooking_requirement_correction(current.terms, proposed_terms):
            raise ValueError("service_data_locked")
    if (
        proposed_terms.service_time != current.terms.service_time
        and not proposed_terms.service_time.complete
    ):
        raise ValueError("service_time_terms_incomplete")
