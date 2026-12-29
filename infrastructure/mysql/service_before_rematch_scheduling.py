"""Borrowed Scheduling and Matching writes for a service-before-rematch transaction."""

from __future__ import annotations

from dataclasses import astuple, dataclass
import json
from typing import Any

from domains.scheduling.generation import SchedulingGenerationCandidate
from infrastructure.mysql.order_terms_read_model import lock_staff_mutexes, preflight_staff_ids
from infrastructure.mysql.scheduling_replacement_writer import persist_scheduling_replacement
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.orders.terms_workflow import SchedulingReplacementCommand


_SOURCE = "service_before_rematch"
_REASON = "服務前重新媒合"


class ServiceBeforeRematchSchedulingConflict(ValueError):
    """The current Scheduling or Matching sources changed after Preview."""


@dataclass(frozen=True, slots=True)
class ServiceBeforeRematchSchedulingState:
    generation_id: int | None
    scheduling_version: int | None
    generation_counter: int = 0
    plan_id_floor: int = 0
    plans: tuple[tuple[int, int, str], ...] = ()
    waiting_locks: tuple[tuple[int, int], ...] = ()
    candidates: tuple[tuple[int, int, str, str, int], ...] = ()
    confirmed_dates_id: int | None = None
    schedule_snapshot_id: int | None = None
    legacy_assignment_ids: tuple[int, ...] = ()
    legacy_schedule_ids: tuple[int, ...] = ()
    waiting_lock_day_scope: tuple[tuple[int, int, int, int, str], ...] = ()

    @property
    def fingerprint_scope(self) -> tuple[object, ...]:
        scope = astuple(self)
        return scope if self.waiting_lock_day_scope else scope[:-1]


def lock_service_before_rematch_staff(cursor: Any, case_no: str) -> tuple[int, ...]:
    """Take the occupancy mutex before the caller locks the case's Orders and Matching rows."""
    cursor.execute(
        "SELECT segment.staff_id FROM caregiver_matching_plan_segments segment "
        "JOIN caregiver_matching_plans plan ON plan.id=segment.plan_id "
        "WHERE plan.case_no=%s AND plan.is_active=1 AND plan.status IN ('proposed','accepted') "
        "UNION SELECT staff_id FROM case_staff_assignments WHERE case_no=%s AND generation_id IS NULL "
        "AND status IN ('planned','active') UNION SELECT staff_id FROM staff_schedule "
        "WHERE case_no=%s AND generation_id IS NULL AND effective_marker=1",
        (case_no, case_no, case_no),
    )
    matching_staff = {int(row["staff_id"]) for row in cursor.fetchall()}
    staff = tuple(sorted(matching_staff.union(preflight_staff_ids(cursor, case_no))))
    lock_staff_mutexes(cursor, staff)
    return staff


def load_service_before_rematch_scheduling_state(
    cursor: Any, case_no: str, *, lock: bool = False,
) -> ServiceBeforeRematchSchedulingState:
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT a.effective_generation_id,a.aggregate_version,a.generation_counter,g.id AS generation_id "
        "FROM scheduling_aggregates a LEFT JOIN scheduling_generations g "
        "ON g.id=a.effective_generation_id AND g.case_no=a.case_no "
        "AND g.status='effective' AND g.effective_marker=1 WHERE a.case_no=%s" + suffix,
        (case_no,),
    )
    aggregate = cursor.fetchone()
    if aggregate and aggregate["effective_generation_id"] != aggregate["generation_id"]:
        raise ServiceBeforeRematchSchedulingConflict("scheduling_generation_conflict")
    cursor.execute(
        "SELECT id,is_active,status,communication_version FROM caregiver_matching_plans "
        "WHERE case_no=%s ORDER BY id" + suffix, (case_no,),
    )
    plans = tuple(cursor.fetchall())
    cursor.execute(
        "SELECT l.id,l.plan_id FROM caregiver_availability_locks l "
        "JOIN caregiver_matching_plans p ON p.id=l.plan_id "
        "WHERE p.case_no=%s AND l.status='active' AND l.is_active=1 ORDER BY l.id" + suffix,
        (case_no,),
    )
    waiting_locks = tuple((int(row["id"]), int(row["plan_id"])) for row in cursor.fetchall())
    waiting_days = _waiting_lock_day_scope(cursor, case_no, waiting_locks, plans, lock=lock)
    cursor.execute(
        "SELECT e.id,e.pool_id,e.status,e.coverage_fingerprint,COALESCE((SELECT event.id "
        "FROM caregiver_candidate_contact_events event WHERE event.candidate_id=e.id "
        "ORDER BY event.id DESC LIMIT 1" + suffix + "),0) AS latest_event_id "
        "FROM caregiver_candidate_contact_pools p JOIN caregiver_candidate_contact_entries e ON e.pool_id=p.id "
        "WHERE p.case_no=%s AND e.active_marker=1 ORDER BY e.id" + suffix,
        (case_no,),
    )
    candidates = tuple(
        (int(row["id"]), int(row["pool_id"]), str(row["status"]), str(row["coverage_fingerprint"]), int(row["latest_event_id"]))
        for row in cursor.fetchall()
    )
    cursor.execute(
        "SELECT id FROM confirmed_service_date_versions WHERE case_no=%s AND is_current=1" + suffix,
        (case_no,),
    )
    confirmed = cursor.fetchone()
    cursor.execute(
        "SELECT id FROM matching_schedule_snapshots WHERE case_no=%s AND current_marker=1" + suffix,
        (case_no,),
    )
    snapshot = cursor.fetchone()
    legacy_assignments, legacy_schedule = _load_legacy_schedule(cursor, case_no, suffix)
    return ServiceBeforeRematchSchedulingState(
        generation_id=(int(aggregate["generation_id"]) if aggregate and aggregate["generation_id"] is not None else None),
        scheduling_version=int(aggregate["aggregate_version"]) if aggregate else None,
        generation_counter=int(aggregate["generation_counter"]) if aggregate else 0,
        plan_id_floor=int(plans[-1]["id"]) if plans else 0,
        plans=tuple(
            (int(row["id"]), int(row["communication_version"]), str(row["status"]))
            for row in plans if row["is_active"] == 1
        ),
        waiting_locks=waiting_locks,
        candidates=candidates,
        confirmed_dates_id=int(confirmed["id"]) if confirmed else None,
        schedule_snapshot_id=int(snapshot["id"]) if snapshot else None,
        legacy_assignment_ids=legacy_assignments,
        legacy_schedule_ids=legacy_schedule,
        waiting_lock_day_scope=waiting_days,
    )


def _waiting_lock_day_scope(cursor, case_no, waiting_locks, plans, *, lock):
    """Fingerprint and validate the original occupancy through the common acquisition owner."""
    from subsystems.scheduling.availability_lock_release_workflow import (
        _acquired_lock_snapshot, _assert_lock_days_active, _load_lock_rows_for_update, _load_plan_snapshot,
    )

    active_plans = {
        int(row["id"]) for row in plans if row["is_active"] == 1 and row["status"] == "accepted"
    }
    values = []
    for lock_id, plan_id in waiting_locks:
        if plan_id not in active_plans:
            raise ServiceBeforeRematchSchedulingConflict("service_before_rematch_waiting_lock_plan_drift")
        try:
            lock_row, days = _load_lock_rows_for_update(cursor, lock_id, lock=lock)
            if (
                lock_row["plan_id"] != plan_id or lock_row["status"] != "active" or lock_row["is_active"] != 1
                or lock_row["released_by"] is not None or lock_row["released_at"] is not None
            ):
                raise ValueError("active waiting lock identity mismatch")
            _assert_lock_days_active(days)
            plan, _, snapshot = _load_plan_snapshot(cursor, case_no, plan_id, lock=lock)
            if plan["status"] != "accepted" or plan["is_active"] != 1:
                raise ValueError("active waiting plan identity mismatch")
            _acquired_lock_snapshot(cursor, snapshot, lock_row, days, lock=lock)
        except ValueError as error:
            raise ServiceBeforeRematchSchedulingConflict("service_before_rematch_waiting_lock_day_drift") from error
        values.extend(
            (lock_id, row["id"], row["segment_id"], row["staff_id"], row["lock_date"].isoformat())
            for row in sorted(days, key=lambda row: row["id"])
        )
    return tuple(values)


def _load_legacy_schedule(cursor: Any, case_no: str, suffix: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    cursor.execute(
        "SELECT id FROM case_staff_assignments WHERE case_no=%s AND generation_id IS NULL "
        "AND status IN ('planned','active') ORDER BY id" + suffix, (case_no,),
    )
    assignments = tuple(int(row["id"]) for row in cursor.fetchall())
    cursor.execute(
        "SELECT s.id FROM staff_schedule s LEFT JOIN case_staff_assignments a ON a.id=s.assignment_id "
        "WHERE s.case_no=%s AND s.generation_id IS NULL AND s.effective_marker=1 "
        "AND (a.id IS NULL OR a.status<>'completed') ORDER BY s.id" + suffix, (case_no,),
    )
    return assignments, tuple(int(row["id"]) for row in cursor.fetchall())


def apply_service_before_rematch_scheduling(
    cursor: Any,
    *,
    case_no: str,
    actor: ActorContext,
    idempotency_key: IdempotencyKey,
    correlation_id: CorrelationId,
    expected_order_version: int,
    expected_scheduling: ServiceBeforeRematchSchedulingState,
    preview_fingerprint: PreviewFingerprint,
    command_fingerprint: PreviewFingerprint,
) -> ServiceBeforeRematchSchedulingState:
    state = load_service_before_rematch_scheduling_state(cursor, case_no, lock=True)
    if state != expected_scheduling:
        raise ServiceBeforeRematchSchedulingConflict("service_before_rematch_scheduling_source_changed")
    generation_id, scheduling_version = state.generation_id, state.scheduling_version
    if state.generation_id is not None and state.scheduling_version is not None:
        cursor.execute(
            "SELECT id FROM case_staff_assignments WHERE case_no=%s AND generation_id=%s "
            "AND status NOT IN ('cancelled','replaced') ORDER BY id FOR UPDATE",
            (case_no, state.generation_id),
        )
        assignment_ids = tuple(int(row["id"]) for row in cursor.fetchall())
        replacement = persist_scheduling_replacement(cursor, SchedulingReplacementCommand(
            candidate=SchedulingGenerationCandidate(
                case_no=case_no,
                generation_number=state.generation_counter + 1,
                expected_aggregate_version=state.scheduling_version,
                resulting_aggregate_version=state.scheduling_version + 1,
                cancelled_assignment_ids=assignment_ids,
                assignments=(),
                buffers=(),
            ),
            command_family="orders_service_before_rematch",
            expected_order_version=expected_order_version,
            command_fingerprint=command_fingerprint,
            preview_fingerprint=preview_fingerprint,
            idempotency_key=idempotency_key,
            actor=actor,
            reason=_REASON,
            correlation_id=correlation_id,
        ))
        generation_id, scheduling_version = replacement.generation_id, replacement.scheduling_version
    _retire_legacy_schedule(cursor, case_no, state)
    event_ref = fingerprint_payload({"case_no": case_no, "idempotency_key": idempotency_key.value}).value
    _release_waiting_locks(cursor, state, actor.actor_id, event_ref)
    _retire_recommendations(cursor, case_no, state, actor.actor_id, event_ref)
    _retire_candidates(cursor, state, actor.actor_id, event_ref)
    cursor.execute(
        "UPDATE matching_schedule_snapshots SET current_marker=NULL,status='invalidated',"
        "invalidated_at_utc=UTC_TIMESTAMP(6) WHERE case_no=%s AND current_marker=1", (case_no,),
    )
    cursor.execute(
        "UPDATE confirmed_service_date_versions SET is_current=NULL,invalidated_at_utc=UTC_TIMESTAMP(6) "
        "WHERE case_no=%s AND is_current=1", (case_no,),
    )
    result = load_service_before_rematch_scheduling_state(cursor, case_no, lock=True)
    if (
        (result.generation_id, result.scheduling_version) != (generation_id, scheduling_version)
        or result.plans or result.waiting_locks or result.candidates or result.confirmed_dates_id is not None
        or result.schedule_snapshot_id is not None or result.legacy_assignment_ids or result.legacy_schedule_ids
    ):
        raise ServiceBeforeRematchSchedulingConflict("service_before_rematch_scheduling_readback_conflict")
    return result


def _retire_legacy_schedule(cursor: Any, case_no: str, state: ServiceBeforeRematchSchedulingState) -> None:
    if state.legacy_schedule_ids:
        placeholders = ",".join("%s" for _ in state.legacy_schedule_ids)
        cursor.execute(
            "UPDATE staff_schedule SET effective_marker=NULL WHERE case_no=%s AND generation_id IS NULL "
            f"AND effective_marker=1 AND id IN ({placeholders})", (case_no, *state.legacy_schedule_ids),
        )
        if cursor.rowcount != len(state.legacy_schedule_ids):
            raise ServiceBeforeRematchSchedulingConflict("service_before_rematch_scheduling_source_changed")
    if state.legacy_assignment_ids:
        placeholders = ",".join("%s" for _ in state.legacy_assignment_ids)
        cursor.execute(
            "UPDATE case_staff_assignments SET status='cancelled',replacement_reason=%s "
            "WHERE case_no=%s AND generation_id IS NULL AND status IN ('planned','active') "
            f"AND id IN ({placeholders})", (_REASON, case_no, *state.legacy_assignment_ids),
        )
        if cursor.rowcount != len(state.legacy_assignment_ids):
            raise ServiceBeforeRematchSchedulingConflict("service_before_rematch_scheduling_source_changed")


def _release_waiting_locks(
    cursor: Any, state: ServiceBeforeRematchSchedulingState, actor_id: str, event_ref: str,
) -> None:
    for lock_id, plan_id in state.waiting_locks:
        from subsystems.scheduling.availability_lock_release_workflow import _persist_released_lock_rows
        expected_days = sum(item[0] == lock_id for item in state.waiting_lock_day_scope)
        try:
            _persist_released_lock_rows(cursor, lock_id, plan_id, actor_id, expected_days)
        except ValueError as error:
            raise ServiceBeforeRematchSchedulingConflict(
                "service_before_rematch_waiting_lock_day_drift"
            ) from error
        cursor.execute(
            "INSERT INTO caregiver_availability_lock_events (lock_id,event_type,event_key,actor,reason,payload) "
            "VALUES (%s,'lock_released',%s,%s,%s,%s)",
            (lock_id, f"rematch-lock:{event_ref}:{lock_id}", actor_id, _REASON,
             json.dumps({"source": _SOURCE, "plan_id": plan_id, "lock_id": lock_id})),
        )


def _retire_recommendations(
    cursor: Any, case_no: str, state: ServiceBeforeRematchSchedulingState, actor_id: str, event_ref: str,
) -> None:
    for plan_id, version, _status in state.plans:
        cursor.execute(
            "UPDATE caregiver_matching_plans SET status='superseded',is_active=NULL,"
            "communication_version=communication_version+1 "
            "WHERE id=%s AND case_no=%s AND is_active=1 AND communication_version=%s",
            (plan_id, case_no, version),
        )
        _require_current_row(cursor)
        cursor.execute(
            "UPDATE matching_line_interactions SET interaction_status='revoked' "
            "WHERE plan_id=%s AND interaction_status='active'", (plan_id,),
        )
        cursor.execute(
            "INSERT INTO caregiver_matching_plan_events (plan_id,segment_id,event_type,event_key,actor,payload) "
            "VALUES (%s,NULL,'plan_cancelled',%s,%s,%s)",
            (plan_id, f"rematch-plan:{event_ref}:{plan_id}", actor_id,
             json.dumps({"source": _SOURCE, "prior_communication_version": version})),
        )


def _retire_candidates(
    cursor: Any, state: ServiceBeforeRematchSchedulingState, actor_id: str, event_ref: str,
) -> None:
    for candidate_id, pool_id, _status, _coverage, _latest in state.candidates:
        cursor.execute(
            "UPDATE caregiver_candidate_contact_entries SET status='withdrawn',active_marker=NULL "
            "WHERE id=%s AND pool_id=%s AND active_marker=1", (candidate_id, pool_id),
        )
        _require_current_row(cursor)
        cursor.execute(
            "INSERT INTO caregiver_candidate_contact_events (pool_id,candidate_id,event_type,event_key,actor,payload) "
            "VALUES (%s,%s,'candidate_withdrawn',%s,%s,%s)",
            (pool_id, candidate_id, f"rematch-pool:{event_ref}:{candidate_id}", actor_id,
             json.dumps({"source": _SOURCE, "candidate_id": candidate_id})),
        )


def _require_current_row(cursor: Any) -> None:
    if cursor.rowcount != 1:
        raise ServiceBeforeRematchSchedulingConflict("service_before_rematch_scheduling_source_changed")
