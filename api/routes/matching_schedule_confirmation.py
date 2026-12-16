"""
File: matching_schedule_confirmation.py
Description: 提供日期表 Query、LINE 發送、人工快照 Preview／Apply 與確認 API。
"""

from typing import Annotated, Literal
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from api.dependencies.admin_auth import require_line_matching_override
from api.dependencies.matching_schedule_confirmation import get_matching_schedule_confirmation_workflow
from api.schemas.base import BaseResponse

router = APIRouter(prefix="/api/v1/orders", tags=["Matching Schedule Confirmation"])


class MatchingScheduleWeekView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    week_number: int = Field(gt=0)
    period_start: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    period_end: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    service_dates: list[Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]] = Field(min_length=1)
    service_day_count: int = Field(gt=0)


class MatchingScheduleRecipientScheduleView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    audience_type: Literal["customer", "caregiver"]
    segment_id: int | None = Field(gt=0)
    total_service_days: int = Field(ge=0)
    total_weeks: int = Field(ge=0)
    weeks: list[MatchingScheduleWeekView]


class MatchingSchedulePreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    week_grouping_policy: Literal["calendar_week_sunday_to_saturday_v1"]
    total_service_days: int = Field(gt=0)
    total_weeks: int = Field(gt=0)
    weeks: list[MatchingScheduleWeekView] = Field(min_length=1)
    recipient_schedules: list[MatchingScheduleRecipientScheduleView] = Field(min_length=2)


class MatchingScheduleRecipientView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    recipient_snapshot_id: int = Field(gt=0)
    audience_type: Literal["customer", "caregiver"]
    segment_id: int | None = Field(gt=0)
    delivery_status: Literal["pending", "queued", "sent", "failed", "blocked"]
    confirmation_status: Literal["pending", "confirmed", "rejected", "manually_confirmed", "manually_revoked"]
    confirmation_source: Literal["line", "admin"] | None
    confirmation_reason: str | None = Field(max_length=500)
    confirmation_occurred_at_utc: str | None


class MatchingScheduleConfirmationStateView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    case_no: str = Field(min_length=1, max_length=50)
    plan_id: int = Field(gt=0)
    confirmed_service_date_version: int = Field(gt=0)
    snapshot_id: int | None = Field(gt=0)
    snapshot_status: Literal["not_sent", "sent", "sent_outdated", "manual_ready"]
    schedule_preview: MatchingSchedulePreviewView
    outdated_schedule_preview: MatchingSchedulePreviewView | None
    recipients: list[MatchingScheduleRecipientView]
    gate_passed: bool


class MatchingScheduleManualPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    case_no: str = Field(min_length=1, max_length=50)
    plan_id: int = Field(gt=0)
    confirmed_service_date_version: int = Field(gt=0)
    schedule_preview: MatchingSchedulePreviewView
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ConfirmationBody(BaseModel):
    value: Literal["confirmed", "rejected", "manually_confirmed", "manually_revoked"]
    reason: str = Field(default="", max_length=500)


class ManualPreparationBody(BaseModel):
    confirmed_service_date_version: int = Field(gt=0)
    preview_fingerprint: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)

@router.get(
    "/{case_no}/matching-plans/{plan_id}/schedule-confirmation",
    response_model=BaseResponse[MatchingScheduleConfirmationStateView],
)
def query(case_no: str, plan_id: int, principal=Depends(require_line_matching_override), workflow=Depends(get_matching_schedule_confirmation_workflow)):
    del principal
    try: return BaseResponse(data=workflow.query(case_no, plan_id), message="成功取得日期表確認狀態")
    except ValueError as error: raise HTTPException(409, detail={"code": str(error)}) from error

@router.post(
    "/{case_no}/matching-plans/{plan_id}/schedule-confirmation/send",
    response_model=BaseResponse[MatchingScheduleConfirmationStateView],
)
def send(case_no: str, plan_id: int, idempotency_key: Annotated[str, Header(alias="Idempotency-Key")], principal=Depends(require_line_matching_override), workflow=Depends(get_matching_schedule_confirmation_workflow)):
    raise HTTPException(410, detail={"code":"schedule_confirmation_retired","message":"日期表已改為排班結果紀錄，請使用服務開始或代班處理。"})
@router.post(
    "/{case_no}/matching-plans/{plan_id}/schedule-confirmation/manual-preview",
    response_model=BaseResponse[MatchingScheduleManualPreviewView],
)
def preview_manual(case_no: str, plan_id: int, principal=Depends(require_line_matching_override), workflow=Depends(get_matching_schedule_confirmation_workflow)):
    raise HTTPException(410, detail={"code":"schedule_confirmation_retired","message":"日期表已改為排班結果紀錄，請使用服務開始或代班處理。"})
@router.post(
    "/{case_no}/matching-plans/{plan_id}/schedule-confirmation/manual-apply",
    response_model=BaseResponse[MatchingScheduleConfirmationStateView],
)
def prepare_manual(case_no: str, plan_id: int, body: ManualPreparationBody, idempotency_key: Annotated[str, Header(alias="Idempotency-Key")], principal=Depends(require_line_matching_override), workflow=Depends(get_matching_schedule_confirmation_workflow)):
    raise HTTPException(410, detail={"code":"schedule_confirmation_retired","message":"日期表已改為排班結果紀錄，請使用服務開始或代班處理。"})
@router.put(
    "/schedule-confirmation/recipients/{recipient_id}",
    response_model=BaseResponse[MatchingScheduleConfirmationStateView],
)
def confirm(recipient_id: int, body: ConfirmationBody, idempotency_key: Annotated[str, Header(alias="Idempotency-Key")], principal=Depends(require_line_matching_override), workflow=Depends(get_matching_schedule_confirmation_workflow)):
    raise HTTPException(410, detail={"code":"schedule_confirmation_retired","message":"日期表已改為排班結果紀錄，請使用服務開始或代班處理。"})
