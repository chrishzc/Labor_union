"""Typed HTTP views for Actual Start Query, Preview, and Apply."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from domains.orders.actual_start import ActualStartCandidateKind
from domains.orders.lifecycle import OrderLifecycleStatus


class ActualStartQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    case_no: str = Field(min_length=1)
    current_actual_start_date: date | None
    planned_start_date: date
    service_data_locked: bool
    order_version: int = Field(ge=0)
    scheduling_version: int | None = Field(default=None, ge=0)
    scheduling_generation: int | None = Field(default=None, ge=0)
    client_finance_version: int | None = Field(default=None, ge=0)
    payroll_version: int | None = Field(default=None, ge=0)
    has_formal_assignments: bool


class ActualStartServiceDateAdjustmentResetView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_dates: list[date] = Field(min_length=1)
    contracted_daily_hours: float = Field(gt=0, multiple_of=0.5)
    nominal_daily_hours: Annotated[list[Annotated[float, Field(gt=0, le=24, multiple_of=0.5)]], Field(min_length=1)] | SkipJsonSchema[None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    confirmed_version: int | None = Field(ge=1)


class ActualStartDateOnlyPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["date_only"]
    case_no: str = Field(min_length=1)
    before_actual_start_date: date | None
    after_actual_start_date: date
    order_version: int = Field(ge=0)
    scheduling_version: int | None = Field(ge=0)
    scheduling_generation: int | None = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    service_date_adjustment_reset: ActualStartServiceDateAdjustmentResetView | None = None
    accounting_freeze_reminder: str | None = None


_PositiveId = Annotated[int, Field(gt=0)]
_CaseNo = Annotated[str, Field(min_length=1)]
_Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ActualStartAssignmentView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_assignment_id: _PositiveId | None
    staff_id: _PositiveId
    sequence: _PositiveId
    assigned_start_date: date
    assigned_end_date: date
    service_dates: list[date]
    actual_hours: float = Field(ge=0, multiple_of=0.5)
    service_hours_overrides: list[tuple[date, Literal[4, 8]]]


class ActualStartScheduleConflictView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: date
    staff_id: _PositiveId
    staff_name: str | None = None
    conflict_type: Literal[
        "case_schedule",
        "unavailability_block",
        "staff_ineligible",
        "requires_review",
    ]
    conflict_case_no: str | None = None
    message: str | None = None


class ActualStartCandidateView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: _CaseNo
    kind: ActualStartCandidateKind
    expected_order_version: int = Field(ge=0)
    expected_scheduling_version: int = Field(ge=0)
    source_generation_number: int = Field(ge=0)
    original_actual_start_date: date | None
    original_scheduling_root_date: date
    new_actual_start_date: date
    shift_days: int
    assignments: list[ActualStartAssignmentView] = Field(min_length=1)
    official_service_dates: list[date] = Field(min_length=1)
    actual_end_date: date
    fingerprint: _Fingerprint


class ActualStartSchedulingAssignmentView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_key: str = Field(min_length=1)
    source_assignment_id: _PositiveId | None
    staff_id: _PositiveId
    sequence: _PositiveId
    assigned_start_date: date
    assigned_end_date: date
    service_dates: list[date]
    actual_hours: float = Field(ge=0, multiple_of=0.5)
    lineage_source_assignment_ids: list[_PositiveId]
    double_pay_dates: list[date]
    service_hours_overrides: list[tuple[date, Literal[4, 8]]]


class ActualStartBufferView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_key: str = Field(min_length=1)
    staff_id: _PositiveId
    dates: list[date]
    active: bool


class ActualStartSchedulingView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: _CaseNo
    generation_number: _PositiveId
    expected_aggregate_version: int = Field(ge=0)
    resulting_aggregate_version: int = Field(ge=0)
    cancelled_assignment_ids: list[_PositiveId]
    assignments: list[ActualStartSchedulingAssignmentView] = Field(min_length=1)
    buffers: list[ActualStartBufferView]


class ActualStartLifecycleImpactView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: _CaseNo
    before_status: OrderLifecycleStatus
    after_status: OrderLifecycleStatus
    actual_end_date: date
    completion_instant: datetime
    business_date: date
    service_completion_reached: bool
    service_data_lock_was_present: bool
    service_data_lock_should_exist: bool
    alert_codes: list[str]
    fingerprint: _Fingerprint


class ActualStartReschedulePreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["reschedule"]
    before_actual_start_date: date | None
    after_actual_start_date: date
    actual_end_date: date
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    scheduling_generation: int = Field(ge=0)
    actual_start: ActualStartCandidateView
    scheduling: ActualStartSchedulingView
    lifecycle_impact: ActualStartLifecycleImpactView
    can_apply: bool = True
    conflicts: list[ActualStartScheduleConflictView] = Field(default_factory=list)
    preview_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    service_date_adjustment_reset: ActualStartServiceDateAdjustmentResetView | None = None
    accounting_freeze_reminder: str | None = None


ActualStartPreviewView = Annotated[
    ActualStartDateOnlyPreviewView | ActualStartReschedulePreviewView,
    Field(discriminator="operation"),
]


class ActualStartDateOnlyResultView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["date_only"]
    case_no: str = Field(min_length=1)
    actual_start_date: date
    order_version: int = Field(ge=0)
    scheduling_version: int | None = Field(ge=0)
    scheduling_generation: int | None = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    changed: bool
    service_date_adjustment_reset: ActualStartServiceDateAdjustmentResetView | None = None


class ActualStartRescheduleReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["reschedule"]
    case_no: str = Field(min_length=1)
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    scheduling_generation: int = Field(ge=0)
    lifecycle_status: OrderLifecycleStatus
    service_data_lock_formed: bool
    cancelled_assignment_ids: list[_PositiveId]
    created_assignment_keys: list[Annotated[str, Field(min_length=1)]]
    official_service_day_count: int = Field(ge=0)
    official_service_hours: float = Field(ge=0, multiple_of=0.5)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    service_date_adjustment_reset: ActualStartServiceDateAdjustmentResetView | None = None
    accounting_freeze_reminder: str | None = None


ActualStartReceiptView = Annotated[
    ActualStartDateOnlyResultView | ActualStartRescheduleReceiptView,
    Field(discriminator="operation"),
]


class ActualStartTypedErrorView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    code: str
    message: str
    correlation_id: str
    field_errors: list[dict[str, Any]] = Field(default_factory=list)
    domain_blockers: list[str] = Field(default_factory=list)
    retryable: bool = False
    current_version: int | None = None
