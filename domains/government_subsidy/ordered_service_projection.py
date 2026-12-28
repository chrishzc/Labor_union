"""Government projection from the shared chronological plan allocation.

This describes volume and period attribution, not permission to submit or
settle a claim. Existing eligibility, completion and settlement guards remain
the responsibility of the existing government workflow.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from domains.client_finance.ordered_service_pricing import AllocatedPricingDay
from domains.client_finance.pricing_policy import IdentityRule
from domains.government_subsidy.claim_schedule import project_claim_schedule
from domains.government_subsidy.pricing import subsidy_claim_amount


@dataclass(frozen=True, slots=True)
class OrderedSubsidyProjection:
    service_start: date | None
    service_end: date | None
    service_days: int
    service_hours: Decimal
    covered_hours: Decimal
    # Keep the actual covered-hour rate breakdown; do not fabricate one
    # blended rate when separate plans have different bound rates.
    covered_hours_by_rate: tuple[tuple[int, Decimal], ...]
    amount_ntd: int
    claim_schedule: tuple[int, int, int] | None


def project_ordered_subsidy(
    days: tuple[AllocatedPricingDay, ...],
) -> OrderedSubsidyProjection:
    eligible = tuple(day for day in days if day.terms.rule is not IdentityRule.NON_CITIZEN)
    by_rate: dict[int, Decimal] = {}
    for day in eligible:
        if day.covered_hours:
            rate = day.terms.payroll.covered
            by_rate[rate] = by_rate.get(rate, Decimal(0)) + day.covered_hours
    breakdown = tuple(sorted(by_rate.items()))
    # Apply the existing integer-NTD claim formula to the covered volume,
    # not the full case volume or a second independently allocated budget.
    amount = sum(subsidy_claim_amount(hours, hours, rate) for rate, hours in breakdown)
    start = min((day.occurred_on for day in eligible), default=None)
    end = max((day.occurred_on for day in eligible), default=None)
    return OrderedSubsidyProjection(
        start, end, len(eligible),
        sum((day.hours for day in eligible), Decimal(0)),
        sum((day.covered_hours for day in eligible), Decimal(0)),
        breakdown, amount, project_claim_schedule(end),
    )
