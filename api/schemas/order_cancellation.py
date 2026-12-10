"""Typed HTTP views for Orders Cancellation Query, Preview, and Apply."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from api.schemas.base import ExactNtd
from api.schemas.historical_unserved_correction import (
    HistoricalUnservedCorrectionPreviewView,
    HistoricalUnservedCorrectionQueryView,
)
from domains.orders.lifecycle import OrderLifecycleStatus


class CancellationServiceDayView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_date: date
    staff_id: int = Field(gt=0)
    reason: str | None = None


class CancellationCaregiverOptionView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    staff_id: int = Field(gt=0)
    display_name: str = Field(min_length=1)


class ClientFinanceMoneyView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: ExactNtd = Field(ge=0)


class ClientFinanceStagePlanView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payment_stage: str = Field(min_length=1)
    service_dates: list[date]
    amount: ClientFinanceMoneyView
    due_date: date | None


class ClientFinanceActionView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1)
    payment_stage: str = Field(min_length=1)
    obligation_identity: str = Field(min_length=1)
    before_amount: ClientFinanceMoneyView
    after_amount: ClientFinanceMoneyView
    obligation_amount: ClientFinanceMoneyView
    before_due_date: date | None
    after_due_date: date | None
    source_obligation_identity: str | None
    direction: Literal[
        "refund_due", "additional_charge_due", "no_finance_change"
    ]
    direction_amount_ntd: ExactNtd = Field(ge=0)

    @model_validator(mode="after")
    def validate_direction_amount(self) -> "ClientFinanceActionView":
        if self.direction == "no_finance_change":
            if self.direction_amount_ntd != 0:
                raise ValueError(
                    "no_finance_change direction amount must be zero"
                )
        elif self.direction_amount_ntd <= 0:
            raise ValueError("financial direction amount must be positive")
        return self


class ClientFinanceSettlementView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deposit_settled: bool
    all_formal_obligations_settled: bool
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ClientCancellationSettlementView(BaseModel):
    service_due_ntd: ExactNtd
    fee_ntd: ExactNtd
    net_received_ntd: ExactNtd
    refund_due_ntd: ExactNtd
    additional_charge_due_ntd: ExactNtd
    fee_received_ntd: ExactNtd
    fee_reason: str
    processed_on: date | None


class ClientFinanceImpactView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1)
    expected_account_version: int = Field(ge=0)
    resulting_account_version: int = Field(ge=0)
    stage_plans: list[ClientFinanceStagePlanView]
    actions: list[ClientFinanceActionView]
    settlement: ClientFinanceSettlementView
    blockers: list[str]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    cancellation_settlement: ClientCancellationSettlementView | None = None


class CancellationPayrollImpactView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1)
    expected_payroll_version: int = Field(ge=0)
    resulting_payroll_version: int = Field(ge=0)
    payroll: dict[str, Any]
    carried_rate_snapshots: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    special_pay_events: list[dict[str, Any]]
    blockers: list[str]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class OrderCancellationQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    lifecycle_status: OrderLifecycleStatus
    actual_start_date: date | None
    contracted_service_days: int = Field(gt=0)
    service_hours_per_day: float = Field(gt=0, le=24, multiple_of=0.5)
    service_started: bool
    historical_mid_service_confirmation_available: bool
    historical_unserved_correction: HistoricalUnservedCorrectionQueryView | None = None
    service_data_locked: bool
    order_version: int = Field(ge=0)
    scheduling_version: int | None = Field(ge=0)
    scheduling_generation: int | None = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    confirmed_service_days: list[CancellationServiceDayView]
    caregiver_options: list[CancellationCaregiverOptionView]


class OrderCancellationPreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cancellation_date: date
    actual_start_date: date | None
    actual_end_date: date | None
    confirmed_service_days: list[CancellationServiceDayView]
    official_service_day_count: int = Field(ge=0)
    official_service_hours: float = Field(ge=0, multiple_of=0.5)
    order_version: int = Field(ge=0)
    scheduling_version: int | None = Field(ge=0)
    scheduling_generation: int | None = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    scheduling: dict[str, Any] | None
    client_finance_impact: ClientFinanceImpactView | None
    payroll_impact: CancellationPayrollImpactView | None
    lifecycle_impact: dict[str, Any]
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    historical_unserved_correction: HistoricalUnservedCorrectionPreviewView | None = None


class OrderCancellationReceiptView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1)
    order_version: int = Field(ge=0)
    scheduling_version: int | None = Field(ge=0)
    scheduling_generation: int | None = Field(ge=0)
    client_finance_version: int | None = Field(ge=0)
    payroll_version: int | None = Field(ge=0)
    lifecycle_status: Literal[OrderLifecycleStatus.CANCELLED, OrderLifecycleStatus.ESTABLISHED_UNSERVED]
    actual_end_date: date | None
    official_service_day_count: int = Field(ge=0)
    official_service_hours: float = Field(ge=0, multiple_of=0.5)
    cancelled_assignment_ids: list[Annotated[int, Field(gt=0)]]
    created_assignment_keys: list[Annotated[str, Field(min_length=1)]]
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class OrderCancellationTypedErrorView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    code: str
    message: str
    correlation_id: str
    field_errors: list[dict[str, Any]] = Field(default_factory=list)
    domain_blockers: list[str] = Field(default_factory=list)
    retryable: bool = False
    current_version: int | None = None
