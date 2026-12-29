"""Immutable physical-to-financial service attribution.

A financial source day remains one pricing/cap unit even when Scheduling
splits it across physical dates or later transfers the unserved fragments.
A verified owner-changing workflow supplies payee identities explicitly;
the effective schedule owner is not proof of financial entitlement.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from shared_kernel.validation import require_canonical_text, require_positive_integer


@dataclass(frozen=True, slots=True)
class FinancialServiceSlice:
    source_assignment_identity: str
    source_date: date
    source_day_hours: Decimal
    offset: Decimal
    hours: Decimal
    effective_date: date
    effective_staff_id: int
    payee_assignment_identity: str
    payee_staff_id: int
    double_pay: bool
    source_staff_id: int

    def __post_init__(self) -> None:
        for value in (self.source_assignment_identity, self.payee_assignment_identity):
            require_canonical_text(value, "financial assignment identity", 191)
        for value in (self.source_staff_id, self.effective_staff_id, self.payee_staff_id):
            require_positive_integer(value, "service slice staff identity")
        if type(self.source_date) is not date or type(self.effective_date) is not date:
            raise ValueError("financial_service_slice_date_invalid")
        for value in (self.source_day_hours, self.offset, self.hours):
            if (not isinstance(value, Decimal) or not value.is_finite()
                    or value * 2 != (value * 2).to_integral_value()):
                raise ValueError("financial_service_slice_hours_invalid")
        if (not 0 < self.source_day_hours <= 24 or self.offset < 0 or self.hours <= 0
                or self.offset + self.hours > self.source_day_hours):
            raise ValueError("financial_service_slice_hours_invalid")
        if type(self.double_pay) is not bool:
            raise ValueError("financial_service_slice_holiday_invalid")

    def canonical_payload(self) -> dict[str, object]:
        return {
            "source_assignment_identity": self.source_assignment_identity,
            "source_date": self.source_date.isoformat(),
            "source_day_hours": str(self.source_day_hours),
            "offset": str(self.offset),
            "hours": str(self.hours),
            "effective_date": self.effective_date.isoformat(),
            "effective_staff_id": self.effective_staff_id,
            "payee_assignment_identity": self.payee_assignment_identity,
            "payee_staff_id": self.payee_staff_id,
            "double_pay": self.double_pay,
            "source_staff_id": self.source_staff_id,
        }


def validate_financial_service_slices(
    slices: tuple[FinancialServiceSlice, ...], *, complete_source_days: bool = True,
) -> dict[date, tuple[FinancialServiceSlice, ...]]:
    """Validate unique cap units, immutable source quantities, and nonoverlap.

    A merge may place slices from different source days on one effective
    date; a split may assign one source day to different verified payees.
    Never infer either relationship from chronological date counts.
    """
    grouped: dict[date, list[FinancialServiceSlice]] = {}
    physical_staff: dict[date, int] = {}
    payee_staff: dict[str, int] = {}
    for row in slices:
        if physical_staff.setdefault(row.effective_date, row.effective_staff_id) != row.effective_staff_id:
            raise ValueError("financial_service_slice_effective_owner_conflict")
        if payee_staff.setdefault(row.payee_assignment_identity, row.payee_staff_id) != row.payee_staff_id:
            raise ValueError("financial_service_slice_payee_conflict")
        grouped.setdefault(row.source_date, []).append(row)
    result = {}
    for day, rows in sorted(grouped.items()):
        ordered = tuple(sorted(rows, key=lambda row: row.offset))
        first = ordered[0]
        end = Decimal(0)
        for row in ordered:
            if ((row.source_assignment_identity, row.source_staff_id, row.source_day_hours)
                    != (first.source_assignment_identity, first.source_staff_id, first.source_day_hours)):
                raise ValueError("financial_service_slice_source_conflict")
            if row.offset < end or (complete_source_days and row.offset != end):
                raise ValueError("financial_service_slice_source_coverage")
            end = row.offset + row.hours
        if complete_source_days and end != first.source_day_hours:
            raise ValueError("financial_service_slice_source_coverage")
        result[day] = ordered
    return result
