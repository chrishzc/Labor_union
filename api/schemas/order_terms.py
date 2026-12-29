"""Typed HTTP contracts for Orders Terms Query, Preview, and Apply."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from domains.orders.lifecycle import OrderLifecycleStatus

_PositiveId = Annotated[int, Field(gt=0)]
_Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_LocalTime = Annotated[str, Field(
    pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:[.][0-9]{1,6})?$",
    examples=["09:00:00"],
)]


class UnconfirmedServiceTimeTermsView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_time: None
    end_time: None
    end_day_offset: None


class ConfirmedServiceTimeTermsView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_time: _LocalTime
    end_time: _LocalTime
    end_day_offset: Literal[0, 1]


ServiceTimeTermsView = UnconfirmedServiceTimeTermsView | ConfirmedServiceTimeTermsView


class ServicePricingRateView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    covered: int = Field(ge=0, strict=True)
    excess: int = Field(gt=0, strict=True)


class ServicePricingQuotaView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_days: int = Field(gt=0, strict=True)
    daily_hours: Decimal = Field(gt=0, le=24, multiple_of=Decimal("0.5"))


class ServicePricingChoiceView(ServicePricingQuotaView):
    identity_name: str = Field(min_length=1, max_length=100)
    client: ServicePricingRateView | None
    payroll: ServicePricingRateView | None


class ServicePricingOptionView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identity_name: str = Field(min_length=1, max_length=100)
    client: ServicePricingRateView
    payroll: ServicePricingRateView
    subsidy_hours: Decimal = Field(ge=0)
    daily_subsidy_hours: Decimal = Field(ge=0, le=24)


class OrderTermsView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    planned_start_date: date
    service_days: int = Field(gt=0)
    service_hours_per_day: float = Field(gt=0, le=24, multiple_of=0.5)
    requires_cooking: bool | None
    floor_fee_ntd: int = Field(ge=0)
    service_time: ServiceTimeTermsView
    service_day_quotas: list[ServicePricingQuotaView] = Field(default_factory=list)
    ordered_pricing_choices: list[ServicePricingChoiceView] = Field(default_factory=list)


class TermsAssignmentView(BaseModel):
    assignment_id: _PositiveId
    staff_id: _PositiveId
    service_days: int = Field(gt=0)
    service_dates: list[date] = Field(default_factory=list)


class AdjustedPhysicalServiceDayView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_date: date
    assignment_id: _PositiveId
    staff_id: _PositiveId
    hours: float = Field(gt=0, le=24, multiple_of=0.5)


class AdjustedServiceSourceDayView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_date: date
    source_day_hours: float = Field(gt=0, le=24, multiple_of=0.5)
    physical_days: list[AdjustedPhysicalServiceDayView] = Field(min_length=1)


class MatchingPlanSyncView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["synced", "conflict", "manual_required", "unchanged", "stale"]
    reason: str | None
    expected_service_dates: list[date]
    matching_service_dates: list[date]
    can_align: bool
    plan_id: int | None = Field(gt=0)
    plan_version: int | None = Field(ge=0)
    matching_segment_id: int | None = Field(gt=0)
    requires_date_reconfirmation: bool = False
    accounting_freeze_reminder: str | None = None
    accounting_due_date_account_version: int | None = None
    reason_code: str | None = None


class OrderTermsQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1)
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    scheduling_generation: int = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    service_data_locked: bool
    service_quantity_lock_reason: Literal["service_started", "service_started_replacement_blocked"] | None = None
    actual_start_date: date | None = None
    service_mode: Literal["休周六", "休周日", "週休2日", "連續服務"] | None = None
    ordered_pricing_options: list[ServicePricingOptionView] = Field(default_factory=list)
    matching_plan_sync: MatchingPlanSyncView | None = None
    floor_fee_correction_available: bool = False
    historical_terms_correction_available: bool = False
    historical_accounting_pending: list[str] = Field(default_factory=list)
    terms: OrderTermsView
    confirmed_service_dates: list[date] = Field(default_factory=list)
    confirmed_service_date_version: int | None = Field(default=None, ge=0)
    assignments: list[TermsAssignmentView] = Field(default_factory=list)
    adjusted_service_source_days: list[AdjustedServiceSourceDayView] | None = None
    adjusted_service_source_days_required: bool = False


class OrderTermsLifecycleImpactView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    before_status: OrderLifecycleStatus
    after_status: OrderLifecycleStatus
    actual_end_date: date | None
    completion_instant: datetime | None
    business_date: date
    service_completion_reached: bool
    service_data_lock_was_present: bool
    service_data_lock_should_exist: bool
    alert_codes: list[str]
    fingerprint: _Fingerprint


class OrderTermsPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    before: OrderTermsView
    after: OrderTermsView
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    scheduling_generation: int = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    scheduling: dict[str, Any]
    client_finance_impact: dict[str, Any] | None
    payroll_impact: dict[str, Any] | None
    lifecycle_impact: OrderTermsLifecycleImpactView
    requires_formal_apply: bool
    historical_accounting_pending: list[str] = Field(default_factory=list)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    accounting_freeze_reminder: str | None = None


class OrderTermsReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1)
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    scheduling_generation: int = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    lifecycle_status: OrderLifecycleStatus
    service_data_lock_formed: bool
    cancelled_assignment_ids: list[_PositiveId]
    created_assignment_keys: list[Annotated[str, Field(min_length=1)]]
    official_service_day_count: int = Field(ge=0)
    official_service_hours: float = Field(ge=0, multiple_of=0.5)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    accounting_freeze_reminder: str | None = None
    matching_plan_sync: MatchingPlanSyncView | None = None


class OrderTermsTypedErrorView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    code: str
    message: str
    correlation_id: str
    field_errors: list[dict[str, Any]] = Field(default_factory=list)
    domain_blockers: list[str] = Field(default_factory=list)
    retryable: bool = False
    current_version: int | None = None
