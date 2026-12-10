"""Wire projections for the official service-date and attribution responses."""

from datetime import date, datetime
from typing import Annotated, Literal, NotRequired

from pydantic import Field
from typing_extensions import TypedDict

from subsystems.orders.official_service_date_correction_workflow import MonetaryBlocker

_PositiveId = Annotated[int, Field(gt=0)]
_Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_FundingKind = Literal["client", "subsidy", "unsplit"]
_SettlementFundingKind = Literal["client", "subsidy"]


class OfficialDateSelectionView(TypedDict):
    assignment_id: _PositiveId
    service_dates: tuple[date, ...]


class AttributionAssignmentView(TypedDict):
    staff_id: _PositiveId
    service_dates: tuple[date, ...]


class OfficialDateAssignmentView(OfficialDateSelectionView):
    staff_id: _PositiveId
    staff_name: str


class OfficialDateHistoryView(TypedDict):
    event_id: _PositiveId
    event_type: Literal["original_completion", "service_date_corrected"]
    recorded_at: datetime
    actor: str
    before_dates: tuple[date, ...]
    after_dates: tuple[date, ...]
    reason: str | None
    completion_instant: datetime | None


class OfficialDateMonetaryBlockerView(TypedDict):
    code: MonetaryBlocker
    message: str
    repair_target: Literal["payroll", "subsidy", "case_profile"]


class OfficialDateQueryView(TypedDict):
    case_no: str
    order_version: int
    scheduling_version: int
    generation_id: int
    order_status: str
    service_data_locked: bool
    actual_end_date: date | None
    assignments: list[OfficialDateAssignmentView]
    monetary_change_blocker: bool
    monetary_blockers: list[OfficialDateMonetaryBlockerView]
    history: list[OfficialDateHistoryView]


class OfficialDatePreviewView(OfficialDateQueryView):
    proposed_assignments: list[OfficialDateSelectionView]
    finance_impact: Literal["no_op"]
    payroll_impact: Literal["no_op"]
    preview_fingerprint: _Fingerprint


class OfficialDateReceiptView(TypedDict):
    case_no: str
    order_version: int
    scheduling_version: int
    generation_id: int
    effective_assignments: list[OfficialDateSelectionView]
    preview_fingerprint: _Fingerprint
    funding_review_pending: bool
    accounting_freeze_reminder: NotRequired[str]


class AttributionAmountView(TypedDict):
    staff_id: int
    amount_ntd: int


class AttributionManualAmountView(TypedDict):
    staff_id: int
    previous_calculated_ntd: int
    manual_ntd: int


class AttributionFundingView(TypedDict):
    staff_id: int
    kind: _FundingKind
    before_ntd: int
    settled_ntd: int | None
    after_ntd: int | None


class AttributionPaidObligationView(TypedDict):
    staff_id: int
    before_ntd: int
    after_ntd: int
    paid_ntd: int
    recovery_increase_ntd: int


class AttributionPreviewView(TypedDict):
    case_no: str
    order_version: int
    scheduling_version: int
    preview_fingerprint: _Fingerprint
    funding_review_pending: bool
    proposed_assignments: list[AttributionAssignmentView]
    staff_entitlements: list[AttributionAmountView]
    manual_amounts: list[AttributionManualAmountView]
    funding: list[AttributionFundingView]
    paid_obligations: list[AttributionPaidObligationView]
    accounting_freeze_reminder: NotRequired[str]


class AttributionFundingAssignmentView(AttributionAmountView):
    assignment_id: int
    service_dates: tuple[date, ...]


class AttributionFundingSourceView(AttributionAmountView):
    kind: _FundingKind
    settled_ntd: int | None


class AttributionFundingInstallmentView(AttributionAmountView):
    kind: _SettlementFundingKind
    settled_ntd: int
    payable_ntd: int
    recovery_ntd: int


class AttributionFundingNotPendingView(TypedDict):
    pending: Literal[False]


class AttributionFundingPendingView(TypedDict):
    pending: Literal[True]
    preview_fingerprint: _Fingerprint
    subsidy_ntd: int
    payment_evidence_missing: bool
    assignments: list[AttributionFundingAssignmentView]
    sources: list[AttributionFundingSourceView]
    installments: list[AttributionFundingInstallmentView]


AttributionFundingReviewView = AttributionFundingNotPendingView | AttributionFundingPendingView
