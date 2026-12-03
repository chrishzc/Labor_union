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


def is_full_subsidy_case(identity_status: str | None, service_hours: Decimal | None,
                         subsidy_limit: Decimal | None) -> bool | None:
    """FULL-01: use the case's effective limit, never a fixed identity threshold."""
    if identity_status is None:
        return None
    identity = normalize_subsidy_policy_identity(identity_status)
    if identity not in _SUBSIDY_HOUR_CAPS:
        return None
    if identity not in {"補助市民", "原住民"}:
        return False
    if service_hours is None or subsidy_limit is None:
        return None
    hours, limit = Decimal(str(service_hours)), Decimal(str(subsidy_limit))
    if not hours.is_finite() or not limit.is_finite() or hours < 0 or limit < 0:
        raise ValueError("full_subsidy_hours_invalid")
    return 0 < hours <= limit


__all__ = [
    "SubsidyCoverage",
    "default_daily_subsidy_hour_cap",
    "default_subsidy_hour_cap",
    "derive_subsidy_coverage",
    "normalize_subsidy_policy_identity",
    "is_full_subsidy_case",
]
