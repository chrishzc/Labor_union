"""Repair funding schedules against an already established payable, never cash."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from domains.payroll.installments import (
    PayrollInstallment,
    rebalance_unpaid_installments,
)


@dataclass(frozen=True, slots=True)
class Rebalanced:
    portions: tuple[PayrollInstallment, ...]
    balance: int
    status: Literal["payable", "partially_paid"]


@dataclass(frozen=True, slots=True)
class NeedsOverpaymentOrReview:
    reason_code: str


@dataclass(frozen=True, slots=True)
class NoChange:
    pass


def reconcile_obligation_installments_and_balance(
    effective_total: int,
    existing_portions: tuple[PayrollInstallment, ...],
    *,
    net_paid: int,
    settled_by_kind: Mapping[str, int],
    unconfirmed_payout: bool,
    funding_held: bool,
) -> Rebalanced | NeedsOverpaymentOrReview | NoChange:
    if funding_held:
        return NeedsOverpaymentOrReview("staff_funding_review_required")
    if (unconfirmed_payout or net_paid < 0
            or any(kind not in {"client", "subsidy"} or amount < 0
                   for kind, amount in settled_by_kind.items())
            or sum(settled_by_kind.values()) != net_paid):
        return NeedsOverpaymentOrReview("staff_funding_settlement_unconfirmed")
    if net_paid > 0 and effective_total <= net_paid:
        return NeedsOverpaymentOrReview("staff_settlement_review_required")
    if effective_total <= 0:
        return NoChange() if not existing_portions else NeedsOverpaymentOrReview("staff_payable_amount_invalid")
    portions = existing_portions
    if portions:
        by_kind = {item.funding_kind: item.amount for item in portions}
        if (len(by_kind) != len(portions) or not set(by_kind) <= {"client", "subsidy"}
                or any(amount < 0 for amount in by_kind.values())):
            return NeedsOverpaymentOrReview("staff_subsidy_split_schedule_changed")
        if sum(by_kind.values()) != effective_total:
            if "client" not in by_kind:
                return NeedsOverpaymentOrReview("staff_subsidy_split_schedule_changed")
            try:
                portions = rebalance_unpaid_installments(portions, sum(by_kind.values()), effective_total)
            except ValueError as error:
                return NeedsOverpaymentOrReview(str(error))
        limits = {item.funding_kind: item.amount for item in portions}
        if any(amount > limits.get(kind, 0) for kind, amount in settled_by_kind.items()):
            return NeedsOverpaymentOrReview("staff_funding_overpayment_review_required")
    return Rebalanced(portions, effective_total - net_paid, "partially_paid" if net_paid else "payable")
