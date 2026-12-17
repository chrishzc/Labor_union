"""
File: line_identity.py
Description: 定義 canonical LINE LIFF、登記與管理端身分流程的 public schemas。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from shared_kernel.clock import SystemBusinessClock
from subsystems.line.liff_chat_messages import LIFF_CHAT_MESSAGE_DEFAULTS


_TAIWAN_ID_LETTER_CODES = {
    "A": 10,
    "B": 11,
    "C": 12,
    "D": 13,
    "E": 14,
    "F": 15,
    "G": 16,
    "H": 17,
    "I": 34,
    "J": 18,
    "K": 19,
    "L": 20,
    "M": 21,
    "N": 22,
    "O": 35,
    "P": 23,
    "Q": 24,
    "R": 25,
    "S": 26,
    "T": 27,
    "U": 28,
    "V": 29,
    "W": 32,
    "X": 30,
    "Y": 31,
    "Z": 33,
}

_FULLWIDTH_ASCII_TRANSLATION = str.maketrans(
    {chr(codepoint): chr(codepoint - 0xFEE0) for codepoint in range(0xFF01, 0xFF5F)}
)


class LiffIdentityContext(BaseModel):
    flow_id: str = Field(min_length=1, max_length=191)
    line_id_token: str = Field(default="", max_length=4096)
    development_line_user_id: str = Field(default="", max_length=191)


class LineIdentityFlowValidationRequest(LiffIdentityContext):
    purpose: Literal["customer_binding", "staff_verification", "admin_binding", "staff_self_service"]


class LineIdentityFlowOpenRequest(BaseModel):
    purpose: Literal["customer_binding", "staff_verification", "admin_binding", "staff_self_service"]
    idempotency_key: str = Field(min_length=1, max_length=191)
    line_id_token: str = Field(default="", max_length=4096)
    development_line_user_id: str = Field(default="", max_length=191)


class LineIdentityFlowOpenResponse(BaseModel):
    flow_id: str
    purpose: str
    expires_at: datetime


class LineIdentityFlowValidationResponse(BaseModel):
    status: Literal["active"]
    expires_at: datetime


class LineIdentityBindingResultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_id_token: str = Field(min_length=1, max_length=4096, pattern=r"\S")
    flow_id: str = Field(min_length=1, max_length=191)
    purpose: Literal["customer_binding", "staff_verification", "admin_binding"]
    attempt_id: UUID


class LineIdentityBindingResultResponse(BaseModel):
    status: Literal["bound", "existing", "unconfirmed"]
    receipt_identity: str | None = None


class LineIdentityReviewStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_type: Literal["customer", "staff", "admin"]


class LineIdentityReviewStatusResponse(BaseModel):
    status: Literal["none", "pending", "approved", "rejected", "cancelled", "expired"]


class CustomerIdentityRequest(LiffIdentityContext):
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=1, max_length=30)


class CustomerIdentityApplyRequest(CustomerIdentityRequest):
    expected_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    attempt_id: UUID | None = None


class StaffIdentityRequest(LiffIdentityContext):
    name: str = Field(min_length=1, max_length=100)
    identity_card: str = Field(min_length=1, max_length=20)
    birthday: date


class StaffIdentityApplyRequest(StaffIdentityRequest):
    expected_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    attempt_id: UUID | None = None


class AdminIdentityBindingRequest(LiffIdentityContext):
    username: str = Field(min_length=1, max_length=100)
    password: SecretStr


class AdminIdentityBindingApplyRequest(AdminIdentityBindingRequest):
    expected_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    attempt_id: UUID | None = None


class LineIdentityCandidateResponse(BaseModel):
    currently_bound: bool
    case_no: str | None = None
    has_completed_survey: bool = True



class LineIdentityPreviewResponse(BaseModel):
    status: str
    expected_version: int
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate: LineIdentityCandidateResponse | None = None


class LineIdentityApplyResponse(BaseModel):
    status: str
    review_request_id: int | None = None
    receipt_identity: str = Field(min_length=1, max_length=255)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProvisionalRegistrationPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    flow_id: str | None = Field(default=None, max_length=191)
    line_id_token: str = Field(default="", max_length=4096)
    development_line_user_id: str = Field(default="", max_length=191)
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=1, max_length=30)
    expected_date: str = Field(min_length=1, max_length=100)
    service_days: int = Field(gt=0)
    address: str = Field(min_length=1, max_length=255)
    gender: str | None = Field(default=None, max_length=50)
    email: str | None = Field(default=None, max_length=255)
    birth_date: str | None = Field(default=None, max_length=50)
    tel: str | None = Field(default=None, max_length=50)
    ext: str | None = Field(default=None, max_length=20)
    city: str | None = Field(default=None, max_length=100)
    zip_code: str | None = Field(default=None, max_length=20)
    id_number: str | None = Field(default=None, max_length=50)
    liff_config_revision: str | None = Field(default=None, max_length=191)
    survey_details: dict[str, Any] = Field(default_factory=dict)
    registration_kind: Literal["subsidy", "non_citizen"] = "subsidy"
    service_start_date: str | None = Field(default=None, max_length=10)
    service_time: str | None = Field(default=None, max_length=100)
    residence_type: str | None = Field(default=None, max_length=50)
    delivery_type: str | None = Field(default=None, max_length=50)
    service_type: str | None = Field(default=None, max_length=100)
    baby_info: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=1000)
    line_id: str | None = Field(default=None, max_length=50)
    passbook_image_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def require_subsidy_passbook(self) -> ProvisionalRegistrationPreviewRequest:
        if self.registration_kind == "subsidy" and self.passbook_image_id is None:
            raise ValueError("passbook_image_id is required for subsidy registration")
        return self

    @field_validator("id_number")
    @classmethod
    def validate_id_number(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return value
        candidate = value.strip().translate(_FULLWIDTH_ASCII_TRANSLATION).upper()
        if not re.fullmatch(r"[A-Z][12]\d{8}", candidate):
            raise ValueError("id_number must be a valid Taiwan national ID number")
        letter_code = _TAIWAN_ID_LETTER_CODES[candidate[0]]
        digits = [int(char) for char in candidate[1:]]
        checksum = (
            letter_code // 10
            + (letter_code % 10) * 9
            + sum(digit * weight for digit, weight in zip(digits, (8, 7, 6, 5, 4, 3, 2, 1, 1)))
        )
        if checksum % 10 != 0:
            raise ValueError("id_number must be a valid Taiwan national ID number")
        return candidate

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return value
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value.strip()):
            raise ValueError("email must be a valid email address")
        return value

    @field_validator("birth_date")
    @classmethod
    def validate_birth_date(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return value
        candidate = value.strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
            raise ValueError("birth_date must be a valid YYYY-MM-DD date")
        try:
            parsed = date.fromisoformat(candidate)
        except ValueError as exc:
            raise ValueError("birth_date must be a valid YYYY-MM-DD date") from exc
        if parsed > SystemBusinessClock().today():
            raise ValueError("birth_date cannot be later than today")
        return value

    @field_validator("expected_date")
    @classmethod
    def validate_expected_date(cls, value: str) -> str:
        candidate = value.strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
            raise ValueError("expected_date must be a valid YYYY-MM-DD date")
        try:
            date.fromisoformat(candidate)
        except ValueError as exc:
            raise ValueError("expected_date must be a valid YYYY-MM-DD date") from exc
        return value


class ProvisionalRegistrationRequest(ProvisionalRegistrationPreviewRequest):
    expected_binding_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProvisionalRegistrationPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    expected_binding_version: int
    payload_fingerprint: str
    preview_fingerprint: str


class ProvisionalRegistrationResponse(BaseModel):
    registration_id: int
    client_id: int | None
    beclass_record_id: int | None
    client_name: str
    replayed: bool
    identity_status: str | None = None
    case_no: str | None = None


class LineIdentityRuntimeConfigResponse(BaseModel):
    liff_id: str
    public_base_url: Annotated[str, Field(json_schema_extra={"format": "uri"})] | None
    staff_schedule_liff_id: str | None = None
    staff_entry_liff_id: str | None = None
    staff_application_liff_id: str | None = None
    liff_chat_messages: dict[str, str] = Field(
        default_factory=lambda: dict(LIFF_CHAT_MESSAGE_DEFAULTS)
    )


class CanonicalLineReviewDecisionPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0)
    reason: str = Field(default="", max_length=1000)


class CanonicalLineReviewDecisionRequest(CanonicalLineReviewDecisionPreviewRequest):
    idempotency_key: str = Field(min_length=1, max_length=191)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class CanonicalLineReviewDecisionPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    request_id: int = Field(gt=0)
    decision: Literal["approve", "reject"]
    before_status: Literal["pending", "approved", "rejected", "cancelled", "expired"]
    after_status: Literal["pending", "approved", "rejected", "cancelled", "expired"]
    expected_version: int = Field(ge=0)
    resulting_version: int = Field(ge=0)
    subject_type: Literal["customer", "staff", "admin"] | None
    subject_reference: str | None
    line_user_id: str
    preview_fingerprint: str = Field(min_length=1)


class CanonicalLineReviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    request_id: int = Field(gt=0)
    review_type: Literal["client_rebind", "staff_verification", "admin_binding"]
    status: Literal["pending", "approved", "rejected", "cancelled", "expired"]
    version: int = Field(ge=0)
    subject_type: Literal["customer", "staff", "admin"] | None
    subject_reference: str | None
    assigned_admin_id: int | None
    due_at: datetime | None
    line_user_id: str
    display_name: str
    current_line_user_id: str | None = None
    subject_display_reference: str | None = None
    decision_reason: str | None
    reviewed_by_actor_id: str | None
    reviewed_at: datetime | None
    created_at: datetime | None
    outcome: Literal["created", "existing"] | None = None
    receipt_identity: str | None = Field(default=None, min_length=1)


class CanonicalLineReviewPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    items: list[CanonicalLineReviewResponse]
    next_cursor: str | None


class CanonicalLineReviewNumberedPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_serialization_defaults_required=True)

    items: list[CanonicalLineReviewResponse]
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)


class CanonicalLineReviewSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    pending_total: int = Field(ge=0)
    staff_pending: int = Field(ge=0)
    rebind_pending: int = Field(ge=0)
    processed_today: int = Field(ge=0)
    stale_pending: int = Field(ge=0)
    stale_hours: int = Field(gt=0)
