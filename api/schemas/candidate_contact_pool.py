"""File: candidate_contact_pool.py
Description: 定義候選聯繫池 API 的 closed request 與 response schemas。
"""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _EventIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor: str = Field(min_length=1, max_length=100)
    event_key: str = Field(min_length=1, max_length=100)


class CandidateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    staff_id: int = Field(gt=0)
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def validate_date_range(self) -> "CandidateInput":
        if self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date")
        return self


class AddCandidatesRequest(_EventIdentity):
    candidates: list[CandidateInput] = Field(min_length=1, max_length=50)


class SendCandidateInformationRequest(_EventIdentity):
    preview_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    resend: bool = False

    @model_validator(mode="after")
    def require_initial_preview(self) -> "SendCandidateInformationRequest":
        if not self.resend and self.preview_fingerprint is None:
            raise ValueError("preview_fingerprint is required for the initial send")
        return self


class CandidateInformationSectionView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)

    title: str = Field(min_length=1, max_length=50)
    rows: list[tuple[str, str]] = Field(min_length=1, max_length=30)


class CandidateInformationPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)
    case_no: str
    candidate_id: int = Field(gt=0)
    info_type: Literal[1, 2, 3]
    staff_name: str
    text: str
    line_sections: list[CandidateInformationSectionView] = Field(min_length=1, max_length=4)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class CandidateInformationPackageDocumentView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)

    info_type: Literal[1, 2, 3]
    line_sections: list[CandidateInformationSectionView] = Field(min_length=1, max_length=4)


class CandidateInformationPackagePreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)

    case_no: str
    candidate_id: int = Field(gt=0)
    staff_name: str
    documents: list[CandidateInformationPackageDocumentView] = Field(min_length=2, max_length=3)
    reply_text: list[str]
    reply_actions: list[str] = Field(min_length=2, max_length=2)
    preview_fingerprint: str | None = Field(pattern=r"^[0-9a-f]{64}$")


class CaseInformationPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)
    case_no: str = Field(min_length=1, max_length=50)
    info_type: Literal[1, 2, 3]
    start_date: date | None
    line_sections: list[CandidateInformationSectionView] = Field(min_length=1, max_length=4)
    content_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    send_allowed: bool


class CaseWeeklyServiceRowView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    serial_number: int = Field(gt=0)
    week_start_date: date
    week_end_date: date
    service_hours_per_day: float = Field(gt=0, le=24, multiple_of=0.5)
    weekly_work_days: int = Field(ge=0, le=7)
    weekly_hours: float = Field(ge=0, multiple_of=0.5)
    special_leave_text: str = ""


class CaseWeeklyServicePreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    case_no: str = Field(min_length=1, max_length=50)
    required_service_days: int | None = Field(ge=0)
    projected_service_days: int = Field(ge=0)
    date_basis: Literal["planned", "confirmed", "draft"]
    warnings: list[str]
    rows: list[CaseWeeklyServiceRowView]


class CandidateWeeklyServiceRowView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    serial_number: int = Field(gt=0)
    staff_name: str = Field(min_length=1, max_length=100)
    week_start_date: date
    week_end_date: date
    service_hours_per_day: float = Field(gt=0, le=24, multiple_of=0.5)
    weekly_work_days: int = Field(ge=0, le=7)
    weekly_hours: float = Field(ge=0, multiple_of=0.5)
    special_leave_text: str = ""


class CandidateWeeklyServiceDatesPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_dates: list[date] = Field(min_length=1)


class CandidateWeeklyServicePreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    case_no: str = Field(min_length=1, max_length=50)
    candidate_id: int = Field(gt=0)
    required_service_days: int | None = Field(ge=0)
    projected_service_days: int = Field(ge=0)
    date_basis: Literal["planned", "confirmed", "draft"]
    warnings: list[str]
    rows: list[CandidateWeeklyServiceRowView]


class ManualCandidateInformationPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    info_type: Literal[1, 2]
    confirmation_method: Literal["phone", "in_person", "paper", "other"]
    reason: str = Field(default="", max_length=500)
    actor: str = Field(min_length=1, max_length=100)


class ManualCandidateInformationApplyRequest(ManualCandidateInformationPreviewRequest):
    event_key: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class CandidateWillingnessRequest(_EventIdentity):
    willingness: Literal["willing", "unwilling"]
    reason: str = Field(default="", max_length=500)


class CandidateInformationDeliveryView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)

    status: Literal[
        "queued",
        "pending",
        "sent",
        "manually_confirmed",
        "retryable_failed",
        "outcome_unknown",
        "failed",
        "cancelled",
    ]
    sent_at: datetime
    event_id: int | None = Field(default=None, gt=0)
    line_task_id: int | None = Field(default=None, gt=0)


class CandidateInformationMap(BaseModel):
    model_config = ConfigDict(
        extra="forbid", from_attributes=True, populate_by_name=True, json_schema_serialization_defaults_required=True,
    )

    information_1: CandidateInformationDeliveryView | None = Field(
        default=None, alias="1"
    )
    information_2: CandidateInformationDeliveryView | None = Field(
        default=None, alias="2"
    )
    information_3: CandidateInformationDeliveryView | None = Field(default=None, alias="3")
    package: CandidateInformationDeliveryView | None = None


class CandidateContactView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)

    id: int = Field(gt=0)
    staff_id: int = Field(gt=0)
    service_start_date: date
    service_end_date: date
    status: Literal["active", "selected", "withdrawn"]
    created_at: datetime
    staff_name: str = Field(min_length=1, max_length=100)
    staff_union_no: str | None = Field(default=None, max_length=50)
    willingness: Literal["pending", "willing", "unwilling"]
    reason: str | None = Field(default=None, max_length=500)
    latest_willingness_event_id: int | None = Field(default=None, gt=0)
    information: CandidateInformationMap
    line_recipient_ready: bool | None = None

    @model_validator(mode="after")
    def validate_service_date_range(self) -> "CandidateContactView":
        if self.service_start_date > self.service_end_date:
            raise ValueError(
                "service_start_date must be on or before service_end_date"
            )
        return self


class CandidateContactPoolView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, json_schema_serialization_defaults_required=True)

    pool_id: int | None = Field(default=None, gt=0)
    case_no: str = Field(min_length=1, max_length=50)
    candidates: list[CandidateContactView] = Field(default_factory=list, max_length=50)


class AddCandidatesResult(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    pool_id: int = Field(gt=0)
    candidate_ids: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=50)
    status: Literal["recorded"]


class SendCandidateInformationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    status: Literal["queued", "idempotent_replay"]
    event_id: int = Field(gt=0)
    line_task_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_delivery_reference(self) -> "SendCandidateInformationResult":
        if self.status == "queued" and self.line_task_id is None:
            raise ValueError("queued result must include line_task_id")
        return self


class QueuedSendCandidateInformationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    status: Literal["queued"]
    event_id: int = Field(gt=0)
    line_task_id: int = Field(gt=0)


class IdempotentReplaySendCandidateInformationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    status: Literal["idempotent_replay"]
    event_id: int = Field(gt=0)
    line_task_id: int | None = Field(default=None, gt=0)


SendCandidateInformationResponse = Annotated[
    QueuedSendCandidateInformationResult | IdempotentReplaySendCandidateInformationResult,
    Field(discriminator="status"),
]


class CandidateWillingnessResult(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    status: Literal["recorded", "idempotent_replay"]
    event_id: int = Field(gt=0)


class ManualCandidateInformationPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    case_no: str = Field(min_length=1, max_length=50)
    pool_id: int = Field(gt=0)
    candidate_id: int = Field(gt=0)
    staff_id: int = Field(gt=0)
    info_type: Literal[1, 2]
    confirmation_method: Literal["phone", "in_person", "paper", "other"]
    reason: str = Field(default="", max_length=500)
    actor: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=0)
    current_status: str | None = Field(default=None, max_length=50)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    apply_allowed: Literal[True]


class ManualCandidateInformationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    status: Literal["recorded", "idempotent_replay"]
    event_id: int = Field(gt=0)
    pool_version: int = Field(gt=0)
    delivery_status: Literal["manually_confirmed"]
    confirmation_method: Literal["phone", "in_person", "paper", "other"]


__all__ = [
    "AddCandidatesRequest",
    "AddCandidatesResult",
    "CandidateInput",
    "CandidateContactPoolView",
    "CandidateContactView",
    "CandidateInformationDeliveryView",
    "CandidateInformationMap",
    "CandidateWillingnessRequest",
    "CandidateWillingnessResult",
    "ManualCandidateInformationApplyRequest",
    "ManualCandidateInformationPreview",
    "ManualCandidateInformationPreviewRequest",
    "ManualCandidateInformationReceipt",
    "SendCandidateInformationRequest",
    "SendCandidateInformationResponse",
    "SendCandidateInformationResult",
]
