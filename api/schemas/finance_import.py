"""
File: finance_import.py
Description: 定義 Finance Import Preview、Apply、receipt 與 correction 的嚴格 HTTP schema。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, StrictInt

from api.schemas.base import ExactNtd
from api.schemas.order_summary import OrderSummaryItemView
from api.schemas.staff_payout import StaffFundingPortionView
from subsystems.finance_import.accounting_workspace import AccountingBankFact
from subsystems.finance_import.monthly_accounting import (
    AccountingRecognition,
    MonthlyAccountingItem,
    ReceivableAccountingList,
)

_DateString = Annotated[str, Field(json_schema_extra={"format": "date"})]
_PositiveExactNtd = Annotated[int, Field(gt=0), PlainSerializer(
    lambda amount: amount if amount <= 9_007_199_254_740_991 else str(amount),
    return_type=Annotated[int, Field(gt=0)] | Annotated[str, Field(pattern=r"^[1-9][0-9]*$")],
    when_used="json",
)]


@dataclass(frozen=True)
class MonthlyAccountingItemView(MonthlyAccountingItem):
    direction: Literal["receivable", "payable"]
    expected_ntd: ExactNtd
    actual_ntd: ExactNtd
    noncash_ntd: ExactNtd
    remaining_ntd: ExactNtd


@dataclass(frozen=True)
class AccountingRecognitionView(AccountingRecognition):
    amount_ntd: _PositiveExactNtd


@dataclass(frozen=True)
class MonthlyAccountingBankFactView(AccountingBankFact):
    direction: Literal["in", "out"]
    amount_ntd: _PositiveExactNtd
    bank: Literal["sinopac", "taishin"] | None = None
    cash_flow: Literal["C", "G", "PS", "PT", "RS", "RT"] | None = None


class MonthlyCashByFlowView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    C: ExactNtd
    G: ExactNtd
    PS: ExactNtd
    PT: ExactNtd
    RS: ExactNtd
    RT: ExactNtd


@dataclass(frozen=True)
class MonthlyAccountingRowView:
    month: str
    expected_in_ntd: ExactNtd
    received_ntd: ExactNtd
    remaining_in_ntd: ExactNtd
    expected_out_ntd: ExactNtd
    paid_ntd: ExactNtd
    remaining_out_ntd: ExactNtd
    cash_in_ntd: ExactNtd | None
    cash_out_ntd: ExactNtd | None
    items: tuple[MonthlyAccountingItemView, ...]
    bank_facts: tuple[MonthlyAccountingBankFactView, ...]
    other_in_ntd: ExactNtd
    other_out_ntd: ExactNtd
    cash_by_flow: MonthlyCashByFlowView | None = None
    sinopac_out_ntd: ExactNtd = 0
    taishin_out_ntd: ExactNtd = 0
    forecast_items: tuple[MonthlyAccountingItemView, ...] = ()


@dataclass(frozen=True)
class MonthlyAccountingReportView:
    start_month: str
    end_month: str
    as_of: str
    excluded_cases: tuple[str, ...]
    undated_item_count: int
    rows: tuple[MonthlyAccountingRowView, ...]
    category: Literal["all", "subsidy", "non_citizen"]
    prior_overdue_receivable_count: Annotated[int, Field(ge=0)]
    prior_overdue_receivable_ntd: ExactNtd
    earliest_prior_overdue_month: Annotated[str, Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")] | None
    cash_unavailable_reason: Literal["mixed_accounting_bank_scope"] | None = None
    recognition_unavailable_reason: Literal["mixed_accounting_recognition_scope"] | None = None
    recognitions: tuple[AccountingRecognitionView, ...] = ()
    undated_payable_ntd: ExactNtd = 0
    undated_items: tuple[MonthlyAccountingItemView, ...] = ()


@dataclass(frozen=True)
class ReceivableAccountingListView(ReceivableAccountingList):
    items: tuple[MonthlyAccountingItemView, ...]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class StatementDuplicateBody(_StrictModel):
    candidate_identity: str = Field(min_length=1, max_length=191)
    kept_identity: str = Field(min_length=1, max_length=191)


class StatementCommandReceiptView(_StrictModel):
    identity: str | None
    saved_count: int
    excluded_count: int


class AccountingWarningBody(_StrictModel):
    item_identity: str = Field(min_length=1, max_length=191)
    kind: Literal["over_received", "over_paid", "under_paid"]
    expected_ntd: StrictInt
    actual_ntd: StrictInt
    difference_ntd: StrictInt
    source_version: str = Field(min_length=1, max_length=191)


class AccountingWarningView(AccountingWarningBody):
    dismissed: bool
    dismissed_by: str | None
    dismissed_at: str | None


class AccountingItemView(_StrictModel):
    staff_id: int | None = None
    staff_union_no: str | None = None
    identity: str
    direction: Literal["receivable", "payable"]
    label: str
    party: str
    expected_ntd: int
    actual_ntd: int
    has_payment: bool
    version: str
    due_date: str | None
    summary_included: bool = True
    unallocated_surplus_ntd: int = 0
    remaining_ntd: int | None = None
    noncash_ntd: int = 0
    settled: bool = False
    recognized_ntd: int = 0
    root_settled_ntd: int = 0
    payment_stage: Literal["deposit", "first", "second"] | None = None
    funding_portions: list[StaffFundingPortionView] = Field(default_factory=list)
    service_days: int | None = None


class ClientAccountingItemView(AccountingItemView):
    obligation_type: str | None = None
    source_event_identity: str | None = None
    payment_evidence: Literal["historical_paid", "historical_settled"] | None = None
    payment_date: str | None = None
    expected_ntd: ExactNtd
    actual_ntd: ExactNtd
    unallocated_surplus_ntd: ExactNtd = 0
    remaining_ntd: ExactNtd | None = None
    noncash_ntd: ExactNtd = 0
    recognized_ntd: ExactNtd = 0
    root_settled_ntd: ExactNtd = 0
    subsidy_covered_ntd: ExactNtd = 0
    collection_expected_ntd: ExactNtd | None = None
    collection_remaining_ntd: ExactNtd | None = None


class AccountingTransactionView(_StrictModel):
    identity: str
    item_identity: str
    occurred_on: str
    kind: str
    amount_ntd: int
    bank: str | None
    bank_amount_ntd: int | None = None
    transfer_fee_ntd: int | None = None
    funding_kind: Literal["client", "subsidy"] | None = None
    combined_payout: bool = False
    payout_event_identity: str | None = None


class AccountingBankFactView(_StrictModel):
    identity: str
    occurred_on: str
    direction: Literal["in", "out"]
    amount_ntd: int = Field(json_schema_extra={"minimum": 1})
    cases: list[str]
    bank: str | None = None
    cash_flow: Literal["C", "G", "PS", "PT", "RS", "RT"] | None = None


class HistoricalAccountingAmountView(_StrictModel):
    identity: str
    direction: Literal["receivable", "payable"]
    expected_ntd: int
    actual_ntd: int
    remaining_ntd: int
    root_settled_ntd: int = 0


class HistoricalAccountingMarkerView(_StrictModel):
    case_no: str
    reason: str
    actor: str
    created_at: str
    amounts: list[HistoricalAccountingAmountView] = Field(default_factory=list)
    line_settlement_recorded: bool = False


class ArrangementEventView(_StrictModel):
    version: int = Field(gt=0)
    action: Literal["confirm_direct", "withdraw_direct"]
    reason: str
    actor: str
    created_at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


class CaseArrangementView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    case_no: str
    version: int = Field(ge=0)
    events: list[ArrangementEventView] = Field(default_factory=list)


class ArrangementApplyView(_StrictModel):
    case_no: str
    applied_version: int = Field(gt=0)
    arrangement: CaseArrangementView


class ArrangementBody(_StrictModel):
    action: Literal["confirm_direct", "withdraw_direct"]
    reason: str = Field(default="", max_length=500)
    expected_version: int = Field(ge=0, strict=True)


class SubsidyPlanEventView(_StrictModel):
    version: int = Field(gt=0)
    scheme: Literal["split", "advance", "direct"]
    actor: str
    created_at: str = Field(json_schema_extra={"format": "date-time"})
    source: Literal['manual', 'bank', 'receipt'] = 'manual'
    bank_row_identity: str | None = None
    receipt_identity: str | None = None


class CaseSubsidyPlanView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    case_no: str
    version: int = Field(ge=0)
    events: list[SubsidyPlanEventView] = Field(default_factory=list)


class SubsidyPlanBody(_StrictModel):
    scheme: Literal["split", "advance", "direct"]
    expected_version: int = Field(ge=0, strict=True)
    preview_fingerprint: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class SubsidyPlanPayableView(_StrictModel):
    identity: str
    recipient: str
    amount_ntd: ExactNtd
    due_date: str | None


class SubsidyPlanPreviewView(_StrictModel):
    case_no: str
    scheme: Literal['split','advance','direct']
    plan_version: int
    subsidy_ntd: ExactNtd | None
    total_ntd: ExactNtd | None
    confirmation_only: bool
    payables: list[SubsidyPlanPayableView]
    blocker: str | None
    preview_fingerprint: str = Field(json_schema_extra={"pattern": r"^[0-9a-f]{64}$"})
    manual_adjustment_reminder: str | None = None
    original_unpaid_refund_ntd: ExactNtd | None = None


class SubsidyPlanApplyView(_StrictModel):
    case_no: str
    applied_version: int = Field(gt=0)
    plan: CaseSubsidyPlanView
    manual_adjustment_reminder: str | None = None


class CollectionProgressView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    stage: Literal["deposit", "first", "second", "scheme", "settled"]
    sources_complete: bool
    expected_ntd: int | None = None
    received_ntd: int | None = None
    remaining_ntd: int | None = None
    due_date: str | None = None
    customer_subsidy_cleared: bool = False
    no_subsidy_required: bool = False


class CaseCancellationSettlementView(_StrictModel):
    processed_on: date
    service_due_ntd: ExactNtd
    fee_ntd: ExactNtd
    net_received_ntd: ExactNtd
    fee_received_ntd: ExactNtd
    refund_due_ntd: ExactNtd
    additional_charge_due_ntd: ExactNtd
    obligation_identity: str | None
    bank_refunded_ntd: ExactNtd | None = None
    transfer_fee_ntd: ExactNtd | None = None
    service_remaining_ntd: ExactNtd = 0
    fee_remaining_ntd: ExactNtd = 0


class CaseBankMemoView(_StrictModel):
    identity: str
    occurred_on: str | None
    memo: str


class ManualSupplementReceiptView(_StrictModel):
    case_no: str
    row_id: int = Field(json_schema_extra={"minimum": 1})
    entry_id: int = Field(json_schema_extra={"minimum": 1})
    direction: str
    target_item: str
    amount_ntd: ExactNtd
    reconciled: bool


class SubsidyPaymentView(_StrictModel):
    staff_id: int | None = None
    staff_union_no: str | None = None
    recipient: Literal["staff", "client"]
    party: str
    amount_ntd: ExactNtd
    due_date: str | None
    source: Literal["estimate", "formal"]


class StaffAccountingAvailabilityView(_StrictModel):
    staff_union_no: str | None = None
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    assignment_id: int | None
    staff_id: int | None
    party: str
    obligation_identities: list[str]
    status: Literal["formal", "not_established", "needs_review"]
    pending_reasons: list[str]
    estimated_self_pay_date: str | None = None
    estimated_subsidy_date: str | None = None
    recorded_due_date: str | None = None
    estimated_amount_ntd: ExactNtd | None = None
    service_days: int | None = None


class FinanceCaseListAccountingView(_StrictModel):
    case_total_ntd: ExactNtd | None
    collection_progress: CollectionProgressView | None
    ongoing_blocking_reasons: tuple[str, ...] = ()
    customer_collection_and_plan_complete: bool = False
    ongoing_completed: bool
    accounting_pending_reasons: tuple[str, ...] = ()
    scheme_pending_reason: str | None = None
    has_formal_obligations: bool = False
    historical_stages: bool = False
    full_subsidy: bool = False
    estimate_stage: Literal["rough", "detailed"] | None = None
    historical_marked: bool = False
    historical_marker_reason: str | None = None


class FinanceCaseListEntryView(_StrictModel):
    order: OrderSummaryItemView
    accounting: FinanceCaseListAccountingView | None
    accounting_read_failed: bool
    client_line_bound: bool = False
    client_line_name: str | None = None


class FinanceCaseListPageView(_StrictModel):
    items: tuple[FinanceCaseListEntryView, ...]
    total_count: int
    unknown_timeline_count: int
    unresolved_accounting_count: int
    next_cursor: str | None
    unresolved_accounting_case_nos: list[str] = Field(default_factory=list)


class CashByFlowView(_StrictModel):
    C: int
    G: int
    PS: int
    PT: int
    RS: int
    RT: int


class CaseAccountingActionHintsView(_StrictModel):
    subsidy_refund_pending: bool
    subsidy_installments_pending: bool
    subsidy_installments_missing: bool
    subsidy_confirmation_evidence_changed: bool
    subsidy_reconfirmation_required: bool
    unpaid_subsidy_refund_ntd: ExactNtd | None
    payroll_review_required: bool


class CaseAccountingView(_StrictModel):
    manual_supplement_receipt: ManualSupplementReceiptView | None = None
    case_no: str
    client_name: str
    receivable_ntd: ExactNtd | None
    received_ntd: ExactNtd | None
    payable_ntd: ExactNtd | None
    paid_ntd: ExactNtd | None
    pending_warning_count: int
    client_items: list[ClientAccountingItemView]
    staff_items: list[AccountingItemView]
    transactions: list[AccountingTransactionView]
    warnings: list[AccountingWarningView]
    bank_facts: list[AccountingBankFactView] = Field(default_factory=list)
    historical_marker: HistoricalAccountingMarkerView | None = None
    remaining_in_ntd: ExactNtd | None = None
    remaining_out_ntd: ExactNtd | None = None
    case_total_ntd: ExactNtd | None = None
    client_net_payable_ntd: ExactNtd | None = None
    staff_receivable_ntd: int | None = None
    customer_amount_ntd: int | None = None
    net_customer_amount_ntd: int | None = None
    customer_fully_received: bool | None = None
    subsidy_ntd: int | None = None
    scheme: Literal["unknown", "waiting", "split", "advance", "direct"] = "unknown"
    cash_by_flow: CashByFlowView | None = None
    cash_net_ntd: int | None = None
    customer_burden_ntd: int | None = None
    arrangement: CaseArrangementView | None = None
    scheme_conflict: bool = False
    scheme_pending_reason: str | None = None
    scheme_evidence_identities: list[str] = Field(default_factory=list)
    unallocated_service_difference_ntd: int | None = None
    can_confirm_direct: bool = False
    collection_progress: CollectionProgressView | None = None
    subsidy_plan: CaseSubsidyPlanView | None = None
    bank_memos: list[CaseBankMemoView] = Field(default_factory=list)
    accounting_action_hints: CaseAccountingActionHintsView | None = None
    subsidy_payments: list[SubsidyPaymentView] = Field(default_factory=list)
    estimated_subsidy_payment_date: str | None = None
    zero_stages: list[Literal["deposit", "first", "second"]] = Field(default_factory=list)
    full_subsidy: bool = False
    stale_payment_evidence_identities: list[str] = Field(default_factory=list)
    pending_bank_row_identities: list[str] = Field(default_factory=list)
    historical_stages: bool = False
    accounting_close_eligible: bool = False
    full_subsidy_eligibility: bool | None = None
    accounting_pending_reasons: list[str] = Field(default_factory=list)
    subsidy_pending_reason: str | None = None
    staff_accounting_availability: list[StaffAccountingAvailabilityView] = Field(default_factory=list)
    ongoing_blocking_reasons: tuple[str, ...] = ()
    customer_collection_and_plan_complete: bool = False
    ongoing_completed: bool = False
    cancellation_settlement: CaseCancellationSettlementView | None = None


class FinanceImportBatchPreviewBody(_StrictModel):
    batch_identity: str = Field(min_length=1, max_length=191)
    staff_subsidy_selections: dict[str, str] = Field(default_factory=dict)
    automatic: bool = False
    review_row_identity: str | None = Field(default=None, min_length=1, max_length=191)


class FinanceImportBatchSummaryView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    batch_id: int = Field(gt=0)
    batch_identity: str | None
    format_id: str
    source_file: str | None
    row_count: int = Field(ge=0)
    status: str
    batch_version: int | None = Field(default=None, ge=0)
    architecture_ready: bool
    created_at: str


class FinanceImportBatchManifestView(_StrictModel):
    batch_id: int = Field(gt=0)
    batch_identity: str
    format_id: str
    source_file: str | None
    sheet_name: str
    header_row: int = Field(gt=0)
    source_row_count: int = Field(ge=0)
    status: str
    batch_version: int = Field(ge=0)
    source_content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    classifier_version: str
    fingerprint_version: str
    canonical_row_count: int = Field(ge=0)
    occurrence_count: int = Field(ge=0)
    review_count: int = Field(ge=0)
    dispatch_event_count: int = Field(ge=0)
    reconciliation_receipt_count: int = Field(ge=0)
    created_at: str
    completed_at: str | None


class FinanceImportReviewRowSummaryView(_StrictModel):
    row_id: int = Field(gt=0)
    row_identity: str
    transaction_date: str | None
    direction: str
    amount_ntd: int = Field(gt=0)
    classification_type: str
    bank_type: Literal["receivable", "payable", "government_subsidy", "subsidy_return", "review", "legacy"] = "legacy"
    disposition: str
    reconciliation_status: str
    source_sheet: str
    source_row: int = Field(gt=0)
    occurrence_count: int = Field(gt=0)
    available_actions: list[str]
    created_at: str


class FinanceImportSourceReviewSummaryView(_StrictModel):
    review_id: int = Field(gt=0)
    review_identity: str
    source_sheet: str
    source_row: int = Field(gt=0)
    issue_codes: list[str]
    created_at: str


class FinanceImportReviewRowPageView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    batch_identity: str
    source_reviews: list[FinanceImportSourceReviewSummaryView]
    next_after_source_review_id: int | None = Field(default=None, gt=0)
    items: list[FinanceImportReviewRowSummaryView]
    next_after_row_id: int | None = Field(default=None, gt=0)


class FinanceBankReconciliationTargetView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    case_no: str
    obligation_identities: list[str]
    staff_id: int | None = Field(default=None, gt=0)
    requires_selection: bool = False


class FinanceBankClientReceiptReviewCandidateView(_StrictModel):
    obligation_identity: str
    obligation_type: str
    due_date: _DateString | None


class FinanceBankClientReceiptReviewView(_StrictModel):
    reason: str
    candidates: list[FinanceBankClientReceiptReviewCandidateView]


class FinanceBankPairingKnownAmountView(_StrictModel):
    status: Literal["known"]
    amount_ntd: ExactNtd = Field(strict=True, ge=0)


class FinanceBankPairingUnavailableAmountView(_StrictModel):
    status: Literal["not_established", "unknown"]


class FinanceBankPairingCandidateView(_StrictModel):
    case_no: str
    purpose: Literal["staff_salary", "client_refund", "client_subsidy_return"]
    person_id: int = Field(json_schema_extra={"minimum": 1})
    person_name: str | None = None
    estimated_subsidy_payment_date: _DateString | None = None
    estimated_self_funded_staff_due_date: _DateString | None = None
    outstanding_amount: FinanceBankPairingKnownAmountView | FinanceBankPairingUnavailableAmountView | None = None


class FinanceBankPurposeReviewView(_StrictModel):
    classification_version: int = Field(ge=0)
    candidates: list[FinanceBankPairingCandidateView]


class FinanceBankReconciliationRecordView(_StrictModel):
    owning_domain: Literal['client_finance', 'staff_payables']
    amount_ntd: int = Field(json_schema_extra={"minimum": 1})
    recorded_at: str


class StaffSubsidyCaseCandidateView(_StrictModel):
    case_no: str
    payable_due_date: _DateString
    payable_amount_ntd: ExactNtd


class FinanceBankTransactionView(_StrictModel):
    row_id: int = Field(json_schema_extra={"minimum": 1})
    bank_memo: str | None = None
    service_end_receipt_case_no: str | None = None
    service_end_receipt_new_refund_ntd: int | None = None
    reconciliation_records: list[FinanceBankReconciliationRecordView] = Field(default_factory=list)
    staff_subsidy_manual_review_allowed: bool = False
    staff_subsidy_cross_month_candidates: list[StaffSubsidyCaseCandidateView] = Field(default_factory=list)
    staff_subsidy_batch_identity: str | None = None
    client_subsidy_batch_identity: str | None = None
    pairing_candidates: list[FinanceBankPairingCandidateView] = Field(default_factory=list)
    pairing_memo: str | None = None
    purpose_review: FinanceBankPurposeReviewView | None = None
    row_identity: str
    transaction_date: str | None
    bank: Literal["sinopac", "taishin"]
    direction: Literal["incoming", "outgoing", "unknown"]
    amount_ntd: int = Field(json_schema_extra={"minimum": 1})
    classification_type: str
    status: Literal["pending", "posted"]
    disposition: str
    review_reason: str | None
    dispatch_reason: str | None = None
    recorded_client_receipt_review: FinanceBankClientReceiptReviewView | None = None
    recorded_pending_reason: str | None = None
    available_actions: list[str]
    reference: str
    counterparty_name: str | None
    staff_id: int | None = None
    staff_union_no: str | None = None
    cases: list[str]
    reconciliation_target: FinanceBankReconciliationTargetView | None = None
    reconciliation_unavailable_reason: str | None = None


class FinanceBankTransactionPageView(_StrictModel):
    items: list[FinanceBankTransactionView]
    pending_count: int | None
    next_before_row_id: Annotated[int, Field(json_schema_extra={"minimum": 1})] | None


class FinanceExcludedBankTransactionView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    row_id: int = Field(json_schema_extra={"minimum": 1})
    row_identity: str
    batch_id: Annotated[int, Field(json_schema_extra={"minimum": 1})] | None = None
    bank: Literal["sinopac", "taishin"]
    transaction_date: str | None = None
    direction: Literal["incoming", "outgoing", "unknown"]
    amount_ntd: int
    summary: str | None = None
    memo: str | None = None
    counterparty_name: str | None = None
    source_file: str | None = None
    sheet_name: str | None = None
    source_row: Annotated[int, Field(json_schema_extra={"minimum": 1})] | None = None
    raw_reference: str | None = None
    excluded_at: str
    excluded_by: str
    exclusion_reason: str


class FinanceExcludedBankTransactionPageView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    items: list[FinanceExcludedBankTransactionView]
    next_before_row_id: Annotated[int, Field(json_schema_extra={"minimum": 1})] | None = None


class FinanceImportHistoryEntryView(_StrictModel):
    identity: str
    started_at: str
    bank: Literal["sinopac", "taishin"] | None
    source_file: str | None
    status: Literal["saved", "posting", "posted", "blocked", "posting_failed", "failed", "legacy"]
    new_count: int | None
    duplicate_count: int | None
    reconciled_count: int | None
    pending_count: int | None
    source_warning_count: int | None
    error_code: str | None


class FinanceImportHistoryPageView(_StrictModel):
    items: list[FinanceImportHistoryEntryView]
    next_before: str | None


class FinanceImportReprocessRunSummaryView(_StrictModel):
    run_id: int = Field(gt=0)
    batch_identity: str
    classifier_version: str
    plan_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    selected_count: int = Field(ge=0)
    changed_count: int = Field(ge=0)
    dispatch_count: int = Field(ge=0)
    reconciled_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    status: str
    created_at: str
    completed_at: str


class FinanceImportReprocessRunPageView(_StrictModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    items: list[FinanceImportReprocessRunSummaryView]
    next_before_run_id: int | None = Field(default=None, gt=0)


class FinanceWorkbookIngestionReceiptView(_StrictModel):
    batch_identity: str
    source_content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_row_count: int = Field(ge=0)
    canonical_created_count: int = Field(ge=0)
    duplicate_occurrence_count: int = Field(ge=0)
    source_warning_count: int = Field(default=0, ge=0)
    source_warning_created_count: int = Field(default=0, ge=0)
    replayed: bool = False


class FinanceImportJobAcceptedView(_StrictModel):
    """Accepted Finance Import command with its exact idempotency replay state."""

    job_id: str = Field(min_length=1, max_length=191)
    status_url: str = Field(min_length=1, max_length=255)
    replayed: bool


class FinanceImportIngestionOutcomeView(_StrictModel):
    status: Literal["committed", "rolled_back", "unknown"]
    receipt: FinanceWorkbookIngestionReceiptView | None
    source_content_digest: str | None
    error_code: str | None
    phase: str | None


class FinanceImportBatchApplyBody(FinanceImportBatchPreviewBody):
    expected_batch_version: StrictInt = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)


class HistoricalOwnerSelectionBody(_StrictModel):
    row_identity: str = Field(min_length=1, max_length=191)
    case_no: str = Field(min_length=1, max_length=50)
    obligation_identity: str = Field(min_length=1, max_length=191)
    reason: str = Field(default="", max_length=500)
    evidence_references: list[str] = Field(min_length=1)


class FinanceImportHistoricalReprocessPreviewBody(_StrictModel):
    batch_identity: str = Field(min_length=1, max_length=191)
    owner_selections: list[HistoricalOwnerSelectionBody] = Field(default_factory=list)


class FinanceImportHistoricalReprocessApplyBody(
    FinanceImportHistoricalReprocessPreviewBody
):
    expected_batch_version: StrictInt = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)


class FinanceImportHistoricalReprocessPlanView(_StrictModel):
    batch_identity: str
    batch_version: int = Field(ge=0)
    row_count: int = Field(ge=1)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    owner_selections: list[HistoricalOwnerSelectionBody] = Field(default_factory=list)


class FinanceImportHistoricalReprocessReceiptView(_StrictModel):
    batch_identity: str
    resulting_batch_version: int = Field(gt=0)
    reprocess_run_id: int = Field(gt=0)
    reclassified_count: int = Field(ge=0)
    dispatched_count: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class FinanceImportPreviewCountsView(_StrictModel):
    source_rows: int = Field(ge=0)
    canonical_created: int = Field(ge=0)
    duplicate_occurrences: int = Field(ge=0)
    ready_dispatch: int = Field(ge=0)
    existing: int = Field(ge=0)
    manual_review: int = Field(ge=0)
    business_pending: int = Field(ge=0)
    blocked: int = Field(ge=0)


class FinanceImportDispatchSummaryView(_StrictModel):
    classification_type: str
    candidate_count: int = Field(ge=0)
    total_amount_ntd: int = Field(ge=0)


class SubsidyConfirmationPreflightView(_StrictModel):
    case_no: str
    scheme: Literal['split','advance']
    subsidy_ntd: ExactNtd | None
    total_ntd: ExactNtd | None
    confirmation_only: bool
    payable_amount_ntd: ExactNtd | None
    payable_due_date: str | None
    bank_cash_ntd: ExactNtd
    transfer_fee_ntd: ExactNtd | None
    settlement_ntd: ExactNtd | None
    remaining_ntd: ExactNtd | None
    blocker: str | None


class FinanceImportRowView(_StrictModel):
    row_identity: str
    canonical_fact_version: int = Field(ge=0)
    amount_ntd: int = Field(gt=0)
    classification_type: str
    disposition: str
    target_identities: list[str]
    evidence: list[str]
    available_actions: list[str]
    integrity_violations: list[str]
    fingerprint_collision: bool
    formal_reference_conflict: bool
    client_receipt_review: FinanceBankClientReceiptReviewView | None = None
    pending_reason: str | None = None
    subsidy_preflight: SubsidyConfirmationPreflightView | None = None
    verified_subsidy_case_no: str | None = None
    staff_subsidy_cases: list[StaffSubsidyCaseCandidateView] | None = None
    selected_staff_subsidy_case: str | None = None


class FinanceImportBatchPreviewView(_StrictModel):
    batch_identity: str
    batch_version: int = Field(ge=0)
    source_content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    classifier_version: str
    fingerprint_version: str
    counts: FinanceImportPreviewCountsView
    dispatch_summaries: list[FinanceImportDispatchSummaryView]
    rows: list[FinanceImportRowView]
    blocking_codes: list[str]
    apply_allowed: bool
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class PendingFinanceReconciliationView(_StrictModel):
    checked_count: int = Field(ge=0)
    reconciled_count: int = Field(ge=0)
    existing_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    payroll_backfilled_count: int = Field(default=0, ge=0)


class FinanceImportBatchReceiptView(_StrictModel):
    batch_identity: str
    resulting_batch_version: int = Field(gt=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reconciled_count: int = Field(ge=0)
    existing_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)


class FinanceImportBatchJobOutcomeView(_StrictModel):
    """Closed terminal view for a batch Apply durable job; never exposes raw payloads."""

    job_id: str = Field(min_length=1, max_length=191)
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    attempt_count: int = Field(ge=0)
    max_attempts: int = Field(ge=0)
    result_reference: str | None = Field(default=None, min_length=1, max_length=191)
    receipt: FinanceImportBatchReceiptView | None = None


class FinanceImportCorrectionSelectionBody(_StrictModel):
    row_identity: str = Field(min_length=1, max_length=191)
    classification_type: Literal[
        "client_receipt",
        "client_refund",
        "client_refund_return",
        "client_subsidy_return",
        "government_subsidy",
        "staff_payout",
    ]
    target_obligation_identities: list[str]
    refund_ledger_entry_identity: str | None = Field(default=None, min_length=1, max_length=191)
    allow_partial_refund_recovery: bool = False
    allow_refund_overage_recovery: bool = False
    allow_client_receipt_overage: bool = False
    service_end_case_no: str | None = Field(default=None, min_length=1, max_length=50)
    reason: str = Field(default="", max_length=500)
    evidence: list[str] = Field(min_length=1)


class FinanceImportCorrectionApplyBody(FinanceImportCorrectionSelectionBody):
    expected_batch_version: StrictInt = Field(ge=0)
    expected_canonical_fact_version: StrictInt = Field(ge=0)
    expected_alert_version: StrictInt = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class FinanceImportCorrectionAllocationView(_StrictModel):
    obligation_identity: str
    amount_ntd: int = Field(gt=0)


class FinanceImportRefundSummaryView(_StrictModel):
    transfer_fee_ntd: int = Field(ge=0, le=100)
    remaining_ntd: int = Field(ge=0)


class FinanceImportServiceEndReceiptSummaryView(_StrictModel):
    case_no: str
    original_deposit_ntd: int | None = Field(default=None, ge=0)
    service_due_ntd: int
    fee_ntd: int
    pending_refund_ntd: int
    new_refund_ntd: int


class FinanceImportCorrectionCandidateView(_StrictModel):
    row_identity: str
    batch_identity: str
    classification_type: str
    owning_domain: str
    bank_amount_ntd: int = Field(gt=0)
    allocations: list[FinanceImportCorrectionAllocationView]
    reason: str
    evidence: list[str]
    refund_ledger_entry_identity: str | None = None
    allow_partial_refund_recovery: bool = False
    allow_refund_overage_recovery: bool = False
    allow_client_receipt_overage: bool = False
    candidate_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    refund_summary: FinanceImportRefundSummaryView | None = None
    service_end_receipt: FinanceImportServiceEndReceiptSummaryView | None = None


class FinanceImportCorrectionPreviewView(_StrictModel):
    candidate: FinanceImportCorrectionCandidateView
    batch_version: int = Field(ge=0)
    canonical_fact_version: int = Field(ge=0)
    alert_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class FinanceImportCorrectionReceiptView(_StrictModel):
    row_identity: str
    batch_identity: str
    resulting_batch_version: int = Field(gt=0)
    classification_event_count: int = Field(gt=0)
    ledger_entry_count: int = Field(gt=0)
    allocation_count: int = Field(gt=0)
    reconciliation_receipt_count: int = Field(gt=0)
    alert_resolved_event_count: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class FinanceImportCorrectionJobOutcomeView(_StrictModel):
    """Closed terminal view for a correction durable job; never exposes raw payloads."""

    job_id: str = Field(min_length=1, max_length=191)
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    attempt_count: int = Field(ge=0)
    max_attempts: int = Field(ge=0)
    result_reference: str | None = Field(default=None, min_length=1, max_length=191)
    receipt: FinanceImportCorrectionReceiptView | None = None
    failure_code: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[a-z0-9_]+$")


class RefundReturnReviewPreviewBody(_StrictModel):
    finance_import_row_id: StrictInt = Field(gt=0)
    original_refund_ledger_entry_id: StrictInt = Field(gt=0)
    case_no: str = Field(min_length=1, max_length=50)
    reason: str = Field(default="", max_length=500)
    evidence: list[str] = Field(min_length=1)


class RefundReturnReviewApplyBody(RefundReturnReviewPreviewBody):
    expected_batch_version: StrictInt = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class RefundReturnReviewPreviewView(_StrictModel):
    batch_version: int = Field(ge=0)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_identity: str
    original_refund_ledger_entry_identity: str


class RefundReturnReviewReceiptView(_StrictModel):
    review_event_identity: str
    row_identity: str
    original_refund_ledger_entry_identity: str
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class FinanceImportTypedErrorView(_StrictModel):
    category: str
    code: str
    message: str
    correlation_id: str
    field_errors: list[dict[str, Any]] = Field(default_factory=list)
    domain_blockers: list[str] = Field(default_factory=list)
    retryable: bool = False
    current_version: int | None = None


__all__ = [
    "FinanceImportBatchApplyBody",
    "FinanceImportBatchJobOutcomeView",
    "FinanceImportBatchManifestView",
    "FinanceImportBatchPreviewBody",
    "FinanceImportBatchPreviewView",
    "FinanceImportBatchReceiptView",
    "FinanceImportBatchSummaryView",
    "FinanceImportCorrectionApplyBody",
    "FinanceImportCorrectionJobOutcomeView",
    "FinanceImportCorrectionPreviewView",
    "FinanceImportCorrectionReceiptView",
    "FinanceImportCorrectionSelectionBody",
    "FinanceImportHistoricalReprocessApplyBody",
    "FinanceImportHistoricalReprocessPlanView",
    "FinanceImportHistoricalReprocessPreviewBody",
    "FinanceImportHistoricalReprocessReceiptView",
    "FinanceImportJobAcceptedView",
    "FinanceImportReprocessRunPageView",
    "FinanceImportReprocessRunSummaryView",
    "FinanceImportReviewRowPageView",
    "FinanceImportReviewRowSummaryView",
    "FinanceImportTypedErrorView",
    "FinanceWorkbookIngestionReceiptView",
    "HistoricalOwnerSelectionBody",
    "RefundReturnReviewApplyBody",
    "RefundReturnReviewPreviewBody",
    "RefundReturnReviewPreviewView",
    "RefundReturnReviewReceiptView",
]
