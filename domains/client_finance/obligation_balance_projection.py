"""Project customer obligation balances from verified, case-scoped facts."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from domains.client_finance.difference_resolution import client_stage_balance
from shared_kernel.money import MoneyNTD


@dataclass(frozen=True, slots=True)
class ObligationBalanceFacts:
    case_no: str
    identity: str
    billing_basis: Literal["gross", "net"] | None
    nominal: MoneyNTD
    cash_received: MoneyNTD
    manual_relief: MoneyNTD


@dataclass(frozen=True, slots=True)
class VerifiedCoverageReceipt:
    case_no: str
    receipt_id: int
    payout_allocation_id: int
    targets: tuple[tuple[str, MoneyNTD], ...]
    original_receipt_id: int | None = None
    government_receipt_id: int | None = None


@dataclass(frozen=True, slots=True)
class ObligationBalance:
    facts: ObligationBalanceFacts
    subsidy_coverage: MoneyNTD
    due: MoneyNTD

    @property
    def settled(self) -> bool:
        return self.due.is_zero


class ReconciliationReason(StrEnum):
    INVALID_OBLIGATION_FACTS = "invalid_obligation_facts"
    INVALID_COVERAGE_LINEAGE = "invalid_coverage_lineage"
    TARGET_NOT_FOUND = "target_not_found"
    GROSS_BASIS_NOT_VERIFIED = "gross_basis_not_verified"
    COVERAGE_EXCEEDS_AVAILABLE = "coverage_exceeds_available"


@dataclass(frozen=True, slots=True)
class BalanceReconciliationNeeded:
    reason: ReconciliationReason
    obligation_identity: str | None = None
    subsidy_coverage: MoneyNTD | None = None


def project_obligation_balances(
    case_no: str,
    obligations: tuple[ObligationBalanceFacts, ...],
    receipts: tuple[VerifiedCoverageReceipt, ...],
) -> tuple[ObligationBalance, ...] | BalanceReconciliationNeeded:
    """Use a coherent snapshot of formal facts. This fold never plans cash refunds."""
    by_identity: dict[str, ObligationBalanceFacts] = {}
    for obligation in obligations:
        if (
            obligation.case_no != case_no or not obligation.identity
            or obligation.identity in by_identity
            or min(obligation.nominal.amount, obligation.cash_received.amount,
                   obligation.manual_relief.amount) < 0
        ):
            return BalanceReconciliationNeeded(
                ReconciliationReason.INVALID_OBLIGATION_FACTS, obligation.identity,
            )
        by_identity[obligation.identity] = obligation

    originals: dict[int, VerifiedCoverageReceipt] = {}
    reversals: dict[int, VerifiedCoverageReceipt] = {}
    seen_ids: set[int] = set()
    invalid_lineage = BalanceReconciliationNeeded(ReconciliationReason.INVALID_COVERAGE_LINEAGE)
    for receipt in receipts:
        if (
            receipt.case_no != case_no or receipt.receipt_id in seen_ids
            or min(receipt.receipt_id, receipt.payout_allocation_id) <= 0
            or (receipt.government_receipt_id is not None and receipt.government_receipt_id <= 0)
            or not receipt.targets
            or any(not identity or amount.amount <= 0 for identity, amount in receipt.targets)
            or len(dict(receipt.targets)) != len(receipt.targets)
        ):
            return invalid_lineage
        seen_ids.add(receipt.receipt_id)
        by_allocation = originals if receipt.original_receipt_id is None else reversals
        if receipt.payout_allocation_id in by_allocation:
            return invalid_lineage
        by_allocation[receipt.payout_allocation_id] = receipt

    for allocation_id, reversal in reversals.items():
        original = originals.get(allocation_id)
        if (
            original is None or original.receipt_id != reversal.original_receipt_id
            or original.government_receipt_id != reversal.government_receipt_id
            or dict(original.targets) != dict(reversal.targets)
        ):
            return invalid_lineage

    active: dict[str, int] = {}
    for allocation_id, receipt in originals.items():
        if allocation_id in reversals:
            continue
        for identity, amount in receipt.targets:
            if identity not in by_identity:
                return BalanceReconciliationNeeded(ReconciliationReason.TARGET_NOT_FOUND, identity)
            active[identity] = active.get(identity, 0) + amount.amount

    balances: list[ObligationBalance] = []
    for obligation in obligations:
        coverage = MoneyNTD(active.get(obligation.identity, 0))
        available_for_coverage = client_stage_balance(
            obligation.nominal.amount, obligation.cash_received.amount, obligation.manual_relief.amount,
        )
        if not coverage.is_zero:
            if obligation.billing_basis != "gross":
                return BalanceReconciliationNeeded(
                    ReconciliationReason.GROSS_BASIS_NOT_VERIFIED, obligation.identity, coverage,
                )
            if coverage.amount > available_for_coverage:
                return BalanceReconciliationNeeded(
                    ReconciliationReason.COVERAGE_EXCEEDS_AVAILABLE, obligation.identity, coverage,
                )
        projected = client_stage_balance(
            obligation.nominal.amount,
            obligation.cash_received.amount,
            obligation.manual_relief.amount + coverage.amount,
        )
        balances.append(ObligationBalance(
            obligation, coverage, MoneyNTD(max(0, projected)),
        ))
    return tuple(balances)


@dataclass(frozen=True, slots=True)
class CustomerCollectionStage:
    identity: str
    stage: str
    nominal_ntd: int
    remaining_ntd: int
    formally_covered_ntd: int


@dataclass(frozen=True, slots=True)
class CustomerCollectionAmount:
    identity: str
    expected_ntd: int
    remaining_ntd: int


def project_customer_subsidy_collection(
    stages: tuple[CustomerCollectionStage, ...], *,
    case_total_ntd: int, subsidy_ntd: int, cap_at_current_net_payable: bool = False,
) -> tuple[CustomerCollectionAmount, ...]:
    """Project who owes the open stage balances; never alter cash or formal receipts.

    Limit expected relief to the subsidy not yet formally applied and to the
    part of the obligation schedule still above the customer's net liability.
    The latter avoids deducting again when legacy obligations were opened net.
    With a confirmed direct arrangement and a verified current principal,
    exclude stale principal above the current total from collection as well.
    """
    priority = {"deposit": 0, "first": 1, "second": 2}
    if (
        not 0 < subsidy_ntd <= case_total_ntd
        or len({row.identity for row in stages}) != len(stages)
        or len({row.stage for row in stages}) != len(stages)
        or any(
            row.stage not in priority or min(row.nominal_ntd, row.remaining_ntd, row.formally_covered_ntd) < 0
            or row.remaining_ntd + row.formally_covered_ntd > row.nominal_ntd
            for row in stages
        )
    ):
        return ()
    formal = sum(row.formally_covered_ntd for row in stages)
    if formal > subsidy_ntd:
        return ()
    excess = sum(row.nominal_ntd for row in stages) - (case_total_ntd - subsidy_ntd) - formal
    budget = max(0, excess)
    if not cap_at_current_net_payable:
        budget = min(subsidy_ntd - formal, budget)
    by_identity = {}
    for row in sorted(stages, key=lambda row: priority[row.stage], reverse=True):
        projected = min(budget, row.remaining_ntd)
        budget -= projected
        by_identity[row.identity] = CustomerCollectionAmount(
            row.identity, row.nominal_ntd - row.formally_covered_ntd - projected, row.remaining_ntd - projected,
        )
    return tuple(by_identity[row.identity] for row in stages)


def effective_obligation_nominal_ntd(
    *, remaining_ntd: int, allocated_cash_ntd: int, noncash_ntd: int,
    last_event_amount_ntd: int, settled: bool,
) -> int:
    """Reconstruct nominal principal without counting unallocated cash or subsidy twice."""
    nominal = remaining_ntd + allocated_cash_ntd + noncash_ntd
    return max(nominal, last_event_amount_ntd) if settled else nominal
