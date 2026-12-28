"""Bounded typed HTTP views for the Client Finance query surface."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from domains.client_finance.ledger_entry_types import ClientLedgerEntryType


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClientFinanceAllocationView(_StrictModel):
    obligation_identity: str = Field(min_length=1, max_length=191)
    amount_ntd: int = Field(gt=0)


class ClientFinanceObligationView(_StrictModel):
    obligation_identity: str = Field(min_length=1, max_length=191)
    obligation_type: Literal[
        "deposit", "first", "second", "refund", "subsidy_return", "adjustment"
    ]
    direction: Literal["receivable_from_client", "payable_to_client"]
    amount_due_ntd: int = Field(ge=0)
    due_date: date | None
    status: Literal["open", "settled", "cancelled"]
    projection_version: str = Field(pattern=r"^(0|[1-9][0-9]*)$")


class ClientFinanceLedgerEntryView(_StrictModel):
    entry_id: int = Field(gt=0)
    entry_type: ClientLedgerEntryType
    amount_ntd: int = Field(gt=0)
    occurred_on: date
    reconciliation_reference: str = Field(min_length=1, max_length=191)
    reversal_of_entry_id: int | None = Field(gt=0)
    created_at: datetime
    allocations: list[ClientFinanceAllocationView]


class ClientFinanceCaseSummaryView(_StrictModel):
    case_no: str = Field(min_length=1, max_length=50)
    account_version: str = Field(pattern=r"^(0|[1-9][0-9]*)$")
    open_receivable_amount_ntd: int = Field(ge=0)
    open_payable_amount_ntd: int = Field(ge=0)
    obligation_count: int = Field(ge=0)
    ledger_entry_count: int = Field(ge=0)
    receipt_entry_count: int = Field(ge=0)
    receipt_status: Literal["pending", "unpaid", "partially_received", "received", "settled"]


class ClientFinanceCaseView(_StrictModel):
    case_no: str = Field(min_length=1, max_length=50)
    account_version: str = Field(pattern=r"^(0|[1-9][0-9]*)$")
    obligations: list[ClientFinanceObligationView]
    ledger_entries: list[ClientFinanceLedgerEntryView]


class ClientFinancePageView(_StrictModel):
    cases: list[ClientFinanceCaseSummaryView]


class InstallmentDueDateCandidateView(_StrictModel):
    obligation_identity: str
    obligation_type: Literal["first", "second"]
    due_date: date | None


class InstallmentDueDateQueryView(_StrictModel):
    case_no: str
    account_version: int = Field(ge=0)
    service_start_date: date | None
    candidates: list[InstallmentDueDateCandidateView]


class InstallmentDueDateApplyBody(_StrictModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    obligation_identity: str = Field(min_length=1, max_length=191)
    new_due_date: date = Field(ge=date(1000, 1, 1))
    expected_account_version: int = Field(ge=0, strict=True)
    reason: str = Field(min_length=1, max_length=500)


class InstallmentDueDateReceiptView(_StrictModel):
    case_no: str
    obligation_identity: str
    old_due_date: date | None
    new_due_date: date
    resulting_account_version: int = Field(ge=0)
    changed: bool
    cancelled_reminders: int = Field(ge=0)


class HistoricalClientPaymentIntentBody(_StrictModel):
    case_no: str = Field(min_length=1, max_length=50)
    direction: Literal["receivable_from_client", "payable_to_client"]
    confirmation_kind: Literal["paid", "settled"]
    obligation_identities: list[str] = Field(min_length=1)
    payment_date: date | None = None
    payment_date_unknown_reason: str | None = Field(default=None, max_length=500)
    source_availability: Literal["missing", "ambiguous", "unrecoverable"]
    evidence_reference: str | None = Field(default=None, min_length=1, max_length=191)


class HistoricalClientPaymentApplyBody(HistoricalClientPaymentIntentBody):
    expected_account_version: int = Field(ge=0)
    expected_adoption_receipt_id: int = Field(gt=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)


class HistoricalClientObligationView(_StrictModel):
    obligation_identity: str
    case_no: str
    obligation_type: str
    direction: Literal["receivable_from_client", "payable_to_client"]
    amount_due_ntd: int = Field(gt=0)
    projection_version: int = Field(ge=0)
    status: Literal["open", "settled", "cancelled"]


class HistoricalClientPaymentQueryView(_StrictModel):
    case_no: str
    account_version: int = Field(ge=0)
    adoption_receipt_id: int | None = Field(default=None, gt=0)
    adopted: bool
    normal_bank_candidate_identities: list[str]
    obligations: list[HistoricalClientObligationView]


class HistoricalClientPaymentPreviewView(_StrictModel):
    case_no: str
    account_version: int = Field(ge=0)
    adoption_receipt_id: int | None = Field(default=None, gt=0)
    obligations: list[HistoricalClientObligationView]
    amount_snapshot_ntd: int = Field(ge=0)
    blockers: list[str]
    can_apply: bool
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class HistoricalClientPaymentReceiptView(_StrictModel):
    event_identity: str
    case_no: str
    obligation_identities: list[str]
    amount_snapshot_ntd: int = Field(gt=0)
    resulting_account_version: int = Field(ge=1)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class HistoricalClientPaymentProjectionView(_StrictModel):
    obligation_identity: str
    amount_snapshot_ntd: int = Field(gt=0)
    obligation_projection_version: int = Field(ge=0)


class HistoricalClientPaymentReadbackView(_StrictModel):
    case_no: str
    account_version: int = Field(ge=0)
    obligations: list[HistoricalClientObligationView]
    projections: list[HistoricalClientPaymentProjectionView]
    owner_terminal: bool


__all__ = [
    "ClientFinanceAllocationView",
    "InstallmentDueDateApplyBody",
    "InstallmentDueDateQueryView",
    "InstallmentDueDateReceiptView",
    "ClientFinanceCaseSummaryView",
    "ClientFinanceCaseView",
    "ClientFinanceLedgerEntryView",
    "ClientFinanceObligationView",
    "ClientFinancePageView",
    "HistoricalClientObligationView",
    "HistoricalClientPaymentApplyBody",
    "HistoricalClientPaymentIntentBody",
    "HistoricalClientPaymentPreviewView",
    "HistoricalClientPaymentProjectionView",
    "HistoricalClientPaymentQueryView",
    "HistoricalClientPaymentReadbackView",
    "HistoricalClientPaymentReceiptView",
]
