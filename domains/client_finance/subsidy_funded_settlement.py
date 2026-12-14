"""Plan Client Finance noncash settlement using facts verified by the source owners."""

from dataclasses import dataclass
from enum import Enum
from hashlib import sha256
from typing import Literal


@dataclass(frozen=True, slots=True)
class GovernmentFunding:
    case_no: str
    member_id: str
    amount_ntd: int


@dataclass(frozen=True, slots=True)
class SettledGeneralRefund:
    ledger_entry_id: str
    amount_ntd: int


@dataclass(frozen=True, slots=True)
class CustomerCash:
    case_no: str
    receipt_ids: tuple[str, ...]
    amount_ntd: int
    settled_general_refund: SettledGeneralRefund | None = None


@dataclass(frozen=True, slots=True)
class PayoutAllocation:
    case_no: str
    allocation_id: str
    allocated_ntd: int


@dataclass(frozen=True, slots=True)
class ReceivableCoverageProof:
    case_no: str
    payout_allocation_id: str
    obligation_id: str
    evidence_id: str
    covered_ntd: int
    remaining_ntd: int


@dataclass(frozen=True, slots=True)
class AppliedCoverage:
    case_no: str
    payout_allocation_id: str
    customer_receipt_ids: tuple[str, ...]
    targets: tuple[ReceivableCoverageProof, ...]
    settled_general_refund: SettledGeneralRefund | None = None
    government_member_id: str | None = None

    @property
    def source_key(self) -> str:
        case_key = sha256(self.case_no.encode()).hexdigest()
        allocation_key = sha256(self.payout_allocation_id.encode()).hexdigest()
        return f"subsidy-coverage:v1:{case_key}:{allocation_key}"


class CoverageStatus(str, Enum):
    PENDING = "pending"
    NO_COVERAGE_REQUIRED = "no_coverage_required"
    RETAIN_EXISTING_REFUND = "retain_existing_refund"
    READY = "ready"


@dataclass(frozen=True, slots=True)
class CoveragePlan:
    status: CoverageStatus
    reason: str | None = None
    credits: tuple[AppliedCoverage, ...] = ()


@dataclass(frozen=True, slots=True)
class CoverageFacts:
    case_no: str
    total_ntd: int | None
    subsidy_ntd: int | None
    cash: CustomerCash | None
    government: GovernmentFunding | None
    staff_payouts: tuple[PayoutAllocation, ...] = ()
    customer_refunds: tuple[PayoutAllocation, ...] = ()
    targets: tuple[ReceivableCoverageProof, ...] = ()
    applied: tuple[AppliedCoverage, ...] = ()  # includes compensated originals, never eligible for recredit
    billing_basis: Literal["gross", "net"] | None = None
    conflicting_evidence: bool = False


def _pending(reason: str) -> CoveragePlan:
    return CoveragePlan(CoverageStatus.PENDING, reason)


def plan_subsidy_funded_settlement(facts: CoverageFacts) -> CoveragePlan:
    """A plan never changes the original bill, cash totals, or the bank allocation."""
    total, subsidy, cash, government = facts.total_ntd, facts.subsidy_ntd, facts.cash, facts.government
    if facts.conflicting_evidence or (facts.staff_payouts and facts.customer_refunds):
        return _pending("subsidy_evidence_conflict")
    if total is None or subsidy is None or not 0 < subsidy <= total:
        return _pending("subsidy_amount_unverified")
    if (cash is None or cash.case_no != facts.case_no or cash.amount_ntd <= 0 or not cash.receipt_ids
            or not all(cash.receipt_ids) or len(set(cash.receipt_ids)) != len(cash.receipt_ids)):
        return _pending("customer_cash_unverified")
    if government is not None and (government.case_no != facts.case_no
            or not government.member_id or government.amount_ntd != subsidy):
        return _pending("government_funding_unverified")

    payouts = facts.staff_payouts or facts.customer_refunds
    if not payouts:
        return _pending("subsidy_payout_unverified")
    if any(p.case_no != facts.case_no or not p.allocation_id or p.allocated_ntd <= 0 for p in payouts):
        return _pending("subsidy_payout_unverified")
    payout_ids = {p.allocation_id for p in payouts}
    if len(payout_ids) != len(payouts):
        return _pending("subsidy_evidence_conflict")
    if sum(p.allocated_ntd for p in payouts) != subsidy:
        return _pending("subsidy_payout_amount_mismatch")

    general_refund = cash.settled_general_refund
    if general_refund is not None and (
        not general_refund.ledger_entry_id or general_refund.ledger_entry_id in cash.receipt_ids
        or not 0 < general_refund.amount_ntd < min(subsidy, cash.amount_ntd)
        or facts.billing_basis != "gross" or facts.customer_refunds or len(payouts) != 1
    ):
        return _pending("subsidy_evidence_conflict")
    if facts.customer_refunds:
        return (CoveragePlan(CoverageStatus.RETAIN_EXISTING_REFUND)
                if cash.amount_ntd == total else _pending("subsidy_recipient_mismatch"))
    refunded = general_refund.amount_ntd if general_refund else 0
    if total - (cash.amount_ntd - refunded) != subsidy:
        return _pending("subsidy_recipient_mismatch")
    if facts.billing_basis == "net":
        return CoveragePlan(CoverageStatus.NO_COVERAGE_REQUIRED)
    if facts.billing_basis != "gross":
        return _pending("receivable_basis_unverified")

    if any(a.case_no != facts.case_no or a.payout_allocation_id not in payout_ids
           or (government is not None and a.government_member_id != government.member_id)
           or not set(a.customer_receipt_ids).issubset(cash.receipt_ids)
           or a.settled_general_refund != general_refund for a in facts.applied):
        return _pending("subsidy_evidence_conflict")
    applied_ids = {a.payout_allocation_id for a in facts.applied}
    if len(applied_ids) != len(facts.applied):
        return _pending("subsidy_evidence_conflict")

    targets: dict[str, dict[str, ReceivableCoverageProof]] = {}
    for target in facts.targets:
        if (target.case_no != facts.case_no or target.payout_allocation_id not in payout_ids
                or not target.obligation_id or not target.evidence_id or target.covered_ntd <= 0):
            return _pending("receivable_coverage_unverified")
        if target.payout_allocation_id in applied_ids:
            continue
        if target.remaining_ntd < target.covered_ntd:
            return _pending("receivable_coverage_unverified")
        per_payout = targets.setdefault(target.payout_allocation_id, {})
        if target.obligation_id in per_payout:
            return _pending("receivable_coverage_conflict")
        per_payout[target.obligation_id] = target

    credits: list[AppliedCoverage] = []
    reserved: dict[str, tuple[int, int]] = {}
    for payout in sorted(payouts, key=lambda item: item.allocation_id):
        if payout.allocation_id in applied_ids:
            continue
        per_payout = targets.get(payout.allocation_id, {})
        if not per_payout or sum(t.covered_ntd for t in per_payout.values()) != payout.allocated_ntd - refunded:
            return _pending("receivable_coverage_unverified")
        for target in per_payout.values():
            used, remaining = reserved.get(target.obligation_id, (0, target.remaining_ntd))
            if remaining != target.remaining_ntd or used + target.covered_ntd > remaining:
                return _pending("receivable_coverage_conflict")
            reserved[target.obligation_id] = (used + target.covered_ntd, remaining)
        credits.append(AppliedCoverage(
            facts.case_no, payout.allocation_id,
            tuple(sorted(cash.receipt_ids)), tuple(per_payout[k] for k in sorted(per_payout)), general_refund,
            government_member_id=government.member_id if government is not None else None,
        ))
    return CoveragePlan(CoverageStatus.READY, credits=tuple(credits))


@dataclass(frozen=True, slots=True)
class InvalidatedCoverageSource:
    case_no: str
    kind: Literal["staff_payout", "government_funding", "customer_cash"]
    source_id: str


@dataclass(frozen=True, slots=True)
class CoverageReversal:
    original: AppliedCoverage
    invalidated: InvalidatedCoverageSource

    @property
    def source_key(self) -> str:
        return f"{self.original.source_key}:reverse"


def plan_subsidy_coverage_reversal(
    applied: AppliedCoverage, invalidated: InvalidatedCoverageSource,
) -> CoverageReversal | None:
    """Return the exact original noncash portions for a proven invalidation only."""
    if applied.case_no != invalidated.case_no:
        return None
    matches = (
        (invalidated.kind == "staff_payout" and invalidated.source_id == applied.payout_allocation_id)
        or (invalidated.kind == "government_funding" and invalidated.source_id == applied.government_member_id)
        or (invalidated.kind == "customer_cash" and invalidated.source_id in applied.customer_receipt_ids)
    )
    return CoverageReversal(applied, invalidated) if matches else None
