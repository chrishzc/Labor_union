"""Read-only subsidy-return amounts; never creates payable or payment facts."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from domains.client_finance.subsidy_advance import subsidy_advance_due_date
from domains.client_finance.subsidy_coverage import (
    AgreedVolume,
    DailyScheduleVolume,
    HistoricalAggregateVolume,
    ServiceVolumeBasis,
    derive_subsidy_coverage,
    normalize_subsidy_policy_identity,
)
from domains.client_finance.pricing_policy import CasePricingTerms, IdentityRule


@dataclass(frozen=True, slots=True)
class SubsidyReturnProjection:
    amount_ntd: int | None
    due_date: date | None
    is_estimate: bool


@dataclass(frozen=True, slots=True)
class OrderedSubsidyReturnBasis:
    eligible: bool
    amount_ntd: int | None


def project_subsidy_return(
    *, identity_status: str, service_hours: Decimal | None,
    floor_fee: Decimal | None, client_hourly_rate_ntd: int | None,
    completed_on: date | None, has_formal_return: bool,
    formal_amount_ntd: int | None, formal_due_date: date | None,
    return_settled: bool,
    pricing: CasePricingTerms | None = None,
    service_volume: ServiceVolumeBasis | None = None,
    ordered_basis: OrderedSubsidyReturnBasis | None = None,
) -> SubsidyReturnProjection | None:
    """Show eligible cases before posting, using the frozen customer terms rate.

    Posted payables remain authoritative. A terms-based amount is explicitly
    an estimate, including after service completion; it is never a payment
    instruction or evidence that the customer's fees have been collected.
    """
    identity = normalize_subsidy_policy_identity(identity_status)
    eligible = pricing.rule is IdentityRule.CITIZEN if pricing is not None else identity == '一般市民'
    if return_settled:
        return None
    # A posted payable is evidence of a real refund even if the currently
    # selected pricing plan or identity has changed. Never re-estimate it.
    if has_formal_return:
        # A cancelled/closed obligation with no open amount is not a new
        # estimate, including when an eligible plan used to exist.
        return (SubsidyReturnProjection(formal_amount_ntd, formal_due_date, False)
                if formal_amount_ntd is not None else None)
    due_date = subsidy_advance_due_date(completed_on) if completed_on else None
    if ordered_basis is not None:
        if not ordered_basis.eligible or ordered_basis.amount_ntd == 0:
            return None
        return SubsidyReturnProjection(ordered_basis.amount_ntd, due_date, True)
    if not eligible:
        return None
    if service_hours is None or floor_fee is None:
        return SubsidyReturnProjection(None, due_date, True)
    if pricing is not None:
        amount = pricing.subsidy_return_for_volume(service_volume or HistoricalAggregateVolume(service_hours))
        return SubsidyReturnProjection(amount, due_date, True) if amount else None
    coverage = derive_subsidy_coverage(
        identity, service_hours, floor_fee,
        service_days=service_volume.service_days if isinstance(service_volume, AgreedVolume) else None,
        daily_service_hours=service_volume.daily_hours if isinstance(service_volume, AgreedVolume) else None,
        daily_hours_sequence=tuple(hours for hours, _ in service_volume.days)
        if isinstance(service_volume, DailyScheduleVolume) else None,
    )
    if coverage.is_full_subsidy_order or coverage.subsidy_hours == 0:
        return None
    if client_hourly_rate_ntd is None or client_hourly_rate_ntd <= 0:
        return SubsidyReturnProjection(None, due_date, True)
    amount = coverage.subsidy_hours * client_hourly_rate_ntd
    if amount != amount.to_integral_value():
        raise ValueError('subsidy return must be whole NTD')
    return SubsidyReturnProjection(int(amount), due_date, True)
