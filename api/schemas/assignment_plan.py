"""Typed HTTP views for Assignment Plan Query, Preview, and Apply."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

_PositiveId = Annotated[int, Field(gt=0)]


class AutomaticArrangementStatusView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    case_no: str
    plan_id: int = Field(gt=0)
    state: Literal['awaiting_service_start', 'awaiting_conditions', 'ready', 'queued', 'running', 'effective', 'failed']
    blockers: tuple[str, ...] = ()
    job_id: str | None = None
    assignment_count: int = Field(default=0, ge=0)


class AssignmentPlanSegmentView(BaseModel):
    # Query and preview serialize model defaults (including a null assignment_id).
    # Keep input defaults while making that wire presence explicit in OpenAPI.
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    assignment_id: int | None = Field(default=None, gt=0)
    candidate_key: str | None = None
    staff_id: int = Field(gt=0)
    sequence: int = Field(gt=0)
    assigned_start_date: date
    assigned_end_date: date
    official_service_dates: list[date] = Field(min_length=1)
    actual_hours: float | None = Field(default=None, ge=0, multiple_of=0.5)
    lineage_source_assignment_ids: list[_PositiveId] = Field(default_factory=list)


class AssignmentPlanQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1, max_length=50)
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    scheduling_generation: int = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    contracted_service_days: int = Field(gt=0)
    service_hours_per_day: float | None = Field(gt=0, le=24, multiple_of=0.5)
    service_started: bool
    assignments: list[AssignmentPlanSegmentView]


class AssignmentPlanBufferView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_key: str
    staff_id: _PositiveId
    dates: list[date]
    active: bool


class AssignmentPlanDomainImpactView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0)
    resulting_version: int = Field(ge=0)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    blockers: list[str]
    # Different domain ports supply different projections here. The public
    # assignment client treats this payload as a record, not a closed model.
    payload: dict[str, Any] | None


class AssignmentPlanPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1, max_length=50)
    order_version: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    scheduling_generation: int = Field(ge=0)
    client_finance_version: int = Field(ge=0)
    payroll_version: int = Field(ge=0)
    cancelled_assignment_ids: list[_PositiveId]
    assignments: list[AssignmentPlanSegmentView] = Field(min_length=1, max_length=4)
    buffers: list[AssignmentPlanBufferView]
    client_finance_impact: AssignmentPlanDomainImpactView
    payroll_impact: AssignmentPlanDomainImpactView
    orders_impact: AssignmentPlanDomainImpactView
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    accounting_freeze_reminder: str | None = None


class AssignmentPlanReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1, max_length=50)
    order_version: int = Field(ge=0)
    scheduling_generation: int = Field(ge=0)
    scheduling_version: int = Field(ge=0)
    client_finance_version: int = Field(ge=0)
    payroll_version: int = Field(ge=0)
    cancelled_assignment_ids: list[_PositiveId]
    created_assignment_keys: list[str]
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    accounting_freeze_reminder: str | None = None


class AssignmentPlanTypedErrorView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    code: str
    message: str
    correlation_id: str
    field_errors: list[dict[str, Any]] = Field(default_factory=list)
    domain_blockers: list[str] = Field(default_factory=list)
    retryable: bool = False
    current_version: int | None = None
