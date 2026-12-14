"""Pure filtering and paging for already projected finance case-list facts."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal, TypeAlias

from domains.client_finance.obligation_balance_projection import CustomerCollectionAmount
from domains.finance_import.statement_archive import CollectionProgress
from domains.orders.lifecycle import OrderLifecycleStatus
from subsystems.orders.core_stage_projection_query import project_core_stage_timeline
from subsystems.orders.stage_projection_query import OrderOperationalTimeline, OrderOperationalTimelinePage, StageProjectionQuery
from subsystems.orders.summary_query import OrderSummaryItem, OrderSummaryPage, OrderSummaryQueryRequest


CollectionStage: TypeAlias = Literal["deposit", "first", "second", "scheme"]
SubTab: TypeAlias = Literal["ongoing", "all"]
TimingFilter: TypeAlias = Literal["all", "action", "future"]
OrderStatusFilter: TypeAlias = Literal["in_service", "not_started", "completed", "terminated_without_service", "cancelled"]

_ORDER_STATUS_FILTERS: dict[OrderStatusFilter, frozenset[str]] = {
    "in_service": frozenset({OrderLifecycleStatus.IN_SERVICE, OrderLifecycleStatus.HISTORICAL_IN_SERVICE}),
    "not_started": frozenset({
        OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.PENDING_COMPLETION, OrderLifecycleStatus.DISCUSSION,
    }),
    "completed": frozenset({
        OrderLifecycleStatus.COMPLETED, OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
        OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
    }),
    "terminated_without_service": frozenset({
        OrderLifecycleStatus.ESTABLISHED_UNSERVED, OrderLifecycleStatus.HISTORICAL_UNSERVED,
    }),
    "cancelled": frozenset({OrderLifecycleStatus.CANCELLED}),
}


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
    historical_marked: bool = False


@dataclass(frozen=True)
class CaseListFilter:
    sub_tab: SubTab
    stage: CollectionStage | None
    timing: TimingFilter
    today: date
    order_status: OrderStatusFilter | None = None


def _is_match(row: CaseListFact, filters: CaseListFilter) -> bool:
    completed = row.ongoing_completed is True
    if filters.sub_tab == "ongoing":
        if row.historical_marked:
            return False
        if not row.timeline_known or not row.deposit_eligible:
            return False
        if row.accounting_read_failed:
            return True
        if completed:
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
    accounting_pending_reasons: tuple[str, ...] = ()
    scheme_pending_reason: str | None = None
    has_formal_obligations: bool = False
    historical_stages: bool = False
    full_subsidy: bool = False
    estimate_stage: Literal["rough", "detailed"] | None = None
    historical_marked: bool = False
    historical_marker_reason: str | None = None
    ongoing_blocking_reasons: tuple[str, ...] = ()
    customer_collection_and_plan_complete: bool = False


@dataclass(frozen=True, slots=True)
class CaseListSource:
    accounting: CaseListAccounting
    staff_parties: str | None = None
    accounting_read_failed: bool = False
    customer_collection: tuple[CustomerCollectionAmount, ...] = ()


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
    unresolved_accounting_case_nos: tuple[str, ...] = ()


_UNRESOLVED_CASE_LIMIT = 20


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
    rows: list[CaseListEntry] = []
    page_sources: dict[str, str] = {}
    total = unknown_timeline = unresolved_accounting = 0
    unresolved_case_nos: dict[str, None] = {}

    def entry(order: OrderSummaryItem, source: CaseListSource | None, failed: bool) -> CaseListEntry:
        primary = order.staff_display_label or order.scheduled_staff_display_label
        if not primary and not order.staff_name:
            primary = order.recommended_staff_display_label
        names = dict.fromkeys(
            name
            for value in (source.staff_parties if source is not None else None, primary, order.staff_name)
            if value
            for part in value.split("、")
            if (name := part.strip())
        )
        labelled = {name.partition(" ")[2] for name in names if " " in name}
        label = "、".join(name for name in names if name not in labelled) or order.recommended_staff_display_label
        return CaseListEntry(
            replace(order, staff_display_label=label),
            source.accounting if source is not None else None,
            failed,
        )

    allowed_statuses = _ORDER_STATUS_FILTERS[filters.order_status] if filters.order_status is not None else None
    for owner_batch in _walk_order_summaries(orders, query_text):
        order_batch = tuple(order for order in owner_batch
                            if allowed_statuses is None or order.order_status in allowed_statuses)
        if not order_batch:
            continue
        skipped_historical_settled = {
            item.case_no.casefold(): False
            for item in order_batch
            if filters.sub_tab == "ongoing" and item.order_status == OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED.value
        }
        ongoing_orders = tuple(
            item for item in order_batch
            if item.case_no.casefold() not in skipped_historical_settled
        )
        ongoing_case_nos = tuple(item.case_no for item in ongoing_orders)
        timeline_page = (
            timelines(StageProjectionQuery(len(ongoing_case_nos), case_nos=ongoing_case_nos))
            if ongoing_case_nos
            else OrderOperationalTimelinePage((), {}, None, "")
        )
        if timeline_page.next_cursor is not None:
            raise ValueError("case_list_timeline_batch_not_bounded")
        status_by_case = {
            **skipped_historical_settled,
            **{
                timeline.case_no.casefold(): (
                    False
                    if (
                        filters.sub_tab == "ongoing"
                        and getattr(timeline, "lifecycle_status", None) == OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED
                    )
                    else _deposit_entered(timeline)
                )
                for timeline in timeline_page.items
            },
        }
        sources = accounting({
            item.case_no: item.order_status for item in ongoing_orders if status_by_case.get(item.case_no.casefold()) is True
        }) if membership_needs_accounting and ongoing_orders else {}
        for order in order_batch:
            entered = status_by_case.get(order.case_no.casefold())
            source = sources.get(order.case_no)
            snapshot = source.accounting if source is not None else None
            progress = snapshot.collection_progress if snapshot is not None else None
            failed = membership_needs_accounting and entered is True and (
                source is None or source.accounting_read_failed
                or (progress is None and not source.accounting.ongoing_completed)
            )
            unknown_timeline += entered is None
            stage = progress.stage if progress is not None else None
            known_stage = stage if stage == 'deposit' or stage == 'first' or stage == 'second' or stage == 'scheme' else None
            fact = CaseListFact(
                order.case_no, entered is not None, entered is True,
                snapshot.ongoing_completed if snapshot is not None else None,
                known_stage,
                progress.sources_complete if progress is not None else None,
                date.fromisoformat(progress.due_date) if not failed and progress is not None and progress.due_date else None,
                accounting_read_failed=failed,
                historical_marked=snapshot.historical_marked if snapshot is not None else False,
            )
            if not _is_match(fact, filters):
                continue
            if failed:
                unresolved_accounting += 1
                if len(unresolved_case_nos) < _UNRESOLVED_CASE_LIMIT:
                    unresolved_case_nos[order.case_no] = None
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
        def source_failed(source: CaseListSource | None) -> bool:
            return source is None or source.accounting_read_failed

        for case_no in page_sources:
            if source_failed(sources.get(case_no)):
                unresolved_accounting += 1
                if len(unresolved_case_nos) < _UNRESOLVED_CASE_LIMIT:
                    unresolved_case_nos[case_no] = None
        shown = [
            entry(row.order, source, source_failed(source))
            for row in shown
            for source in (sources.get(row.order.case_no),)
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
    return FinanceCaseListPage(
        tuple(shown), total, unknown_timeline, unresolved_accounting, next_cursor,
        tuple(unresolved_case_nos),
    )
