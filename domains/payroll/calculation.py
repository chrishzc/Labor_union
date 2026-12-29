"""Pure integer Payroll calculation from assignment-owned service facts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from enum import StrEnum
from fractions import Fraction
from math import lcm
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from domains.orders.financial_service_slices import FinancialServiceSlice

from domains.client_finance.subsidy_coverage import (
    DailyScheduleVolume,
    SubsidyAllocationSegment,
    allocate_subsidy_hours,
)
from domains.client_finance.ordered_service_pricing import (
    EffectivePricingDay, ServicePricingPlan, allocate_ordered_pricing_days, allocate_financial_service_slices,
)
from domains.client_finance.pricing_policy import CasePricingTerms, IdentityRule
from domains.orders.service_day_quota import resolve_service_day_quotas
from domains.orders.floor_fee import (
    allocate_largest_remainder,
    prorate_floor_fee,
)
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.money import MoneyNTD
from domains.payroll.tiered_rates import TieredPayrollRate
from shared_kernel.validation import (
    require_canonical_text,
    require_nonnegative_integer,
    require_positive_half_hour,
    require_positive_integer,
)

_IDENTITY_MAXIMUM_LENGTH = 191
DEFAULT_PAYROLL_POLICY_VERSION = "approved-rates-v1"


class PayrollPolicyKind(StrEnum):
    CITIZEN = "citizen"
    SUBSIDIZED_CITIZEN = "subsidized_citizen"
    NON_CITIZEN = "non_citizen"
    TWINS = "twins"


_HOURLY_RATE_BY_POLICY = {
    PayrollPolicyKind.CITIZEN: MoneyNTD(300),
    PayrollPolicyKind.SUBSIDIZED_CITIZEN: MoneyNTD(350),
    PayrollPolicyKind.NON_CITIZEN: MoneyNTD(320),
    PayrollPolicyKind.TWINS: MoneyNTD(450),
}


def standard_hourly_rate(policy_kind: PayrollPolicyKind) -> MoneyNTD:
    return _HOURLY_RATE_BY_POLICY[policy_kind]


@dataclass(frozen=True, slots=True)
class OfficialAssignmentServiceFacts:
    assignment_identity: str
    staff_id: int
    service_dates: tuple[date, ...]
    double_pay_dates: tuple[date, ...] = ()
    effective: bool = True
    financial_assignment_identity: str | None = None
    holiday_hour_segments: tuple[tuple[date, Decimal, Decimal], ...] = ()
    service_hours_overrides: tuple[tuple[date, int], ...] = ()

    def __post_init__(self) -> None:
        _validate_identity(self.assignment_identity, "assignment identity")
        if self.financial_assignment_identity is not None:
            _validate_identity(self.financial_assignment_identity, "financial assignment identity")
        require_positive_integer(self.staff_id, "staff id")
        _validate_dates(self.service_dates, "service dates")
        if self.effective and not self.service_dates:
            raise ValueError("effective_assignment_service_days_required")
        previous_end_by_date: dict[date, Decimal] = {}
        for service_date, offset, hours in self.holiday_hour_segments:
            if service_date not in self.service_dates or not offset.is_finite() or offset < 0:
                raise ValueError("payroll_holiday_segment_invalid")
            require_positive_half_hour(hours, "holiday service hours")
            if offset < previous_end_by_date.get(service_date, Decimal(0)):
                raise ValueError("payroll_holiday_segments_overlap")
            previous_end_by_date[service_date] = offset + hours
        if (len(dict(self.service_hours_overrides)) != len(self.service_hours_overrides)
                or any(day not in self.service_dates or hours not in (4, 8) for day, hours in self.service_hours_overrides)):
            raise ValueError("payroll_service_hours_override_invalid")
        if not isinstance(self.effective, bool):
            raise TypeError("effective must be bool")


@dataclass(frozen=True, slots=True)
class AssignmentRateSnapshot:
    assignment_identity: str
    policy_version: str
    policy_kind: PayrollPolicyKind
    hourly_rate: MoneyNTD
    tiered: TieredPayrollRate | None = None

    def __post_init__(self) -> None:
        _validate_identity(self.assignment_identity, "assignment identity")
        _validate_identity(self.policy_version, "payroll policy version")
        _require_nonnegative_money(self.hourly_rate, "hourly rate")
        if self.tiered is not None and self.hourly_rate.amount != self.tiered.base_rate:
            raise ValueError("payroll_tiered_snapshot_mismatch")
        if self.tiered is None and self.hourly_rate != _HOURLY_RATE_BY_POLICY[self.policy_kind]:
            raise ValueError("payroll_rate_snapshot_mismatch")


@dataclass(frozen=True, slots=True)
class PayrollTerms:
    contracted_service_days: int
    service_hours_per_day: Decimal | int
    floor_fee: MoneyNTD
    ordered_pricing_plans: tuple[ServicePricingPlan, ...] = ()
    pricing_entitlement: CasePricingTerms | None = None
    confirmed_plan_shortening: bool = False
    allocate_by_hours: bool | None = None
    financial_service_slices: tuple[FinancialServiceSlice, ...] = ()
    original_assignment_floor_fees: tuple[tuple[str, MoneyNTD], ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.service_hours_per_day, float):
            raise TypeError("service hours per day must use Decimal or int")
        require_positive_integer(
            self.contracted_service_days,
            "contracted service days",
        )
        require_positive_half_hour(
            self.service_hours_per_day,
            "service hours per day",
        )
        _require_nonnegative_money(self.floor_fee, "floor fee")
        if self.financial_service_slices and not self.ordered_pricing_plans:
            raise ValueError("payroll_financial_slice_ordered_plans_required")
        if self.original_assignment_floor_fees:
            if not self.financial_service_slices:
                raise ValueError("payroll_financial_slice_original_floor_fee_unexpected")
            keys = tuple(identity for identity, _ in self.original_assignment_floor_fees)
            if len(keys) != len(set(keys)):
                raise ValueError("payroll_financial_slice_original_floor_fee_conflict")
            for identity, amount in self.original_assignment_floor_fees:
                _validate_identity(identity, "original assignment identity")
                _require_nonnegative_money(amount, "original assignment floor fee")
            if sum(amount.amount for _, amount in self.original_assignment_floor_fees) > self.floor_fee.amount:
                raise ValueError("payroll_financial_slice_original_floor_fee_mismatch")
        if self.ordered_pricing_plans:
            if self.pricing_entitlement is None:
                raise ValueError("payroll_ordered_plan_entitlement_missing")
            if sum(p.service_days for p in self.ordered_pricing_plans) != self.contracted_service_days:
                raise ValueError("pricing_service_plan_days_mismatch")


@dataclass(frozen=True, slots=True)
class PayrollAdjustment:
    assignment_identity: str
    amount: MoneyNTD

    def __post_init__(self) -> None:
        _validate_identity(self.assignment_identity, "assignment identity")
        if not isinstance(self.amount, MoneyNTD):
            raise TypeError("payroll adjustment must be MoneyNTD")


@dataclass(frozen=True, slots=True)
class AssignmentPayrollCandidate:
    assignment_identity: str
    staff_id: int
    official_service_day_count: int
    actual_hours: Decimal | int
    double_pay_hours: Decimal | int
    hourly_rate: MoneyNTD
    service_salary: MoneyNTD
    floor_fee_allocated: MoneyNTD
    effective_adjustments: MoneyNTD
    total_payable: MoneyNTD
    covered_salary: int = 0
    excess_salary: int = 0
    directly_subsidized: bool = False
    tiered_pricing: bool = False
    covered_holiday_salary: int = 0


@dataclass(frozen=True, slots=True)
class CasePayrollCandidate:
    assignments: tuple[AssignmentPayrollCandidate, ...]
    earned_floor_fee: MoneyNTD
    total_payable: MoneyNTD
    fingerprint: PreviewFingerprint


def build_case_payroll_candidate(
    service_facts: tuple[OfficialAssignmentServiceFacts, ...],
    rate_snapshots: tuple[AssignmentRateSnapshot, ...],
    terms: PayrollTerms,
    adjustments: tuple[PayrollAdjustment, ...] = (),
) -> CasePayrollCandidate:
    effective_facts = tuple(item for item in service_facts if item.effective)
    _validate_service_ownership(effective_facts, allow_shared_dates=bool(terms.financial_service_slices))
    rates = _index_rates(rate_snapshots, effective_facts)
    adjustment_totals = _index_adjustments(adjustments, effective_facts)
    if terms.ordered_pricing_plans:
        return _build_ordered_case_payroll(effective_facts, rates, terms)
    earned_floor_fee = _earned_floor_fee(terms, effective_facts)
    floor_allocations = _allocate_floor_fee(earned_floor_fee, effective_facts, terms)
    assignments = _build_assignment_candidates(
        effective_facts,
        rates,
        terms,
        floor_allocations,
        adjustment_totals,
    )
    return _case_candidate(assignments, earned_floor_fee, effective_facts, rates, terms)


def _ordered_payroll_allocation(facts, terms):
    if terms.financial_service_slices:
        allocation, pieces = allocate_financial_service_slices(
            terms.ordered_pricing_plans, terms.financial_service_slices,
            terms.pricing_entitlement, confirmed_shortening=terms.confirmed_plan_shortening,
            allocate_by_hours=terms.allocate_by_hours,
        )
        by_payee = {item.assignment_identity: item for item in facts}
        actual = {}
        represented: dict[str, set[date]] = {}
        for part in terms.financial_service_slices:
            owner = by_payee.get(part.payee_assignment_identity)
            if owner is None or owner.staff_id != part.payee_staff_id:
                raise ValueError("official_service_ownership_conflict")
            # The service facts remain a record of the payee's dated financial
            # volume. Receipt slices can point to the distinct effective date.
            if part.source_date not in owner.service_dates and part.effective_date not in owner.service_dates:
                raise ValueError("official_service_ownership_conflict")
            represented.setdefault(part.payee_assignment_identity, set()).update((part.source_date, part.effective_date))
            actual[part.source_date] = part.source_day_hours
        if set(represented) != set(by_payee) or any(
            not set(item.service_dates).issubset(represented[identity]) for identity, item in by_payee.items()
        ):
            raise ValueError("official_service_ownership_conflict")
        days = tuple(sorted(actual))
        return days, {}, actual, allocation, pieces
    days = tuple(sorted(day for item in facts for day in item.service_dates))
    overrides = {day: Decimal(hours) for item in facts for day, hours in item.service_hours_overrides}
    membership = resolve_service_day_quotas(
        tuple(plan.quota for plan in terms.ordered_pricing_plans), days,
        confirmed_shortening=terms.confirmed_plan_shortening,
        day_hours=overrides, allocate_by_hours=terms.allocate_by_hours,
    )
    nominal = {row.occurred_on: row.nominal_hours for row in membership}
    actual = {day: overrides.get(day, nominal[day]) for day in days}
    allocation = allocate_ordered_pricing_days(
        terms.ordered_pricing_plans,
        tuple(EffectivePricingDay(day, actual[day]) for day in days),
        terms.pricing_entitlement,
        confirmed_shortening=terms.confirmed_plan_shortening,
        allocate_by_hours=terms.allocate_by_hours,
    )
    return days, overrides, actual, allocation, ()


def ordered_payroll_fully_subsidized(terms: PayrollTerms, facts: tuple[OfficialAssignmentServiceFacts, ...]) -> bool:
    """Use the same actual allocation for the existing funding date rule."""
    _, _, _, allocation, _ = _ordered_payroll_allocation(
        tuple(item for item in facts if item.effective), terms,
    )
    covered = sum((row.covered_hours for row in allocation), Decimal(0))
    excess = sum((row.excess_hours for row in allocation), Decimal(0))
    return terms.pricing_entitlement.is_full_subsidy(
        covered + excess, floor_fee=terms.floor_fee.amount, customer_self_pay_ntd=int(excess > 0),
    ) is True


def _build_ordered_case_payroll(facts, rates, terms):
    """Price each financial service day once using the case-wide ordered allocation.

    Assignment rates remain provenance for the existing writer; the plan's
    immutable covered/excess rates own the amounts, never an average rate.
    """
    _, _, actual, allocation, pieces = _ordered_payroll_allocation(facts, terms)
    by_date = {row.occurred_on: row for row in allocation}
    slices = terms.financial_service_slices
    if slices:
        # Preserve the authoritative integral allocation of each original
        # assignment. It may be less than the contract fee after legitimate
        # shortening/overrides; never infer it from the changed physical days.
        original = dict(terms.original_assignment_floor_fees)
        if not original and terms.floor_fee.is_zero:
            original = {part.source_assignment_identity: MoneyNTD(0) for part in slices}
        earned = MoneyNTD(sum(amount.amount for amount in original.values()))
        floor_by_assignment = allocate_financial_slice_floor_fee(
            earned, slices, original_assignment_floor_fees=original,
        )
    else:
        earned = _earned_floor_fee(terms, facts, actual_hours_by_date=actual)
        floor_by_assignment = _allocate_floor_fee(earned, facts, terms, actual_hours_by_date=actual)
    projections = {}
    for item in facts:
        if slices:
            owned = tuple((part, row) for part, row in pieces if part.payee_assignment_identity == item.assignment_identity)
            owned_parts = tuple(part for part, _ in owned)
            rows = tuple(row for _, row in owned)
            segments = tuple((part.source_date, part.offset, part.hours) for part in owned_parts if part.double_pay)
        else:
            rows = tuple(by_date[day] for day in item.service_dates)
            segments = item.holiday_hour_segments or tuple(
                (day, Decimal(0), actual[day]) for day in item.service_dates if day in item.double_pay_dates
            )
        if any(offset + hours > actual[day] for day, offset, hours in segments):
            raise ValueError("payroll_holiday_hours_exceed_service_hours")
        regular_covered = sum((row.covered_hours * row.terms.payroll.covered for row in rows), Decimal(0))
        regular_excess = sum((row.excess_hours * row.terms.payroll.excess for row in rows), Decimal(0))
        # Preserve base precision: normal tier amounts must be integral NTD.
        regular_covered, regular_excess = _whole_ntd(regular_covered), _whole_ntd(regular_excess)
        premium_covered = premium_excess = Decimal(0)
        for day, offset, hours in segments:
            row = by_date[day]
            covered = max(Decimal(0), min(hours, row.covered_hours - offset))
            premium_covered += covered * row.terms.payroll.covered
            premium_excess += (hours - covered) * row.terms.payroll.excess
        premium = _whole_ntd(premium_covered + premium_excess)
        projections[item.assignment_identity] = (
            rows, regular_covered, regular_excess, premium_covered, premium,
            sum((hours for _, _, hours in segments), Decimal(0)),
        )

    # As in the existing case pricing kernel, round only covered holiday
    # premium, let excess absorb the remainder; allocate the rounding once at
    # case level so multiple caregivers cannot create an extra dollar.
    covered_premium = {identity: int(values[3]) for identity, values in projections.items()}
    target = int(sum((row[3] for row in projections.values()), Decimal(0))
                 .to_integral_value(rounding=ROUND_HALF_UP))
    residual = target - sum(covered_premium.values())
    financial_owners = {item.assignment_identity: item.financial_assignment_identity or item.assignment_identity
                        for item in facts}
    if slices:
        slice_order = {
            identity: min((part.payee_staff_id, part.source_date, part.offset)
                          for part in slices if part.payee_assignment_identity == identity)
            for identity in projections
        }
        rank = sorted(projections, key=lambda identity: (
            -(projections[identity][3] - covered_premium[identity]), slice_order[identity],
        ))
    else:
        rank = sorted(projections, key=lambda identity: (
            -(projections[identity][3] - covered_premium[identity]),
            assignment_floor_fee_order(financial_owners[identity]), assignment_floor_fee_order(identity),
        ))
    for identity in rank[:residual]:
        covered_premium[identity] += 1

    assignments = []
    for item in facts:
        identity = item.assignment_identity
        rows, covered_base, excess_base, _, premium, holiday_hours = projections[identity]
        covered = covered_base + covered_premium[identity]
        excess = excess_base + premium - covered_premium[identity]
        salary = MoneyNTD(covered + excess)
        fee = floor_by_assignment[identity]
        assignments.append(AssignmentPayrollCandidate(
            assignment_identity=identity, staff_id=item.staff_id,
            official_service_day_count=len({r.occurred_on for r in rows}),
            actual_hours=sum((r.hours for r in rows), Decimal(0)),
            double_pay_hours=holiday_hours,
            hourly_rate=rates[identity].hourly_rate,
            service_salary=salary, floor_fee_allocated=fee,
            effective_adjustments=MoneyNTD(0), total_payable=salary + fee,
            covered_salary=covered, excess_salary=excess,
            directly_subsidized=any(r.terms.rule is IdentityRule.SOCIAL for r in rows),
            tiered_pricing=True, covered_holiday_salary=covered_premium[identity],
        ))
    return _case_candidate(tuple(assignments), earned, facts, rates, terms)


def _case_candidate(assignments, earned_floor_fee, facts, rates, terms):
    return CasePayrollCandidate(
        assignments=assignments,
        earned_floor_fee=earned_floor_fee,
        total_payable=MoneyNTD(
            sum(item.total_payable.amount for item in assignments)
        ),
        fingerprint=fingerprint_payload(
            _candidate_payload(assignments, facts, rates, terms)
        ),
    )


def rate_snapshot(
    assignment_identity: str,
    policy_version: str,
    policy_kind: PayrollPolicyKind,
) -> AssignmentRateSnapshot:
    return AssignmentRateSnapshot(
        assignment_identity,
        policy_version,
        policy_kind,
        standard_hourly_rate(policy_kind),
    )


def _validate_service_ownership(
    facts: tuple[OfficialAssignmentServiceFacts, ...],
    *, allow_shared_dates: bool = False,
) -> None:
    identities = tuple(item.assignment_identity for item in facts)
    if identities != tuple(sorted(set(identities))):
        raise ValueError("assignment_identities_must_be_sorted_and_unique")
    all_dates = tuple(value for item in facts for value in item.service_dates)
    if not allow_shared_dates and len(all_dates) != len(set(all_dates)):
        raise ValueError("official_service_ownership_conflict")


def _index_rates(rate_snapshots, service_facts):
    rates = {item.assignment_identity: item for item in rate_snapshots}
    expected = {item.assignment_identity for item in service_facts}
    if set(rates) != expected or len(rates) != len(rate_snapshots):
        raise ValueError("payroll_rate_policy_not_found")
    return rates


def _index_adjustments(adjustments, service_facts):
    identities = {item.assignment_identity for item in service_facts}
    totals = {identity: MoneyNTD(0) for identity in identities}
    for adjustment in adjustments:
        if adjustment.assignment_identity not in identities:
            raise ValueError("payroll_adjustment_assignment_not_effective")
        current = totals[adjustment.assignment_identity]
        totals[adjustment.assignment_identity] = current + adjustment.amount
    return totals


def _hours_by_date(facts, default_hours):
    overrides = dict(facts.service_hours_overrides)
    return {day: Decimal(str(overrides.get(day, default_hours))) for day in facts.service_dates}


def _earned_floor_fee(terms, facts, *, actual_hours_by_date=None) -> MoneyNTD:
    if any(item.service_hours_overrides for item in facts):
        if actual_hours_by_date is not None:
            actual_hours = sum(actual_hours_by_date.values(), Decimal(0))
            contracted_hours = sum((p.daily_hours * p.service_days for p in terms.ordered_pricing_plans), Decimal(0))
        else:
            actual_hours = sum(sum(_hours_by_date(item, terms.service_hours_per_day).values()) for item in facts)
            contracted_hours = Decimal(str(terms.service_hours_per_day)) * terms.contracted_service_days
        return _prorate_hour_floor_fee(terms.floor_fee, actual_hours, contracted_hours)
    actual_service_days = sum(len(item.service_dates) for item in facts)
    return prorate_floor_fee(
        terms.floor_fee,
        terms.contracted_service_days,
        actual_service_days,
    )


def _prorate_hour_floor_fee(floor_fee, actual_hours, contracted_hours):
    if actual_hours > contracted_hours:
        raise ValueError("actual service days exceed contracted service days")
    fee = Decimal(floor_fee.amount) * actual_hours / contracted_hours
    return MoneyNTD(int(fee.to_integral_value(rounding=ROUND_HALF_UP)))


def assignment_floor_fee_order(identity: str) -> tuple[int, int, str]:
    prefix, separator, value = identity.partition(":")
    if prefix == "assignment" and separator and value.isdecimal():
        return (0, int(value), identity)
    return (1, 0, identity)


def original_assignment_floor_fee_allocations(
    source_facts: tuple[OfficialAssignmentServiceFacts, ...],
    terms: PayrollTerms,
) -> tuple[tuple[str, MoneyNTD], ...]:
    """Replay exactly the existing floor allocation on verified pre-adjustment facts.

    The owner supplies the original financial dates, explicit override markers,
    and terms. Never call on already-transferred slices or inferred physical
    schedule rows; durable slice receipts retain the resulting integral map.
    """
    if terms.financial_service_slices or terms.original_assignment_floor_fees:
        raise ValueError("payroll_original_floor_fee_source_required")
    facts = tuple(item for item in source_facts if item.effective)
    _validate_service_ownership(facts)
    actual = None
    if terms.ordered_pricing_plans:
        _, _, actual, _, _ = _ordered_payroll_allocation(facts, terms)
    earned = _earned_floor_fee(terms, facts, actual_hours_by_date=actual)
    allocations = _allocate_floor_fee(earned, facts, terms, actual_hours_by_date=actual)
    return tuple(sorted(allocations.items()))


def original_assignment_floor_fee_allocations_from_volume(
    source_facts: tuple[OfficialAssignmentServiceFacts, ...],
    *,
    contracted_service_days: int,
    contracted_service_hours: Decimal,
    floor_fee: MoneyNTD,
    actual_hours_by_date: Mapping[date, Decimal],
) -> tuple[tuple[str, MoneyNTD], ...]:
    """Owner-only original fee replay when verified volume is already available.

    Reuses the same day/explicit-override rule and integer allocation as the
    canonical payroll builder. No rate lookup is needed for floor fees.
    """
    _require_nonnegative_money(floor_fee, "original floor fee")
    require_positive_integer(contracted_service_days, "contracted service days")
    require_positive_half_hour(contracted_service_hours, "contracted service hours")
    facts = tuple(item for item in source_facts if item.effective)
    _validate_service_ownership(facts)
    days = {day for item in facts for day in item.service_dates}
    if set(actual_hours_by_date) != days:
        raise ValueError("payroll_original_floor_fee_source_required")
    for day, value in actual_hours_by_date.items():
        if not isinstance(value, Decimal) or not value.is_finite() or not 0 < value <= 24:
            raise ValueError("payroll_original_floor_fee_source_required")
        require_positive_half_hour(value, "original service hours")
    if any(actual_hours_by_date[day] != hours for item in facts for day, hours in item.service_hours_overrides):
        raise ValueError("payroll_original_floor_fee_source_required")
    if any(item.service_hours_overrides for item in facts):
        earned = _prorate_hour_floor_fee(floor_fee, sum(actual_hours_by_date.values(), Decimal(0)), contracted_service_hours)
    else:
        earned = prorate_floor_fee(floor_fee, contracted_service_days, len(days))
    allocations = _allocate_floor_fee(earned, facts, None, actual_hours_by_date=actual_hours_by_date)
    return tuple(sorted(allocations.items()))


def allocate_original_floor_fee(
    earned_floor_fee: MoneyNTD,
    retained_slices: tuple[FinancialServiceSlice, ...],
) -> tuple[tuple[str, MoneyNTD], ...]:
    """Allocate an explicitly changed terms fee to retained whole source days.

    Only the authoritative Terms mutation path, after validating source-day
    retention and accounting protections, establishes a new earned fee.
    Leave/transfer and rebuild must instead use the durable prior allocation.
    """
    from domains.orders.financial_service_slices import validate_financial_service_slices

    _require_nonnegative_money(earned_floor_fee, "earned floor fee")
    source_days = validate_financial_service_slices(retained_slices)
    counts: dict[str, int] = {}
    for parts in source_days.values():
        owner = parts[0].source_assignment_identity
        counts[owner] = counts.get(owner, 0) + 1
    ordered = sorted(counts, key=assignment_floor_fee_order)
    width = len(str(len(ordered)))
    indexed = tuple((str(index).zfill(width), owner) for index, owner in enumerate(ordered))
    allocated = allocate_largest_remainder(earned_floor_fee, {key: counts[owner] for key, owner in indexed})
    return tuple(sorted((owner, allocated[key]) for key, owner in indexed))


def allocate_financial_slice_floor_fee(
    earned_floor_fee: MoneyNTD,
    slices: tuple[FinancialServiceSlice, ...],
    *,
    original_assignment_floor_fees: Mapping[str, MoneyNTD],
) -> dict[str, MoneyNTD]:
    """Transfer only original financial-day fractions of each integral owner fee.

    This does not establish fee entitlement or authorize changes to paid,
    manual or closed obligations. Unrelated original assignments retain the
    exact amount previously allocated to them.
    """
    from domains.orders.financial_service_slices import validate_financial_service_slices

    _require_nonnegative_money(earned_floor_fee, "earned floor fee")
    validate_financial_service_slices(slices)
    originals = {part.source_assignment_identity for part in slices}
    if set(original_assignment_floor_fees) != originals:
        raise ValueError("payroll_financial_slice_original_floor_fee_required")
    for amount in original_assignment_floor_fees.values():
        _require_nonnegative_money(amount, "original assignment floor fee")
    if sum(amount.amount for amount in original_assignment_floor_fees.values()) != earned_floor_fee.amount:
        raise ValueError("payroll_financial_slice_original_floor_fee_mismatch")
    result: dict[str, MoneyNTD] = {}
    for source in sorted(originals, key=assignment_floor_fee_order):
        parts = tuple(part for part in slices if part.source_assignment_identity == source)
        weights: dict[str, Fraction] = {}
        for part in parts:
            owner = part.payee_assignment_identity
            weights[owner] = weights.get(owner, Fraction(0)) + Fraction(part.hours) / Fraction(part.source_day_hours)
        # Preview candidate keys become numeric assignment IDs on apply.
        # Tie-breaking uses immutable staff and source offsets instead of the
        # transient ID so a cent cannot move when rebuilding the same receipt.
        owner_order = {
            owner: min((part.payee_staff_id, part.source_date, part.offset)
                       for part in parts if part.payee_assignment_identity == owner)
            for owner in weights
        }
        ordered = sorted(weights, key=owner_order.__getitem__)
        width = len(str(len(ordered)))
        indexed = tuple((str(index).zfill(width), owner) for index, owner in enumerate(ordered))
        denominator = lcm(*(weight.denominator for weight in weights.values()))
        integer_weights = {key: int(weights[owner] * denominator) for key, owner in indexed}
        allocations = allocate_largest_remainder(original_assignment_floor_fees[source], integer_weights)
        for key, owner in indexed:
            result[owner] = result.get(owner, MoneyNTD(0)) + allocations[key]
    return result


def _allocate_floor_fee(earned_floor_fee, facts, terms, *, actual_hours_by_date=None):
    ordered = sorted(facts, key=lambda item: (
        assignment_floor_fee_order(item.financial_assignment_identity or item.assignment_identity),
        assignment_floor_fee_order(item.assignment_identity),
    ))
    width = len(str(len(ordered)))
    indexed = tuple((str(index).zfill(width), item) for index, item in enumerate(ordered))
    by_hours = any(item.service_hours_overrides for item in facts)
    def weight(item):
        if not by_hours:
            return len(item.service_dates)
        actual = (sum(actual_hours_by_date[day] for day in item.service_dates)
                  if actual_hours_by_date is not None
                  else sum(_hours_by_date(item, terms.service_hours_per_day).values()))
        return int(actual * 2)

    service_days = {key: weight(item) for key, item in indexed}
    allocations = allocate_largest_remainder(earned_floor_fee, service_days)
    return {item.assignment_identity: allocations[key] for key, item in indexed}


def _build_assignment_candidate(
    facts: OfficialAssignmentServiceFacts, rate: AssignmentRateSnapshot,
    terms: PayrollTerms, floor_fee: MoneyNTD, adjustments: MoneyNTD,
    allocation_by_date: dict[date, SubsidyAllocationSegment],
) -> AssignmentPayrollCandidate:
    service_day_count = len(facts.service_dates)
    hours_by_date = _hours_by_date(facts, terms.service_hours_per_day)
    actual_hours = (sum(hours_by_date.values(), Decimal(0)) if facts.service_hours_overrides
                    else service_day_count * terms.service_hours_per_day)
    segments = facts.holiday_hour_segments or tuple(
        (day, Decimal(0), hours_by_date[day]) for day in facts.service_dates if day in facts.double_pay_dates
    )
    if any(offset + hours > hours_by_date[day] for day, offset, hours in segments):
        raise ValueError("payroll_holiday_hours_exceed_service_hours")
    double_pay_hours = sum((hours for _, _, hours in segments), Decimal(0))
    service_salary = MoneyNTD(_whole_ntd(
        (Decimal(str(actual_hours)) + double_pay_hours) * rate.hourly_rate.amount
    ))
    covered_salary = excess_salary = covered_holiday_salary = 0
    if rate.tiered is not None:
        for day in facts.service_dates:
            allocation = allocation_by_date[day]
            covered, excess = _price_tiered_hours(allocation.covered_hours, allocation.excess_hours, rate.tiered)
            covered_salary += covered
            excess_salary += excess
        for day, offset, hours in segments:
            # Add the holiday premium over the same covered interval; do not spend coverage again.
            covered_hours = max(Decimal(0), min(hours, allocation_by_date[day].covered_hours - offset))
            covered, excess = _price_tiered_hours(covered_hours, hours - covered_hours, rate.tiered)
            covered_holiday_salary += covered
            covered_salary += covered
            excess_salary += excess
        service_salary = MoneyNTD(covered_salary + excess_salary)
    total_payable = service_salary + floor_fee
    return AssignmentPayrollCandidate(
        assignment_identity=facts.assignment_identity,
        staff_id=facts.staff_id,
        official_service_day_count=service_day_count,
        actual_hours=actual_hours,
        double_pay_hours=double_pay_hours,
        hourly_rate=rate.hourly_rate,
        service_salary=service_salary,
        floor_fee_allocated=floor_fee,
        effective_adjustments=MoneyNTD(0),
        total_payable=total_payable,
        covered_salary=covered_salary,
        covered_holiday_salary=covered_holiday_salary,
        excess_salary=excess_salary,
        directly_subsidized=bool(rate.tiered and rate.tiered.directly_subsidized),
        tiered_pricing=rate.tiered is not None,
    )


def _whole_ntd(value: Decimal | int) -> int:
    if isinstance(value, Decimal) and value != value.to_integral_value():
        raise ValueError("half-hour payroll amount must resolve to whole NTD")
    return int(value)


def _price_tiered_hours(covered: Decimal, excess: Decimal, rate: TieredPayrollRate) -> tuple[int, int]:
    amounts = covered * rate.covered_rate, excess * rate.excess_rate
    if any(value != value.to_integral_value() for value in amounts):
        raise ValueError("payroll_tiered_amount_must_be_whole_ntd")
    return int(amounts[0]), int(amounts[1])


def _build_assignment_candidates(facts, rates, terms, floor_fees, adjustments):
    ordered_days = sorted(
        (day, hours, item.assignment_identity)
        for item in facts
        for day, hours in _hours_by_date(item, terms.service_hours_per_day).items()
    )
    allocations = {}
    consumed = Decimal(0)
    for day, hours, identity in ordered_days:
        tier = rates[identity].tiered
        if tier is None:
            # Preserve the existing chronology for service without a tier snapshot.
            consumed += hours
            continue
        allocation = allocate_subsidy_hours(
            DailyScheduleVolume(((hours, False),)),
            subsidy_limit=tier.subsidy_hours,
            daily_subsidy_limit=tier.daily_subsidy_hours,
            consumed=consumed,
        )
        allocations[day] = allocation.segments[0]
        consumed = allocation.consumed_after
    return tuple(
        _build_assignment_candidate(
            item,
            rates[item.assignment_identity],
            terms,
            floor_fees[item.assignment_identity],
            adjustments[item.assignment_identity],
            allocations,
        )
        for item in facts
    )


def _candidate_payload(assignments, facts, rates, terms) -> dict[str, object]:
    return {
        "assignments": tuple(_assignment_payload(item) for item in assignments),
        "root_facts": tuple(_facts_payload(item, rates) for item in facts),
        "terms": {
            "contracted_service_days": terms.contracted_service_days,
            "service_hours_per_day": terms.service_hours_per_day,
            "floor_fee_ntd": terms.floor_fee.amount,
            **({"allocate_by_hours": terms.allocate_by_hours} if terms.allocate_by_hours is not None else {}),
            **({"financial_service_slices": tuple(part.canonical_payload() for part in terms.financial_service_slices)}
               if terms.financial_service_slices else {}),
            **({"original_assignment_floor_fees": tuple((identity, amount.amount) for identity, amount in sorted(terms.original_assignment_floor_fees))}
               if terms.original_assignment_floor_fees else {}),
            **({"ordered_pricing_plans": tuple(asdict(plan) for plan in terms.ordered_pricing_plans),
                "pricing_entitlement": asdict(terms.pricing_entitlement),
                "confirmed_plan_shortening": terms.confirmed_plan_shortening}
               if terms.ordered_pricing_plans else {}),
        },
    }


def _assignment_payload(item) -> dict[str, object]:
    payload = {
        "assignment_identity": item.assignment_identity,
        "staff_id": item.staff_id,
        "official_service_day_count": item.official_service_day_count,
        "actual_hours": item.actual_hours,
        "double_pay_hours": item.double_pay_hours,
        "hourly_rate_ntd": item.hourly_rate.amount,
        "service_salary_ntd": item.service_salary.amount,
        "floor_fee_allocated_ntd": item.floor_fee_allocated.amount,
        "effective_adjustments_ntd": item.effective_adjustments.amount,
        "total_payable_ntd": item.total_payable.amount,
    }
    if item.covered_holiday_salary:
        payload["covered_holiday_salary"] = item.covered_holiday_salary
    if item.tiered_pricing:
        payload.update(covered_salary=item.covered_salary, excess_salary=item.excess_salary,
            directly_subsidized=item.directly_subsidized)
    return payload


def _facts_payload(item, rates) -> dict[str, object]:
    rate = rates[item.assignment_identity]
    return {
        "assignment_identity": item.assignment_identity,
        "service_dates": tuple(value.isoformat() for value in item.service_dates),
        "double_pay_dates": tuple(
            value.isoformat() for value in item.double_pay_dates
        ),
        "holiday_hour_segments": tuple((day.isoformat(), offset, hours) for day, offset, hours in item.holiday_hour_segments),
        **({"service_hours_overrides": tuple((day.isoformat(), hours) for day, hours in item.service_hours_overrides)}
           if item.service_hours_overrides else {}),
        "policy_version": rate.policy_version,
        "policy_kind": rate.policy_kind.value,
    }


def _validate_dates(values: tuple[date, ...], field_name: str) -> None:
    if not isinstance(values, tuple):
        raise TypeError(f"{field_name} must be a tuple")
    if any(not isinstance(value, date) for value in values):
        raise TypeError(f"{field_name} contains an invalid date")
    if values != tuple(sorted(set(values))):
        raise ValueError(f"{field_name} must be sorted and unique")


def _require_nonnegative_money(value: MoneyNTD, field_name: str) -> None:
    if not isinstance(value, MoneyNTD):
        raise TypeError(f"{field_name} must be MoneyNTD")
    require_nonnegative_integer(value.amount, field_name)


def _validate_identity(value: str, field_name: str) -> None:
    require_canonical_text(value, field_name, _IDENTITY_MAXIMUM_LENGTH)
