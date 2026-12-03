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
    government_receipt_id: int
    targets: tuple[tuple[str, MoneyNTD], ...]
    original_receipt_id: int | None = None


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
            or min(receipt.receipt_id, receipt.payout_allocation_id, receipt.government_receipt_id) <= 0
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
