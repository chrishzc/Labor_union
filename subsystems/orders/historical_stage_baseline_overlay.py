"""Overlay immutable Historical Orders baselines onto the operational timeline.

Historical evidence may complete predecessor steps, but it never fabricates an
owning Domain root.  Once a baseline exists, the selected baseline step remains
immutable while current/future owner facts decide normal forward progression.
A concrete non-terminal predecessor owner fact may also move the current step
backward; a merely unavailable predecessor remains a historical gap and is not
interpreted as a new invalidation.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
import hashlib
import json
from typing import Mapping, Protocol

from domains.orders.lifecycle import OrderLifecycleStatus
from shared_kernel.identities import CorrelationId
from subsystems.orders.historical_completion_oracle import CompletionOwner
from subsystems.orders.historical_completion_query import (
    HistoricalCompletionQueryError,
    HistoricalCompletionQueryRequest,
    HistoricalCompletionQueryWorkflow,
)
from subsystems.orders.stage_projection_query import (
    OrderOperationalTimeline,
    OrderOperationalTimelinePage,
    ProjectionNotice,
    SopStepProjection,
    SourceLineage,
    StageProjection,
    StageProjectionQuery,
    SettlementProjection,
    settlement_notice_belongs_to_part,
)


@dataclass(frozen=True, slots=True)
class HistoricalStageBaselineFacts:
    case_no: str
    adoption_receipt_id: int
    lifecycle_status: OrderLifecycleStatus
    actual_start_date: date | None
    selected_step: int | None = None
    baseline_event_identity: str | None = None
    baseline_event_version: int | None = None


class HistoricalStageBaselineRepository(Protocol):
    def fetch_for_cases(
        self, case_nos: tuple[str, ...]
    ) -> tuple[HistoricalStageBaselineFacts, ...]: ...


class OperationalTimelineQueryPort(Protocol):
    def query(self, request: StageProjectionQuery) -> OrderOperationalTimelinePage: ...


_HISTORICAL_SETTLEMENT_BLOCKER_MESSAGES: Mapping[str, str] = {
    "service_completion": "服務完成尚有資料待完成。",
    "client_settlement": "本案有客戶款項尚未結清",
    "staff_payout": "本案有月嫂款項尚未結清，請核對應付明細",
}


class HistoricalStageBaselineOverlayService:
    """Keep immutable historical predecessors and fresh owner progression together."""

    def __init__(
        self,
        base: OperationalTimelineQueryPort,
        repository: HistoricalStageBaselineRepository,
        completion: HistoricalCompletionQueryWorkflow | None = None,
    ) -> None:
        self._base = base
        self._repository = repository
        self._completion = completion

    def query(self, request: StageProjectionQuery) -> OrderOperationalTimelinePage:
        page = self._base.query(request)
        facts = {
            item.case_no: item
            for item in self._repository.fetch_for_cases(
                tuple(item.case_no for item in page.items)
            )
        }
        items = tuple(
            self._settlement(_overlay(item, facts.get(item.case_no)))
            for item in page.items
        )
        counts = {code: 0 for code in page.stage_counts}
        for item in items:
            if item.current_stage_code is not None:
                counts[item.current_stage_code] += 1
        etag = _digest(
            {
                "items": tuple(
                    (
                        item.case_no,
                        item.base_revision,
                        item.lifecycle_status.value,
                        item.current_stage_code,
                        item.current_step_ordinal,
                        item.projection_digest,
                    )
                    for item in items
                ),
                "next_cursor": page.next_cursor,
            }
        )
        return OrderOperationalTimelinePage(items, counts, page.next_cursor, etag)

    def _settlement(self, timeline: OrderOperationalTimeline) -> OrderOperationalTimeline:
        if self._completion is None or timeline.lifecycle_status not in {
            OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
            OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
        }:
            return timeline
        try:
            result = self._completion.query(
                HistoricalCompletionQueryRequest(timeline.case_no),
                CorrelationId(f"historical-stage:{timeline.case_no}"),
            )
        except HistoricalCompletionQueryError:
            result = None
        # A changed Orders snapshot cannot be combined with the earlier timeline.
        if result is not None and result.orders_readback.readback_available and (
            result.orders_readback.lifecycle_version != timeline.base_revision
            or result.orders_readback.canonical_status != timeline.lifecycle_status
        ):
            result = None
        parts = []
        for code, owner, owners in (
            ("service_completion", "Orders", (CompletionOwner.ORDERS, CompletionOwner.SCHEDULING)),
            ("client_settlement", "Client Finance", (CompletionOwner.CLIENT_FINANCE,)),
            ("staff_payout", "Staff Payables", (CompletionOwner.STAFF_PAYABLES,)),
        ):
            missing = tuple(item for item in result.missing_roots if item.owner in owners) if result else ()
            unavailable = result is None or any(item.code.endswith("readback_unavailable") for item in missing)
            status = "unavailable" if unavailable else "blocked" if missing else "completed"
            identity = None
            version = None
            if result is not None:
                if code == "service_completion":
                    identity = result.orders_readback.completion_lineage_identity
                    version = result.orders_readback.lifecycle_version
                else:
                    readback = next(item for item in result.settlement_readbacks if item.owner in owners)
                    identity = readback.settlement_lineage_identity
                    version = readback.aggregate_version
            parts.append(SettlementProjection(
                code, status, SourceLineage(owner, identity, version), None,
                "historical_completion_readback_unavailable" if unavailable else None,
            ))
        statuses = {part.status for part in parts}
        if statuses == {"completed"}:
            status = "completed"
        elif "blocked" in statuses:
            status = "blocked"
        elif "completed" in statuses:
            status = "in_progress"
        else:
            status = "unavailable"
        original_notices = tuple(
            notice for stage in timeline.stages if stage.code == "settlement_payout"
            for notice in stage.blockers
        )
        blockers = tuple(
            next(
                (notice for notice in original_notices if settlement_notice_belongs_to_part(notice, part.code)),
                ProjectionNotice(
                    f"{part.code}_not_complete",
                    _HISTORICAL_SETTLEMENT_BLOCKER_MESSAGES.get(part.code, "結算項目尚有資料待完成。"),
                ),
            )
            for part in parts if part.status == "blocked"
        )
        stages = tuple(
            replace(
                stage, status=status, settlement=tuple(parts), blockers=blockers, warnings=(),
                occurred_at=None, availability_reason=None,
                source=SourceLineage(
                    "Historical completion owners",
                    result.fingerprint.value if result else None, timeline.base_revision,
                ),
            ) if stage.code == "settlement_payout" else stage
            for stage in timeline.stages
        )
        steps = tuple(
            replace(
                step, status=status, blockers=blockers, warnings=(),
                occurred_at=None, availability_reason=None,
            ) if step.ordinal == 11 else step for step in timeline.sop_steps
        )
        return _with_projection_digest(
            timeline, current_stage_code=timeline.current_stage_code,
            current_step_ordinal=timeline.current_step_ordinal, stages=stages, steps=steps,
        )


def historical_baseline_step(facts: HistoricalStageBaselineFacts) -> int | None:
    """Return the immutable selected step, falling back only for legacy adoption rows."""

    if facts.selected_step is not None:
        if isinstance(facts.selected_step, bool) or not 1 <= facts.selected_step <= 11:
            raise ValueError("historical_stage_baseline_step_invalid")
        return facts.selected_step
    if facts.lifecycle_status in {
        OrderLifecycleStatus.COMPLETED,
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
        OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
    }:
        return 11
    if facts.lifecycle_status in {
        OrderLifecycleStatus.IN_SERVICE,
        OrderLifecycleStatus.HISTORICAL_IN_SERVICE,
    }:
        return 10
    if (
        facts.actual_start_date is not None
        and facts.lifecycle_status
        in {
            OrderLifecycleStatus.DISCUSSION,
            OrderLifecycleStatus.ESTABLISHED,
        }
    ):
        return 10
    if facts.lifecycle_status in {
        OrderLifecycleStatus.ESTABLISHED,
        OrderLifecycleStatus.HISTORICAL_UNSERVED,
    }:
        return 9
    return None


def _overlay(
    timeline: OrderOperationalTimeline,
    facts: HistoricalStageBaselineFacts | None,
) -> OrderOperationalTimeline:
    if facts is None or timeline.lifecycle_status is OrderLifecycleStatus.ESTABLISHED_UNSERVED:
        return timeline
    if timeline.lifecycle_status is OrderLifecycleStatus.CANCELLED:
        if facts.selected_step is None and facts.lifecycle_status is OrderLifecycleStatus.CANCELLED:
            return _cancelled_timeline(timeline, facts)
        return timeline
    if facts.selected_step is None and facts.lifecycle_status is OrderLifecycleStatus.CANCELLED:
        return _cancelled_timeline(timeline, facts)
    selected_step = historical_baseline_step(facts)
    if selected_step is None:
        return timeline

    current_step = _current_step(timeline, selected_step)
    historical_cutoff = min(selected_step, current_step)
    current_stage_ordinal = _stage_ordinal_for_step(current_step)

    steps = tuple(
        _baseline_step(step, facts)
        if step.ordinal < historical_cutoff and step.status != "completed"
        else step
        for step in timeline.sop_steps
    )
    stages = tuple(
        _baseline_stage(stage, facts)
        if stage.ordinal < current_stage_ordinal and stage.status != "completed"
        else stage
        for stage in timeline.stages
    )
    current_stage_code = timeline.stages[current_stage_ordinal - 1].code
    return _with_projection_digest(
        timeline,
        current_stage_code=current_stage_code,
        current_step_ordinal=current_step,
        stages=stages,
        steps=steps,
    )


def _current_step(
    timeline: OrderOperationalTimeline,
    selected_step: int,
) -> int:
    """Use the canonical base projection and require typed re-entry evidence.

    Generic predecessor status is not an H-06 invalidation event.  A baseline
    may move backward only when the lifecycle itself returns to pending intake,
    or when an applied service-before-replacement successor supplies the
    persisted resume step carried by the base timeline.
    """

    current_step = timeline.current_step_ordinal
    if current_step is None:
        return selected_step
    if current_step >= selected_step:
        return current_step
    if timeline.lifecycle_status is OrderLifecycleStatus.PENDING_COMPLETION:
        return current_step
    if (
        timeline.lifecycle_status is OrderLifecycleStatus.ESTABLISHED
        and timeline.replacement_resume_step_ordinal is not None
    ):
        return current_step
    return selected_step


def _stage_ordinal_for_step(step: int) -> int:
    if step == 1:
        return 1
    if 2 <= step <= 4:
        return 2
    if step == 5:
        return 3
    if 6 <= step <= 8:
        return 4
    if step == 9:
        return 5
    if step == 10:
        return 6
    if step == 11:
        return 7
    raise ValueError("historical_stage_baseline_step_invalid")


def _baseline_source(facts: HistoricalStageBaselineFacts) -> SourceLineage:
    if facts.baseline_event_identity is not None:
        return SourceLineage(
            "Historical Orders",
            facts.baseline_event_identity,
            facts.baseline_event_version,
        )
    return SourceLineage(
        "Historical Orders",
        f"historical-order-adoption-receipt:{facts.adoption_receipt_id}",
        facts.adoption_receipt_id,
    )


def _baseline_notice() -> ProjectionNotice:
    return ProjectionNotice(
        "historical_baseline_completed",
        "歷史訂單已略過此前置作業；未補造原流程 owner 事件。",
    )


def _baseline_stage(
    stage: StageProjection, facts: HistoricalStageBaselineFacts
) -> StageProjection:
    return replace(
        stage,
        owner="Historical Orders",
        status="completed",
        source=_baseline_source(facts),
        blockers=(),
        warnings=(_baseline_notice(),),
        availability_reason=None,
    )


def _baseline_step(
    step: SopStepProjection, facts: HistoricalStageBaselineFacts
) -> SopStepProjection:
    return replace(
        step,
        owner="Historical Orders",
        status="completed",
        blockers=(),
        warnings=(_baseline_notice(),),
        availability_reason=None,
    )


def _cancelled_timeline(
    timeline: OrderOperationalTimeline,
    facts: HistoricalStageBaselineFacts,
) -> OrderOperationalTimeline:
    notice = ProjectionNotice(
        "historical_order_cancelled",
        "歷史訂單已取消；前置作業不要求補齊。",
    )
    stages = tuple(
        replace(
            stage,
            owner="Historical Orders",
            status="unavailable",
            source=_baseline_source(facts),
            blockers=(),
            warnings=(notice,),
            availability_reason="historical_order_cancelled",
        )
        for stage in timeline.stages
    )
    steps = tuple(
        replace(
            step,
            owner="Historical Orders",
            status="unavailable",
            blockers=(),
            warnings=(notice,),
            availability_reason="historical_order_cancelled",
        )
        for step in timeline.sop_steps
    )
    return _with_projection_digest(
        timeline,
        current_stage_code=None,
        current_step_ordinal=None,
        stages=stages,
        steps=steps,
    )


def _with_projection_digest(
    timeline: OrderOperationalTimeline,
    *,
    current_stage_code: str | None,
    current_step_ordinal: int | None,
    stages: tuple[StageProjection, ...],
    steps: tuple[SopStepProjection, ...],
) -> OrderOperationalTimeline:
    payload = {
        "case_no": timeline.case_no,
        "base_revision": timeline.base_revision,
        "lifecycle_status": timeline.lifecycle_status.value,
        "current_stage_code": current_stage_code,
        "current_step_ordinal": current_step_ordinal,
        "stages": tuple(asdict(stage) for stage in stages),
        "sop_steps": tuple(asdict(step) for step in steps),
    }
    return OrderOperationalTimeline(
        timeline.case_no,
        timeline.base_revision,
        timeline.lifecycle_status,
        timeline.replacement_resume_step_ordinal,
        current_stage_code,
        current_step_ordinal,
        stages,
        steps,
        _digest(payload),
    )


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=_json_default,
        ).encode("utf-8")
    ).hexdigest()


def _json_default(value: object) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, OrderLifecycleStatus):
        return value.value
    raise TypeError(f"unsupported historical baseline value: {type(value).__name__}")


__all__ = [
    "HistoricalStageBaselineFacts",
    "HistoricalStageBaselineOverlayService",
    "HistoricalStageBaselineRepository",
    "OperationalTimelineQueryPort",
    "historical_baseline_step",
]
