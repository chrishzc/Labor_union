"""
File: subsidy_coverage.py
Description: 定義補助政策身分別正規化與預設時數上限及費率對照。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


_ZERO = Decimal("0")
_SUBSIDY_HOUR_CAPS = {
    "一般市民": Decimal("40"),
    "補助市民": Decimal("120"),
    "原住民": Decimal("80"),
    "非市民": _ZERO,
}
_DAILY_SUBSIDY_HOUR_CAPS = {
    "一般市民": Decimal("4"),
    "補助市民": Decimal("8"),
    "原住民": Decimal("8"),
    "非市民": _ZERO,
}
_SUBSIDY_CLAIM_HOURLY_RATES = {
    "一般市民": Decimal("300"),
    "補助市民": Decimal("350"),
    "原住民": Decimal("350"),
    "非市民": _ZERO,
}
_POLICY_IDENTITY_BY_SOURCE_IDENTITY = {
    "社福": "補助市民",
    "低收入戶": "補助市民",
    "中低收入戶": "補助市民",
    "原民": "原住民",
    "原住民市民": "原住民",
}


@dataclass(frozen=True, slots=True)
class DailyScheduleVolume:
    """Explicit per-day service hours with double-pay flags."""

    days: tuple[tuple[Decimal, bool], ...]


@dataclass(frozen=True, slots=True)
class AgreedVolume:
    """Unscheduled contract estimate defined by agreed days and daily hours."""

    service_days: int
    daily_hours: Decimal


@dataclass(frozen=True, slots=True)
class HistoricalAggregateVolume:
    """Historical total service hours without per-day schedule; never daily-capped."""

    total_hours: Decimal


ServiceVolumeBasis = DailyScheduleVolume | AgreedVolume | HistoricalAggregateVolume


@dataclass(frozen=True, slots=True)
class SubsidyAllocationSegment:
    hours: Decimal
    covered_hours: Decimal
    excess_hours: Decimal
    double_pay: bool = False


@dataclass(frozen=True, slots=True)
class SubsidyAllocationResult:
    segments: tuple[SubsidyAllocationSegment, ...]
    covered_hours: Decimal
    excess_hours: Decimal
    consumed_after: Decimal


def allocate_subsidy_hours(
    volume: ServiceVolumeBasis,
    *,
    subsidy_limit: Decimal,
    daily_subsidy_limit: Decimal | None = None,
    consumed: Decimal = _ZERO,
) -> SubsidyAllocationResult:
    """Split service hours into covered vs. excess using one canonical rule."""
    limit = Decimal(str(subsidy_limit))
    current_consumed = Decimal(str(consumed))
    if not limit.is_finite() or limit < _ZERO or not current_consumed.is_finite() or current_consumed < _ZERO:
        raise ValueError("pricing_subsidy_hours_invalid")

    if isinstance(volume, HistoricalAggregateVolume):
        hours = Decimal(str(volume.total_hours))
        if not hours.is_finite() or hours < _ZERO:
            raise ValueError("pricing_service_hours_invalid")
        covered = min(hours, max(_ZERO, limit - current_consumed))
        excess = hours - covered
        return SubsidyAllocationResult(
            segments=(SubsidyAllocationSegment(hours, covered, excess, False),),
            covered_hours=covered,
            excess_hours=excess,
            consumed_after=current_consumed + covered,
        )

    if isinstance(volume, AgreedVolume):
        if type(volume.service_days) is not int or volume.service_days < 0:
            raise ValueError("pricing_service_days_invalid")
        daily_hours = Decimal(str(volume.daily_hours))
        if not daily_hours.is_finite() or daily_hours < _ZERO:
            raise ValueError("pricing_service_hours_invalid")
        day_entries = tuple((daily_hours, False) for _ in range(volume.service_days))
    elif isinstance(volume, DailyScheduleVolume):
        day_entries = volume.days
    else:
        raise TypeError("unsupported service volume basis")

    daily_cap = None if daily_subsidy_limit is None else Decimal(str(daily_subsidy_limit))
    if daily_cap is not None and (not daily_cap.is_finite() or daily_cap < _ZERO):
        raise ValueError("pricing_daily_subsidy_hours_invalid")

    segments: list[SubsidyAllocationSegment] = []
    total_covered = _ZERO
    total_excess = _ZERO
    for raw_hours, double_pay in day_entries:
        hours = Decimal(str(raw_hours))
        if not hours.is_finite() or hours < _ZERO:
            raise ValueError("pricing_service_hours_invalid")
        cap = hours if daily_cap is None else daily_cap
        covered = min(hours, cap, max(_ZERO, limit - current_consumed))
        excess = hours - covered
        segments.append(SubsidyAllocationSegment(hours, covered, excess, double_pay))
        total_covered += covered
        total_excess += excess
        current_consumed += covered

    return SubsidyAllocationResult(
        segments=tuple(segments),
        covered_hours=total_covered,
        excess_hours=total_excess,
        consumed_after=current_consumed,
    )


@dataclass(frozen=True, slots=True)
class SubsidyCoverage:
    """Coverage result; eligibility never itself states a client amount."""

    identity_status: str
    total_service_hours: Decimal
    subsidy_hours: Decimal
    self_pay_service_hours: Decimal
    client_floor_fee: Decimal
    subsidy_claim_hourly_rate: Decimal

    @property
    def is_full_subsidy_order(self) -> bool:
        return is_full_subsidy_case(
            self.identity_status, self.total_service_hours, self.subsidy_hours,
            floor_fee=self.client_floor_fee,
        ) is True


def derive_subsidy_coverage(
    identity_status: str,
    total_service_hours: Decimal,
    client_floor_fee: Decimal,
    *,
    service_days: int | None = None,
    daily_service_hours: Decimal | None = None,
    daily_hours_sequence: tuple[Decimal, ...] | None = None,
) -> SubsidyCoverage:
    """Derive capped subsidy hours and the self-pay portion of a service case."""
    policy_identity_status = normalize_subsidy_policy_identity(identity_status)
    if policy_identity_status not in _SUBSIDY_HOUR_CAPS:
        raise ValueError("unsupported identity_status")
    if total_service_hours < _ZERO:
        raise ValueError("total_service_hours cannot be negative")
    if client_floor_fee < _ZERO:
        raise ValueError("client_floor_fee cannot be negative")
    hour_cap = _SUBSIDY_HOUR_CAPS[policy_identity_status]
    daily_cap = _DAILY_SUBSIDY_HOUR_CAPS[policy_identity_status]
    if daily_hours_sequence is not None:
        raw_subsidy_hours = sum(
            (min(Decimal(str(day_hours)), daily_cap) for day_hours in daily_hours_sequence),
            _ZERO,
        )
    elif service_days is not None and daily_service_hours is not None:
        raw_subsidy_hours = Decimal(service_days) * min(Decimal(str(daily_service_hours)), daily_cap)
    else:
        raw_subsidy_hours = total_service_hours
    subsidy_hours = min(hour_cap, raw_subsidy_hours)
    return SubsidyCoverage(
        policy_identity_status,
        total_service_hours,
        subsidy_hours,
        total_service_hours - subsidy_hours,
        client_floor_fee,
        _SUBSIDY_CLAIM_HOURLY_RATES[policy_identity_status],
    )


def normalize_subsidy_policy_identity(identity_status: str) -> str:
    """Map recorded low-income identities to their approved subsidy policy."""
    identity_status = identity_status.strip()
    return _POLICY_IDENTITY_BY_SOURCE_IDENTITY.get(identity_status, identity_status)


def default_subsidy_hour_cap(identity_status: str) -> Decimal:
    """Return the default statutory subsidy hour cap for a normalized identity."""
    return _SUBSIDY_HOUR_CAPS.get(normalize_subsidy_policy_identity(identity_status), _ZERO)


def default_daily_subsidy_hour_cap(identity_status: str) -> Decimal:
    """Return the default daily subsidy hour cap for a normalized identity."""
    return _DAILY_SUBSIDY_HOUR_CAPS.get(normalize_subsidy_policy_identity(identity_status), _ZERO)


def is_full_subsidy_case(
    identity_status: str | None, service_hours: Decimal | None, subsidy_limit: Decimal | None,
    *, floor_fee: Decimal | int | None = None, customer_self_pay_ntd: int | None = None,
) -> bool | None:
    """Resolve full coverage from applicable hours and any known self-pay amounts."""
    if identity_status is None:
        return None
    identity = normalize_subsidy_policy_identity(identity_status)
    if identity not in _SUBSIDY_HOUR_CAPS:
        return None
    if identity not in {"補助市民", "原住民"}:
        return False
    if (floor_fee is not None and floor_fee != 0) or (
        customer_self_pay_ntd is not None and customer_self_pay_ntd > 0
    ):
        return False
    if service_hours is None or subsidy_limit is None:
        return None
    hours, limit = Decimal(str(service_hours)), Decimal(str(subsidy_limit))
    if not hours.is_finite() or not limit.is_finite() or hours < 0 or limit < 0:
        raise ValueError("full_subsidy_hours_invalid")
    return 0 < hours <= limit


def is_full_subsidy_client_cash_reconciled(
    *, unpaid_receivable_ntd: int, net_received_ntd: int, open_general_refund_ntd: int,
    net_general_refunded_ntd: int, has_subsidy_return_conflict: bool,
) -> bool:
    return (
        unpaid_receivable_ntd == 0
        and net_received_ntd >= 0
        and net_received_ntd == open_general_refund_ntd + net_general_refunded_ntd
        and not has_subsidy_return_conflict
    )


@dataclass(frozen=True, slots=True)
class FullSubsidyCashSettlement:
    before_unpaid_receivable_ntd: int
    after_unpaid_receivable_ntd: int
    before_open_general_refund_ntd: int
    after_open_general_refund_ntd: int


@dataclass(frozen=True, slots=True)
class FullSubsidyClientCash:
    unpaid_receivable_ntd: int
    net_received_ntd: int
    open_general_refund_ntd: int
    net_general_refunded_ntd: int
    has_subsidy_return_conflict: bool
    unsupported_history: bool = False

    @property
    def reconciled(self) -> bool:
        return not self.unsupported_history and is_full_subsidy_client_cash_reconciled(
            unpaid_receivable_ntd=self.unpaid_receivable_ntd,
            net_received_ntd=self.net_received_ntd,
            open_general_refund_ntd=self.open_general_refund_ntd,
            net_general_refunded_ntd=self.net_general_refunded_ntd,
            has_subsidy_return_conflict=self.has_subsidy_return_conflict,
        )

    @property
    def can_settle(self) -> bool:
        return (
            not self.unsupported_history
            and not self.has_subsidy_return_conflict
            and self.net_received_ntd > 0
            and 0 <= self.net_general_refunded_ntd <= self.net_received_ntd
        )

    @property
    def settlement(self) -> FullSubsidyCashSettlement:
        return FullSubsidyCashSettlement(
            self.unpaid_receivable_ntd, 0, self.open_general_refund_ntd,
            self.net_received_ntd - self.net_general_refunded_ntd,
        )


__all__ = [
    "AgreedVolume",
    "DailyScheduleVolume",
    "FullSubsidyCashSettlement",
    "FullSubsidyClientCash",
    "HistoricalAggregateVolume",
    "ServiceVolumeBasis",
    "SubsidyAllocationResult",
    "SubsidyAllocationSegment",
    "SubsidyCoverage",
    "allocate_subsidy_hours",
    "default_daily_subsidy_hour_cap",
    "default_subsidy_hour_cap",
    "derive_subsidy_coverage",
    "normalize_subsidy_policy_identity",
    "is_full_subsidy_case",
    "is_full_subsidy_client_cash_reconciled",
]


DEFAULT_ADVANCE_START_ROC_YEAR = 116
SYSTEM_DEFAULT_SUBSIDY_PLAN_ACTOR = "system_default"
SYSTEM_DEFAULT_ADVANCE_OPERATION_PREFIX = "system-default-advance"


def is_default_advance_case_no(case_no: str) -> bool:
    """Return True iff case_no starts with a 3-digit ROC year >= 116 (excludes A* non-citizen)."""
    prefix = str(case_no).strip()[:3]
    return len(prefix) == 3 and prefix.isascii() and prefix.isdigit() and int(prefix) >= DEFAULT_ADVANCE_START_ROC_YEAR


def should_seed_default_advance_subsidy_plan(
    *,
    case_no: str,
    identity_status: str | None,
    subsidy_ntd: int | None,
    full_subsidy: bool | None,
    existing_plan_version: int,
) -> bool:
    """Decide whether a new case qualifies for automatic default scheme='advance'."""
    if existing_plan_version != 0:
        return False
    if not is_default_advance_case_no(case_no):
        return False
    if identity_status is None or identity_status.strip() == "非市民":
        return False
    if full_subsidy is not False:
        return False
    return subsidy_ntd is not None and subsidy_ntd > 0
