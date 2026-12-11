"""
File: caregiver_segment_availability.py
Description: 提供月嫂媒合可用性查詢，並將來源未備妥轉為 typed 409 conflict。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Literal, NoReturn

from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.dependencies.admin_auth import require_system_admin
from api.candidate_matching_errors import candidate_matching_http_error
from api.error_contracts import internal_query_error, query_correlation_id, typed_http_error
from domains.scheduling.matching_communication import CandidateMatchingError
from api.schemas.base import BaseResponse
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.scheduling.segmented_availability_query import (
    search_segmented_caregiver_availability,
    search_candidate_inquiry_availability,
)
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.mysql.segmented_availability_repository import (
    MySqlSegmentedAvailabilityFactsRepository,
)


router = APIRouter(
    prefix="/api/v1/orders",
    tags=["Multi-caregiver schedules"],
)

_STRICT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _as_iso_date(value: Any, field_name: str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        raise ValueError(f"{field_name} must be YYYY-MM-DD")
    if not isinstance(value, str) or not _STRICT_DATE_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be YYYY-MM-DD")
    return date.fromisoformat(value)


class CaregiverSegmentDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    staff_id: int | None = Field(default=None, strict=True, gt=0)
    start_date: date | None = Field(default=None)
    end_date: date | None = Field(default=None)

    @field_validator("staff_id", mode="before")
    @classmethod
    def _validate_staff_id(cls, value: int | None) -> int | None:
        if value is None:
            return value
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError("staff_id must be a positive integer")
        return value

    @field_validator("start_date", mode="before")
    @classmethod
    def _validate_start_date(cls, value: date | str | None) -> date | None:
        if value is None:
            return value
        return _as_iso_date(value, "start_date")

    @field_validator("end_date", mode="before")
    @classmethod
    def _validate_end_date(cls, value: date | str | None) -> date | None:
        if value is None:
            return value
        return _as_iso_date(value, "end_date")


class CaregiverMatchingFilterPolicy(BaseModel):
    """Legacy request shape; service preferences no longer exclude candidates."""
    model_config = ConfigDict(extra="forbid")

    schedule: bool = True
    region: bool = True
    preferred_service_days: bool = Field(default=True, description="相容舊請求；週間服務僅作提示，不排除候選")
    cooking: bool = True
    daily_service_hours: bool = Field(default=True, description="相容舊請求；每日時數已退出偏好比對")
    preferred_service_days_tolerance: int = Field(default=0, ge=0, le=60)
    enabled_preference_keys: list[str] = Field(default_factory=list)

class CaregiverSegmentAvailabilitySearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_count: Literal[1, 2, 3, 4] = Field(...)
    segment_drafts: list[CaregiverSegmentDraft] = Field(...)
    as_of: date = Field(...)
    filters: CaregiverMatchingFilterPolicy = Field(
        default_factory=CaregiverMatchingFilterPolicy
    )

    @field_validator("as_of", mode="before")
    @classmethod
    def _validate_as_of(cls, value: date | str) -> date:
        if isinstance(value, bool):
            raise ValueError("as_of must be YYYY-MM-DD")
        return _as_iso_date(value, "as_of")


class CandidateInquiryAvailabilityRequest(CaregiverSegmentAvailabilitySearchRequest):
    segment_count: Literal[1] = 1


class SingleCaregiverEligibilityRequest(BaseModel):
    """Internal product gate used before showing the 2–4 segment fallback."""

    model_config = ConfigDict(extra="forbid")

    start_date: date
    end_date: date
    as_of: date

    @field_validator("start_date", mode="before")
    @classmethod
    def _validate_start_date(cls, value: date | str) -> date:
        return _as_iso_date(value, "start_date")

    @field_validator("end_date", mode="before")
    @classmethod
    def _validate_end_date(cls, value: date | str) -> date:
        return _as_iso_date(value, "end_date")

    @field_validator("as_of", mode="before")
    @classmethod
    def _validate_gate_as_of(cls, value: date | str) -> date:
        return _as_iso_date(value, "as_of")


class CaregiverSegmentCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_index: int
    staff_id: int
    start_date: date
    end_date: date


class CaregiverAvailabilityRange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_date: date
    end_date: date


class CaregiverSupportedRange(CaregiverAvailabilityRange):
    service_day_count: int = Field(ge=1)


class CaregiverMatchingCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["matched", "not_matched", "pending"]
    required_value: str | None
    staff_values: list[str]


class CaregiverMatchingConditions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    region: CaregiverMatchingCondition
    preferred_service_days: CaregiverMatchingCondition


class CaregiverCandidateOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_index: int
    staff_id: int
    staff_name: str
    staff_union_no: str | None = Field(default=None, max_length=50)
    # A filtered candidate may remain useful diagnostic evidence even when every
    # required service day is blocked.  Zero is therefore a valid partial-search
    # result, not a response-contract violation.
    coverage_day_count: int = Field(ge=0)
    available_ranges: list[CaregiverAvailabilityRange]
    case_period_start: date
    case_period_end: date
    required_service_dates: list[date]
    supported_service_dates: list[date]
    supported_ranges: list[CaregiverSupportedRange]
    supported_day_count: int = Field(ge=0)
    required_day_count: int = Field(ge=1)
    full_case_coverage: bool
    selected_segment_start: date
    selected_segment_end: date
    full_selected_segment_coverage: bool
    uncovered_segment_dates: list[date]
    source_scheduling_version: int = Field(ge=0)
    filter_results: dict[str, bool] = Field(default_factory=dict)
    matching_conditions: CaregiverMatchingConditions


class CaregiverConflict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_index: int
    staff_id: int | None
    work_date: date
    reason_code: str
    case_no: str | None = None
    actual_start_date: date | None = None
    service_start_at: datetime | None = None
    service_end_at: datetime | None = None
    assignment_start_date: date | None = Field(default=None, exclude_if=lambda value: value is None)
    assignment_end_date: date | None = Field(default=None, exclude_if=lambda value: value is None)


class CaregiverSegmentAvailabilityResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    planned_start_date: date
    planned_end_date: date
    feasibility: Literal["complete", "partial"]
    complete_combinations: list[list[CaregiverSegmentCandidate]]
    segment_candidates: list[CaregiverSegmentCandidate]
    candidate_options: list[CaregiverCandidateOption] = Field(default_factory=list)
    conflicts: list[CaregiverConflict]


def _value_to_status(message: str) -> int:
    if message == "case not found":
        return 404
    if message in {
        "case is not in negotiation stage",
        "matching_preference_source_not_ready",
        "official_service_dates_incomplete",
    }:
        return 409
    return 422


def _value_to_error_code(message: str) -> str:
    if message == "case not found":
        return "caregiver_availability_case_not_found"
    if message == "case is not in negotiation stage":
        return "caregiver_availability_stage_conflict"
    if message == "matching_preference_source_not_ready":
        return message
    if message == "official_service_dates_incomplete":
        return message
    return "caregiver_availability_request_invalid"


def _raise_availability_value_error(
    error: ValueError,
    failure_message: str,
    correlation_id: str,
) -> NoReturn:
    raw_message = str(error)
    status_code = _value_to_status(raw_message)
    category = {
        404: "not_found",
        409: "conflict",
    }.get(status_code, "validation")
    raise typed_http_error(
        status_code,
        category,
        _value_to_error_code(raw_message),
        failure_message,
        correlation_id,
    ) from error


def _response_from_service(
    service_result: dict[str, Any],
    message: str,
) -> BaseResponse[CaregiverSegmentAvailabilityResponse]:
    return BaseResponse(
        data=CaregiverSegmentAvailabilityResponse(**service_result),
        message=message,
    )


@router.post(
    "/{case_no}/candidate-contact-pool/availability/search",
    response_model=BaseResponse[CaregiverSegmentAvailabilityResponse],
)
def search_candidate_inquiry(
    http_request: Request,
    request: CandidateInquiryAvailabilityRequest,
    case_no: str = Path(..., min_length=1),
    principal: AdminPrincipal = Depends(require_system_admin),
) -> BaseResponse[CaregiverSegmentAvailabilityResponse]:
    """Planned-window inquiry only; does not establish formal service dates."""
    del principal
    try:
        result = search_candidate_inquiry_availability(
            case_no=case_no,
            segment_drafts=[draft.model_dump(mode="json", exclude_none=True) for draft in request.segment_drafts],
            as_of=request.as_of,
            facts_port=MySqlSegmentedAvailabilityFactsRepository(get_connection, candidate_inquiry=True),
            filter_policy=request.filters.model_dump(),
            include_assignment_dates=True,
        )
        return _response_from_service(result, "預計服務期間候選查詢完成；未確認需求待確認。")
    except CandidateMatchingError as exc:
        raise candidate_matching_http_error(exc, "candidate-inquiry-availability") from exc
    except ValueError as exc:
        _raise_availability_value_error(exc, "預計服務期間候選查詢未通過。", "candidate-inquiry-availability")
    except Exception as exc:
        raise internal_query_error(
            "candidate_inquiry_availability_internal_error", "候選詢問檔期查詢失敗。", query_correlation_id(http_request)
        ) from exc


@router.post(
    "/{case_no}/caregiver-single-eligibility/check",
    response_model=BaseResponse[CaregiverSegmentAvailabilityResponse],
)
def check_single_caregiver_eligibility(
    http_request: Request,
    request: SingleCaregiverEligibilityRequest,
    case_no: str = Path(..., min_length=1),
    principal: AdminPrincipal = Depends(require_system_admin),
) -> BaseResponse[CaregiverSegmentAvailabilityResponse]:
    """Check whether one caregiver covers the whole period before multi-segment UI."""
    del principal
    if request.start_date > request.end_date:
        raise typed_http_error(
            422,
            "validation",
            "caregiver_availability_date_range_invalid",
            "開始日期不得晚於結束日期。",
            "caregiver-single-eligibility",
        )
    try:
        result = search_segmented_caregiver_availability(
            case_no=case_no,
            segment_count=1,
            segment_drafts=[
                {
                    "start_date": request.start_date.isoformat(),
                    "end_date": request.end_date.isoformat(),
                }
            ],
            as_of=request.as_of,
            facts_port=MySqlSegmentedAvailabilityFactsRepository(get_connection),
        )
        return _response_from_service(
            result,
            "Single-caregiver eligibility check completed",
        )
    except ValueError as exc:
        _raise_availability_value_error(
            exc,
            "月嫂檔期資格查詢未通過。",
            "caregiver-single-eligibility",
        )
    except Exception as exc:
        raise internal_query_error(
            "caregiver_single_eligibility_internal_error",
            "月嫂單人檔期資格查詢失敗。",
            query_correlation_id(http_request),
        ) from exc


@router.post(
    "/{case_no}/caregiver-segment-availability/search",
    response_model=BaseResponse[CaregiverSegmentAvailabilityResponse],
)
def search_caregiver_segment_availability(
    http_request: Request,
    request: CaregiverSegmentAvailabilitySearchRequest,
    case_no: str = Path(..., min_length=1),
    principal: AdminPrincipal = Depends(require_system_admin),
) -> BaseResponse[CaregiverSegmentAvailabilityResponse]:
    """Return availability candidates for multi-caregiver segmented search."""
    del principal
    try:
        service_result = search_segmented_caregiver_availability(
            case_no=case_no,
            segment_count=request.segment_count,
            segment_drafts=[draft.model_dump(mode="json", exclude_none=True) for draft in request.segment_drafts],
            as_of=request.as_of,
            facts_port=MySqlSegmentedAvailabilityFactsRepository(get_connection),
            filter_policy=request.filters.model_dump(),
        )
        return _response_from_service(
            service_result,
            "Caregiver segment availability search completed",
        )
    except ValueError as exc:
        _raise_availability_value_error(
            exc,
            "月嫂分段檔期查詢未通過。",
            "caregiver-segment-availability",
        )
    except Exception as exc:
        raise internal_query_error(
            "caregiver_segment_availability_internal_error",
            "月嫂分段檔期查詢失敗。",
            query_correlation_id(http_request),
        ) from exc
