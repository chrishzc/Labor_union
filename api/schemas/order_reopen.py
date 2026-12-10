"""Typed HTTP views for controlled order reopening."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from domains.orders.lifecycle import OrderLifecycleStatus


class OrderReopenPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    order_version: int = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    cancellation_event_id: int = Field(gt=0)
    before_status: Literal[OrderLifecycleStatus.CANCELLED]
    after_status: Literal[OrderLifecycleStatus.DISCUSSION, OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.IN_SERVICE]
    requires_fresh_scheduling_preview: Literal[True]
    restored_assignment_ids: list[int] = Field(max_length=0)
    restored_schedule_ids: list[int] = Field(max_length=0)
    restored_lock_ids: list[int] = Field(max_length=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class OrderReopenReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    order_version: int = Field(ge=0)
    lifecycle_status: Literal[OrderLifecycleStatus.DISCUSSION, OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.IN_SERVICE]
    cancellation_event_id: int = Field(gt=0)
    requires_fresh_scheduling_preview: Literal[True]
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class OrderReopenTypedErrorView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    code: str
    message: str
    correlation_id: str
    field_errors: list[dict[str, Any]] = Field(default_factory=list)
    domain_blockers: list[str] = Field(default_factory=list)
    retryable: bool = False
    current_version: int | None = None
