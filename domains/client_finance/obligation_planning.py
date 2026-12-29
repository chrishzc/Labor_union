"""
File: obligation_planning.py
Description: 規劃客戶帳務義務，並表達未排班條款補正的零寫入影響。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum

from domains.client_finance.difference_resolution import client_stage_balance
from domains.client_finance.reconciliation import PaymentStage
from domains.orders.terms import OrderTerms
from domains.orders.floor_fee import prorate_floor_fee
from domains.client_finance.subsidy_advance import subsidy_advance_due_date
from domains.client_finance.pricing_policy import CasePricingTerms, calculate_holiday_premium
from domains.client_finance.ordered_service_pricing import (
    EffectivePricingDay, ServicePricingPlan, allocate_ordered_pricing_days, ordered_subsidy_return_amount,
)
from domains.orders.service_day_quota import resolve_service_day_quotas
from domains.orders.financial_service_slices import FinancialServiceSlice, validate_financial_service_slices
from domains.government_subsidy.ordered_service_projection import project_ordered_subsidy
from domains.client_finance.subsidy_coverage import (
    DailyScheduleVolume,
    FullSubsidyCashSettlement,
    FullSubsidyClientCash,
    allocate_subsidy_hours,
    default_daily_subsidy_hour_cap,
    default_subsidy_hour_cap,
    derive_subsidy_coverage,
    normalize_subsidy_policy_identity,
)
from domains.scheduling.generation import SchedulingGenerationCandidate
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.money import MoneyNTD
from shared_kernel.validation import (
    require_canonical_text,
    require_nonnegative_integer,
    require_positive_half_hour,
    require_positive_integer,
)

_IDENTITY_MAXIMUM_LENGTH = 191
_FIRST_PAYMENT_MAXIMUM_DAYS = 15


class ClientObligationActionKind(StrEnum):
    CREATE_STAGE = "create_stage"
    REPLACE_OPEN = "replace_open"
    CANCEL_OPEN = "cancel_open"
    CREATE_ADJUSTMENT = "create_adjustment"
    CREATE_REFUND = "create_refund"
    UNCHANGED = "unchanged"


class ClientFinanceDirection(StrEnum):
    """Server-owned cash impact direction for a Client Finance action."""

    REFUND_DUE = "refund_due"
    ADDITIONAL_CHARGE_DUE = "additional_charge_due"
    NO_FINANCE_CHANGE = "no_finance_change"


@dataclass(frozen=True, slots=True)
class ClientChargeDay:
    service_date: date
    is_double_pay: bool
    holiday_hours: Decimal = Decimal(0)
    holiday_hour_segments: tuple[tuple[Decimal, Decimal], ...] = ()
    service_hours: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.service_date, date):
            raise TypeError("client charge service date must be a date")
        if not self.holiday_hours.is_finite() or self.holiday_hours < 0:
            raise ValueError("client_holiday_hours_invalid")
        if not isinstance(self.is_double_pay, bool):
            raise TypeError("client charge double-pay marker must be bool")
        if self.service_hours is not None and (
            not isinstance(self.service_hours, Decimal) or not self.service_hours.is_finite() or self.service_hours <= 0
        ):
            raise ValueError("client_charge_service_hours_invalid")

    def hours(self, default_hours: float | int | Decimal) -> Decimal:
        return self.service_hours if self.service_hours is not None else Decimal(str(default_hours))


@dataclass(frozen=True, slots=True)
class ClientPaymentTerms:
    deposit_service_days: int
    client_hourly_rate: MoneyNTD
    deposit_due_date: date
    first_payment_due_date: date
    second_payment_due_date: date | None

    def __post_init__(self) -> None:
        require_nonnegative_integer(
            self.deposit_service_days,
            "deposit service days",
        )
        _require_positive_money(self.client_hourly_rate, "client hourly rate")
        _require_date(self.deposit_due_date, "deposit due date")
        _require_date(self.first_payment_due_date, "first payment due date")
        if self.second_payment_due_date is not None:
            _require_date(self.second_payment_due_date, "second payment due date")


@dataclass(frozen=True, slots=True)
class ExistingClientStageObligation:
    obligation_identity: str
    payment_stage: PaymentStage
    contracted_amount: MoneyNTD
    net_settled_amount: MoneyNTD
    due_date: date | None
    formal_history_exists: bool
    net_receipt_amount: MoneyNTD | None = None
    automatic_amount: MoneyNTD | None = None
    manual_amount: MoneyNTD | None = None
    is_cancelled: bool = False

    def __post_init__(self) -> None:
        _validate_identity(self.obligation_identity, "obligation identity")
        _require_nonnegative_money(self.contracted_amount, "contracted amount")
        _require_nonnegative_money(self.net_settled_amount, "settled amount")
        if self.net_receipt_amount is not None:
            _require_nonnegative_money(self.net_receipt_amount, "net receipt amount")
        if self.automatic_amount is not None:
            _require_nonnegative_money(self.automatic_amount, "automatic amount")
        if self.manual_amount is not None:
            _require_nonnegative_money(self.manual_amount, "manual amount")
        if self.net_settled_amount.amount > self.contracted_amount.amount:
            raise ValueError("settled amount exceeds contracted amount")
        if self.formal_history_exists:
            _validate_exact_history(self)


@dataclass(frozen=True, slots=True)
class ClientFinanceTermsFacts:
    case_no: str
    account_version: int
    service_hours_per_day: float | int
    floor_fee: MoneyNTD
    charge_days: tuple[ClientChargeDay, ...]
    payment_terms: ClientPaymentTerms
    existing_obligations: tuple[ExistingClientStageObligation, ...]
    open_nonstage_obligation_count: int = 0
    client_service_charge_waived: bool = False
    identity_status: str | None = None
    pricing: CasePricingTerms | None = None
    existing_subsidy_return_count: int = 0
    subsidy_return_confirmed: bool = False
    confirmed_subsidy_amount: MoneyNTD | None = None
    full_subsidy_client_cash: FullSubsidyClientCash | None = None
    actual_end_date: date | None = None
    formal_correction_net: MoneyNTD | None = None
    ordered_pricing_plans: tuple[ServicePricingPlan, ...] = ()
    confirmed_plan_shortening: bool = False
    allocate_by_hours: bool | None = None

    @property
    def ordered_allocations(self):
        if not self.ordered_pricing_plans:
            return ()
        if self.pricing is None:
            raise ValueError("pricing_service_plan_entitlement_mismatch")
        membership = resolve_service_day_quotas(
            tuple(plan.quota for plan in self.ordered_pricing_plans),
            tuple(day.service_date for day in self.charge_days),
            confirmed_shortening=self.confirmed_plan_shortening,
            day_hours={day.service_date: day.service_hours for day in self.charge_days if day.service_hours is not None},
            allocate_by_hours=self.allocate_by_hours,
        )
        effective = tuple(EffectivePricingDay(
            day.service_date, day.hours(row.nominal_hours), day.is_double_pay
        ) for day, row in zip(self.charge_days, membership, strict=True))
        return allocate_ordered_pricing_days(
            self.ordered_pricing_plans, effective, self.pricing,
            confirmed_shortening=self.confirmed_plan_shortening,
            allocate_by_hours=self.allocate_by_hours,
        )

    @property
    def charge_volume(self) -> DailyScheduleVolume:
        if self.ordered_pricing_plans:
            return DailyScheduleVolume(tuple((row.hours, row.double_pay) for row in self.ordered_allocations))
        return DailyScheduleVolume(tuple((day.hours(self.service_hours_per_day), day.is_double_pay)
                                         for day in self.charge_days))

    @property
    def total_charge_hours(self) -> Decimal:
        return sum((hours for hours, _ in self.charge_volume.days), Decimal(0))

    def __post_init__(self) -> None:
        _validate_identity(self.case_no, "case number")
        if self.actual_end_date is not None:
            _require_date(self.actual_end_date, "actual service end date")
        require_nonnegative_integer(self.account_version, "account version")
        require_positive_half_hour(
            self.service_hours_per_day,
            "service hours per day",
        )
        _require_nonnegative_money(self.floor_fee, "floor fee")
        _validate_charge_days(self.charge_days)
        _validate_existing_stages(self.existing_obligations)
        require_nonnegative_integer(
            self.open_nonstage_obligation_count,
            "open nonstage obligation count",
        )
        if not isinstance(self.client_service_charge_waived, bool):
            raise TypeError("client service charge waived must be boolean")
        if not isinstance(self.subsidy_return_confirmed, bool):
            raise TypeError("subsidy return confirmation must be boolean")
        if self.confirmed_subsidy_amount is not None:
            _require_nonnegative_money(self.confirmed_subsidy_amount, "confirmed subsidy amount")


@dataclass(frozen=True, slots=True)
class ClientFinanceTermsSourceFacts:
    case_no: str
    account_version: int
    payment_terms: ClientPaymentTerms
    double_pay_dates: tuple[date, ...]
    existing_obligations: tuple[ExistingClientStageObligation, ...]
    open_nonstage_obligation_count: int = 0
    deposit_gate_override_active: bool = False
    identity_status: str | None = None
    existing_subsidy_return_count: int = 0
    effective_start_date: date | None = None
    pricing: CasePricingTerms | None = None
    full_subsidy_client_cash: FullSubsidyClientCash | None = None
    confirmed_split_subsidy_ntd: int | None = None
    actual_end_date: date | None = None
    formal_correction_net: MoneyNTD | None = None
    early_end_scheme: str | None = None
    early_end_subsidy_manually_controlled: bool = False
    early_end_scheme_version: int | None = None
    unestablished_split_funding_deferred: bool = False
    ordered_pricing_plans: tuple[ServicePricingPlan, ...] = ()
    confirmed_plan_shortening: bool = False
    allocate_by_hours: bool | None = None
    financial_service_slices: tuple[FinancialServiceSlice, ...] = ()

    def __post_init__(self) -> None:
        _validate_identity(self.case_no, "case number")
        if self.actual_end_date is not None:
            _require_date(self.actual_end_date, "actual service end date")
        require_nonnegative_integer(self.account_version, "account version")
        _validate_dates(self.double_pay_dates, "client double-pay dates")
        _validate_existing_stages(self.existing_obligations)
        require_nonnegative_integer(
            self.open_nonstage_obligation_count,
            "open nonstage obligation count",
        )
        if not isinstance(self.deposit_gate_override_active, bool):
            raise TypeError("deposit_gate_override_active must be boolean")
        require_nonnegative_integer(
            self.existing_subsidy_return_count,
            "existing subsidy return count",
        )


@dataclass(frozen=True, slots=True)
class ClientStagePlan:
    payment_stage: PaymentStage
    service_dates: tuple[date, ...]
    amount: MoneyNTD
    due_date: date | None


@dataclass(frozen=True, slots=True)
class ClientObligationAction:
    action: ClientObligationActionKind
    payment_stage: PaymentStage
    obligation_identity: str
    before_amount: MoneyNTD
    after_amount: MoneyNTD
    obligation_amount: MoneyNTD
    before_due_date: date | None
    after_due_date: date | None
    source_obligation_identity: str | None
    direction: ClientFinanceDirection
    direction_amount_ntd: int

    def __post_init__(self) -> None:
        _require_nonnegative_money(self.before_amount, "before amount")
        _require_nonnegative_money(self.after_amount, "after amount")
        _require_nonnegative_money(self.obligation_amount, "obligation amount")
        if not isinstance(self.direction, ClientFinanceDirection):
            raise TypeError("client finance direction must be ClientFinanceDirection")
        require_nonnegative_integer(
            self.direction_amount_ntd,
            "client finance direction amount",
        )
        expected_direction, expected_amount = _expected_direction(
            self.action,
            self.before_amount,
            self.after_amount,
            self.payment_stage,
        )
        if self.direction is not expected_direction:
            raise ValueError("client_finance_direction_mismatch")
        if self.direction_amount_ntd != expected_amount:
            raise ValueError("client_finance_direction_amount_mismatch")


@dataclass(frozen=True, slots=True)
class ClientFinanceTermsCandidate:
    case_no: str
    expected_account_version: int
    resulting_account_version: int
    stage_plans: tuple[ClientStagePlan, ...]
    actions: tuple[ClientObligationAction, ...]
    settlement: ClientSettlementProjection
    blockers: tuple[str, ...]
    fingerprint: PreviewFingerprint
    subsidy_return_plan: ClientSubsidyReturnPlan | None = None
    payment_terms: ClientPaymentTerms | None = None
    cancellation_settlement: ClientCancellationSettlement | None = None
    cancellation_obligation_identity: str | None = None
    cancellation_cash_difference_requires_review: bool = False
    full_subsidy_cash_settlement: FullSubsidyCashSettlement | None = None
    split_shortening_refund_ntd: int | None = None
    split_shortening_coverage_target: tuple[str, int, int] | None = None
    early_end_split_subsidy_ntd: int | None = None
    early_end_split_self_pay_ntd: int | None = None
    early_end_non_split_payable_ntd: int | None = None
    early_end_split_scheme_version: int | None = None
    early_end_full_subsidy: bool = False
    started_service_scheme: str | None = None
    started_service_scheme_version: int | None = None


@dataclass(frozen=True, slots=True)
class ClientCancellationSettlement:
    service_due_ntd: int
    fee_ntd: int
    net_received_ntd: int
    refund_due_ntd: int
    additional_charge_due_ntd: int
    fee_received_ntd: int
    fee_reason: str
    processed_on: date | None


@dataclass(frozen=True, slots=True)
class LateServiceEndReceiptBalance:
    net_received_ntd: int
    pending_refund_ntd: int
    new_refund_ntd: int
    additional_charge_due_ntd: int
    fee_received_ntd: int


def build_late_service_end_receipt_balance(
    *, service_due: MoneyNTD, authorized_fee: MoneyNTD, net_cash_before: MoneyNTD,
    confirmed_bank_receipt: MoneyNTD, existing_pending_refund: MoneyNTD,
    defer_refund: bool = False,
) -> LateServiceEndReceiptBalance:
    """Calculate the incremental balance; the caller owns source and case validation."""
    _require_nonnegative_money(service_due, "service amount")
    _require_nonnegative_money(authorized_fee, "authorized fee")
    _require_nonnegative_money(net_cash_before, "net cash before posting")
    _require_nonnegative_money(existing_pending_refund, "existing pending refund")
    _require_nonnegative_money(confirmed_bank_receipt, "bank receipt amount")
    require_positive_integer(confirmed_bank_receipt.amount, "bank receipt amount")
    received = net_cash_before.amount + confirmed_bank_receipt.amount
    charge, refund = _client_cash_balance(service_due.amount, authorized_fee.amount, received)
    if defer_refund:
        refund = existing_pending_refund.amount
    if existing_pending_refund.amount > refund:
        raise ValueError("late_service_end_receipt_existing_refund_requires_review")
    refund_increment = refund - existing_pending_refund.amount
    # A newly linked receipt cannot by itself justify a larger historical correction.
    if refund_increment > confirmed_bank_receipt.amount:
        raise ValueError("late_service_end_receipt_prior_unresolved_refund")
    if max(received, service_due.amount + authorized_fee.amount) > 9_223_372_036_854_775_807:
        raise ValueError("cancellation_amount_out_of_storage_range")
    return LateServiceEndReceiptBalance(
        received, refund, refund_increment, charge,
        cancellation_fee_collected(authorized_fee.amount, service_due.amount, received),
    )


def _client_cash_balance(service_due_ntd: int, fee_ntd: int, received_ntd: int) -> tuple[int, int]:
    balance = service_due_ntd + fee_ntd - received_ntd
    return max(0, balance), max(0, -balance)


@dataclass(frozen=True, slots=True)
class PriorClientCancellationBalance:
    obligation_identity: str
    payment_stage: PaymentStage
    contracted_amount: MoneyNTD
    remaining_amount: MoneyNTD
    due_date: date | None
    source_obligation_identity: str | None

    def __post_init__(self) -> None:
        _validate_identity(self.obligation_identity, "cancellation obligation identity")
        if self.payment_stage not in {PaymentStage.REFUND, PaymentStage.ADJUSTMENT}:
            raise ValueError("historical_unserved_prior_settlement_invalid")
        _require_nonnegative_money(self.contracted_amount, "cancellation contracted amount")
        _require_nonnegative_money(self.remaining_amount, "cancellation remaining amount")
        if self.remaining_amount.amount > self.contracted_amount.amount:
            raise ValueError("historical_unserved_prior_settlement_invalid")
        if self.source_obligation_identity is not None:
            _validate_identity(self.source_obligation_identity, "cancellation source obligation identity")


def has_unidentified_cancellation_cash_difference(
    source: ClientFinanceTermsSourceFacts, prior_balance: PriorClientCancellationBalance | None,
) -> bool:
    known_open_balance = prior_balance is not None and not prior_balance.remaining_amount.is_zero
    return source.open_nonstage_obligation_count > int(known_open_balance)


@dataclass(frozen=True, slots=True)
class ClientSubsidyReturnPlan:
    obligation_identity: str
    amount: MoneyNTD
    due_date: date

    def __post_init__(self) -> None:
        _validate_identity(self.obligation_identity, "subsidy return identity")
        _require_nonnegative_money(self.amount, "subsidy return amount")
        _require_date(self.due_date, "subsidy return due date")


@dataclass(frozen=True, slots=True)
class PrecontractDepositCandidate:
    """The sole receivable that may exist before the client signs."""

    case_no: str
    expected_account_version: int
    resulting_account_version: int
    deposit_stage: ClientStagePlan
    deposit_action: ClientObligationAction
    mutates: bool
    fingerprint: PreviewFingerprint


@dataclass(frozen=True, slots=True)
class ClientSettlementProjection:
    deposit_settled: bool
    all_formal_obligations_settled: bool
    fingerprint: PreviewFingerprint


def deposit_gate_override_survives_terms_impact(
    source: ClientFinanceTermsSourceFacts,
    candidate: ClientFinanceTermsCandidate,
) -> bool:
    """A real payment-terms change expires the independent unpaid override."""
    if not source.deposit_gate_override_active:
        return False
    if candidate.payment_terms is not None:
        return candidate.payment_terms == source.payment_terms
    second = next((stage for stage in candidate.stage_plans
                   if stage.payment_stage is PaymentStage.SECOND), None)
    return second is None or second.due_date == source.payment_terms.second_payment_due_date


def refund_due_date(service_end_or_cancelled_on: date) -> date:
    """Use the fifteenth of the following month for ordinary refunds."""
    _require_date(service_end_or_cancelled_on, "refund reference date")
    year, month = service_end_or_cancelled_on.year, service_end_or_cancelled_on.month
    return date(year + (month == 12), month % 12 + 1, 15)


def build_client_finance_terms_candidate(
    facts: ClientFinanceTermsFacts,
    change_identity: str,
    *, settle_full_subsidy: bool = False,
) -> ClientFinanceTermsCandidate:
    _validate_identity(change_identity, "change identity")
    stage_plans = _build_stage_plans(facts)
    existing_by_stage = {
        item.payment_stage: item for item in facts.existing_obligations
    }
    service_end = facts.actual_end_date or max((day.service_date for day in facts.charge_days), default=None)
    projected_refund_due = refund_due_date(service_end) if service_end is not None else None
    actions = tuple(
        _build_stage_action(
            facts.case_no,
            change_identity,
            stage_plan,
            existing_by_stage.get(stage_plan.payment_stage),
            refund_due=projected_refund_due,
        )
        for stage_plan in stage_plans
    )
    candidate = _candidate(facts, stage_plans, actions)
    if not _full_subsidy(facts):
        return candidate
    cash = facts.full_subsidy_client_cash
    if (
        settle_full_subsidy and cash is not None and cash.can_settle
        and not facts.existing_subsidy_return_count
        and all(item.manual_amount is None for item in facts.existing_obligations)
        and any(item.net_receipt_amount and item.net_receipt_amount.amount > 0 for item in facts.existing_obligations)
    ):
        return replace(
            candidate,
            full_subsidy_cash_settlement=cash.settlement,
            fingerprint=fingerprint_payload({
                'terms': candidate.fingerprint.value,
                'unpaid_receivable_ntd': cash.unpaid_receivable_ntd,
                'net_received_ntd': cash.net_received_ntd,
                'open_general_refund_ntd': cash.open_general_refund_ntd,
                'net_general_refunded_ntd': cash.net_general_refunded_ntd,
            }),
        )
    if facts.existing_subsidy_return_count or any(
        item.formal_history_exists and item.contracted_amount.amount > 0 for item in facts.existing_obligations
    ):
        return replace(candidate, blockers=('full_subsidy_existing_financial_history_conflict',))
    return candidate


def build_client_finance_rate_correction_candidate(
    facts: ClientFinanceTermsFacts,
    change_identity: str,
) -> ClientFinanceTermsCandidate:
    """Update payment terms before matching without inventing service obligations."""

    if facts.charge_days or facts.existing_obligations or facts.open_nonstage_obligation_count:
        return build_client_finance_terms_candidate(facts, change_identity)
    _validate_identity(change_identity, "change identity")
    settlement = ClientSettlementProjection(
        False,
        False,
        fingerprint_payload({"mode": "preassignment", "settlement": "none"}),
    )
    return ClientFinanceTermsCandidate(
        facts.case_no,
        facts.account_version,
        facts.account_version + 1,
        (),
        (),
        settlement,
        (),
        fingerprint_payload({
            "change_identity": change_identity,
            "case_no": facts.case_no,
            "account_version": facts.account_version,
            "payment_terms": _payment_terms_payload(facts.payment_terms),
            "settlement": settlement.fingerprint.value,
        }),
        payment_terms=facts.payment_terms,
    )


def build_precontract_deposit_candidate(
    facts: ClientFinanceTermsFacts,
    commitment_identity: str,
) -> PrecontractDepositCandidate:
    """Create only the deposit obligation from signed precontract service days."""

    full_candidate = build_client_finance_terms_candidate(
        facts, commitment_identity,
    )
    deposit_stage = _required_deposit_stage(full_candidate.stage_plans)
    deposit_action = _required_deposit_action(full_candidate.actions)
    _validate_precontract_deposit_action(deposit_action)
    mutates = deposit_action.action is ClientObligationActionKind.CREATE_STAGE
    resulting_version = facts.account_version + 1 if mutates else facts.account_version
    return PrecontractDepositCandidate(
        facts.case_no,
        facts.account_version,
        resulting_version,
        deposit_stage,
        deposit_action,
        mutates,
        fingerprint_payload(
            {
                "case_no": facts.case_no,
                "commitment_identity": commitment_identity,
                "account_version": facts.account_version,
                "deposit_action": _action_payload(deposit_action),
                "mutates": mutates,
            }
        ),
    )


def precontract_deposit_terms_impact(
    candidate: PrecontractDepositCandidate,
) -> ClientFinanceTermsCandidate:
    """Adapt the single permitted precontract action for the canonical writer."""

    return ClientFinanceTermsCandidate(
        candidate.case_no,
        candidate.expected_account_version,
        candidate.resulting_account_version,
        (candidate.deposit_stage,),
        (candidate.deposit_action,),
        ClientSettlementProjection(
            False,
            False,
            fingerprint_payload(
                {
                    "deposit_settled": False,
                    "all_formal_obligations_settled": False,
                }
            ),
        ),
        (),
        candidate.fingerprint,
    )


def early_end_split_customer_self_pay_ntd(pricing_rule, gross_ntd: int, subsidy_ntd: int) -> int:
    """Gross stage charge includes citizen subsidy but social already excludes it."""
    from domains.client_finance.pricing_policy import IdentityRule

    if pricing_rule is IdentityRule.CITIZEN:
        return max(0, gross_ntd - subsidy_ntd)
    if pricing_rule is IdentityRule.SOCIAL:
        return gross_ntd
    raise ValueError("early_end_split_requires_subsidy_identity")


def build_client_finance_terms_impact(
    source_facts: ClientFinanceTermsSourceFacts,
    order_terms: OrderTerms,
    scheduling: SchedulingGenerationCandidate,
    change_identity: str,
    *, settle_full_subsidy: bool = False, settle_split_shortening: bool = False,
    reconcile_early_end: bool = False,
    reconcile_started_service_change: bool = False,
) -> ClientFinanceTermsCandidate:
    source_facts = replace(source_facts, payment_terms=_payment_terms_for_order(
        source_facts.payment_terms, order_terms, source_facts.effective_start_date,
    ))
    facts = _materialize_terms_facts(source_facts, order_terms, scheduling)
    candidate = build_client_finance_terms_candidate(facts, change_identity, settle_full_subsidy=settle_full_subsidy)
    reconcile_verified_change = reconcile_early_end or reconcile_started_service_change
    if reconcile_verified_change and not candidate.blockers:
        candidate = replace(candidate, early_end_full_subsidy=_full_subsidy(facts),
                            started_service_scheme=source_facts.early_end_scheme,
                            started_service_scheme_version=source_facts.early_end_scheme_version,
                            fingerprint=fingerprint_payload({
                                "terms": candidate.fingerprint.value,
                                "verified_started_scheme": (source_facts.early_end_scheme,
                                                            source_facts.early_end_scheme_version),
                            }))
        total = sum(stage.amount.amount for stage in candidate.stage_plans)
        cash = source_facts.full_subsidy_client_cash
        # Even before scheme selection, confirmed cash beyond the entire
        # revised gross bill is unambiguously a surplus; this does not select
        # a subsidy scheme or anticipate a future subsidy refund.
        gross_surplus = (
            source_facts.early_end_scheme is None and cash is not None
            and not cash.unsupported_history
            and cash.net_received_ntd - cash.net_general_refunded_ntd - cash.open_general_refund_ntd > total
        )
        if (source_facts.early_end_scheme in {"advance", "direct"} or gross_surplus
                or (source_facts.early_end_scheme != "split" and facts.pricing is not None and facts.pricing.subsidy_hours == 0)):
            candidate = replace(candidate, early_end_non_split_payable_ntd=total, fingerprint=fingerprint_payload({
                "terms": candidate.fingerprint.value, "early_end_non_split": total,
            }))
    if reconcile_verified_change and source_facts.confirmed_split_subsidy_ntd is not None and not candidate.blockers:
        # Confirmed split funding is a projection of the earned subsidy, not
        # an immutable payment. Recalculate only the unpaid allocation.
        confirmed = source_facts.confirmed_split_subsidy_ntd
        if facts.pricing is not None:
            from domains.client_finance.subsidy_coverage import allocate_subsidy_hours
            from domains.government_subsidy.pricing import subsidy_claim_amount
            if facts.ordered_pricing_plans:
                calculated_subsidy = project_ordered_subsidy(facts.ordered_allocations).amount_ntd
            else:
                allocation = allocate_subsidy_hours(
                    facts.charge_volume, subsidy_limit=facts.pricing.subsidy_hours,
                    daily_subsidy_limit=facts.pricing.daily_subsidy_hours,
                )
                calculated_subsidy = subsidy_claim_amount(
                    allocation.covered_hours, facts.pricing.subsidy_hours, facts.pricing.payroll.covered,
                )
            earned = (
                confirmed if source_facts.early_end_subsidy_manually_controlled else
                calculated_subsidy if reconcile_started_service_change else min(confirmed, calculated_subsidy)
            )
            total = sum(stage.amount.amount for stage in candidate.stage_plans)
            # Social pricing already bills only the self-pay volume; citizen
            # split uses gross stage amounts less the earned subsidy.
            self_pay = (
                0 if _full_subsidy(facts) else
                early_end_split_customer_self_pay_ntd(facts.pricing.rule, total, earned)
            )
            candidate = replace(
                candidate, early_end_split_subsidy_ntd=earned,
                early_end_split_self_pay_ntd=self_pay,
                early_end_split_scheme_version=source_facts.early_end_scheme_version,
                fingerprint=fingerprint_payload({
                    "terms": candidate.fingerprint.value,
                    "early_end_split": (earned, self_pay, source_facts.early_end_scheme_version),
                }),
            )
    if not settle_split_shortening or _full_subsidy(facts) or candidate.blockers:
        return candidate
    cash = source_facts.full_subsidy_client_cash
    subsidy = _earned_confirmed_split_subsidy(source_facts, facts)
    if cash is None or not cash.can_settle or subsidy is None or subsidy != source_facts.confirmed_split_subsidy_ntd:
        return candidate
    total = sum(stage.amount.amount for stage in candidate.stage_plans)
    before = sum(stage.contracted_amount.amount for stage in facts.existing_obligations)
    self_pay = total - subsidy
    if not 0 < self_pay < cash.net_received_ntd or total >= before:
        return candidate
    refund = cash.net_received_ntd - cash.net_general_refunded_ntd - self_pay
    if refund < 0:
        return candidate
    by_stage = {existing.payment_stage: existing for existing in facts.existing_obligations}
    unpaid = tuple(
        (by_stage[stage.payment_stage].obligation_identity,
         stage.amount.amount - by_stage[stage.payment_stage].net_settled_amount.amount)
        for stage in candidate.stage_plans
        if stage.payment_stage in by_stage and stage.amount.amount > by_stage[stage.payment_stage].net_settled_amount.amount
    )
    # Only one exact remaining obligation may be deferred from dunning:
    # expected subsidy minus the customer cash ultimately returned.
    if len(unpaid) != 1 or unpaid[0][1] != subsidy - (cash.net_received_ntd - self_pay):
        return candidate
    return replace(candidate, split_shortening_refund_ntd=refund,
                   split_shortening_coverage_target=(*unpaid[0], self_pay),
                   fingerprint=fingerprint_payload({
        "terms": candidate.fingerprint.value, "split_earned_subsidy": subsidy,
        "customer_receipts": cash.net_received_ntd, "already_refunded": cash.net_general_refunded_ntd,
        "open_refund": cash.open_general_refund_ntd, "split_shortening_refund": refund, "split_coverage_target": unpaid[0],
    }))


def payment_terms_inputs_changed(before: OrderTerms, after: OrderTerms) -> bool:
    return any(getattr(before, name) != getattr(after, name) for name in (
        "planned_start_date", "service_days", "service_hours_per_day", "floor_fee",
        "service_day_quotas", "ordered_pricing_choices",
    ))


def _payment_terms_for_order(terms, order_terms, effective_start_date=None):
    return replace(
        terms, first_payment_due_date=effective_start_date or order_terms.planned_start_date,
        deposit_due_date=min(terms.deposit_due_date, order_terms.planned_start_date),
    )


def build_preassignment_client_finance_terms_impact(
    source_facts, before, after, scheduling, change_identity,
    *, service_dates: tuple[date, ...] | None = None,
) -> ClientFinanceTermsCandidate:
    _validate_identity(change_identity, "change identity")
    if source_facts.case_no != scheduling.case_no or scheduling.assignments:
        raise ValueError("preassignment_client_finance_facts_conflict")
    if source_facts.open_nonstage_obligation_count:
        raise ValueError("preassignment_client_finance_obligation_conflict")
    if not payment_terms_inputs_changed(before, after):
        return build_preassignment_client_finance_noop(
            source_facts, after, scheduling, change_identity,
        )
    dates = service_dates if service_dates is not None else tuple(
        after.planned_start_date + timedelta(days=i) for i in range(after.service_days)
    )
    if len(dates) != after.service_days or len(set(dates)) != len(dates):
        raise ValueError("preassignment_client_finance_service_dates_conflict")
    first = source_facts.effective_start_date or min(dates)
    terms = replace(source_facts.payment_terms, first_payment_due_date=first,
                    deposit_due_date=min(source_facts.payment_terms.deposit_due_date, first))
    facts = _terms_facts_from_service_dates(
        replace(source_facts, payment_terms=terms), after, dates,
    )
    # All stages follow complete terms, independently of signing or assignment.
    return build_client_finance_terms_candidate(facts, change_identity)


def automatic_subsidy_return_plan(facts: ClientFinanceTermsFacts, *, identity_status: str | None,
                                  completed_on: date | None, existing_return_count: int) -> ClientSubsidyReturnPlan | None:
    """A confirmed customer-return purpose and Government Subsidy's amount are required."""
    if completed_on is None or _full_subsidy(facts) or not facts.subsidy_return_confirmed:
        return None
    amount = facts.confirmed_subsidy_amount
    if amount is None or amount.amount <= 0:
        return None
    return confirmed_subsidy_return_plan(facts.case_no, amount, completed_on)


def confirmed_subsidy_return_plan(case_no: str, amount: MoneyNTD, completed_on: date) -> ClientSubsidyReturnPlan:
    """Schedule a qualified return; qualification remains with the original owner facts."""
    if amount.amount <= 0:
        raise ValueError('subsidy_return_amount_missing')
    return ClientSubsidyReturnPlan(f"client-subsidy-return:{case_no}:terminal",
                                 amount, subsidy_advance_due_date(completed_on))


def _payment_terms_payload(terms):
    return {
        "deposit_service_days": terms.deposit_service_days,
        "client_hourly_rate_ntd": terms.client_hourly_rate.amount,
        "deposit_due_date": _date_text(terms.deposit_due_date),
        "first_payment_due_date": _date_text(terms.first_payment_due_date),
        "second_payment_due_date": _date_text(terms.second_payment_due_date),
    }


def build_preassignment_client_finance_noop(
    source_facts: ClientFinanceTermsSourceFacts,
    order_terms: OrderTerms,
    scheduling: SchedulingGenerationCandidate,
    change_identity: str,
) -> ClientFinanceTermsCandidate:
    _validate_identity(change_identity, "change identity")
    if source_facts.case_no != scheduling.case_no or scheduling.assignments:
        raise ValueError("preassignment_client_finance_facts_conflict")
    if source_facts.existing_obligations or source_facts.open_nonstage_obligation_count:
        raise ValueError("preassignment_client_finance_obligation_conflict")
    settlement = ClientSettlementProjection(
        False,
        False,
        fingerprint_payload({"mode": "preassignment", "settlement": "none"}),
    )
    return ClientFinanceTermsCandidate(
        source_facts.case_no,
        source_facts.account_version,
        source_facts.account_version,
        (),
        (),
        settlement,
        (),
        fingerprint_payload(
            {
                "mode": "preassignment_noop",
                "case_no": source_facts.case_no,
                "account_version": source_facts.account_version,
                "terms": order_terms.canonical_payload(),
                "scheduling_generation": scheduling.generation_number,
                "settlement": settlement.fingerprint.value,
            }
        ),
    )


def build_client_finance_cancellation_impact(
    source_facts: ClientFinanceTermsSourceFacts,
    order_terms: OrderTerms,
    scheduling: SchedulingGenerationCandidate | None,
    change_identity: str,
    *,
    net_cash_received: MoneyNTD | None = None,
    fee: MoneyNTD = MoneyNTD(0),
    fee_reason: str = "",
    processed_on: date | None = None,
    prior_balance: PriorClientCancellationBalance | None = None,
    confirmed_zero_service: bool = False,
) -> ClientFinanceTermsCandidate:
    service_dates = _scheduling_service_dates(scheduling) if scheduling is not None else ()
    if confirmed_zero_service and service_dates:
        raise ValueError("historical_unserved_confirmation_required")
    earned_floor_fee = prorate_floor_fee(
        order_terms.floor_fee,
        order_terms.service_days,
        len(service_dates),
    )
    cancellation_terms = replace(order_terms, floor_fee=earned_floor_fee)
    cancellation_source = replace(_cancellation_source_facts(
        source_facts, service_dates
    ), confirmed_plan_shortening=True)
    facts = (
        _materialize_terms_facts(cancellation_source, cancellation_terms, scheduling)
        if scheduling is not None
        else _terms_facts_from_service_dates(cancellation_source, cancellation_terms, ())
    )
    candidate = build_client_finance_terms_candidate(facts, change_identity)
    candidate = _settle_cancellation(
        candidate, source_facts, change_identity, net_cash_received, fee, fee_reason, processed_on,
        prior_balance, confirmed_zero_service, earned_split_subsidy=_earned_confirmed_split_subsidy(source_facts, facts),
    )
    plan = _cancellation_subsidy_return_plan(
        cancellation_source,
        cancellation_terms,
        service_dates,
        facts,
    )
    if plan is None:
        return candidate
    return replace(
        candidate,
        subsidy_return_plan=plan,
        fingerprint=fingerprint_payload({
            "terms_impact": candidate.fingerprint.value,
            "subsidy_return": {
                "identity": plan.obligation_identity,
                "amount_ntd": plan.amount.amount,
                "due_date": plan.due_date.isoformat(),
            },
        }),
    )


def _earned_subsidy_return(facts: ClientFinanceTermsFacts) -> int:
    if facts.ordered_pricing_plans:
        return ordered_subsidy_return_amount(facts.ordered_allocations)
    return facts.pricing.subsidy_return_for_volume(facts.charge_volume)


def _earned_confirmed_split_subsidy(source: ClientFinanceTermsSourceFacts, facts: ClientFinanceTermsFacts) -> int | None:
    confirmed = source.confirmed_split_subsidy_ntd
    if (confirmed is None or confirmed <= 0 or not facts.charge_days
            or facts.pricing is None or any(day.is_double_pay for day in facts.charge_days)):
        return None
    earned = _earned_subsidy_return(facts)
    return min(confirmed, earned) if earned > 0 else None


def _settle_cancellation(candidate, source, change_identity, net_cash_received, fee, fee_reason, processed_on,
                         prior_balance, confirmed_zero_service, *, earned_split_subsidy=None):
    stages = source.existing_obligations
    received = net_cash_received.amount if net_cash_received is not None else sum(
        item.net_settled_amount.amount for item in stages
    )
    service_due = max(0, sum(item.amount.amount for item in candidate.stage_plans) - (earned_split_subsidy or 0))
    additional_charge, refund_due = _client_cash_balance(service_due, fee.amount, received)
    net_due = additional_charge - refund_due
    summary = ClientCancellationSettlement(
        service_due, fee.amount, received, refund_due, additional_charge,
        cancellation_fee_collected(fee.amount, service_due, received), fee_reason, processed_on,
    )
    actions = [
        _open_stage_action(ClientStagePlan(item.payment_stage, (), item.net_settled_amount, item.due_date), item)
        for item in stages
        if item.net_settled_amount.amount < item.contracted_amount.amount
    ]
    settlement_obligation = None
    unidentified_difference = has_unidentified_cancellation_cash_difference(source, prior_balance)
    review_required = confirmed_zero_service and unidentified_difference
    if prior_balance is not None and not prior_balance.remaining_amount.is_zero and not review_required:
        direction_matches = (
            (net_due < 0 and prior_balance.payment_stage is PaymentStage.REFUND)
            or (net_due > 0 and prior_balance.payment_stage is PaymentStage.ADJUSTMENT)
        )
        remaining = abs(net_due) if direction_matches else 0
        if remaining != prior_balance.remaining_amount.amount:
            actions.append(_revise_prior_cancellation_balance(prior_balance, remaining))
        if direction_matches:
            settlement_obligation = prior_balance.obligation_identity
    if net_due and received >= 0 and settlement_obligation is None and not review_required:
        kind = ClientObligationActionKind.CREATE_REFUND if net_due < 0 else ClientObligationActionKind.CREATE_ADJUSTMENT
        source_stage = next((item for item in stages if item.net_settled_amount.amount > 0), None)
        before, after = MoneyNTD(received), MoneyNTD(service_due + fee.amount)
        actions.append(ClientObligationAction(
            kind, PaymentStage.ADJUSTMENT,
            f"client-cancellation:{kind.value}:{change_identity.removeprefix('cancellation:')}",
            before, after, MoneyNTD(abs(net_due)), None,
            refund_due_date(processed_on) if net_due < 0 and processed_on is not None else None,
            source_stage.obligation_identity if source_stage else None,
            *_expected_direction(kind, before, after),
        ))
        settlement_obligation = actions[-1].obligation_identity
    blockers = candidate.blockers
    if confirmed_zero_service:
        blockers = tuple(code for code in blockers if code != "full_subsidy_existing_financial_history_conflict")
    if unidentified_difference and not review_required:
        blockers += ("cancellation_existing_cash_difference_requires_review",)
    if received < 0:
        blockers += ("cancellation_net_receipts_inconsistent",)
    if service_due + fee.amount > 9_223_372_036_854_775_807 or any(
        action.after_amount.amount > 9_223_372_036_854_775_807
        or action.obligation_amount.amount > 9_223_372_036_854_775_807 for action in actions
    ):
        blockers += ("cancellation_amount_out_of_storage_range",)
    return replace(
        candidate, actions=tuple(actions), blockers=blockers,
        resulting_account_version=source.account_version + 1,
        cancellation_settlement=summary,
        cancellation_obligation_identity=settlement_obligation,
        cancellation_cash_difference_requires_review=review_required,
        fingerprint=fingerprint_payload({
            "terms": candidate.fingerprint.value, "net_received_ntd": received,
            "fee_ntd": fee.amount, "fee_reason": fee_reason,
            "actions": [_action_payload(action) for action in actions],
            "blockers": blockers,
            **({
                "settlement_obligation_identity": settlement_obligation,
                "cash_difference_requires_review": review_required,
            } if confirmed_zero_service else {}),
        }),
    )


def _revise_prior_cancellation_balance(balance: PriorClientCancellationBalance, remaining: int) -> ClientObligationAction:
    retained_amount = balance.contracted_amount.amount - balance.remaining_amount.amount
    after = MoneyNTD(retained_amount + remaining)
    kind = ClientObligationActionKind.CANCEL_OPEN if after.is_zero else ClientObligationActionKind.REPLACE_OPEN
    return ClientObligationAction(
        kind, balance.payment_stage, balance.obligation_identity, balance.contracted_amount,
        after, MoneyNTD(remaining), balance.due_date, balance.due_date,
        balance.source_obligation_identity,
        *_expected_direction(kind, balance.contracted_amount, after, balance.payment_stage),
    )


def cancellation_fee_collected(fee: int, service_due: int, net_cash_received: int) -> int:
    return min(fee, max(0, net_cash_received - service_due))


def _cancellation_subsidy_return_plan(
    source_facts,
    order_terms,
    service_dates,
    facts: ClientFinanceTermsFacts,
):
    if not source_facts.existing_subsidy_return_count:
        return None  # Cancellation does not prove that subsidy is payable to the customer.
    if not service_dates:
        if source_facts.existing_subsidy_return_count:
            return ClientSubsidyReturnPlan(f"client-subsidy-return:{source_facts.case_no}:terminal",MoneyNTD(0),
                subsidy_advance_due_date(order_terms.planned_start_date))
        return None
    if source_facts.pricing is not None:
        amount = _earned_subsidy_return(facts)
        return ClientSubsidyReturnPlan(
            f"client-subsidy-return:{source_facts.case_no}:terminal",
            MoneyNTD(amount), subsidy_advance_due_date(max(service_dates)),
        )
    identity_status = normalize_subsidy_policy_identity(
        str(source_facts.identity_status or "")
    )
    if identity_status != "一般市民":
        return None
    coverage = derive_subsidy_coverage(
        identity_status, facts.total_charge_hours, Decimal(facts.floor_fee.amount),
        daily_hours_sequence=tuple(hours for hours, _ in facts.charge_volume.days),
    )
    amount = coverage.subsidy_hours * Decimal(source_facts.payment_terms.client_hourly_rate.amount)
    if amount <= 0 or amount != amount.to_integral_value():
        raise ValueError("subsidy return amount must be positive whole NTD")
    return ClientSubsidyReturnPlan(
        f"client-subsidy-return:{source_facts.case_no}:terminal",
        MoneyNTD(int(amount)),
        subsidy_advance_due_date(max(service_dates)),
    )


def _scheduling_service_dates(scheduling):
    assignment_dates = tuple(
        service_date
        for assignment in scheduling.assignments
        for service_date in assignment.service_dates
    )
    if len(assignment_dates) != len(set(assignment_dates)):
        raise ValueError("official client service days must be unique")
    return tuple(sorted(assignment_dates))


def _cancellation_source_facts(source_facts, service_dates):
    payment_terms = replace(
        source_facts.payment_terms,
        deposit_service_days=min(
            source_facts.payment_terms.deposit_service_days,
            len(service_dates),
        ),
    )
    return replace(
        source_facts,
        payment_terms=payment_terms,
        double_pay_dates=tuple(
            value
            for value in source_facts.double_pay_dates
            if value in service_dates
        ),
    )


def _materialize_terms_facts(source_facts, order_terms, scheduling):
    if source_facts.case_no != scheduling.case_no:
        raise ValueError("Client Finance and Scheduling case numbers must match")
    service_dates = _scheduling_service_dates(scheduling)
    overrides = {
        day: Decimal(hours)
        for assignment in scheduling.assignments
        for day, hours in assignment.service_hours_overrides
    }
    return _terms_facts_from_service_dates(source_facts, order_terms, service_dates, overrides=overrides)


def financial_slice_charge_days(slices: tuple[FinancialServiceSlice, ...]) -> tuple[ClientChargeDay, ...]:
    """Use each original financial date once; holiday premiums retain slice offsets."""
    source_days = validate_financial_service_slices(slices)
    return tuple(ClientChargeDay(
        day, False,
        holiday_hours=sum((part.hours for part in parts if part.double_pay), Decimal(0)),
        holiday_hour_segments=tuple((part.offset, part.hours) for part in parts if part.double_pay),
        service_hours=parts[0].source_day_hours,
    ) for day, parts in source_days.items())


def _terms_facts_from_service_dates(source_facts, order_terms, service_dates, *, overrides=None):
    if source_facts.financial_service_slices:
        if not source_facts.ordered_pricing_plans:
            raise ValueError("pricing_financial_slice_ordered_plans_required")
        charge_days = financial_slice_charge_days(source_facts.financial_service_slices)
    else:
        charge_days = tuple(replace(day, is_double_pay=day.service_date in source_facts.double_pay_dates,
                                    service_hours=(overrides or {}).get(day.service_date))
                            for day in _charge_days(service_dates))
    client_service_charge_waived = False
    if source_facts.identity_status is not None and source_facts.pricing is None:
        coverage = derive_subsidy_coverage(
            source_facts.identity_status,
            sum((day.hours(order_terms.service_hours_per_day) for day in charge_days), Decimal(0))
            if overrides else Decimal(str(order_terms.service_days)) * Decimal(str(order_terms.service_hours_per_day)),
            Decimal(order_terms.floor_fee.amount),
        )
        client_service_charge_waived = coverage.is_full_subsidy_order
    return ClientFinanceTermsFacts(
        source_facts.case_no,
        source_facts.account_version,
        order_terms.service_hours_per_day,
        order_terms.floor_fee,
        charge_days,
        source_facts.payment_terms,
        source_facts.existing_obligations,
        source_facts.open_nonstage_obligation_count,
        client_service_charge_waived,
        source_facts.identity_status,
        source_facts.pricing,
        source_facts.existing_subsidy_return_count,
        full_subsidy_client_cash=source_facts.full_subsidy_client_cash,
        actual_end_date=source_facts.actual_end_date,
        ordered_pricing_plans=source_facts.ordered_pricing_plans,
        confirmed_plan_shortening=source_facts.confirmed_plan_shortening,
        allocate_by_hours=source_facts.allocate_by_hours,
    )


def _charge_days(service_dates):
    if service_dates != tuple(sorted(set(service_dates))):
        raise ValueError("official client service days must be sorted and unique")
    return tuple(
        ClientChargeDay(value, False)
        for value in service_dates
    )


def confirmed_zero_payment_stages(
    facts: ClientFinanceTermsFacts, *, require_correction: bool = False,
) -> frozenset[PaymentStage]:
    """Prove zero stages without treating a pending refund as paid cash."""
    if facts.payment_terms.deposit_service_days and not facts.charge_days:
        return frozenset()
    stages = {plan.payment_stage: plan.amount for plan in _build_stage_plans(facts)}
    if not require_correction and all(
        stages[item.payment_stage] == item.contracted_amount for item in facts.existing_obligations
    ):
        return frozenset(stage for stage, amount in stages.items() if amount.is_zero)

    correction = facts.formal_correction_net
    if correction is None or correction.is_zero:
        return frozenset()
    effective = {item.payment_stage: item for item in facts.existing_obligations if not item.is_cancelled}
    positive = {stage for stage, item in effective.items() if not item.contracted_amount.is_zero}
    if any(not amount.is_zero and stage not in positive for stage, amount in stages.items()):
        return frozenset()
    # Only exact, fully settled source history can explain a frozen mismatch.
    if any(
        stages[stage] != item.contracted_amount
        and (not item.formal_history_exists or item.net_settled_amount != item.contracted_amount)
        for stage, item in effective.items()
    ):
        return frozenset()
    original_total = sum(item.contracted_amount.amount for item in effective.values())
    if original_total + correction.amount != sum(amount.amount for amount in stages.values()):
        return frozenset()
    return frozenset(stage for stage, amount in stages.items() if amount.is_zero and stage not in positive)


def _build_stage_plans(
    facts: ClientFinanceTermsFacts,
) -> tuple[ClientStagePlan, ...]:
    full_subsidy = _full_subsidy(facts)
    charges = _daily_charges(facts)
    deposit_days, first_days, second_days = _split_charge_days(facts, charges)
    return (
        _stage_plan(facts, PaymentStage.DEPOSIT, deposit_days, facts.floor_fee, charges, full_subsidy),
        _stage_plan(facts, PaymentStage.FIRST, first_days, MoneyNTD(0), charges, full_subsidy),
        _stage_plan(facts, PaymentStage.SECOND, second_days, MoneyNTD(0), charges, full_subsidy),
    )


def _required_deposit_stage(
    stage_plans: tuple[ClientStagePlan, ...],
) -> ClientStagePlan:
    return next(
        item for item in stage_plans if item.payment_stage is PaymentStage.DEPOSIT
    )


def _required_deposit_action(
    actions: tuple[ClientObligationAction, ...],
) -> ClientObligationAction:
    return next(
        item for item in actions if item.payment_stage is PaymentStage.DEPOSIT
    )


def _validate_precontract_deposit_action(action: ClientObligationAction) -> None:
    allowed = {
        ClientObligationActionKind.CREATE_STAGE,
        ClientObligationActionKind.UNCHANGED,
    }
    if action.action not in allowed:
        raise ValueError("precontract_deposit_obligation_conflict")


def _split_charge_days(facts, charges: dict[date, MoneyNTD]):
    deposit_count = facts.payment_terms.deposit_service_days
    if deposit_count and not facts.charge_days:
        raise ValueError("deposit service days exceed official service days")
    # The policy selects the first N actual dates; shortening service does not
    # create extra charge dates or rewrite the original payment terms.
    deposit_count = min(deposit_count, len(facts.charge_days))
    charge_days = facts.charge_days
    uses_payable_days = (
        deposit_count == 0
        and normalize_subsidy_policy_identity(facts.identity_status or "") == "補助市民"
    ) or (facts.pricing is not None and facts.pricing.deposit_service_days is not None)
    if uses_payable_days:
        charge_days = tuple(day for day in charge_days if not charges[day.service_date].is_zero)
    if not facts.ordered_pricing_plans and any(day.service_hours is not None for day in facts.charge_days):
        # Date adjustments can split one contracted service day across multiple
        # calendar dates. Keep the original stage capacity in service hours.
        agreed_daily_hours = Decimal(str(facts.service_hours_per_day))
        deposit_limit = deposit_count * agreed_daily_hours
        first_limit = deposit_limit + _FIRST_PAYMENT_MAXIMUM_DAYS * agreed_daily_hours
        stages: tuple[list[ClientChargeDay], list[ClientChargeDay], list[ClientChargeDay]] = ([], [], [])
        consumed = Decimal(0)
        for day in charge_days:
            stage = 0 if consumed < deposit_limit else 1 if consumed < first_limit else 2
            stages[stage].append(day)
            consumed += day.hours(agreed_daily_hours)
        return tuple(stages[0]), tuple(stages[1]), tuple(stages[2])
    first_end = deposit_count + _FIRST_PAYMENT_MAXIMUM_DAYS
    return (
        charge_days[:deposit_count],
        charge_days[deposit_count:first_end],
        charge_days[first_end:],
    )


def _stage_plan(facts, payment_stage, charge_days, floor_fee, charges: dict[date, MoneyNTD], full_subsidy: bool):
    amount = MoneyNTD(0)
    if not full_subsidy:
        amount = MoneyNTD(sum(charges[item.service_date].amount for item in charge_days)) + floor_fee
    due_date = _stage_due_date(facts.payment_terms, payment_stage, amount)
    if full_subsidy:
        prior = next((item for item in facts.existing_obligations if item.payment_stage is payment_stage), None)
        if prior is not None and prior.due_date is not None:
            due_date = prior.due_date
    return ClientStagePlan(
        payment_stage,
        tuple(item.service_date for item in charge_days),
        amount,
        due_date,
    )


def _full_subsidy(facts: ClientFinanceTermsFacts) -> bool:
    if facts.pricing is None:
        if facts.client_service_charge_waived and facts.identity_status is not None and facts.charge_days:
            # An aggregate waiver from a legacy reader cannot waive actual excess
            # daily hours. Keep the fallback only when the daily facts are absent.
            coverage = derive_subsidy_coverage(
                facts.identity_status, facts.total_charge_hours, Decimal(facts.floor_fee.amount),
                daily_hours_sequence=tuple(hours for hours, _ in facts.charge_volume.days),
            )
            return coverage.is_full_subsidy_order
        return facts.client_service_charge_waived
    if facts.ordered_pricing_plans:
        rows = facts.ordered_allocations
        return facts.pricing.is_full_subsidy(facts.total_charge_hours, floor_fee=facts.floor_fee.amount,
            customer_self_pay_ntd=int(any(row.excess_hours > 0 for row in rows))) is True
    return facts.pricing.is_full_subsidy_for_schedule(facts.charge_volume, floor_fee=facts.floor_fee.amount) is True


def _holiday_funding_pending(facts: ClientFinanceTermsFacts) -> bool:
    if facts.pricing is not None:
        return _full_subsidy(facts)
    # No immutable case binding means the effective subsidy limit is unknown.
    return normalize_subsidy_policy_identity(facts.identity_status or "") in {"補助市民", "原住民"}


def _daily_charges(facts: ClientFinanceTermsFacts) -> dict[date, MoneyNTD]:
    charges: dict[date, MoneyNTD] = {}
    consumed = Decimal(0)
    pricing = facts.pricing
    identity = normalize_subsidy_policy_identity(facts.identity_status or "")
    unbound_social = pricing is None and identity == "補助市民"
    unbound_allocation = (
        allocate_subsidy_hours(
            facts.charge_volume, subsidy_limit=default_subsidy_hour_cap(identity),
            daily_subsidy_limit=default_daily_subsidy_hour_cap(identity),
        ) if unbound_social else None
    )
    skip_unbound_holiday_premium = pricing is None and _holiday_funding_pending(facts)
    allocated = facts.ordered_allocations
    for index, day in enumerate(facts.charge_days):
        row = allocated[index] if allocated else None
        day_pricing = row.terms if row is not None else pricing
        hours = row.hours if row is not None else day.hours(facts.service_hours_per_day)
        premium = hours if day.is_double_pay else day.holiday_hours
        if day_pricing is not None:
            segments = day.holiday_hour_segments or ((Decimal(0), premium),)
            consumed_before = row.consumed_before if row is not None else consumed
            amount = day_pricing.client_charge(hours, consumed_before) + calculate_holiday_premium(
                day_pricing, ((hours, segments),), consumed=consumed_before,
            )
            if row is None:
                daily_cap = pricing.daily_subsidy_hours if pricing.daily_subsidy_hours is not None else hours
                consumed = min(pricing.subsidy_hours, consumed + min(hours, daily_cap))
        else:
            if skip_unbound_holiday_premium:
                premium = Decimal(0)
            billed = unbound_allocation.segments[index].excess_hours if unbound_allocation is not None else hours
            amount = _whole_ntd((billed + premium) * facts.payment_terms.client_hourly_rate.amount)
        charges[day.service_date] = MoneyNTD(amount)
    return charges


def _whole_ntd(value: Decimal | float | int) -> int:
    if isinstance(value, Decimal):
        if not value.is_finite() or value != value.to_integral_value():
            raise ValueError("half-hour charge must resolve to whole NTD")
        return int(value)
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("half-hour charge must resolve to whole NTD")
    return int(value)


def _stage_due_date(payment_terms, payment_stage, amount):
    if payment_stage is PaymentStage.DEPOSIT:
        return payment_terms.deposit_due_date
    if payment_stage is PaymentStage.FIRST:
        return payment_terms.first_payment_due_date
    if amount.amount == 0:
        return None
    return payment_terms.first_payment_due_date + timedelta(days=15)


def _build_stage_action(
    case_no: str, change_identity: str, stage_plan: ClientStagePlan,
    existing: ExistingClientStageObligation | None,
    *, refund_due: date | None = None,
) -> ClientObligationAction:
    if existing is None:
        return _new_stage_action(case_no, stage_plan)
    if existing.manual_amount is not None:
        return ClientObligationAction(
            ClientObligationActionKind.UNCHANGED, stage_plan.payment_stage, existing.obligation_identity,
            existing.manual_amount, existing.manual_amount, MoneyNTD(0), existing.due_date,
            stage_plan.due_date or existing.due_date, None, ClientFinanceDirection.NO_FINANCE_CHANGE, 0,
        )
    if not existing.formal_history_exists:
        return _open_stage_action(stage_plan, existing)
    received = existing.net_receipt_amount
    if existing.net_settled_amount.amount < existing.contracted_amount.amount:
        if received is not None and received.amount > stage_plan.amount.amount:
            return _settled_stage_action(change_identity, stage_plan, existing, received, refund_due=refund_due)
        return _open_stage_action(stage_plan, existing)
    before_amount = existing.automatic_amount or existing.net_settled_amount
    if received is not None:
        noncash = max(0, existing.net_settled_amount.amount - received.amount)
        change = (client_stage_balance(stage_plan.amount.amount, received.amount, noncash)
                  - client_stage_balance(before_amount.amount, received.amount, noncash))
        before_amount = stage_plan.amount - MoneyNTD(change)
    return _settled_stage_action(change_identity, stage_plan, existing, before_amount, refund_due=refund_due)


def _new_stage_action(case_no, stage_plan):
    action = (
        ClientObligationActionKind.UNCHANGED
        if stage_plan.amount.is_zero
        else ClientObligationActionKind.CREATE_STAGE
    )
    return ClientObligationAction(
        action,
        stage_plan.payment_stage,
        _base_obligation_identity(case_no, stage_plan.payment_stage),
        MoneyNTD(0),
        stage_plan.amount,
        stage_plan.amount,
        None,
        stage_plan.due_date,
        None,
        *_expected_direction(action, MoneyNTD(0), stage_plan.amount),
    )


def _open_stage_action(stage_plan, existing):
    action = _open_action_kind(stage_plan, existing)
    return ClientObligationAction(
        action,
        stage_plan.payment_stage,
        existing.obligation_identity,
        existing.contracted_amount,
        stage_plan.amount,
        abs_money(stage_plan.amount - existing.contracted_amount),
        existing.due_date,
        stage_plan.due_date,
        None,
        *_expected_direction(action, existing.contracted_amount, stage_plan.amount),
    )


def _open_action_kind(
    stage_plan: ClientStagePlan, existing: ExistingClientStageObligation,
) -> ClientObligationActionKind:
    if _stage_is_unchanged(stage_plan, existing):
        return ClientObligationActionKind.UNCHANGED
    if stage_plan.amount.is_zero:
        if existing.contracted_amount.is_zero:
            return ClientObligationActionKind.UNCHANGED
        return ClientObligationActionKind.CANCEL_OPEN
    return ClientObligationActionKind.REPLACE_OPEN


def _settled_stage_action(
    change_identity: str, stage_plan: ClientStagePlan, existing: ExistingClientStageObligation,
    before_amount: MoneyNTD,
    *, refund_due: date | None,
) -> ClientObligationAction:
    difference = stage_plan.amount - before_amount
    action = _settled_action_kind(difference)
    return ClientObligationAction(
        action,
        stage_plan.payment_stage,
        _difference_identity(change_identity, stage_plan.payment_stage, action),
        before_amount,
        stage_plan.amount,
        abs_money(difference),
        None,
        refund_due if action is ClientObligationActionKind.CREATE_REFUND else stage_plan.due_date,
        existing.obligation_identity,
        *_expected_direction(action, before_amount, stage_plan.amount),
    )


def _settled_action_kind(difference):
    if difference.is_zero:
        return ClientObligationActionKind.UNCHANGED
    if difference.amount > 0:
        return ClientObligationActionKind.CREATE_ADJUSTMENT
    return ClientObligationActionKind.CREATE_REFUND


def _expected_direction(
    action: ClientObligationActionKind,
    before_amount: MoneyNTD,
    after_amount: MoneyNTD,
    payment_stage: PaymentStage | None = None,
) -> tuple[ClientFinanceDirection, int]:
    """Return the canonical public direction for the cancellation action.

    The action kind explains the ledger operation; this mapping is the sole
    authority for the customer-facing cash impact and is fingerprinted below.
    """

    if action is ClientObligationActionKind.CREATE_STAGE:
        if after_amount.amount <= 0:
            raise ValueError("client_finance_direction_mapping_invalid")
        return ClientFinanceDirection.ADDITIONAL_CHARGE_DUE, after_amount.amount
    if action is ClientObligationActionKind.REPLACE_OPEN:
        difference = after_amount.amount - before_amount.amount
        # An open obligation can be replaced solely to update its due date.
        # That preserves the obligation amount and must not create a customer
        # receivable or refund impact.
        if difference <= 0:
            return ClientFinanceDirection.NO_FINANCE_CHANGE, 0
        direction = (
            ClientFinanceDirection.REFUND_DUE
            if payment_stage is PaymentStage.REFUND else ClientFinanceDirection.ADDITIONAL_CHARGE_DUE
        )
        return direction, difference
    if action is ClientObligationActionKind.CANCEL_OPEN:
        if after_amount.amount != 0 or before_amount.amount <= 0:
            raise ValueError("client_finance_direction_mapping_invalid")
        return ClientFinanceDirection.NO_FINANCE_CHANGE, 0
    if action is ClientObligationActionKind.CREATE_ADJUSTMENT:
        difference = after_amount.amount - before_amount.amount
        if difference <= 0:
            raise ValueError("client_finance_direction_mapping_invalid")
        return ClientFinanceDirection.ADDITIONAL_CHARGE_DUE, difference
    if action is ClientObligationActionKind.CREATE_REFUND:
        difference = before_amount.amount - after_amount.amount
        if difference <= 0:
            raise ValueError("client_finance_direction_mapping_invalid")
        return ClientFinanceDirection.REFUND_DUE, difference
    if action is ClientObligationActionKind.UNCHANGED:
        if before_amount != after_amount:
            raise ValueError("client_finance_direction_mapping_invalid")
        return ClientFinanceDirection.NO_FINANCE_CHANGE, 0
    raise ValueError("client_finance_direction_mapping_invalid")


def _candidate(facts, stage_plans, actions):
    settlement = _settlement_projection(facts, stage_plans, actions)
    payload = {
        "case_no": facts.case_no,
        "account_version": facts.account_version,
        "stage_plans": tuple(_stage_payload(item) for item in stage_plans),
        "actions": tuple(_action_payload(item) for item in actions),
        "settlement_fingerprint": settlement.fingerprint.value,
    }
    second = next(stage for stage in stage_plans if stage.payment_stage is PaymentStage.SECOND)
    payment_terms = replace(facts.payment_terms, second_payment_due_date=second.due_date)
    payload["payment_terms"] = _payment_terms_payload(payment_terms)
    subsidy_return = automatic_subsidy_return_plan(facts, identity_status=facts.identity_status,
        completed_on=max((day.service_date for day in facts.charge_days), default=None), existing_return_count=0)
    if subsidy_return is not None:
        payload['subsidy_return'] = {'amount_ntd': subsidy_return.amount.amount, 'due_date': subsidy_return.due_date.isoformat()}
    return ClientFinanceTermsCandidate(
        facts.case_no,
        facts.account_version,
        facts.account_version + 1,
        stage_plans,
        actions,
        settlement,
        (),
        fingerprint_payload(payload),
        payment_terms=payment_terms,
        subsidy_return_plan=subsidy_return,
    )


def _settlement_projection(facts, stage_plans, actions):
    existing = {
        item.payment_stage: item for item in facts.existing_obligations
    }
    settled_by_stage = {
        item.payment_stage: _stage_settled(item, existing.get(item.payment_stage))
        for item in stage_plans
    }
    all_settled = (
        all(settled_by_stage.values())
        and facts.open_nonstage_obligation_count == 0
        and not _creates_open_difference(actions)
    )
    payload = {
        "deposit_settled": settled_by_stage[PaymentStage.DEPOSIT],
        "all_formal_obligations_settled": all_settled,
    }
    return ClientSettlementProjection(
        payload["deposit_settled"],
        all_settled,
        fingerprint_payload(payload),
    )


def _stage_settled(stage_plan, existing):
    expected = existing.manual_amount if existing and existing.manual_amount is not None else stage_plan.amount
    if expected.is_zero:
        return True
    if existing is None or not existing.formal_history_exists:
        return False
    return existing.net_settled_amount.amount >= expected.amount


def _creates_open_difference(actions):
    open_actions = {
        ClientObligationActionKind.CREATE_STAGE,
        ClientObligationActionKind.REPLACE_OPEN,
        ClientObligationActionKind.CREATE_ADJUSTMENT,
        ClientObligationActionKind.CREATE_REFUND,
    }
    return any(
        item.action in open_actions and not item.obligation_amount.is_zero
        for item in actions
    )


def _stage_payload(stage_plan):
    return {
        "stage": stage_plan.payment_stage.value,
        "service_dates": tuple(
            value.isoformat() for value in stage_plan.service_dates
        ),
        "amount_ntd": stage_plan.amount.amount,
        "due_date": _date_text(stage_plan.due_date),
    }


def _action_payload(action):
    return {
        "action": action.action.value,
        "stage": action.payment_stage.value,
        "obligation_identity": action.obligation_identity,
        "before_amount_ntd": action.before_amount.amount,
        "after_amount_ntd": action.after_amount.amount,
        "obligation_amount_ntd": action.obligation_amount.amount,
        "before_due_date": _date_text(action.before_due_date),
        "after_due_date": _date_text(action.after_due_date),
        "source_obligation_identity": action.source_obligation_identity,
        "direction": action.direction.value,
        "direction_amount_ntd": action.direction_amount_ntd,
    }


def _validate_charge_days(charge_days):
    if not isinstance(charge_days, tuple):
        raise TypeError("client charge days must be a tuple")
    ordered_dates = tuple(item.service_date for item in charge_days)
    if ordered_dates != tuple(sorted(set(ordered_dates))):
        raise ValueError("client charge days must be sorted and unique")


def _validate_dates(values, field_name):
    if not isinstance(values, tuple):
        raise TypeError(f"{field_name} must be a tuple")
    if any(not isinstance(value, date) for value in values):
        raise TypeError(f"{field_name} contains an invalid date")
    if values != tuple(sorted(set(values))):
        raise ValueError(f"{field_name} must be sorted and unique")


def _validate_existing_stages(existing_obligations):
    stages = tuple(item.payment_stage for item in existing_obligations)
    allowed = {PaymentStage.DEPOSIT, PaymentStage.FIRST, PaymentStage.SECOND}
    if any(stage not in allowed for stage in stages):
        raise ValueError("invalid client stage obligation")
    if len(stages) != len(set(stages)):
        raise ValueError("duplicate client stage obligation")


def _validate_exact_history(existing):
    if existing.net_settled_amount.amount > existing.contracted_amount.amount:
        raise ValueError("formal client obligation history exceeds expected amount")


def _stage_is_unchanged(stage_plan, existing):
    return (
        stage_plan.amount == existing.contracted_amount
        and stage_plan.due_date == existing.due_date
    )


def _base_obligation_identity(case_no, payment_stage):
    return f"client-obligation:{case_no}:{payment_stage.value}"


def _difference_identity(change_identity, payment_stage, action):
    return f"client-{action.value}:{change_identity}:{payment_stage.value}"


def abs_money(value: MoneyNTD) -> MoneyNTD:
    return MoneyNTD(abs(value.amount))


def _date_text(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _require_date(value, field_name):
    if not isinstance(value, date):
        raise TypeError(f"{field_name} must be a date")


def _require_positive_money(value, field_name):
    if not isinstance(value, MoneyNTD) or value.amount <= 0:
        raise ValueError(f"{field_name} must be positive MoneyNTD")


def _require_nonnegative_money(value, field_name):
    if not isinstance(value, MoneyNTD) or value.amount < 0:
        raise ValueError(f"{field_name} must be nonnegative MoneyNTD")


def _validate_identity(value, field_name):
    require_canonical_text(value, field_name, _IDENTITY_MAXIMUM_LENGTH)
