"""Funding portions are schedules of one entitlement, not additional salary."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from collections.abc import Mapping

from domains.payroll.calculation import AssignmentPayrollCandidate
from domains.payroll.tiered_rates import funding_due_date


@dataclass(frozen=True, slots=True)
class PayrollInstallment:
    funding_kind: str
    amount: int
    due_date: date | None


@dataclass(frozen=True)
class ObsoleteSubsidyPortion:
    identity: str
    amount_ntd: int
    due_date: date | None


def defer_unestablished_full_subsidy_funding(full_subsidy: bool, established_subsidy_amounts) -> bool:
    """Keep full-subsidy entitlement unsplit until its funding arrangement is established."""
    return full_subsidy is True and not any(amount > 0 for amount in established_subsidy_amounts)


def unpaid_client_installment_amount(new_total: int, fixed_subsidy: int) -> int:
    if new_total < fixed_subsidy:
        raise ValueError("payroll_installment_amount_below_subsidy")
    return new_total - fixed_subsidy


def rebalance_unpaid_installments(
    portions: tuple[PayrollInstallment, ...], old_total: int, new_total: int,
) -> tuple[PayrollInstallment, ...]:
    """Keep existing funding and dates; reprice only the unpaid self-pay portion."""
    by_kind = {portion.funding_kind: portion for portion in portions}
    if len(by_kind) != len(portions) or set(by_kind) not in ({"client"}, {"client", "subsidy"}):
        raise ValueError("staff_subsidy_split_schedule_changed")
    if sum(portion.amount for portion in portions) != old_total:
        raise ValueError("staff_subsidy_split_schedule_changed")
    fixed_subsidy = by_kind["subsidy"].amount if "subsidy" in by_kind else 0
    client_amount = unpaid_client_installment_amount(new_total, fixed_subsidy)
    return tuple(PayrollInstallment(
        portion.funding_kind, client_amount if portion.funding_kind == "client" else portion.amount,
        portion.due_date,
    ) for portion in portions)



def early_end_unverified_subsidy_shortfall(new_total: int, established_subsidy: int) -> int:
    """A historical split is not evidence for a lower new subsidy entitlement."""
    if any(type(value) is not int or value < 0 for value in (new_total, established_subsidy)):
        raise ValueError("staff_subsidy_split_amount_conflict")
    return min(0, new_total - established_subsidy)


def rebalance_early_end_unpaid_installments(
    portions: tuple[PayrollInstallment, ...], old_total: int, new_total: int,
) -> tuple[PayrollInstallment, ...]:
    """Keep known funding only when it still fits. Reallocation requires a verified basis."""
    subsidy = sum(part.amount for part in portions if part.funding_kind == "subsidy")
    if early_end_unverified_subsidy_shortfall(new_total, subsidy):
        raise ValueError("staff_funding_review_required")
    return rebalance_unpaid_installments(portions, old_total, new_total)


def confirmed_subsidy_installments(total: int, subsidy: int, client_due: date | None, completed_on: date) -> tuple[PayrollInstallment, ...]:
    """Schedule a confirmed split of one existing entitlement; never add salary."""
    if any(not isinstance(v, int) or isinstance(v, bool) for v in (total, subsidy)) or total <= 0 or not 0 <= subsidy <= total:
        raise ValueError('staff_subsidy_split_amount_conflict')
    client_due_date = client_due if client_due is not None else funding_due_date(completed_on, directly_subsidized=False)
    return (PayrollInstallment('client', total - subsidy, client_due_date),
            PayrollInstallment('subsidy', subsidy, funding_due_date(completed_on, directly_subsidized=True)))


def allocate_primary_staff_subsidy(
    subsidy: int, service: Mapping[int, tuple[Decimal, int]], amounts: Mapping[int, int],
) -> dict[int, int]:
    """Allocate a new partial split to the longest-serving staff member.

    Preserve fully funded payroll without inventing a self-pay segment. For
    partial funding do not silently fall back to the next staff member or
    overdraw the primary owner's entitlement.
    """
    total = sum(amounts.values())
    if subsidy < 0 or subsidy > total:
        raise ValueError("staff_subsidy_split_amount_conflict")
    if subsidy == 0:
        return dict.fromkeys(amounts, 0)
    if subsidy == total:
        return dict(amounts)
    if set(service) != set(amounts) or any(hours <= 0 or days <= 0 for hours, days in service.values()):
        raise ValueError("staff_subsidy_primary_service_missing")
    primary = min(service, key=lambda staff_id: (-service[staff_id][0], -service[staff_id][1], staff_id))
    if amounts[primary] < subsidy:
        raise ValueError("staff_subsidy_primary_capacity_insufficient")
    return {staff_id: subsidy if staff_id == primary else 0 for staff_id in amounts}


def allocate_historical_subsidy(subsidy: int, days: dict[int, int]) -> dict[int, int]:
    """Allocate a confirmed case subsidy by service-day share, in whole NTD."""
    total_days = sum(days.values())
    shares = {staff_id: divmod(subsidy * count, total_days) for staff_id, count in days.items()}
    allocated = {staff_id: share[0] for staff_id, share in shares.items()}
    remainder = subsidy - sum(allocated.values())
    for staff_id in sorted(shares, key=lambda item: (-shares[item][1], item))[:remainder]:
        allocated[staff_id] += 1
    return allocated


def payroll_installments(candidate: AssignmentPayrollCandidate, completed_on: date | None, *, effective_total: int | None = None) -> tuple[PayrollInstallment, ...]:
    total = candidate.total_payable.amount if effective_total is None else effective_total
    if not isinstance(total,int) or isinstance(total,bool) or total<0:
        raise ValueError('payroll_installment_amount_invalid')
    subsidy = min(total, candidate.covered_salary - candidate.covered_holiday_salary) if candidate.directly_subsidized else 0
    client = total - subsidy
    return tuple(PayrollInstallment(kind, amount,
        funding_due_date(completed_on, directly_subsidized=kind == "subsidy") if completed_on else None)
        for kind, amount in (("client", client), ("subsidy", subsidy)) if amount > 0)
