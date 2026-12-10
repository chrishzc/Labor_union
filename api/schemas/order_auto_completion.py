"""
File: order_auto_completion.py
Description: 定義 Orders 服務完成 Preview 與 Apply receipt 的 typed HTTP view。
"""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OrderAutoCompletionStatusView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    case_no: str
    current_status: str
    completion_instant: datetime | None
    state: Literal['awaiting_schedule', 'awaiting_service', 'waiting', 'due', 'blocked', 'completed', 'cancelled']
    blockers: tuple[str, ...]
    completion_date_sync_available: bool = False
    current_actual_end_date: str | None = None
    formal_last_service_date: str | None = None
    expected_order_version: int = 0
    completion_date_sync_fingerprint: str | None = None
    background_job_failed: bool = False


class CompletionDateSyncReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str
    order_version: int = Field(ge=0)
    previous_actual_end_date: str | None
    actual_end_date: str
    changed: bool


class OrderAutoCompletionPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    expected_order_version: int = Field(ge=0)
    resulting_order_version: int = Field(ge=1)
    current_status: str
    completion_instant: datetime
    evaluation_at: datetime
    official_service_dates: tuple[date, ...] = Field(min_length=1)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class OrderAutoCompletionReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    idempotency_key: str
    order_version: int = Field(ge=1)
    lifecycle_event_id: int = Field(gt=0)
    completion_instant: datetime
    evaluation_at: datetime
    command_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
