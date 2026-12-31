"""Bounded Client Finance accounting facts for the finance workspace."""
from dataclasses import dataclass
from decimal import Decimal
from datetime import date

from domains.client_finance.reconciliation import PaymentStage
from domains.client_finance.subsidy_coverage import FullSubsidyClientCash, is_full_subsidy_case


def client_adjustment_label(identity: str) -> str:
    """Name additional receivables consistently in case readback and bank exports."""
    if identity.startswith("client-correction:"):
        return "更正差額"
    if identity.startswith("client-cancellation:"):
        return "取消結算補收"
    return "帳務調整"


@dataclass(frozen=True)
class ClientCaseFunding:
    case_no: str
    identity_status: str | None
    service_hours: Decimal
    subsidy_limit: Decimal
    total_ntd: int
    has_subsidy_return: bool = False
    floor_fee_ntd: int | None = None
    # Ordered plans can include self-pay days even when the aggregate hours
    # fit inside the entitlement. A proved schedule result takes precedence.
    schedule_full_subsidy: bool | None = None

    @property
    def full_subsidy(self) -> bool:
        if self.schedule_full_subsidy is not None:
            return self.schedule_full_subsidy
        return is_full_subsidy_case(
            self.identity_status, self.service_hours, self.subsidy_limit,
            floor_fee=self.floor_fee_ntd,
        ) is True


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
    full_subsidy_client_cash: FullSubsidyClientCash | None = None
    deposit_gate_override_active: bool = False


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

    subsidy_covered_ntd: int = 0

    root_settled_ntd: int = 0

    @property
    def remaining_ntd(self):
        return 0 if self.settled else max(0, self.expected_ntd - self.actual_ntd - self.recognized_ntd - self.root_settled_ntd - self.subsidy_covered_ntd)

    @property
    def noncash_ntd(self):
        return max(self.recognized_ntd, max(0, self.expected_ntd - self.actual_ntd - self.subsidy_covered_ntd) if self.settled else self.root_settled_ntd + self.recognized_ntd)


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
