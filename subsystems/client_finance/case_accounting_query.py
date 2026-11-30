"""Bounded Client Finance accounting facts for the finance workspace."""
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from datetime import date

from domains.client_finance.obligation_planning import ClientFinanceTermsFacts, confirmed_zero_payment_stages
from domains.client_finance.reconciliation import PaymentStage
from domains.client_finance.subsidy_coverage import is_full_subsidy_case


@dataclass(frozen=True)
class ClientCaseFunding:
    case_no: str
    identity_status: str
    service_hours: Decimal
    subsidy_limit: Decimal
    total_ntd: int
    has_subsidy_return: bool = False

    @property
    def full_subsidy(self) -> bool:
        return is_full_subsidy_case(self.identity_status, self.service_hours, self.subsidy_limit) is True


@dataclass(frozen=True)
class ClientCasePaymentTerms:
    funding: ClientCaseFunding | None = None
    zero_stages: frozenset[PaymentStage] = frozenset()
    historical_stages: bool = False
    service_end_date: date | None = None
    full_subsidy_eligibility: bool | None = None
    pending_reasons: tuple[str, ...] = ()
    stale_payment_evidence_identities: tuple[str, ...] = ()
    pending_bank_row_identities: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClientZeroPaymentStageSource:
    """Complete owner calculation facts, distinct from scalar recorded terms.

    The reader must verify account, current terms event, required order fields
    and applicable pricing binding before supplying finance_facts. A batch
    must use the caller's same read snapshot and retain real obligations.
    """

    case_no: str
    status: str
    service_days: int
    finance_facts: ClientFinanceTermsFacts | None


def collection_terms_allow_planned_days(status: str) -> bool:
    return status not in ("訂單完成", "訂單取消", "成立後未服務")


def confirm_normal_zero_payment_stages_batch(
    sources: Sequence[ClientZeroPaymentStageSource],
) -> dict[str, frozenset[PaymentStage] | None]:
    """Prove zero for at most 100 prepared cases without I/O or writes.

    None means outside the normal rule or insufficient facts. An empty set
    means no stage was proved zero, never paid or complete collection sources.
    Dates, funding, historical evidence and source completeness stay with their
    existing owners. This does not load or manufacture calculation facts.
    """
    if len(sources) > 100:
        raise ValueError("zero_payment_stage_batch_too_large")
    result: dict[str, frozenset[PaymentStage] | None] = {}
    for source in sources:
        if source.case_no in result:
            raise ValueError("duplicate_zero_payment_stage_case")
        facts = source.finance_facts
        if facts is not None and facts.case_no != source.case_no:
            raise ValueError("zero_payment_stage_case_mismatch")
        if (source.status.startswith("歷史") or source.status in ("訂單取消", "成立後未服務")
                or facts is None or not facts.charge_days or len(facts.charge_days) != source.service_days):
            result[source.case_no] = None
        else:
            result[source.case_no] = confirmed_zero_payment_stages(facts)
    return result


def resolve_normal_collection_terms(
    source: ClientZeroPaymentStageSource, service_end_date: date | None,
) -> ClientCasePaymentTerms:
    """Project the same prepared current terms for the drawer or the list."""
    from domains.client_finance.pricing_policy import calculate_case_total_amount

    facts = source.finance_facts
    if facts is None or not facts.charge_days:
        return ClientCasePaymentTerms(service_end_date=service_end_date)
    pricing = facts.pricing
    funding = None
    if pricing is not None:
        if facts.identity_status is None:
            raise ValueError("collection_terms_identity_missing")
        hours = Decimal(str(facts.service_hours_per_day))
        funding = ClientCaseFunding(
            facts.case_no, facts.identity_status, hours * len(facts.charge_days),
            pricing.subsidy_hours, calculate_case_total_amount(
                pricing, tuple((hours, False) for _ in facts.charge_days), facts.floor_fee.amount,
            ), facts.existing_subsidy_return_count > 0,
        )

    zero_stages = confirm_normal_zero_payment_stages_batch((source,))[source.case_no]
    return ClientCasePaymentTerms(funding, zero_stages or frozenset(), service_end_date=service_end_date)


@dataclass(frozen=True)
class ClientEffectiveServiceDay:
    schedule_id: int
    service_date: date
    staff_id: int
    assignment_id: int | None
    assignment_verified: bool
    service_hours_override: int | None


@dataclass(frozen=True)
class ClientEffectiveServiceDatesSource:
    """Observed Scheduling facts, not financial charge days or payment terms.

    Complete hours require unique effective days, verified assignments and the
    entire Orders service volume. Date count may change after a 4/8-hour split.
    Commitments, confirmed/planned dates, financial attribution, pricing and
    historical actual-service facts are outside this source.
    """

    case_no: str
    status: str
    identity_status: str | None
    service_days: int | None
    service_hours_per_day: Decimal | None
    scheduling_version: int | None
    generation_counter: int | None
    effective_generation_id: int | None
    generation_number: int | None
    effective_days: tuple[ClientEffectiveServiceDay, ...]
    unknown_reasons: tuple[str, ...]

    @property
    def allow_planned(self) -> bool:
        return not self.status.startswith('歷史') and self.status not in ('訂單完成', '訂單取消', '成立後未服務')

    @property
    def observed_service_hours(self) -> Decimal | None:
        total = Decimal(0)
        for day in self.effective_days:
            hours = (Decimal(day.service_hours_override) if day.service_hours_override is not None
                     else self.service_hours_per_day)
            if hours is None or not hours.is_finite() or hours <= 0:
                return None
            total += hours
        return total

    @property
    def complete_service_hours(self) -> Decimal | None:
        """Only this volume may enter eligibility; missing data is never zero."""
        return self.observed_service_hours if not self.unknown_reasons else None


@dataclass(frozen=True)
class ClientCancellationAccounting:
    processed_on: date
    service_due_ntd: int
    fee_ntd: int
    net_received_ntd: int
    fee_received_ntd: int
    refund_due_ntd: int
    additional_charge_due_ntd: int
    obligation_identity: str | None
    bank_refunded_ntd: int | None = None
    transfer_fee_ntd: int | None = None
    service_remaining_ntd: int = 0
    fee_remaining_ntd: int = 0


@dataclass(frozen=True)
class RecordedClientPaymentTerms:
    """Stored PaymentTerms values; presence alone does not prove a zero stage."""

    policy_version: str
    client_hourly_rate_ntd: int
    deposit_service_days: int
    deposit_due_date: date | None
    first_payment_due_date: date | None
    second_payment_due_date: date | None
    current_event_id: int
    current_event_present: bool


@dataclass(frozen=True)
class ClientCollectionTermsSource:
    """Inputs only, distinct from calculated ClientCasePaymentTerms.

    Recorded dates must not replace obligation dates. Normal zero stages still
    need calculable service/pricing facts and agreement with obligations;
    historical funding and payment evidence must use their own owner sources.
    """

    case_no: str
    historical_stages: bool
    service_end_date: date | None
    account_version: int | None
    recorded_terms: RecordedClientPaymentTerms | None


@dataclass(frozen=True)
class ClientAccountingItem:
    identity: str
    direction: str
    label: str
    party: str
    expected_ntd: int
    actual_ntd: int
    has_payment: bool
    version: str
    due_date: str | None
    settled: bool = False
    recognized_ntd: int = 0
    payment_stage: str | None = None
    obligation_type: str | None = None
    source_event_identity: str | None = None
    payment_evidence: str | None = None
    payment_date: str | None = None

    @property
    def remaining_ntd(self):
        return 0 if self.settled else max(0, self.expected_ntd - self.actual_ntd - self.recognized_ntd)

    @property
    def noncash_ntd(self):
        return max(self.recognized_ntd, max(0, self.expected_ntd - self.actual_ntd) if self.settled else 0)


@dataclass(frozen=True)
class ClientAccountingTransaction:
    identity: str
    item_identity: str
    occurred_on: str
    kind: str
    amount_ntd: int
    bank: str | None
    bank_amount_ntd: int | None = None
    transfer_fee_ntd: int | None = None
