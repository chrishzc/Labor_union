"""Pure filtering and paging for already projected finance case-list facts."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal, TypeAlias


CollectionStage: TypeAlias = Literal["deposit", "first", "second", "scheme"]
SubTab: TypeAlias = Literal["ongoing", "all"]
TimingFilter: TypeAlias = Literal["all", "action", "future"]


@dataclass(frozen=True)
class CaseListFact:
    """One projected case, preserving absent owner facts as unknown values."""

    case_no: str
    timeline_known: bool
    deposit_eligible: bool
    ongoing_completed: bool | None
    stage: CollectionStage | None
    sources_complete: bool | None
    due_date: date | None
    accounting_read_failed: bool = False


@dataclass(frozen=True)
class CaseListSuccess:
    rows: tuple[CaseListFact, ...]


@dataclass(frozen=True)
class CaseListFailure:
    """The full source read failed; this must not be confused with zero rows."""

    reason: str


CaseListRead: TypeAlias = CaseListSuccess | CaseListFailure


@dataclass(frozen=True)
class CaseListFilter:
    sub_tab: SubTab
    stage: CollectionStage | None
    timing: TimingFilter
    today: date


@dataclass(frozen=True)
class CaseListPage:
    rows: tuple[CaseListFact, ...]
    total_count: int
    unknown_timeline_count: int
    unresolved_accounting_count: int
    offset: int
    limit: int


@dataclass(frozen=True)
class CaseListQueryFailure:
    reason: str


CaseListQueryResult: TypeAlias = CaseListPage | CaseListQueryFailure


def _is_match(row: CaseListFact, filters: CaseListFilter) -> bool:
    completed = row.ongoing_completed is True
    if filters.sub_tab == "ongoing":
        if completed or not row.timeline_known or not row.deposit_eligible:
            return False

    if filters.stage is not None and row.stage != filters.stage:
        return False

    if filters.timing != "all":
        if completed:
            return False
        if row.stage == "scheme":
            state = "unknown"
        elif row.sources_complete is not True or row.due_date is None:
            state = "unknown"
        elif row.due_date > filters.today:
            state = "future"
        else:
            state = "action"
        if filters.timing == "future" and state != "future":
            return False
        if filters.timing == "action" and state == "future":
            return False

    return True


def query_case_list(
    source: CaseListRead,
    filters: CaseListFilter,
    *,
    offset: int,
    limit: int,
) -> CaseListQueryResult:
    """Filter all source rows before calculating count and slicing one page."""
    if isinstance(source, CaseListFailure):
        return CaseListQueryFailure(source.reason)
    if offset < 0 or limit < 0:
        raise ValueError("offset and limit must be non-negative")

    matching = tuple(row for row in source.rows if _is_match(row, filters))
    unknown_timeline_count = sum(not row.timeline_known for row in source.rows)
    return CaseListPage(
        rows=matching[offset : offset + limit],
        total_count=len(matching),
        unknown_timeline_count=unknown_timeline_count,
        unresolved_accounting_count=sum(row.accounting_read_failed for row in source.rows),
        offset=offset,
        limit=limit,
    )
