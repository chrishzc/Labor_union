"""Closed public contracts for policy versions and individual case pricing."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from domains.client_finance.pricing_policy import (
    CasePricingTerms,
    HourlyRates,
    IdentityRule,
    PricingPolicy,
)


class PricingModel(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class HourlyRatesBody(PricingModel):
    covered: int = Field(strict=True, ge=0)
    excess: int = Field(strict=True, gt=0)


class CasePricingTermsBody(PricingModel):
    identity_name: str = Field(min_length=1, max_length=100)
    rule: Literal["citizen", "social", "non_citizen"]
    subsidy_hours: float = Field(ge=0, multiple_of=0.5, allow_inf_nan=False)
    daily_subsidy_hours: float | None = Field(default=None, ge=0, le=24, multiple_of=0.5, allow_inf_nan=False)
    client: HourlyRatesBody
    payroll: HourlyRatesBody

    def domain(self):
        daily = Decimal(str(self.daily_subsidy_hours)) if self.daily_subsidy_hours is not None else None
        return CasePricingTerms(self.identity_name.strip(), IdentityRule(self.rule), Decimal(str(self.subsidy_hours)),
            HourlyRates(**self.client.model_dump()), HourlyRates(**self.payroll.model_dump()),
            daily_subsidy_hours=daily)


class PolicyIdentityBody(CasePricingTermsBody):
    deposit_service_days: int | None = Field(default=None, strict=True, ge=0, le=2_147_483_647)

    def domain(self):
        return replace(super().domain(), deposit_service_days=self.deposit_service_days)


class PricingPolicyBody(PricingModel):
    effective_on: date
    identities: list[PolicyIdentityBody] = Field(min_length=1, max_length=100)
    twins_client: HourlyRatesBody
    twins_payroll: HourlyRatesBody
    indigenous_deposit_service_days: int | None = Field(default=None, strict=True, ge=0, le=2_147_483_647)

    def domain(self):
        return PricingPolicy(self.effective_on, tuple(item.domain() for item in self.identities),
            HourlyRates(**self.twins_client.model_dump()), HourlyRates(**self.twins_payroll.model_dump()),
            self.indigenous_deposit_service_days)


class PolicyVersionView(PricingModel):
    revision: int = Field(json_schema_extra={"minimum": 1})
    policy: PricingPolicyBody
    actor: str
    reason: str


class PricingCatalogView(PricingModel):
    revision: int
    versions: list[PolicyVersionView]


class SavePricingPolicyBody(PricingModel):
    policy: PricingPolicyBody
    expected_revision: int = Field(ge=0)
    reason: str = Field(default="", max_length=500)


class PricingImpactView(PricingModel):
    covered_hours: float | None
    excess_hours: float | None
    client_amount: int | None
    staff_covered_amount: int | None
    staff_excess_amount: int | None
    staff_total_amount: int | None
    subsidy_amount: int | None
    subsidy_return_amount: int | None
    case_total_amount: int | None
    union_income_amount: int | None


class HistoricalPersonPricingView(PricingModel):
    assignment_identity: str
    staff_id: int = Field(json_schema_extra={"minimum": 1})
    staff_name: str
    hours: float | None
    before_amount: int | None
    after_amount: int | None
    delta: int | None
    snapshot_hourly_rate: int | None = None
    effective_hourly_rate: int | None = None
    calculated_amount: int | None = None


class CasePricingView(PricingModel):
    case_no: str
    revision: int
    source: str = Field(json_schema_extra={"enum": ["legacy", "policy", "manual"]})
    terms: CasePricingTermsBody
    impact: PricingImpactView
    historical: bool = False
    accounting_pending: list[str] = Field(default_factory=list)
    historical_payroll: list[HistoricalPersonPricingView] = Field(default_factory=list)


class CasePricingPreviewBody(PricingModel):
    terms: CasePricingTermsBody
    expected_revision: int = Field(ge=0)


class CasePricingApplyBody(CasePricingPreviewBody):
    preview_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)


class UnsettledAdjustmentApplyBody(PricingModel):
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("unsettled_adjustment_reason_required")
        return value.strip()


class UnsettledAdjustmentAmountRow(PricingModel):
    obligation_identity: str
    before_ntd: int
    paid_ntd: int
    remaining_before_ntd: int | None
    remaining_after_ntd: int | None


class UnsettledClientAdjustmentRow(UnsettledAdjustmentAmountRow):
    after_ntd: int
    payment_stage: str
    action: Literal["unchanged", "adjust_unpaid", "protected"] = "unchanged"


class UnsettledPayrollAdjustmentRow(UnsettledAdjustmentAmountRow):
    after_ntd: int | None
    staff_id: int
    assignment_id: int | None = None
    service_days: int | None = None
    service_hours: float | None = None
    delta_ntd: int | None = 0
    action: Literal["unchanged", "adjust_unpaid", "create_missing", "protected"] = "unchanged"


class UnsettledAdjustmentResponse(PricingModel):
    status: Literal["ready", "blocked", "not_needed"]
    reason_code: str | None
    preview_fingerprint: str | None
    client_before_ntd: int | None
    client_after_ntd: int | None
    payroll_before_ntd: int | None
    payroll_after_ntd: int | None
    client_paid_ntd: int | None
    payroll_paid_ntd: int | None
    client_rows: list[UnsettledClientAdjustmentRow] = Field(default_factory=list)
    payroll_rows: list[UnsettledPayrollAdjustmentRow] = Field(default_factory=list)


class HistoricalAmountUpdateView(PricingModel):
    identity: str
    computed: int
    effective: int
    before_computed: int
    before_effective: int
    mode: Literal['automatic', 'manual']


class FullSubsidyCashSettlementView(PricingModel):
    before_unpaid_receivable_ntd: int
    after_unpaid_receivable_ntd: int
    before_open_general_refund_ntd: int
    after_open_general_refund_ntd: int


class HistoricalRepricingPlanView(PricingModel):
    client_updates: list[HistoricalAmountUpdateView]
    staff_updates: list[HistoricalAmountUpdateView]
    persons: list[HistoricalPersonPricingView]
    pending: list[str]
    client_exempt: bool
    client_delta: int | None
    subsidy_delta: int | None
    full_subsidy_cash_settlement: FullSubsidyCashSettlementView | None = None


class CasePricingPreviewView(PricingModel):
    current: CasePricingView
    candidate: CasePricingTermsBody
    before: PricingImpactView
    after: PricingImpactView
    preview_fingerprint: str = Field(json_schema_extra={"pattern": r"^[0-9a-f]{64}$"})
    historical_plan: HistoricalRepricingPlanView | None = None
    full_subsidy_cash_settlement: FullSubsidyCashSettlementView | None = None


class PricingReceiptView(PricingModel):
    revision: int = Field(json_schema_extra={"minimum": 1})
    accounting_pending: list[str] = Field(default_factory=list)
