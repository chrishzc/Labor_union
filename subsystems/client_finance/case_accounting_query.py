"""Bounded Client Finance accounting facts for the finance workspace."""
from dataclasses import dataclass
from decimal import Decimal
from datetime import date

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
