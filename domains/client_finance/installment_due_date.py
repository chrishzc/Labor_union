"""Manual installment date correction; no authority to edit monetary terms."""
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Literal


class InstallmentDueDateConflict(ValueError):
    pass


class InstallmentDueDateNotFound(ValueError):
    pass


@dataclass(frozen=True)
class InstallmentDueDateFact:
    obligation_identity: str
    obligation_type: str
    direction: str
    due_date: date | None
    status: str
    amount_due_ntd: int
    nominal_ntd: int
    mutable: bool


@dataclass(frozen=True)
class InstallmentDueDateCandidate:
    obligation_identity: str
    obligation_type: Literal["first", "second"]
    due_date: date | None


def eligible_due_date_candidates(
    facts: tuple[InstallmentDueDateFact, ...], *, historical: bool, root_closed: bool, has_terms: bool,
) -> tuple[InstallmentDueDateCandidate, ...]:
    if historical or root_closed or not has_terms:
        return ()
    # A stage has one authoritative terms date; never guess which of several
    # noncancelled obligations owns that date.
    active = tuple(row for row in facts if row.direction == "receivable_from_client"
                   and row.obligation_type in ("first", "second") and row.status != "cancelled")
    counts = Counter(row.obligation_type for row in active)
    return tuple(
        InstallmentDueDateCandidate(row.obligation_identity, row.obligation_type, row.due_date)
        for row in active
        if row.status == "open" and row.mutable and row.amount_due_ntd == row.nominal_ntd > 0
        and counts[row.obligation_type] == 1
    )
