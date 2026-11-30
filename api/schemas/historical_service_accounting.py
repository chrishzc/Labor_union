"""Strict HTTP contract for historical per-caregiver service-day accounting."""

from datetime import date, time
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator


class HistoricalCaregiverDaysBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    assignment_identity: str = Field(min_length=1, max_length=191)
    staff_id: StrictInt = Field(gt=0)
    actual_service_days: StrictInt = Field(gt=0)


class HistoricalServiceAccountingPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    caregivers: list[HistoricalCaregiverDaysBody] = Field(min_length=1, max_length=20)


class HistoricalServiceAccountingApplyBody(HistoricalServiceAccountingPreviewBody):
    expected_lifecycle_version: StrictInt = Field(ge=0)
    expected_historical_day_revision: StrictInt = Field(ge=0)
    expected_client_finance_version: StrictInt = Field(ge=0)
    expected_payroll_version: StrictInt = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)


class HistoricalAttributionDaysBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    staff_id: StrictInt = Field(gt=0)
    actual_service_days: StrictInt = Field(gt=0)


class HistoricalStaffServiceDates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    staff_id: StrictInt = Field(gt=0)
    service_dates: list[date] = Field(min_length=1)

    @field_validator("service_dates", mode="before")
    @classmethod
    def require_calendar_dates(cls, dates):
        if not isinstance(dates, list):
            raise ValueError("service_dates must be a list")
        for day in dates:
            if type(day) is date:
                continue
            if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
                raise ValueError("service_dates must contain ISO calendar dates")
        return dates


class HistoricalSchedulePeriod(BaseModel):
    start_date: date
    end_date: date


class HistoricalAssignmentServiceFactBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assignment_identity: str = Field(min_length=1, max_length=191)
    staff_id: StrictInt = Field(gt=0)
    actual_start_date: date
    actual_end_date: date
    service_start_time: time
    service_end_time: time
    service_hours_per_day: Decimal = Field(gt=0, le=24, multiple_of=0.5, allow_inf_nan=False)
    service_end_day_offset: StrictInt = Field(default=0, ge=0, le=1)


class HistoricalAttributionPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    caregivers: list[HistoricalAttributionDaysBody] = Field(max_length=20)
    evidence: str = Field(min_length=1, max_length=500)
    service_facts: list[HistoricalAssignmentServiceFactBody] = Field(default_factory=list, max_length=20)
    service_dates_by_staff: list[HistoricalStaffServiceDates] | None = Field(default=None, min_length=1, max_length=20)
    order_actual_start_date: date | None = None

    @field_validator("order_actual_start_date", mode="before")
    @classmethod
    def require_order_actual_start_date(cls, value: object) -> date | None:
        if value is None or type(value) is date:
            return value
        if isinstance(value, str):
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        raise ValueError("order_actual_start_date must be an ISO calendar date")

    @model_validator(mode="after")
    def require_days_or_service_facts(self) -> "HistoricalAttributionPreviewBody":
        if self.order_actual_start_date is not None:
            if self.caregivers or self.service_facts or self.service_dates_by_staff is not None:
                raise ValueError("historical_order_actual_start_date_separate")
        elif not self.caregivers and not self.service_facts:
            raise ValueError("historical_attribution_days_required")
        return self


class HistoricalAttributionApplyBody(HistoricalAttributionPreviewBody):
    adopt_calculated_amounts: bool = False
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1, max_length=500)


class HistoricalServiceAccountingAssignmentView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    assignment_identity: str
    staff_id: int
    staff_name: str
    policy_version: str
    policy_kind: str
    hourly_rate_ntd: int
    actual_service_days: int | None = None
    actual_service_hours: str | None = None
    adopted_start_date: date | None = None
    adopted_end_date: date | None = None
    service_fact: dict[str, str | int] | None = None


class HistoricalServiceAccountingQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case_no: str
    lifecycle_status: str
    lifecycle_version: int
    adoption_receipt_id: int
    adoption_source_identity: str
    historical_day_revision: int
    client_finance_version: int
    payroll_version: int
    contracted_service_days: int
    service_hours_per_day: float = Field(gt=0, le=24, multiple_of=0.5)
    contractual_floor_fee_ntd: int
    client_identity_status: str
    assignments: list[HistoricalServiceAccountingAssignmentView]
    accounting_pending: list[str] = Field(default_factory=list)
    schedule_period: HistoricalSchedulePeriod | None = None
    official_service_dates: list[HistoricalStaffServiceDates] = Field(default_factory=list)
    order_actual_start_date: date | None = None
    can_correct_order_actual_start_date: bool = False


class HistoricalServiceDaysAllocationView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    assignment_identity: str
    staff_id: int
    actual_service_days: int
    actual_service_hours: str
    floor_fee_ntd: int


class HistoricalPayrollAssignmentView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    assignment_identity: str
    staff_id: int
    actual_service_days: int
    actual_hours: float = Field(gt=0, multiple_of=0.5)
    double_pay_hours: int
    hourly_rate_ntd: int
    service_salary_ntd: int
    floor_fee_allocated_ntd: int
    effective_adjustments_ntd: int
    total_payable_ntd: int


class HistoricalServiceAccountingPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    facts: HistoricalServiceAccountingQueryView
    total_actual_service_days: int
    total_actual_service_hours: str
    historical_floor_fee_ntd: int
    historical_double_pay_days: int
    historical_double_pay_hours: str
    allocations: list[HistoricalServiceDaysAllocationView]
    payroll_assignments: list[HistoricalPayrollAssignmentView]
    staff_obligation_amount_ntd: int
    client_obligation_amount_ntd: int
    client_service_receivable_ntd: int
    client_subsidy_hours: float
    client_self_pay_service_hours: float
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_delta_ntd: int | None = None
    subsidy_delta_ntd: int | None = None
    accounting_pending: list[str] = Field(default_factory=list)


class HistoricalServiceAccountingReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case_no: str
    resulting_historical_day_revision: int
    resulting_client_finance_version: int
    resulting_payroll_version: int
    total_actual_service_days: int
    client_obligation_amount_ntd: int
    staff_obligation_amount_ntd: int
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    replayed: bool
    accounting_pending: list[str] = Field(default_factory=list)


class HistoricalPrecisionRestartPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class HistoricalPrecisionRestartApplyBody(HistoricalPrecisionRestartPreviewBody):
    expected_order_version: StrictInt = Field(ge=0)
    expected_scheduling_version: StrictInt = Field(ge=0)
    expected_historical_day_revision: StrictInt = Field(ge=0)
    expected_confirmed_service_date_version: StrictInt | None = Field(default=None, ge=1)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)


class HistoricalPrecisionRestartQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case_no: str
    lifecycle_status: str
    order_version: int
    scheduling_version: int
    client_finance_version: int
    payroll_version: int
    historical_day_revision: int
    confirmed_service_date_version: int | None
    planned_start_date: date
    actual_start_date: date | None
    contracted_service_days: int
    assignments: list[dict]
    blockers: list[str]


class HistoricalPrecisionRestartPreviewView(HistoricalPrecisionRestartQueryView):
    target_status: str
    actual_end_date: date | None
    official_service_dates: list[date] = Field(max_length=0)
    client_finance_resulting_version: int
    payroll_resulting_version: int
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class HistoricalPrecisionRestartReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case_no: str
    lifecycle_status: str
    order_version: int
    scheduling_version: int
    scheduling_generation: int
    client_finance_version: int
    payroll_version: int
    historical_day_revision: int
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    replayed: bool


__all__ = [name for name in globals() if name.startswith("Historical")]
