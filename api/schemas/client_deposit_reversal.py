"""Typed HTTP contracts for a deposit receipt reversal."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DepositReversalReceiptCandidateView(_StrictModel):
    original_ledger_entry_id: int = Field(gt=0)
    occurred_on: date
    amount_ntd: int = Field(gt=0)


class DepositReversalCandidatesView(_StrictModel):
    case_no: str
    account_version: int | None = Field(ge=0)
    deposit_nominal_ntd: int | None = Field(ge=0)
    deposit_received_ntd: int | None = Field(ge=0)
    deposit_due_ntd: int | None = Field(ge=0)
    deposit_settled: bool | None
    candidates: list[DepositReversalReceiptCandidateView]


class DepositReversalPreviewBody(_StrictModel):
    original_ledger_entry_id: int = Field(gt=0)
    reversal_occurred_on: date


class DepositReversalApplyBody(DepositReversalPreviewBody):
    expected_account_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        reason = value.strip()
        if not reason:
            raise ValueError("deposit_reversal_reason_required")
        return reason


class DepositReversalLifecycleImpactView(_StrictModel):
    lifecycle_intent: Literal["deposit_reversed"]
    block_enter_service: bool
    preserve_service_state: bool
    require_actual_start_reconfirmation: bool
    anomaly_code: str | None
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class DepositReversalCandidateView(_StrictModel):
    case_no: str
    deposit_obligation_identity: str
    original_ledger_entry_id: int = Field(gt=0)
    reversal_amount_ntd: int = Field(gt=0)
    reversed_settlement_identity: str | None = Field(pattern=r"^[0-9a-f]{64}$")
    reversal_occurred_on: date
    resulting_account_version: int = Field(ge=0)
    lifecycle_impact: DepositReversalLifecycleImpactView | None
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    contracted_amount_ntd: int = Field(gt=0)
    before_amount_due_ntd: int = Field(ge=0)
    after_amount_due_ntd: int = Field(gt=0)
    after_net_received_ntd: int = Field(ge=0)


class DepositReversalPreviewView(_StrictModel):
    account_version: int = Field(ge=0)
    candidate: DepositReversalCandidateView
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class DepositReversalReceiptView(_StrictModel):
    case_no: str
    account_version: int = Field(ge=0)
    original_ledger_entry_id: int = Field(gt=0)
    reversal_amount_ntd: int = Field(gt=0)
    lifecycle_intent: Literal["deposit_reversed"] | None
    anomaly_code: str | None
