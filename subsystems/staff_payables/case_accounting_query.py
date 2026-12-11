"""Bounded Staff Payables accounting facts without a month filter."""
from dataclasses import dataclass
from datetime import date
from typing import Literal


@dataclass(frozen=True)
class StaffAccountingAvailability:
    assignment_id: int | None
    staff_id: int | None
    party: str
    obligation_identities: tuple[str, ...]
    status: Literal["formal", "not_established", "needs_review"]
    pending_reasons: tuple[str, ...]
    estimated_self_pay_date: str | None = None
    estimated_subsidy_date: str | None = None
    recorded_due_date: str | None = None
    estimated_amount_ntd: int | None = None
    service_days: int | None = None
    staff_union_no: str | None = None


@dataclass(frozen=True)
class StaffFundingPortion:
    funding_kind: str
    amount_ntd: int
    due_date: date | None
    settled_ntd: int | None
    remaining_ntd: int | None


@dataclass(frozen=True)
class StaffAccountingItem:
    identity: str
    direction: str
    label: str
    party: str
    expected_ntd: int
    actual_ntd: int
    has_payment: bool
    version: str
    due_date: str | None
    summary_included: bool = True
    unallocated_surplus_ntd: int = 0
    settled: bool = False
    recognized_ntd: int = 0
    funding_portions: tuple[StaffFundingPortion, ...] = ()

    root_settled_ntd: int = 0
    service_days: int | None = None
    staff_id: int | None = None
    staff_union_no: str | None = None

    @property
    def remaining_ntd(self):
        return 0 if self.settled else max(0, self.expected_ntd - self.actual_ntd - self.recognized_ntd - self.root_settled_ntd)

    @property
    def noncash_ntd(self):
        return max(self.recognized_ntd,max(0, self.expected_ntd - self.actual_ntd) if self.settled else self.root_settled_ntd + self.recognized_ntd)


@dataclass(frozen=True)
class StaffAccountingTransaction:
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
