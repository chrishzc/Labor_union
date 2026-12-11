"""
File: accounts_payable_export.py
Description: 定義應付帳款canonical preview與封存清單的嚴格HTTP views。
"""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt


class AccountsPayableRowView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payment_date: date
    payment_type: Literal["staff_payable", "client_refund", "client_subsidy_return"]
    recipient_name: str
    bank_code: str
    bank_account: str
    amount_ntd: PositiveInt = Field(description="目前未付款金額；月嫂部分付款只列剩餘款，不列原始應付總額。")
    obligation_identities: list[str]
    case_numbers: list[str]
    recipient_identity_card: str


class BlockedSettlementCaseView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str
    reason: str


class UnselectedSubsidyCaseView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_no: str
    client_name: str
    identity_status: str
    full_subsidy: bool
    case_total_ntd: NonNegativeInt
    client_paid_ntd: NonNegativeInt
    client_unpaid_ntd: NonNegativeInt
    subsidy_ntd: NonNegativeInt
    staff_names: list[str]
    plan_version: NonNegativeInt


class AccountsPayablePreflightView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    needs_refresh_count: NonNegativeInt
    refresh_breakdown: str
    blocked_settlement_cases: list[BlockedSettlementCaseView]
    unselected_scheme_cases: list[UnselectedSubsidyCaseView]


class AccountsPayablePreviewView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_payment_date: date
    row_count: NonNegativeInt
    total_amount_ntd: NonNegativeInt = Field(description="本次清冊各列未付款金額的合計。")
    rows: list[AccountsPayableRowView]
    preflight: AccountsPayablePreflightView


class CashRequirementRowView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_id: str
    case_no: str
    recipient_name: str | None
    payment_type: Literal["staff_payable", "client_refund", "client_subsidy_return"]
    certainty: Literal["estimated", "confirmed"]
    source: Literal["staff_obligation", "historical_payroll", "missing_payroll", "client_refund", "subsidy_estimate"]
    source_amount_ntd: int | None = Field(ge=0)
    unpaid_amount_ntd: int | None = Field(ge=0)
    payment_date: date | None
    date_is_estimate: bool
    pending_reasons: list[str]
    staff_id: int | None = Field(default=None, gt=0)
    payment_status: Literal["pending", "partially_paid", "paid", "settled"]


class CashRequirementsPageView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[CashRequirementRowView]
    next_cursor: str | None


class CaseStaffPayableAuditItemView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    staff_id: int | None = Field(default=None, gt=0)
    recipient_name: str | None
    obligation_identity: str | None
    amount_due_ntd: int | None = Field(default=None, ge=0)
    balance_ntd: int | None = Field(default=None, ge=0, description="目前未付款餘額；與原始 amount_due_ntd 分開呈現。")
    order_due_date: date | None
    effective_due_date: date | None
    source: Literal["formal_obligation", "historical_projection", "order_facts"]
    disposition: Literal[
        "selected_month",
        "other_month",
        "date_not_formed",
        "missing_calculation_basis",
        "paid_or_settled",
        "blocked",
    ]
    reason: str


class HistoricalStaffPayableAuditItemView(CaseStaffPayableAuditItemView):
    current_event_id: int | None = None


class CaseStaffPayableAuditView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str
    target_payment_date: date
    items: list[CaseStaffPayableAuditItemView]


class AccountsPayableArchiveRecordView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str
    sha256: str
    size_bytes: int


class AccountsPayableArchiveView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    year: int
    records: list[AccountsPayableArchiveRecordView]
