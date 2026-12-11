"""Wire models for verified LIFF intake and registry-only review."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)


class StaffApplicationProfile(_Strict):
    name: str
    identity_card: str
    birthday: str
    phone: str
    email: str
    city: str
    address: str
    tel: str | None = None
    tel_ext: str | None = None
    zip_code: str | None = None
    education: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None


class StaffApplicationBank(_Strict):
    bank_code: str
    branch_code: str
    account_no: str
    account_holder: str


class StaffApplicationPreferences(_Strict):
    service_regions: list[str] = Field(default_factory=list)
    service_hours: list[Literal[4, 8]] = Field(default_factory=list)
    preferred_start_times: list[str] = Field(default_factory=list)
    min_days: int | None = Field(default=None, ge=0)
    max_days: int | None = Field(default=None, ge=0)
    rest_schedule: list[str]
    baby_types: list[str]
    holiday_availability: list[str]
    transportation: list[str] = Field(default_factory=list)
    notes: str | None = None


class StaffApplicationPayload(_Strict):
    profile: StaffApplicationProfile
    bank: StaffApplicationBank
    preferences: StaffApplicationPreferences


class StaffApplicationPreflight(_Strict):
    id_token: str = Field(min_length=1, max_length=4096)
    submission_id: UUID | None = None


class StaffApplicationSubmit(StaffApplicationPayload):
    id_token: str = Field(min_length=1, max_length=4096)
    submission_id: UUID


ReviewStatus = Literal["pending", "approving", "approved", "rejected", "expired"]


class StaffApplicationIntakeResult(_Strict):
    status: Literal["eligible", "already_bound", "pending", "approving", "approved", "rejected", "expired"]
    application_id: str | None


class StaffApplicationDecisionResult(_Strict):
    id: str = Field(min_length=1)
    status: ReviewStatus
    version: int = Field(ge=0)


class StaffApplicationSummary(StaffApplicationDecisionResult):
    name: str | None
    bank_account_masked: str | None
    submitted_at: datetime


class StaffApplicationDetail(StaffApplicationSummary):
    application: StaffApplicationPayload | None
    suggested_union_no: str | None
    reason: str | None
    approved_union_no: str | None


class StaffApplicationList(_Strict):
    items: list[StaffApplicationSummary]
    pending_count: int = Field(ge=0)


class StaffApplicationApprove(_Strict):
    expected_version: int = Field(ge=0)
    union_no: str = Field(min_length=1, max_length=50)


class StaffApplicationReject(_Strict):
    expected_version: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=500)


class UnionNumberAvailability(_Strict):
    union_no: str
    available: bool
