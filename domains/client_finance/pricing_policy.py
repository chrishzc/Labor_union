"""Versioned client pricing and subsidy limits; transport and persistence free."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from domains.client_finance.subsidy_coverage import (
    AgreedVolume,
    DailyScheduleVolume,
    HistoricalAggregateVolume,
    ServiceVolumeBasis,
    allocate_subsidy_hours,
    default_daily_subsidy_hour_cap,
    is_full_subsidy_case,
    normalize_subsidy_policy_identity,
)


class IdentityRule(StrEnum):
    CITIZEN = "citizen"
    SOCIAL = "social"
    NON_CITIZEN = "non_citizen"


@dataclass(frozen=True, slots=True)
class HourlyRates:
    covered: int
    excess: int

    def __post_init__(self):
        if type(self.covered) is not int or self.covered < 0 or type(self.excess) is not int or self.excess <= 0:
            raise ValueError("pricing_hourly_rate_invalid")


@dataclass(frozen=True, slots=True)
class CasePricingTerms:
    identity_name: str
    rule: IdentityRule
    subsidy_hours: Decimal
    client: HourlyRates
    payroll: HourlyRates
    deposit_service_days: int | None = None
    daily_subsidy_hours: Decimal | None = None

    def __post_init__(self):
        if not self.identity_name.strip() or len(self.identity_name) > 100:
            raise ValueError("pricing_identity_name_required")
        if self.identity_name != self.identity_name.strip():
            raise ValueError("pricing_identity_name_must_be_trimmed")
        if not isinstance(self.rule, IdentityRule):
            raise ValueError("pricing_identity_rule_invalid")
        days = self.deposit_service_days
        if days is not None and (type(days) is not int or not 0 <= days <= 2_147_483_647):
            raise ValueError("pricing_deposit_service_days_invalid")
        hours = Decimal(str(self.subsidy_hours))
        if not hours.is_finite() or hours < 0 or hours * 2 != (hours * 2).to_integral_value():
            raise ValueError("pricing_subsidy_hours_invalid")
        if self.rule is IdentityRule.NON_CITIZEN and hours != 0:
            raise ValueError("pricing_non_citizen_subsidy_hours_must_be_zero")
        raw_daily = self.daily_subsidy_hours
        if raw_daily is None:
            if self.rule is IdentityRule.NON_CITIZEN:
                daily = Decimal("0")
            elif self.identity_name == "補助市民" and self.rule is IdentityRule.CITIZEN:
                daily = Decimal("4")
            elif self.identity_name == "社福" and self.rule is IdentityRule.SOCIAL:
                daily = Decimal("8")
            else:
                daily = default_daily_subsidy_hour_cap(self.identity_name)
        else:
            daily = Decimal(str(raw_daily))
        if not daily.is_finite() or daily < 0 or daily > 24 or daily * 2 != (daily * 2).to_integral_value():
            raise ValueError("pricing_daily_subsidy_hours_invalid")
        if self.rule is IdentityRule.NON_CITIZEN and daily != 0:
            raise ValueError("pricing_non_citizen_daily_subsidy_hours_must_be_zero")
        if hours > 0 and (self.client.covered == 0 or self.payroll.covered == 0):
            raise ValueError("pricing_covered_rate_must_be_positive")
        if self.rule is IdentityRule.NON_CITIZEN:
            # Unused historical covered rates carry no entitlement or money.
            object.__setattr__(self, "client", HourlyRates(0, self.client.excess))
            object.__setattr__(self, "payroll", HourlyRates(0, self.payroll.excess))
        object.__setattr__(self, "subsidy_hours", hours)
        object.__setattr__(self, "daily_subsidy_hours", daily)

    def validate_subsidy_rates(self) -> None:
        """Guard new settings; historical unequal settings remain readable."""
        if self.client.covered != self.payroll.covered:
            raise ValueError("pricing_covered_rates_must_match")

    def split_hours(self, total: Decimal) -> tuple[Decimal, Decimal]:
        total = Decimal(str(total))
        if not total.is_finite() or total < 0:
            raise ValueError("pricing_service_hours_invalid")
        covered = min(total, self.subsidy_hours)
        return covered, total - covered

    def is_full_subsidy(
        self, total_hours: Decimal | None, *, floor_fee: Decimal | int | None = None,
        customer_self_pay_ntd: int | None = None,
    ) -> bool | None:
        if self.identity_name == "補助市民" and self.rule is IdentityRule.CITIZEN:
            # The same label denotes a general citizen in a bound legacy policy.
            return False
        return is_full_subsidy_case(
            self.identity_name, total_hours, self.subsidy_hours,
            floor_fee=floor_fee, customer_self_pay_ntd=customer_self_pay_ntd,
        )

    def is_full_subsidy_for_schedule(self, volume: DailyScheduleVolume, *, floor_fee: int) -> bool | None:
        allocation = allocate_subsidy_hours(
            volume, subsidy_limit=self.subsidy_hours, daily_subsidy_limit=self.daily_subsidy_hours,
        )
        return self.is_full_subsidy(
            allocation.covered_hours + allocation.excess_hours, floor_fee=floor_fee,
            customer_self_pay_ntd=int(allocation.excess_hours > 0),
        )

    def client_charge(self, hours: Decimal, consumed: Decimal = Decimal(0), *, apply_daily_cap: bool = True) -> int:
        volume: ServiceVolumeBasis = (
            DailyScheduleVolume(((Decimal(str(hours)), False),))
            if apply_daily_cap
            else HistoricalAggregateVolume(Decimal(str(hours)))
        )
        allocation = allocate_subsidy_hours(
            volume,
            subsidy_limit=self.subsidy_hours,
            daily_subsidy_limit=self.daily_subsidy_hours,
            consumed=consumed,
        )
        covered, excess = allocation.covered_hours, allocation.excess_hours
        amount = excess * self.client.excess
        if self.rule is not IdentityRule.SOCIAL:
            amount += covered * self.client.covered
        return whole_ntd(amount)

    def subsidy_return(
        self,
        total_hours: Decimal,
        *,
        service_days: int | None = None,
        daily_hours: Decimal | None = None,
    ) -> int:
        volume: ServiceVolumeBasis = (
            AgreedVolume(service_days, Decimal(str(daily_hours)))
            if service_days is not None and daily_hours is not None
            else HistoricalAggregateVolume(Decimal(str(total_hours)))
        )
        return self.subsidy_return_for_volume(volume)

    def subsidy_return_for_volume(self, volume: ServiceVolumeBasis) -> int:
        allocation = allocate_subsidy_hours(
            volume,
            subsidy_limit=self.subsidy_hours,
            daily_subsidy_limit=self.daily_subsidy_hours,
        )
        return whole_ntd(allocation.covered_hours * self.client.covered) if self.rule is IdentityRule.CITIZEN else 0

    def calculate_total_for_volume(self, volume: ServiceVolumeBasis, floor_fee: int) -> int:
        """Compute full service charge plus floor fee from canonical volume basis."""
        if type(floor_fee) is not int or floor_fee < 0:
            raise ValueError("pricing_floor_fee_invalid")
        allocation = allocate_subsidy_hours(
            volume,
            subsidy_limit=self.subsidy_hours,
            daily_subsidy_limit=self.daily_subsidy_hours,
        )
        amount = Decimal(floor_fee) + sum(
            (
                (seg.covered_hours * self.client.covered + seg.excess_hours * self.client.excess)
                * (2 if seg.double_pay else 1)
                for seg in allocation.segments
            ),
            Decimal(0),
        )
        return whole_ntd(amount)

@dataclass(frozen=True, slots=True)
class PricingPolicy:
    effective_on: date
    identities: tuple[CasePricingTerms, ...]
    twins_client: HourlyRates
    twins_payroll: HourlyRates
    indigenous_deposit_service_days: int | None = None

    def __post_init__(self):
        if type(self.effective_on) is not date or not self.identities:
            raise ValueError("pricing_policy_date_and_identities_required")
        names = tuple(item.identity_name for item in self.identities)
        days = self.indigenous_deposit_service_days
        if days is not None and (type(days) is not int or not 0 <= days <= 2_147_483_647):
            raise ValueError("pricing_indigenous_deposit_service_days_invalid")
        if len(set(names)) != len(names):
            raise ValueError("pricing_identity_names_must_be_unique")
        if {"低收入戶", "中低收入戶"}.intersection(names):
            raise ValueError("pricing_identity_alias_reserved")
        expected = ({"補助市民": IdentityRule.CITIZEN, "社福": IdentityRule.SOCIAL, "非市民": IdentityRule.NON_CITIZEN}
                    if self.uses_legacy_identity_names else
                    {"一般市民": IdentityRule.CITIZEN, "補助市民": IdentityRule.SOCIAL, "非市民": IdentityRule.NON_CITIZEN})
        if not set(expected).issubset(names):
            raise ValueError("pricing_existing_identities_required")
        if any(item.rule is not expected[item.identity_name] for item in self.identities if item.identity_name in expected):
            raise ValueError("pricing_existing_identity_rule_immutable")

    def for_case(self, identity: str, *, twins=False) -> CasePricingTerms:
        if self.uses_legacy_identity_names:
            # Bound historical policies retain the exact meaning of their stored keys.
            identity = {"一般市民": "補助市民", "低收入戶": "社福", "中低收入戶": "社福"}.get(identity, identity)
        else:
            identity = normalize_subsidy_policy_identity(identity)
        result = next((item for item in self.identities if item.identity_name == identity), None)
        if result is None:
            raise ValueError("pricing_identity_not_in_bound_policy")
        deposit_days = result.deposit_service_days
        if deposit_days is None and identity == "原住民":
            deposit_days = self.indigenous_deposit_service_days
        if not twins and deposit_days == result.deposit_service_days:
            return result
        return CasePricingTerms(result.identity_name, result.rule, result.subsidy_hours,
            self.twins_client if twins else result.client, self.twins_payroll if twins else result.payroll,
            deposit_days, result.daily_subsidy_hours)

    @property
    def uses_legacy_identity_names(self) -> bool:
        return "一般市民" not in {item.identity_name for item in self.identities} and any(
            item.identity_name == "社福" and item.rule is IdentityRule.SOCIAL for item in self.identities)

    def validate_current_identity_names(self) -> None:
        if self.uses_legacy_identity_names or any(item.identity_name == "社福" for item in self.identities):
            raise ValueError("pricing_policy_identity_names_outdated")

    def validate_subsidy_rates(self) -> None:
        for item in self.identities:
            item.validate_subsidy_rates()
        if self.twins_client.covered != self.twins_payroll.covered:
            raise ValueError("pricing_covered_rates_must_match")
        if self.twins_client.covered == 0:
            raise ValueError("pricing_covered_rate_must_be_positive")


def calculate_case_total_amount(
    terms: CasePricingTerms,
    service_hours: tuple[tuple[Decimal, bool], ...],
    floor_fee: int,
    *,
    apply_daily_cap: bool = True,
    consumed: Decimal = Decimal(0),
) -> int:
    """Full service charge before subsidy funding, plus the case's fixed fee.

    Funding rules change who pays; they do not remove covered service from T.
    Salary adjustments and cash receipts are not service-price components.
    """
    if type(floor_fee) is not int or floor_fee < 0:
        raise ValueError("pricing_floor_fee_invalid")
    allocation = allocate_subsidy_hours(
        DailyScheduleVolume(service_hours),
        subsidy_limit=terms.subsidy_hours,
        daily_subsidy_limit=terms.daily_subsidy_hours if apply_daily_cap else None,
        consumed=consumed,
    )
    amount = Decimal(floor_fee) + sum(
        (
            (seg.covered_hours * terms.client.covered + seg.excess_hours * terms.client.excess)
            * (2 if seg.double_pay else 1)
            for seg in allocation.segments
        ),
        Decimal(0),
    )
    return whole_ntd(amount)


def whole_ntd(value: Decimal) -> int:
    if not value.is_finite() or value != value.to_integral_value():
        raise ValueError("pricing_amount_must_be_whole_ntd")
    return int(value)


def calculate_holiday_premium(
    terms: CasePricingTerms,
    service_hours: tuple[tuple[Decimal, tuple[tuple[Decimal, Decimal], ...]], ...],
    *,
    payroll: bool = False,
    consumed: Decimal = Decimal(0),
) -> int:
    covered, excess = calculate_holiday_premium_amounts(
        terms, service_hours, payroll=payroll, consumed=consumed,
    )
    return whole_ntd(covered + excess)


def calculate_holiday_premium_amounts(
    terms: CasePricingTerms,
    service_hours: tuple[tuple[Decimal, tuple[tuple[Decimal, Decimal], ...]], ...],
    *,
    payroll: bool = False,
    consumed: Decimal = Decimal(0),
) -> tuple[Decimal, Decimal]:
    rates = terms.payroll if payroll else terms.client
    allocation = allocate_subsidy_hours(
        DailyScheduleVolume(tuple((hours, False) for hours, _ in service_hours)),
        subsidy_limit=terms.subsidy_hours,
        daily_subsidy_limit=terms.daily_subsidy_hours,
        consumed=consumed,
    )
    covered_amount = excess_amount = Decimal(0)
    for (_, segments), day in zip(service_hours, allocation.segments, strict=True):
        for offset, premium_hours in segments:
            covered = min(premium_hours, max(Decimal(0), day.covered_hours - offset))
            covered_amount += covered * rates.covered
            excess_amount += (premium_hours - covered) * rates.excess
    return covered_amount, excess_amount
