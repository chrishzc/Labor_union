"""File: line_staff_self_service.py
Description: 定義已驗證月嫂 LIFF 查詢與請假申請的傳輸模型。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from api.schemas.staff_availability import StaffUnavailabilityBlockView


class StaffLiffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    flow_id: str = Field(default="", max_length=191)
    line_id_token: str = Field(default="", max_length=4096)
    development_line_user_id: str = Field(default="", max_length=191)


class StaffAvailabilityLiffAuth(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_id_token: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]


class StaffAvailabilityLiffQueryBody(StaffAvailabilityLiffAuth):
    after_id: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=200)


class StaffAvailabilityLiffPreviewBody(StaffAvailabilityLiffAuth):
    start_date: date
    end_date: date
    reason: str = Field(default="", max_length=500)


class StaffAvailabilityLiffApplyBody(StaffAvailabilityLiffPreviewBody):
    expected_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    idempotency_key: UUID


class StaffAvailabilityLiffPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    staff_id: int = Field(gt=0)
    items: list[StaffUnavailabilityBlockView]
    next_after_id: int | None = Field(gt=0)


class StaffOrderSearchRequest(StaffLiffRequest):
    keyword: str = Field(default="", max_length=100)
    closure_filter: Literal["all", "open", "closed"] = "all"


class StaffOrderServicePlanView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_days: int = Field(gt=0)
    daily_hours: float = Field(gt=0, le=24, multiple_of=0.5)


class StaffOrderView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str
    client_name: str
    client_phone: str | None = None
    city: str | None = None
    address: str | None = None
    order_status: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    actual_start_date: date | None = None
    actual_end_date: date | None = None
    service_days: int | None = None
    service_hours_per_day: float | None = Field(default=None, gt=0, le=24, multiple_of=0.5)
    service_plan_segments: list[StaffOrderServicePlanView] | None = Field(default=None, min_length=2)
    total_service_hours: float | None = Field(default=None, gt=0, multiple_of=0.5)
    due_month: str | None = None
    service_start_date: str | None = None
    service_time: str | None = None
    residence_type: str | None = None
    delivery_type: str | None = None
    service_type: str | None = None
    multi_birth_count: str | None = None
    notes: str | None = None

    @model_validator(mode="after")
    def validate_service_plan_volume(self) -> StaffOrderView:
        if self.service_plan_segments is None:
            if self.total_service_hours is not None:
                raise ValueError("staff_order_service_plan_volume_inconsistent")
        elif self.total_service_hours != sum(plan.service_days * plan.daily_hours for plan in self.service_plan_segments):
            raise ValueError("staff_order_service_plan_volume_inconsistent")
        return self


class StaffOrderPageView(BaseModel):
    staff_id: int
    staff_name: str
    items: list[StaffOrderView]


class StaffLiffPreviewContextView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    staff_id: int = Field(gt=0)
    union_no: str | None = None
    staff_name: str
    status: str | None = None
    has_line_user_id: bool
    binding_resolved: bool


class StaffScheduleDayView(BaseModel):
    model_config = ConfigDict(extra="ignore")
    work_date: date
    status: Literal[
        "available",
        "working",
        "resting",
        "historical_assignment",
        "waiting_deposit_lock",
        "staff_unavailability",
        "buffer",
    ]
    assignment_id: int | None = None
    case_no: str | None = None
    staff_id: int
    client_name: str | None = None
    order_status: str | None = None
    staff_name: str | None = None
    is_work_day: bool
    is_double_pay: bool
    notes: str | None = None
    service_date: date | None = None
    starts_at: str | None = None
    ends_at: str | None = None
    lock_id: int | None = None
    plan_id: int | None = None
    unavailability_block_id: int | None = None
    unavailability_kind: Literal["long_leave", "paused_service"] | None = None
    unavailability_reason: str | None = None


class StaffScheduleView(BaseModel):
    staff_id: int
    staff_name: str
    year: int
    month: int
    days: list[StaffScheduleDayView]


class StaffPayoutTransactionView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    transaction_type: str
    transaction_status: str
    amount: Decimal
    occurred_at: date | None = None


class StaffPayoutItemView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    assignment_id: int
    case_no: str
    total_payable: Decimal
    amount_paid: Decimal
    amount_remaining: Decimal
    due_date: date | None = None
    paid_at: date | None = None
    payment_status: str
    transactions: list[StaffPayoutTransactionView]


class StaffPayoutPageView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    staff_id: int
    staff_name: str
    year: int
    month: int
    items: list[StaffPayoutItemView]
    unscheduled_items: list[StaffPayoutItemView] = Field(default_factory=list)


class StaffLeaveRequestCreate(StaffLiffRequest):
    model_config = ConfigDict(extra="forbid")

    leave_start_date: date
    leave_end_date: date
    leave_reason: str = Field(default="", max_length=1000)


class StaffLeaveRequestCreateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: int
    status: str
    staff_id: int
    staff_name: str
    version: int


class StaffLeaveRequestApply(StaffLeaveRequestCreate):
    """帶入 Preview 指紋的正式請假 Apply payload。"""

    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class StaffLeaveRequestPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    staff_id: int
    staff_name: str
    leave_start_date: date
    leave_end_date: date
    leave_reason: str
    can_apply: bool
    blockers: list[str]
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class StaffLeaveRequestReadbackResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: int
    status: str
    staff_id: int
    staff_name: str
    leave_start_date: date
    leave_end_date: date
    leave_reason: str
    version: int


class StaffLeaveRequestCancel(StaffLiffRequest):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    reason: str = Field(default="", max_length=500)


class StaffServiceDayLogMediaAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    controlled_file_object_id: str | None = Field(
        default=None, pattern=r"^cf_[0-9a-f]{32}$"
    )
    staging_id: str = Field(pattern=r"^cfs_[0-9a-f]{32}$")
    sha256_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    attachment_kind: Literal["meal_photo", "baby_log_photo"] = "meal_photo"
    sequence: int = Field(default=1, ge=1, le=10)


class StaffServiceDayLogPreviewRequest(StaffLiffRequest):
    model_config = ConfigDict(extra="forbid")
    assignment_id: int = Field(gt=0)
    service_date: date
    baby_log_text: str = Field(min_length=1, max_length=5000)
    controlled_file_attachments: list["StaffServiceDayLogMediaAttachment"] = Field(
        default_factory=list, max_length=10
    )


class StaffServiceDayLogApplyRequest(StaffServiceDayLogPreviewRequest):
    preview_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class StaffServiceDayLogOptionsRequest(StaffLiffRequest):
    model_config = ConfigDict(extra="forbid")
    assignment_id: int = Field(gt=0)
    service_date: date


class StaffServiceDayLogOptionsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requires_cooking: bool


class StaffServiceDayLogPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str
    assignment_id: int
    service_date: str
    baby_log_text: str
    requires_cooking: bool | None
    can_apply: bool
    blockers: list[str]
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class StaffServiceDayLogReadbackResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    log_id: int
    case_no: str
    assignment_id: int
    service_date: str
    baby_log_text: str
    requires_cooking: bool
    outcome: Literal["created", "existing"]
    controlled_file_attachments: list["StaffServiceDayLogMediaAttachment"] = Field(
        default_factory=list
    )


class StaffServiceDayLogReceiptResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    log_id: int
    outcome: Literal["created", "existing"]
    receipt_reference: str


class StaffServiceDayLogApplyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt: StaffServiceDayLogReceiptResponse
    readback: StaffServiceDayLogReadbackResponse


class StaffServiceDayMediaResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    staging_id: str = Field(pattern=r"^cfs_[0-9a-f]{32}$")
    content_type: str
    size_bytes: int
    sha256_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires_at: str
    outcome: Literal["created", "existing"]
