"""Typed API views for administrative LINE identity management."""

from collections.abc import Mapping
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from domains.line.identity_binding import LineBindingSubjectType, LineIdentityBindingStatus
from domains.line.platform_user import LineFriendStatus
from subsystems.line.outbox_contracts import LineRichMenuSyncStatus
from subsystems.line.identity_management_contracts import (
    LineIdentityCurrentFactFinding,
    LineIdentityCurrentFactReadbackStatus,
    LineIdentityRevocationStatus,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class _StrictViewModel(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)


class LineIdentityBindingView(_StrictViewModel):
    line_user_id: str
    line_display_name: str | None = None
    status: LineIdentityBindingStatus
    version: int
    subject_type: LineBindingSubjectType
    subject_reference: str
    subject_name: str
    subject_display_reference: str | None = None
    updated_at: datetime | None = None
    revocation_request_id: int | None = None
    revocation_status: LineIdentityRevocationStatus | None = None
    revoked_at: datetime | None = None
    rich_menu_sync_status: LineRichMenuSyncStatus | None = None
    rich_menu_sync_error_code: str | None = None
    rich_menu_sync_stale: bool = False
    questionnaire_backfill_warning: str | None = None
    friend_status: LineFriendStatus = LineFriendStatus.UNKNOWN


class LineIdentityRoleCountsView(_StrictViewModel):
    staff: int = 0
    customer: int = 0
    admin: int = 0

    @model_validator(mode="before")
    @classmethod
    def _normalize_role_keys(cls, value):
        if isinstance(value, Mapping):
            return {getattr(key, "value", key): count for key, count in value.items()}
        return value


class LineIdentityBindingPageView(_StrictViewModel):
    items: list[LineIdentityBindingView]
    total: int
    page: int
    page_size: int
    role_counts: LineIdentityRoleCountsView = Field(
        default_factory=LineIdentityRoleCountsView
    )


class LineIdentityCurrentFactBindingView(_StrictViewModel):
    subject_type: LineBindingSubjectType
    subject_reference: str
    subject_name: str
    owner_line_user_id: str | None = None


class LineIdentityCurrentFactReadbackView(_StrictViewModel):
    line_user_id: str
    root_status: LineIdentityBindingStatus | None = None
    root_version: int | None = None
    root_binding: LineIdentityCurrentFactBindingView | None = None
    owner_projections: list[LineIdentityCurrentFactBindingView]
    findings: list[LineIdentityCurrentFactFinding]
    readback_status: LineIdentityCurrentFactReadbackStatus
    manual_actions: list[str]
    dual_role_persistence_supported: bool


class LineIdentityRevocationPreviewView(_StrictViewModel):
    binding: LineIdentityBindingView
    default_menu_publication_id: int | None = None
    provider_menu_id: str | None = None
    blockers: list[str]


class LineIdentityReplacementPreviewView(_StrictViewModel):
    binding: LineIdentityBindingView
    target_subject_reference: str
    target_subject_name: str
    blockers: list[str]


class LineIdentityRevocationRequestView(_StrictViewModel):
    request_id: int = Field(gt=0)
    line_user_id: str
    subject_type: LineBindingSubjectType
    subject_reference: str
    status: LineIdentityRevocationStatus
    pending_binding_version: int
    publication_id: int
    provider_menu_id: str
    requested_by_actor_id: str
    reason: str
    attempt_count: int
    last_error_code: str | None = None
    last_error_message: str | None = None

    @field_validator("line_user_id", "pending_binding_version", mode="before")
    @classmethod
    def unwrap_value_object(cls, value):
        return getattr(value, "value", value)


class LineIdentityCandidateView(_StrictViewModel):
    subject_type: LineBindingSubjectType
    subject_reference: str
    subject_name: str
    subject_display_reference: str | None = None
    current_line_user_id: str | None = None


class LineIdentityCandidatePageView(_StrictViewModel):
    items: list[LineIdentityCandidateView]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)


class LineIdentityRevocationApplyRequest(_StrictModel):
    expected_version: int = Field(ge=0)
    reason: str = Field(default="", max_length=1000)
    idempotency_key: str = Field(min_length=1, max_length=191)
    correlation_id: str = Field(min_length=1, max_length=191)


class LineIdentityRevocationActionRequest(_StrictModel):
    reason: str = Field(default="", max_length=1000)


class LineIdentityBindingActionRequest(_StrictModel):
    expected_version: int = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=191)


class LineIdentityDeleteRevokedRequest(LineIdentityBindingActionRequest):
    expected_updated_at: datetime


class LineIdentityReplacementRequest(_StrictModel):
    expected_version: int = Field(ge=0)
    target_subject_reference: str = Field(min_length=1, max_length=191)
    reason: str = Field(default="", max_length=1000)
    idempotency_key: str = Field(min_length=1, max_length=191)
    correlation_id: str = Field(min_length=1, max_length=191)


class UnboundOrderCandidateView(_StrictViewModel):
    case_no: str
    client_id: int
    client_name: str
    client_phone: str
    start_date: str | None = None
    status: str


class UnboundProvisionalCandidateView(_StrictViewModel):
    registration_id: int
    name: str
    phone: str
    line_user_id: str
    client_id: int | None = None
    submitted_at: str | None = None
    version: int


class UnboundPairingCandidatesResponseView(_StrictViewModel):
    orders: list[UnboundOrderCandidateView]
    provisional_registrations: list[UnboundProvisionalCandidateView]


class PairProvisionalRegistrationRequest(_StrictModel):
    provisional_registration_id: int = Field(gt=0)
    target_case_no: str = Field(min_length=1, max_length=50)
    reason: str = Field(default="", max_length=1000)
    idempotency_key: str = Field(min_length=1, max_length=191)
    correlation_id: str = Field(min_length=1, max_length=191)


class PairProvisionalRegistrationResultView(_StrictViewModel):
    case_no: str
    client_id: int
    client_name: str
    line_user_id: str
    status: str


__all__ = [
    name
    for name in globals()
    if name.startswith("LineIdentity")
    or name.startswith("Unbound")
    or name.startswith("Pair")
]
