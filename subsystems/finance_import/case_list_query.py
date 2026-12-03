"""Pure filtering and paging for already projected finance case-list facts."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal, TypeAlias

from domains.finance_import.statement_archive import CollectionProgress
from subsystems.orders.core_stage_projection_query import project_core_stage_timeline
from subsystems.orders.stage_projection_query import OrderOperationalTimeline, OrderOperationalTimelinePage, StageProjectionQuery
from subsystems.orders.summary_query import OrderSummaryItem, OrderSummaryPage, OrderSummaryQueryRequest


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
class CaseListFilter:
    sub_tab: SubTab
    stage: CollectionStage | None
    timing: TimingFilter
    today: date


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


@dataclass(frozen=True, slots=True)
class CaseListAccounting:
    case_total_ntd: int | None
    collection_progress: CollectionProgress | None
    ongoing_completed: bool


@dataclass(frozen=True, slots=True)
class CaseListSource:
    accounting: CaseListAccounting
    staff_parties: str | None = None


@dataclass(frozen=True, slots=True)
class CaseListEntry:
    order: OrderSummaryItem
    accounting: CaseListAccounting | None
    accounting_read_failed: bool
    client_line_bound: bool = False
    client_line_name: str | None = None


@dataclass(frozen=True, slots=True)
class FinanceCaseListPage:
    items: tuple[CaseListEntry, ...]
    total_count: int
    unknown_timeline_count: int
    unresolved_accounting_count: int
    next_cursor: str | None


def _walk_order_summaries(
    read: Callable[[OrderSummaryQueryRequest], OrderSummaryPage], query_text: str | None,
) -> Iterator[tuple[OrderSummaryItem, ...]]:
    cursor = None
    while True:
        page = read(OrderSummaryQueryRequest(100, cursor, query_text))
        yield page.items
        if page.next_cursor is None:
            return
        if not page.items or page.next_cursor == cursor:
            raise ValueError("case_list_order_cursor_invalid")
        cursor = page.next_cursor


def _walk_timelines(read: Callable[[StageProjectionQuery], OrderOperationalTimelinePage]) -> Iterator[OrderOperationalTimeline]:
    cursor = None
    while True:
        page = read(StageProjectionQuery(100, cursor))
        yield from page.items
        if page.next_cursor is None:
            return
        if not page.items or page.next_cursor == cursor:
            raise ValueError("case_list_timeline_cursor_invalid")
        cursor = page.next_cursor


def _deposit_entered(source: OrderOperationalTimeline) -> bool:
    timeline = project_core_stage_timeline(source)
    return ((timeline.current_core_stage_ordinal or 0) >= 8
            or (timeline.historical_current_owner_stage_ordinal or 0) >= 8
            or (len(timeline.core_stages) >= 8 and timeline.core_stages[7].status == "completed"))


def query_finance_case_list_page(
    orders: Callable[[OrderSummaryQueryRequest], OrderSummaryPage],
    timelines: Callable[[StageProjectionQuery], OrderOperationalTimelinePage],
    accounting: Callable[[dict[str, str]], dict[str, CaseListSource | None]],
    filters: CaseListFilter,
    *, query_text: str | None, after_case_no: str | None, page_size: int,
    client_line_names: Callable[[tuple[str, ...]], dict[str, tuple[bool, str | None]]] | None = None,
) -> FinanceCaseListPage:
    """Stream searched owner pages in case order, keeping only the requested display page."""
    if not 1 <= page_size <= 100:
        raise ValueError("case_list_page_size_invalid")
    membership_needs_accounting = filters.sub_tab == "ongoing" or filters.stage is not None or filters.timing != "all"
    timeline_source = _walk_timelines(timelines)
    timeline = None
    timeline_started = False
    rows: list[CaseListEntry] = []
    page_sources: dict[str, str] = {}
    total = unknown_timeline = unresolved_accounting = 0

    def entry(order: OrderSummaryItem, source: CaseListSource | None, failed: bool) -> CaseListEntry:
        label = (source.staff_parties if source is not None else None) or order.staff_name
        return CaseListEntry(
            replace(order, staff_display_label=label),
            source.accounting if source is not None else None,
            failed,
        )

    for order_batch in _walk_order_summaries(orders, query_text):
        status_by_case: dict[str, bool | None] = {}
        if order_batch and not timeline_started:
            timeline = next(timeline_source, None)
            timeline_started = True
        for order in order_batch:
            key = order.case_no.casefold()
            while timeline is not None and timeline.case_no.casefold() < key:
                timeline = next(timeline_source, None)
            known = timeline is not None and timeline.case_no.casefold() == key
            status_by_case[order.case_no] = _deposit_entered(timeline) if known and timeline is not None else None
        sources = accounting({
            item.case_no: item.order_status for item in order_batch if status_by_case[item.case_no] is True
        }) if membership_needs_accounting else {}
        for order in order_batch:
            entered = status_by_case[order.case_no]
            source = sources.get(order.case_no)
            snapshot = source.accounting if source is not None else None
            progress = snapshot.collection_progress if snapshot is not None else None
            failed = membership_needs_accounting and entered is True and (
                snapshot is None or progress is None
            )
            unknown_timeline += entered is None
            unresolved_accounting += failed
            fact = CaseListFact(
                order.case_no, entered is not None, entered is True,
                snapshot.ongoing_completed if snapshot is not None else None,
                progress.stage if progress is not None else None,
                progress.sources_complete if progress is not None else None,
                date.fromisoformat(progress.due_date) if progress is not None and progress.due_date else None,
                accounting_read_failed=failed,
            )
            if not _is_match(fact, filters):
                continue
            total += 1
            if after_case_no is not None and order.case_no.casefold() <= after_case_no.casefold():
                continue
            if len(rows) <= page_size:
                if not membership_needs_accounting and len(rows) < page_size:
                    # The All tab has no stage eligibility gate: the drawer can read
                    # formal accounting even when the operational timeline is absent.
                    page_sources[order.case_no] = order.order_status
                rows.append(entry(order, source, failed))
    next_cursor = rows[page_size - 1].order.case_no if len(rows) > page_size else None
    shown = rows[:page_size]
    if page_sources:
        sources = accounting(page_sources)
        unresolved_accounting = sum(sources.get(case_no) is None for case_no in page_sources)
        shown = [
            entry(row.order, sources.get(row.order.case_no), sources.get(row.order.case_no) is None)
            if row.order.case_no in page_sources else row
            for row in shown
        ]
    if client_line_names is not None and shown:
        line_by_case = client_line_names(tuple(row.order.case_no for row in shown))
        shown = [
            replace(
                row,
                client_line_bound=line_by_case.get(row.order.case_no, (False, None))[0],
                client_line_name=line_by_case.get(row.order.case_no, (False, None))[1],
            )
            for row in shown
        ]
    return FinanceCaseListPage(tuple(shown), total, unknown_timeline, unresolved_accounting, next_cursor)
