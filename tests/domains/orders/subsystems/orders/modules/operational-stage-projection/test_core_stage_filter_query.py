"""Focused tests for Beta core-stage server-side filters, counts, and pagination."""

from dataclasses import replace
from datetime import datetime, timezone
from typing import Literal

import pytest

from domains.orders.lifecycle import OrderLifecycleStatus
from subsystems.orders.core_stage_filter_query import (
    CoreStageProjectionFilterQuery,
    query_core_stage_page,
)
from subsystems.orders.core_stage_projection_query import CoreStageProjectionContractError
from subsystems.orders.stage_projection_query import (
    AvailableAction,
    MAXIMUM_PAGE_SIZE,
    OrderOperationalTimeline,
    OrderOperationalTimelinePage,
    ProjectionNotice,
    SettlementProjection,
    SopStepProjection,
    SourceLineage,
    StageProjection,
)


_AT = datetime(2026, 9, 2, 8, 0, tzinfo=timezone.utc)
_DIGEST = "a" * 64
_STAGE_CODES = (
    "intake_terms",
    "matching_willingness",
    "client_review",
    "contract_deposit",
    "date_confirmation",
    "active_service",
    "settlement_payout",
)
_STEP_CODES = (
    "intake_validation",
    "matching_pool",
    "caregiver_line_delivery",
    "caregiver_willingness_reply",
    "formal_recommendation",
    "external_signing_dispatch",
    "external_signing_completion",
    "deposit_settlement",
    "confirmed_service_dates",
    "formal_service",
    "settlement_close",
)


def _source(owner: str, identity: str) -> SourceLineage:
    return SourceLineage(owner, identity, 1)


def _stage(ordinal: int, code: str, *, settlement=()) -> StageProjection:
    return StageProjection(
        ordinal=ordinal,
        code=code,
        label=code,
        owner=f"owner-{code}",
        status="completed",
        source=_source(f"source-{code}", f"{code}:1"),
        occurred_at=_AT,
        blockers=(),
        warnings=(),
        available_actions=(AvailableAction(f"read.{code}", "GET", f"/read/{code}"),),
        availability_reason=None,
        settlement=settlement,
    )


def _step(
    ordinal: int,
    *,
    status: str = "completed",
    blockers: tuple[ProjectionNotice, ...] = (),
    warnings: tuple[ProjectionNotice, ...] = (),
) -> SopStepProjection:
    return SopStepProjection(
        ordinal=ordinal,
        code=_STEP_CODES[ordinal - 1],
        label=_STEP_CODES[ordinal - 1],
        owner=f"step-owner-{ordinal}",
        status=status,
        occurred_at=_AT,
        blockers=blockers,
        warnings=warnings,
        available_actions=(),
        availability_reason=None,
    )


def _timeline(
    case_no: str,
    *,
    lifecycle: OrderLifecycleStatus = OrderLifecycleStatus.IN_SERVICE,
    current_step: int | None = 10,
    step10_status: str = "in_progress",
    step10_blockers: tuple[ProjectionNotice, ...] = (),
    step10_warnings: tuple[ProjectionNotice, ...] = (),
) -> OrderOperationalTimeline:
    settlement = (
        SettlementProjection(
            "service_completion",
            "completed",
            _source("Orders", f"service-completion:{case_no}"),
            _AT,
            None,
        ),
        SettlementProjection(
            "client_settlement",
            "completed",
            _source("Client Finance", f"client-settlement:{case_no}"),
            _AT,
            None,
        ),
        SettlementProjection(
            "staff_payout",
            "completed",
            _source("Staff Payables", f"staff-payout:{case_no}"),
            _AT,
            None,
        ),
    )
    stages = tuple(
        _stage(index + 1, code, settlement=settlement if code == "settlement_payout" else ())
        for index, code in enumerate(_STAGE_CODES)
    )
    steps = tuple(
        _step(
            index,
            status=step10_status if index == 10 else "completed",
            blockers=step10_blockers if index == 10 else (),
            warnings=step10_warnings if index == 10 else (),
        )
        for index in range(1, 12)
    )
    return OrderOperationalTimeline(
        case_no=case_no,
        base_revision=1,
        lifecycle_status=lifecycle,
        replacement_resume_step_ordinal=None,
        current_stage_code="active_service" if current_step == 10 else None,
        current_step_ordinal=current_step,
        stages=stages,
        sop_steps=steps,
        projection_digest=_DIGEST,
    )


def _page(
    *items: OrderOperationalTimeline,
    next_cursor: str | None = None,
    etag: str = "b" * 64,
) -> OrderOperationalTimelinePage:
    return OrderOperationalTimelinePage(
        items=tuple(items),
        stage_counts={code: 0 for code in _STAGE_CODES},
        next_cursor=next_cursor,
        etag=etag,
    )


class _Source:
    def __init__(self, pages: dict[str | None, OrderOperationalTimelinePage]) -> None:
        self.pages = pages
        self.requests = []

    def query(self, request):
        self.requests.append(request)
        return self.pages[request.after_case_no]


def test_typed_query_rejects_unknown_or_cross_stage_substatus():
    with pytest.raises(ValueError):
        CoreStageProjectionFilterQuery(50, stage="unknown")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CoreStageProjectionFilterQuery(
            50,
            stage="formal_service",
            substatus_code="unknown",
        )  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CoreStageProjectionFilterQuery(
            50,
            stage="formal_service",
            substatus_code="intake_pending",
        )
    with pytest.raises(ValueError):
        CoreStageProjectionFilterQuery(50, substatus_code="waiting_to_start")


def test_formal_service_planned_and_active_filters_share_consistent_facet_counts():
    planned = _timeline("CASE-001", step10_status="not_started")
    active = _timeline("CASE-002", step10_status="in_progress")
    source = _Source({None: _page(planned, active)})

    stage_page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, stage="formal_service"),
    )
    assert [item.case_no for item in stage_page.items] == ["CASE-001", "CASE-002"]
    assert stage_page.stage_counts["formal_service"] == 2
    assert stage_page.substatus_counts["waiting_to_start"] == 1
    assert stage_page.substatus_counts["service_in_progress"] == 1

    planned_page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(
            50,
            stage="formal_service",
            substatus_code="waiting_to_start",
        ),
    )
    assert [item.case_no for item in planned_page.items] == ["CASE-001"]
    assert planned_page.stage_counts["formal_service"] == 2
    assert planned_page.substatus_counts["waiting_to_start"] == 1
    assert planned_page.substatus_counts["service_in_progress"] == 1


def test_deposit_filter_counts_include_the_unpaid_override_substatus():
    source = _Source({None: _page(_timeline("CASE-001"))})

    page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, stage="deposit_settlement"),
    )

    assert set(page.substatus_counts) == {
        "deposit_pending",
        "deposit_in_progress",
        "deposit_blocked",
        "deposit_settled",
        "deposit_unpaid_override",
        "deposit_unavailable",
    }


def test_blocker_warning_case_search_and_branch_filters_are_server_side():
    blocker = ProjectionNotice("service_blocked", "服務根事實有 blocker。")
    warning = ProjectionNotice("service_warning", "服務根事實有 warning。")
    source = _Source(
        {
            None: _page(
                _timeline("CASE-BLOCK", step10_status="blocked", step10_blockers=(blocker,)),
                _timeline(
                    "CASE-CANCEL",
                    lifecycle=OrderLifecycleStatus.CANCELLED,
                    current_step=None,
                ),
                _timeline(
                    "CASE-HIST",
                    lifecycle=OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
                    current_step=10,
                ),
                _timeline("CASE-WARN", step10_warnings=(warning,)),
            )
        }
    )

    blocker_page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, blocker_only=True),
    )
    assert [item.case_no for item in blocker_page.items] == ["CASE-BLOCK"]

    warning_page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, warning_only=True),
    )
    assert [item.case_no for item in warning_page.items] == ["CASE-WARN"]

    historical_page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, branch_type="historical"),
    )
    assert [item.case_no for item in historical_page.items] == ["CASE-HIST"]

    cancelled_page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, branch_type="cancelled"),
    )
    assert [item.case_no for item in cancelled_page.items] == ["CASE-CANCEL"]

    search_page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, case_no_search="warn"),
    )
    assert [item.case_no for item in search_page.items] == ["CASE-WARN"]


def test_filtered_pagination_has_no_duplicates_or_gaps_and_counts_ignore_cursor():
    source = _Source(
        {
            None: _page(
                _timeline("CASE-001", step10_status="not_started"),
                _timeline("CASE-002", step10_status="in_progress"),
                next_cursor="CASE-002",
            ),
            "CASE-002": _page(
                _timeline("CASE-003", step10_status="not_started"),
                _timeline("CASE-004", step10_status="in_progress"),
            ),
        }
    )

    first = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(2, stage="formal_service"),
    )
    second = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(
            2,
            after_case_no=first.next_cursor,
            stage="formal_service",
        ),
    )

    assert [item.case_no for item in first.items] == ["CASE-001", "CASE-002"]
    assert first.next_cursor == "CASE-002"
    assert [item.case_no for item in second.items] == ["CASE-003", "CASE-004"]
    assert second.next_cursor is None
    assert first.stage_counts["formal_service"] == 4
    assert second.stage_counts["formal_service"] == 4
    assert first.substatus_counts == second.substatus_counts
    assert first.etag != second.etag
    assert all(request.page_size == MAXIMUM_PAGE_SIZE for request in source.requests)


def test_partial_unfiltered_page_does_not_reuse_whole_source_etag():
    source_etag = "c" * 64
    source = _Source(
        {
            None: _page(
                _timeline("CASE-001"),
                _timeline("CASE-002"),
                _timeline("CASE-003"),
                etag=source_etag,
            )
        }
    )

    page = query_core_stage_page(source, CoreStageProjectionFilterQuery(2))

    assert [item.case_no for item in page.items] == ["CASE-001", "CASE-002"]
    assert page.next_cursor == "CASE-002"
    assert page.etag != source_etag


@pytest.mark.parametrize("scope,statuses", [
    ("in_progress", {"待補件", "洽談中", "訂單成立", "服務中", "歷史訂單－未服務", "歷史訂單－服務中"}),
    ("completed", {"訂單完成", "成立後未服務", "歷史訂單－服務完成", "歷史訂單－帳務完成"}),
    ("cancelled", {"訂單取消"}),
])
def test_workbench_categories_cover_current_lifecycle_with_stable_pagination(scope, statuses):
    timelines = tuple(_timeline(f"CASE-{index:03}", lifecycle=status, current_step=None)
                      for index, status in enumerate(OrderLifecycleStatus))
    source = _Source({None: _page(*timelines)})
    first = query_core_stage_page(source, CoreStageProjectionFilterQuery(2, workbench_scope=scope))
    collected = list(first.items)
    cursor = first.next_cursor
    while cursor is not None:
        page = query_core_stage_page(source, CoreStageProjectionFilterQuery(2, after_case_no=cursor, workbench_scope=scope))
        assert page.stage_counts == first.stage_counts
        collected.extend(page.items)
        cursor = page.next_cursor
    assert {item.lifecycle_status.value for item in collected} == statuses
    assert len(collected) == len(statuses)
    if scope != "in_progress":
        assert not any(first.stage_counts.values())
        assert first.substatus_counts == {}


def test_completed_service_with_open_client_settlement_remains_in_progress_step_twelve():
    completed = _timeline(
        "CASE-SETTLEMENT-PENDING",
        lifecycle=OrderLifecycleStatus.COMPLETED,
        current_step=11,
    )
    settlement_stage = completed.stages[-1]
    open_client_settlement = replace(
        completed,
        stages=completed.stages[:-1] + (
            replace(
                settlement_stage,
                settlement=tuple(
                    replace(part, status="blocked")
                    if part.code == "client_settlement"
                    else part
                    for part in settlement_stage.settlement
                ),
            ),
        ),
    )
    source = _Source({None: _page(open_client_settlement)})

    in_progress = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, workbench_scope="in_progress"),
    )
    completed_page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, workbench_scope="completed"),
    )

    assert [item.case_no for item in in_progress.items] == ["CASE-SETTLEMENT-PENDING"]
    assert in_progress.items[0].current_core_stage_code == "client_settlement"
    assert in_progress.stage_counts["client_settlement"] == 1
    assert completed_page.items == ()


@pytest.mark.parametrize("pending_side", ["client_settlement", "staff_payout"])
def test_established_unserved_stays_in_progress_with_either_settlement_pending(
    pending_side: Literal["client_settlement", "staff_payout"],
) -> None:
    unserved = _timeline(
        "CASE-UNSERVED",
        lifecycle=OrderLifecycleStatus.ESTABLISHED_UNSERVED,
        current_step=None,
    )
    settlement_stage = unserved.stages[-1]
    service, client, staff = settlement_stage.settlement
    pending = replace(
        unserved,
        stages=unserved.stages[:-1] + (
            replace(settlement_stage, settlement=(
                replace(service, status="unavailable", occurred_at=None),
                replace(client, status="blocked") if pending_side == "client_settlement" else client,
                replace(staff, status="blocked") if pending_side == "staff_payout" else staff,
            )),
        ),
    )
    source = _Source({None: _page(pending)})

    in_progress = query_core_stage_page(source, CoreStageProjectionFilterQuery(50, workbench_scope="in_progress"))
    completed = query_core_stage_page(source, CoreStageProjectionFilterQuery(50, workbench_scope="completed"))

    assert [(item.case_no, item.lifecycle_status) for item in in_progress.items] == [
        ("CASE-UNSERVED", OrderLifecycleStatus.ESTABLISHED_UNSERVED),
    ]
    assert completed.items == ()


def test_unrelated_cancelled_projection_drift_does_not_disable_active_workbench():
    active = _timeline("CASE-ACTIVE")
    cancelled = _timeline(
        "CASE-CANCELLED-DRIFT",
        lifecycle=OrderLifecycleStatus.CANCELLED,
        current_step=None,
    )
    settlement = cancelled.stages[-1]
    cancelled_without_completion = replace(
        cancelled,
        stages=cancelled.stages[:-1] + (
            replace(
                settlement,
                settlement=tuple(
                    item
                    for item in settlement.settlement
                    if item.code != "service_completion"
                ),
            ),
        ),
    )
    source = _Source({None: _page(active, cancelled_without_completion)})

    page = query_core_stage_page(
        source,
        CoreStageProjectionFilterQuery(50, workbench_scope="in_progress"),
    )
    assert [item.case_no for item in page.items] == ["CASE-ACTIVE"]

    with pytest.raises(
        CoreStageProjectionContractError,
        match="service_completion settlement source is missing",
    ):
        query_core_stage_page(
            source,
            CoreStageProjectionFilterQuery(50, workbench_scope="cancelled"),
        )


@pytest.mark.parametrize("extra", [
    {"branch_type": "normal"}, {"historical_lifecycle": "unserved"},
    {"stage": "client_settlement"}, {"substatus_code": "client_settled"},
])
def test_terminal_scope_rejects_legacy_or_stage_filters(extra):
    with pytest.raises(ValueError):
        CoreStageProjectionFilterQuery(50, workbench_scope="completed", **extra)


def test_historical_active_owner_stage_participates_in_workbench_counts_only():
    source = _Source({None: _page(_timeline("CASE-H", lifecycle=OrderLifecycleStatus.HISTORICAL_IN_SERVICE))})
    all_active = query_core_stage_page(source, CoreStageProjectionFilterQuery(50, workbench_scope="in_progress"))
    owner_stage = all_active.items[0].historical_current_owner_stage_code
    assert owner_stage is not None
    filtered = query_core_stage_page(source, CoreStageProjectionFilterQuery(50, workbench_scope="in_progress", stage=owner_stage))
    assert [item.case_no for item in filtered.items] == ["CASE-H"]
    assert filtered.stage_counts[owner_stage] == 1
    legacy = query_core_stage_page(source, CoreStageProjectionFilterQuery(50, branch_type="historical"))
    assert not any(legacy.stage_counts.values())


def test_exact_case_query_passes_only_the_selected_case_to_the_source():
    class ExactSource:
        def __init__(self):
            self.requests = []

        def query(self, query):
            self.requests.append(query)
            assert query.case_nos == ("CASE-1",) and query.page_size == 1
            return OrderOperationalTimelinePage(items=(_timeline("CASE-1"),), stage_counts={}, next_cursor=None, etag=_DIGEST)

    source = ExactSource()
    page = query_core_stage_page(source, CoreStageProjectionFilterQuery(page_size=1, case_no="CASE-1"))
    assert [item.case_no for item in page.items] == ["CASE-1"]
    assert len(source.requests) == 1 and page.next_cursor is None


def test_refund_substatus_is_only_allowed_for_client_settlement():
    with pytest.raises(ValueError, match="does not belong to stage"):
        CoreStageProjectionFilterQuery(50, stage="staff_payout", substatus_code="client_refund_pending")
    assert CoreStageProjectionFilterQuery(
        50, stage="client_settlement", substatus_code="client_refund_pending",
    ).substatus_code == "client_refund_pending"
