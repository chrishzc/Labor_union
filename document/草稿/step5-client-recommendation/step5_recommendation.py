"""Standalone reference adapted from Muse's revised Step 5 draft.

These interfaces are synthetic. Product wiring must reuse the Finance owner
and the existing F41 store. Do not import this as a second production calculator.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Iterable, Protocol


@dataclass(frozen=True)
class EstimateInput:
    # Callers pass the amounts already resolved by existing pricing policy.
    # A waived service day is zero; waived floor fee is zero as well.
    daily_client_amounts: tuple[Decimal, ...]
    deposit_days: int
    floor_fee: Decimal


@dataclass(frozen=True)
class Estimate:
    deposit: Decimal
    first: Decimal
    second: Decimal

    @property
    def total(self) -> Decimal:
        return self.deposit + self.first + self.second


def estimate(terms: EstimateInput) -> Estimate:
    """Project a single contract preview, with no writes or holiday multiplier.

    The caller supplies the Step 5 baseline appropriate to the existing policy,
    including the day basis it selects. Never infer rates or fee exemptions here.
    """
    if type(terms.deposit_days) is not int or terms.deposit_days < 0:
        raise ValueError("deposit_days")
    if any(not a.is_finite() or a < 0 for a in (*terms.daily_client_amounts, terms.floor_fee)):
        raise ValueError("invalid amount")
    days = terms.daily_client_amounts
    end = min(terms.deposit_days, len(days))
    first_end = end + 15
    zero = Decimal(0)
    return Estimate(
        sum(days[:end], zero) + terms.floor_fee,
        sum(days[end:first_end], zero),
        sum(days[first_end:], zero),
    )


@dataclass(frozen=True)
class NationalHoliday:
    day: date
    name: str
    double_pay_enabled: bool = False


def special_leave_text(
    start: date, end: date, existing_leave: Iterable[str], holidays: Iterable[NationalHoliday]
) -> tuple[str, ...]:
    """One conditions text for both recipients; not a write to rest dates."""
    if end < start:
        raise ValueError("service interval")
    return (
        *existing_leave,
        *(
            f"{h.day.isoformat()} {h.name}：服務區間內國定假日，是否服務依雙方議定"
            for h in sorted(holidays, key=lambda h: h.day)
            if start <= h.day <= end
        ),
    )


class ExistingContractNote(Protocol):
    existing_contract_note: str


def read_contract_note(store: ExistingContractNote) -> str:
    return store.existing_contract_note


def save_contract_note(store: ExistingContractNote, text: str) -> None:
    store.existing_contract_note = text


def line_send_text(custom: str) -> str:
    return custom
