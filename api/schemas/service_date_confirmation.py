"""Typed views for confirmed planned service dates."""

from datetime import date, datetime
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema
from api.schemas.order_terms import MatchingPlanSyncView
from api.schemas.holidays import HolidayCaseRepricingView


class OfficeScheduleFundingPortionView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["client", "subsidy"]
    amount_ntd: int


class OfficeScheduleStaffEntitlementView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    staff_id: int
    amount_ntd: int
    funding: list[OfficeScheduleFundingPortionView]


class OfficeScheduleQuoteView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    actual_start_date: date
    staff_entitlements: list[OfficeScheduleStaffEntitlementView]


class ServiceWeekView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    week_number: int = Field(gt=0)
    period_start: date
    period_end: date
    service_dates: list[date]
    service_day_count: int = Field(gt=0)


class BoundServiceStaffView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    staff_id: int = Field(gt=0)
    staff_name: str = Field(min_length=1)


class AdjustableServiceDayView(BaseModel):
    service_date: date
    staff_id: int | None = Field(gt=0)
    hours_override: Literal[4, 8] | None
    service_hours: float


class ServiceDateAdjustmentPairView(BaseModel):
    receipt_id: int = Field(gt=0)
    removed: list[AdjustableServiceDayView]
    inserted: list[AdjustableServiceDayView]


class ServiceDateAdjustmentQueryView(BaseModel):
    accounting_result: HolidayCaseRepricingView | None = None
    days: list[AdjustableServiceDayView]
    staff: list[BoundServiceStaffView]
    pairs: list[ServiceDateAdjustmentPairView]
    total_hours: float
    contracted_daily_hours: float
    nominal_daily_hours: Annotated[list[Annotated[float, Field(gt=0, le=24, multiple_of=0.5)]], Field(min_length=1)] | SkipJsonSchema[None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    first_schedule_days: list[AdjustableServiceDayView]


class ServiceDateAdjustmentHistoryDayView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_date: date
    staff_id: int | None = Field(gt=0)
    hours_override: Literal[4, 8] | None
    service_hours: Literal[4, 8] | None


class ServiceDateAdjustmentHistoryEntryView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_id: int = Field(gt=0)
    operation: Literal["merge", "split", "reverse"]
    created_at: datetime
    actor: str
    source: list[ServiceDateAdjustmentHistoryDayView]
    target: list[ServiceDateAdjustmentHistoryDayView]
    reverse_receipt_id: int | None = Field(gt=0)


class ServiceDateAdjustmentHistoryView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_date_adjustment_history: list[ServiceDateAdjustmentHistoryEntryView]


class ServiceDateAdjustmentPreviewView(BaseModel):
    order_version: int
    scheduling_version: int
    confirmed_version: int | None = Field(gt=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    removed: list[AdjustableServiceDayView]
    inserted: list[AdjustableServiceDayView]


class ServiceDateAdjustmentReceiptView(BaseModel):
    case_result: HolidayCaseRepricingView | None = None
    receipt_id: int = Field(gt=0)
    scheduling_version: int
    confirmed_version: int | None = Field(gt=0)


class ServiceDateConfirmationQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    case_no: str
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    contracted_service_days: int = Field(gt=0)
    suggested_dates: list[date]
    selectable_dates: list[date]
    current_version: int | None = Field(default=None, gt=0)
    current_dates: list[date]
    effective_service_dates: list[date] = Field(
        description="Dates from the complete effective Scheduling generation",
    )
    bound_staff: list[BoundServiceStaffView]
    arrangement_pending: bool
    historical_schedule_pending: bool = False
    date_adjustment: ServiceDateAdjustmentQueryView | None = None


class HistoricalArrangementSegmentView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    staff_id: int = Field(gt=0)
    assigned_start_date: date
    assigned_end_date: date
    service_dates: list[date] = Field(min_length=1)


class HistoricalArrangementPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    confirmed_version: int = Field(gt=0)
    segments: list[HistoricalArrangementSegmentView] = Field(min_length=1)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class HistoricalArrangementReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str
    scheduling_version: int = Field(ge=0)
    generation_number: int = Field(gt=0)
    assignment_ids: list[Annotated[int, Field(gt=0)]] = Field(min_length=1)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ServiceDateConfirmationPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    case_no: str
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    current_version: int | None = Field(default=None, gt=0)
    service_dates: list[date]
    weeks: list[ServiceWeekView]
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ServiceDateConfirmationReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str
    confirmed_version: int = Field(gt=0)
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    service_dates: list[date]
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    matching_plan_sync: MatchingPlanSyncView | None = None
    accounting_freeze_reminder: str | None = None
    accounting_due_date_account_version: int | None = None
