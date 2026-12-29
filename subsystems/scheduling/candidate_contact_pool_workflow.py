"""File: candidate_contact_pool_workflow.py
Description: 管理候選聯繫池 workflow 與其 typed state，不建立正式指派。
"""
from __future__ import annotations

from infrastructure.mysql.line_message_copy import configured_message_payload
from domains.line.canonical_payload import canonical_line_payload_json

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping

from domains.line.delivery_idempotency import resolve_delivery_key, versioned_delivery_key
from domains.line.delivery import (
    LineDeliveryRequest,
    LineMessageKind,
    LineRecipient,
    LineRecipientType,
)
from domains.line.identities import LineUserId
from domains.scheduling.matching_communication import (
    CandidateMatchingError, candidate_inquiry_period, matching_max_span_days,
)
from infrastructure.mysql.replacement_matching_query import require_candidate_matching_open
from infrastructure.mysql.segmented_availability_repository import lock_active_candidate_staff
from infrastructure.mysql.line_delivery_task_repository import MySqlLineDeliveryTaskRepository
from infrastructure.mysql.order_information_repository import (
    MySqlOrderInformationRepository,
    effective_preview_period,
    load_confirmed_service_dates,
)
from infrastructure.mysql.matching_notification_repository import MySqlMatchingNotificationRepository
from shared_kernel.clock import SystemBusinessClock
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import CorrelationId, IdempotencyKey
from subsystems.line.table_image_contracts import candidate_information_document
from subsystems.line.table_image_messages import candidate_action_bubble, with_table_images
from subsystems.orders.order_information import CandidateInformationPreview
from subsystems.scheduling.ports import unconfigured_connection_factory
from subsystems.scheduling.matching_line_cards import candidate_contact_information_card
from subsystems.scheduling.segmented_availability_query import (
    search_candidate_inquiry_availability,
    search_segmented_caregiver_availability,
)


get_connection = unconfigured_connection_factory
segmented_facts_port: Any | None = None


def _required_text(value: Any, field: str, maximum: int = 191, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not value.strip() and not allow_empty) or len(value.strip()) > maximum:
        raise ValueError(f"{field}_invalid")
    return value.strip()


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field}_invalid")
    return value


@dataclass(frozen=True, slots=True)
class CandidateInformationDelivery:
    status: str
    sent_at: datetime
    event_id: int | None = None
    line_task_id: int | None = None

    def __post_init__(self) -> None:
        if self.status not in {
            "queued",
            "pending",
            "sent",
            "manually_confirmed",
            "retryable_failed",
            "outcome_unknown",
            "failed",
            "cancelled",
        }:
            raise ValueError("information_delivery_status_invalid")
        if not isinstance(self.sent_at, datetime):
            raise TypeError("sent_at_invalid")
        if self.event_id is not None:
            _positive_int(self.event_id, "information_event_id")
        if self.line_task_id is not None:
            _positive_int(self.line_task_id, "information_line_task_id")


@dataclass(frozen=True, slots=True)
class CandidateInformationState:
    information_1: CandidateInformationDelivery | None = None
    information_2: CandidateInformationDelivery | None = None
    information_3: CandidateInformationDelivery | None = None
    package: CandidateInformationDelivery | None = None

    def __post_init__(self) -> None:
        if self.information_1 is not None and not isinstance(
            self.information_1, CandidateInformationDelivery
        ):
            raise TypeError("information_1_invalid")
        if self.information_2 is not None and not isinstance(
            self.information_2, CandidateInformationDelivery
        ):
            raise TypeError("information_2_invalid")
        if self.information_3 is not None and not isinstance(self.information_3, CandidateInformationDelivery):
            raise TypeError("information_3_invalid")
        if self.package is not None and not isinstance(self.package, CandidateInformationDelivery):
            raise TypeError("information_package_invalid")


@dataclass(frozen=True, slots=True)
class CandidateInformationPackagePreview:
    case_no: str
    candidate_id: int
    staff_name: str
    documents: tuple[CandidateInformationPreview, ...]
    reply_text: tuple[str, ...]
    reply_actions: tuple[str, ...]
    preview_fingerprint: str | None


@dataclass(frozen=True, slots=True)
class CandidateContactEventState:
    id: int
    candidate_id: int | None
    event_key: str
    event_type: str
    actor: str
    occurred_at: datetime
    payload_fingerprint: str

    def __post_init__(self) -> None:
        _positive_int(self.id, "event_id")
        if self.candidate_id is not None:
            _positive_int(self.candidate_id, "candidate_id")
        _required_text(self.event_key, "event_key", 100)
        _required_text(self.actor, "actor", 100)
        if self.event_type not in {
            "candidates_added",
            "info_1_sent",
            "info_2_sent",
            "info_3_sent",
            "willingness_changed",
            "candidate_selected",
            "candidate_withdrawn",
        }:
            raise ValueError("event_type_invalid")
        if self.event_type == "candidates_added":
            if self.candidate_id is not None:
                raise ValueError("candidates_added_candidate_invalid")
        elif self.candidate_id is None:
            raise ValueError("candidate_id_required")
        if not isinstance(self.occurred_at, datetime):
            raise TypeError("occurred_at_invalid")
        if (
            not isinstance(self.payload_fingerprint, str)
            or len(self.payload_fingerprint) != 64
            or self.payload_fingerprint != self.payload_fingerprint.lower()
            or any(char not in "0123456789abcdef" for char in self.payload_fingerprint)
        ):
            raise ValueError("payload_fingerprint_invalid")


@dataclass(frozen=True, slots=True)
class CandidateContactEntryState:
    id: int
    staff_id: int
    service_start_date: date
    service_end_date: date
    status: str
    created_at: datetime
    staff_name: str
    willingness: str
    reason: str | None
    information: CandidateInformationState
    latest_willingness_event_id: int | None = None
    staff_union_no: str | None = None
    line_recipient_ready: bool | None = None

    def __post_init__(self) -> None:
        _positive_int(self.id, "candidate_id")
        _positive_int(self.staff_id, "staff_id")
        if not isinstance(self.service_start_date, date) or not isinstance(
            self.service_end_date, date
        ):
            raise TypeError("service_date_invalid")
        if self.service_start_date > self.service_end_date:
            raise ValueError("service_date_range_invalid")
        if self.status not in {"active", "selected", "withdrawn"}:
            raise ValueError("candidate_status_invalid")
        if not isinstance(self.created_at, datetime):
            raise TypeError("created_at_invalid")
        _required_text(self.staff_name, "staff_name", 100)
        if self.staff_union_no is not None:
            _required_text(self.staff_union_no, "staff_union_no", 50)
        if self.willingness not in {"pending", "willing", "unwilling"}:
            raise ValueError("willingness_invalid")
        if self.reason is not None:
            _required_text(self.reason, "reason", 500, allow_empty=True)
        if not isinstance(self.information, CandidateInformationState):
            raise TypeError("information_invalid")
        if self.latest_willingness_event_id is not None:
            _positive_int(self.latest_willingness_event_id, "latest_willingness_event_id")


@dataclass(frozen=True, slots=True)
class CandidateContactPoolState:
    pool_id: int | None
    case_no: str
    candidates: tuple[CandidateContactEntryState, ...]
    events: tuple[CandidateContactEventState, ...] = ()

    def __post_init__(self) -> None:
        if self.pool_id is not None:
            _positive_int(self.pool_id, "pool_id")
        _required_text(self.case_no, "case_no", 50)
        if not isinstance(self.candidates, tuple) or len(self.candidates) > 50:
            raise TypeError("candidates_invalid")
        if any(not isinstance(item, CandidateContactEntryState) for item in self.candidates):
            raise TypeError("candidate_entry_invalid")
        if not isinstance(self.events, tuple) or any(
            not isinstance(item, CandidateContactEventState) for item in self.events
        ):
            raise TypeError("events_invalid")
        event_ids = tuple(item.id for item in self.events)
        if event_ids != tuple(sorted(set(event_ids))):
            raise ValueError("event_ids_not_sorted_unique")


def _close(resource: Any) -> None:
    closer = getattr(resource, "close", None)
    if callable(closer):
        closer()


def _require_current_candidate(case_no: str, staff_id: int, start_date: str, end_date: str) -> dict[str, Any]:
    availability_kwargs = {
        "case_no": case_no,
        "segment_drafts": [{"staff_id": staff_id, "start_date": start_date, "end_date": end_date}],
        "as_of": SystemBusinessClock().today().isoformat(),
        "filter_policy": {"region": False, "cooking": False, "preferred_service_days": False, "daily_service_hours": False},
    }
    if segmented_facts_port is not None:
        availability_kwargs["facts_port"] = segmented_facts_port
    result = search_candidate_inquiry_availability(
        **availability_kwargs,
    )
    candidate = next(
        (item for item in result.get("candidate_options", []) if item.get("staff_id") == staff_id),
        None,
    )
    # Contacting a candidate is coordination, not a reservation or assignment.
    # Keep fresh coverage evidence even when dates need union coordination.
    if not isinstance(candidate, Mapping):
        raise CandidateMatchingError("candidate_staff_not_active")
    return dict(candidate)


def _coverage_fingerprint(case_no: str, candidate: Mapping[str, Any]) -> str:
    """Bind the saved contact candidate to the availability facts just rechecked."""
    return fingerprint_payload(
        {
            "case_no": case_no,
            "staff_id": candidate["staff_id"],
            "case_period_start": candidate["case_period_start"],
            "case_period_end": candidate["case_period_end"],
            "required_service_dates": candidate["required_service_dates"],
            "supported_service_dates": candidate["supported_service_dates"],
            "source_scheduling_version": candidate["source_scheduling_version"],
        }
    ).value


def _event_payload(value: Any) -> dict[str, Any]:
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, Mapping):
        raise ValueError("candidate_contact_event_invalid")
    return dict(parsed)


def _run_in_application_uow(operation: Callable[[Any, Any], dict[str, Any]]) -> dict[str, Any]:
    """Own one candidate-pool mutation transaction at the Application boundary."""
    connection = cursor = None
    unit_of_work = None
    try:
        connection = get_connection()
        unit_of_work = connection
        cursor = connection.cursor()
        result = operation(connection, cursor)
        if result.get("result") != "existing" and result.get("status") != "idempotent_replay":
            unit_of_work.commit()
        else:
            unit_of_work.rollback()
        return result
    except Exception:
        if unit_of_work is not None:
            try:
                unit_of_work.rollback()
            except BaseException:
                pass
        raise
    finally:
        _close(cursor)
        _close(connection)


def add_candidates(case_no: Any, candidates: Any, actor: Any, event_key: Any) -> dict[str, Any]:
    case_no = _required_text(case_no, "case_no", 50)
    actor = _required_text(actor, "actor", 100)
    event_key = _required_text(event_key, "event_key", 100)
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("candidate_list_required")
    selections = []
    seen: set[int] = set()
    for item in candidates:
        if not isinstance(item, Mapping):
            raise ValueError("candidate_invalid")
        staff_id = _positive_int(item.get("staff_id"), "staff_id")
        if staff_id in seen:
            continue
        seen.add(staff_id)
        start_date = _required_text(item.get("start_date"), "start_date", 10)
        end_date = _required_text(item.get("end_date"), "end_date", 10)
        selections.append((staff_id, start_date, end_date))
    return _run_in_application_uow(
        lambda connection, cursor: _add_candidates_in_transaction(
            connection, cursor, case_no, selections, actor, event_key
        )
    )


def _add_candidates_in_transaction(
    connection: Any,
    cursor: Any,
    case_no: str,
    selections: list[tuple[int, str, str]],
    actor: str,
    event_key: str,
) -> dict[str, Any]:
    try:
        cursor.execute("SELECT case_no,status FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
        order = cursor.fetchone()
        if not isinstance(order, Mapping):
            raise CandidateMatchingError("candidate_contact_order_not_negotiating")
        require_candidate_matching_open(cursor, case_no)
        lock_active_candidate_staff(cursor, [staff_id for staff_id, _, _ in selections])
        validated = []
        for staff_id, start_date, end_date in selections:
            candidate = _require_current_candidate(case_no, staff_id, start_date, end_date)
            candidate["coverage_fingerprint"] = _coverage_fingerprint(case_no, candidate)
            validated.append(candidate)
        cursor.execute("SELECT id FROM caregiver_candidate_contact_pools WHERE case_no=%s FOR UPDATE", (case_no,))
        pool = cursor.fetchone()
        if isinstance(pool, Mapping):
            pool_id = _positive_int(pool["id"], "pool_id")
        else:
            cursor.execute("INSERT INTO caregiver_candidate_contact_pools (case_no, created_by) VALUES (%s,%s)", (case_no, actor))
            pool_id = _positive_int(cursor.lastrowid, "pool_id")
        created_ids = []
        for candidate in validated:
            cursor.execute("SELECT id,status,service_start_date,service_end_date FROM caregiver_candidate_contact_entries WHERE pool_id=%s AND staff_id=%s AND active_marker=1 FOR UPDATE", (pool_id, candidate["staff_id"]))
            existing = cursor.fetchone()
            if isinstance(existing, Mapping):
                created_ids.append(_positive_int(existing["id"], "candidate_id"))
                before = (existing.get("service_start_date"), existing.get("service_end_date"))
                after = (candidate["case_period_start"], candidate["case_period_end"])
                if all(value is not None for value in before) and tuple(map(str, before)) != tuple(map(str, after)):
                    if existing.get("status") != "active":
                        raise ValueError("candidate_contact_period_not_editable")
                    cursor.execute(
                        "UPDATE caregiver_candidate_contact_entries SET service_start_date=%s,service_end_date=%s,coverage_fingerprint=%s WHERE id=%s",
                        (*after, candidate["coverage_fingerprint"], existing["id"]),
                    )
                    cursor.execute(
                        "INSERT INTO caregiver_candidate_contact_events (pool_id,candidate_id,event_type,event_key,actor,payload) VALUES (%s,%s,'willingness_changed',%s,%s,%s)",
                        (pool_id, existing["id"], "candidate-period-" + hashlib.sha256(f"{event_key}:{existing['id']}".encode()).hexdigest(), actor,
                         json.dumps({"response_kind": "candidate_period_refreshed", "willingness": "pending", "reason": "詢問期間已更新，請重新確認接案意願。", "before_start_date": str(before[0]), "before_end_date": str(before[1]), "after_start_date": str(after[0]), "after_end_date": str(after[1])}, ensure_ascii=False, sort_keys=True)),
                    )
                continue
            cursor.execute("INSERT INTO caregiver_candidate_contact_entries (pool_id, staff_id, service_start_date, service_end_date, coverage_fingerprint, active_marker) VALUES (%s,%s,%s,%s,%s,1)", (pool_id, candidate["staff_id"], candidate["case_period_start"], candidate["case_period_end"], candidate["coverage_fingerprint"]))
            created_ids.append(_positive_int(cursor.lastrowid, "candidate_id"))
        payload = {
            "candidate_ids": created_ids,
            "candidate_coverage_fingerprints": [
                {
                    "staff_id": candidate["staff_id"],
                    "coverage_fingerprint": candidate["coverage_fingerprint"],
                }
                for candidate in validated
            ],
        }
        cursor.execute(
            "SELECT id,pool_id,candidate_id,event_type,actor,payload "
            "FROM caregiver_candidate_contact_events WHERE event_key=%s FOR UPDATE",
            (event_key,),
        )
        existing_event = cursor.fetchone()
        if isinstance(existing_event, Mapping):
            if (
                existing_event.get("pool_id") == pool_id
                and existing_event.get("candidate_id") is None
                and existing_event.get("event_type") == "candidates_added"
                and existing_event.get("actor") == actor
                and _event_payload(existing_event.get("payload")) == payload
            ):
                return {
                    "pool_id": pool_id,
                    "candidate_ids": created_ids,
                    "status": "recorded",
                }
            raise ValueError("candidate_contact_idempotency_conflict")
        cursor.execute("INSERT INTO caregiver_candidate_contact_events (pool_id, candidate_id, event_type, event_key, actor, payload) VALUES (%s,NULL,'candidates_added',%s,%s,%s)", (pool_id, event_key, actor, json.dumps(payload, sort_keys=True)))
        return {"pool_id": pool_id, "candidate_ids": created_ids, "status": "recorded"}
    finally:
        pass


def case_for_information_delivery(task_id: int, event_key: str) -> str | None:
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pool.case_no FROM caregiver_candidate_contact_events event "
                "JOIN caregiver_candidate_contact_pools pool ON pool.id=event.pool_id "
                "JOIN caregiver_candidate_contact_entries entry "
                "ON entry.id=event.candidate_id AND entry.pool_id=pool.id "
                "WHERE event.event_key=%s AND event.event_type IN ('info_1_sent','info_2_sent','info_3_sent') "
                "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.line_task_id')) AS UNSIGNED)=%s "
                "AND entry.active_marker=1",
                (event_key, task_id),
            )
            row = cursor.fetchone()
            return _required_text(row["case_no"], "case_no", 50) if isinstance(row, Mapping) else None
    finally:
        _close(connection)


def query_pool(
    case_no: Any,
    *,
    connection: Any | None = None,
    for_update: bool = False,
) -> CandidateContactPoolState:
    """Read a typed pool; borrowed connections are never committed or closed."""

    case_no = _required_text(case_no, "case_no", 50)
    owns_connection = connection is None
    cursor = None
    try:
        if connection is None:
            connection = get_connection()
        cursor = connection.cursor()
        lock_clause = " FOR UPDATE" if for_update else ""
        cursor.execute(
            "SELECT id, case_no FROM caregiver_candidate_contact_pools WHERE case_no=%s"
            + lock_clause,
            (case_no,),
        )
        pool = cursor.fetchone()
        if not isinstance(pool, Mapping):
            return CandidateContactPoolState(pool_id=None, case_no=case_no, candidates=())
        pool_id = _positive_int(pool["id"], "pool_id")
        cursor.execute(
            "SELECT e.id, e.staff_id, e.service_start_date, e.service_end_date, e.status, e.created_at, "
            "s.name AS staff_name, s.union_no AS staff_union_no, EXISTS ("
            "SELECT 1 FROM line_identity_role_bindings binding WHERE binding.subject_type='staff' "
            "AND binding.subject_reference=CAST(s.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
            "AND binding.binding_status='bound' AND binding.line_user_id=s.line_user_id "
            "AND TRIM(binding.line_user_id) <> ''"
            ") AS line_recipient_ready "
            "FROM caregiver_candidate_contact_entries e JOIN staff s ON s.id=e.staff_id "
            "WHERE e.pool_id=%s AND e.active_marker=1 ORDER BY e.id" + lock_clause,
            (pool_id,),
        )
        entries = [dict(row) for row in cursor.fetchall() or []]
        cursor.execute(
            "SELECT event.id,event.candidate_id,event.event_type,event.event_key,event.actor,event.payload,event.occurred_at,"
            "CASE WHEN task.processing_status='failed' AND (task.error_code='line_reply_outcome_uncertain' OR EXISTS ("
            "SELECT 1 FROM line_delivery_attempt_events attempt WHERE attempt.task_id=task.id "
            "AND attempt.provider_outcome_type IN ('timeout','unavailable'))) THEN 'outcome_unknown' "
            "ELSE task.processing_status END AS current_delivery_status,task.sent_at_utc AS current_sent_at_utc "
            "FROM caregiver_candidate_contact_events event LEFT JOIN line_delivery_tasks task "
            "ON task.id=CAST(JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.line_task_id')) AS UNSIGNED) "
            "AND task.source_aggregate_identity=event.event_key "
            "AND task.source_aggregate_type IN ('candidate_matching_willingness_card','candidate_weekly_service_information') "
            "WHERE event.pool_id=%s ORDER BY event.occurred_at,event.id" + lock_clause, (pool_id,))
        events = [dict(row) for row in cursor.fetchall() or []]
        typed_events: list[CandidateContactEventState] = []
        for event in events:
            event_id = _positive_int(event.get("id"), "event_id")
            candidate_id = event.get("candidate_id")
            if candidate_id is not None:
                candidate_id = _positive_int(candidate_id, "candidate_id")
            occurred_at = event.get("occurred_at")
            if not isinstance(occurred_at, datetime):
                raise TypeError("event occurred_at must be a datetime value")
            payload = _event_payload(event.get("payload"))
            typed_events.append(
                CandidateContactEventState(
                    id=event_id,
                    candidate_id=candidate_id,
                    event_key=_required_text(event.get("event_key"), "event_key", 100),
                    event_type=_required_text(event.get("event_type"), "event_type", 100),
                    actor=_required_text(event.get("actor"), "actor", 100),
                    occurred_at=occurred_at,
                    payload_fingerprint=fingerprint_payload(payload).value,
                )
            )
        by_candidate: dict[int, list[dict[str, Any]]] = {}
        for event in events:
            candidate_id = event.get("candidate_id")
            if isinstance(candidate_id, int):
                by_candidate.setdefault(candidate_id, []).append(event)
        candidates: list[CandidateContactEntryState] = []
        for entry in entries:
            service_start_date = entry["service_start_date"]
            service_end_date = entry["service_end_date"]
            created_at = entry["created_at"]
            if type(service_start_date) is not date or type(service_end_date) is not date:
                raise TypeError("candidate service dates must be date values")
            if type(created_at) is not datetime:
                raise TypeError("candidate created_at must be a datetime value")
            willingness, reason, latest_willingness_event_id, information = _typed_candidate_projection(
                by_candidate.get(entry["id"], [])
            )
            candidates.append(
                CandidateContactEntryState(
                    id=entry["id"],
                    staff_id=entry["staff_id"],
                    service_start_date=service_start_date,
                    service_end_date=service_end_date,
                    status=entry["status"],
                    created_at=created_at,
                    staff_name=entry["staff_name"],
                    staff_union_no=entry.get("staff_union_no"),
                    line_recipient_ready=bool(entry["line_recipient_ready"]) if "line_recipient_ready" in entry else None,
                    willingness=willingness,
                    reason=reason,
                    information=information,
                    latest_willingness_event_id=latest_willingness_event_id,
                )
            )
        return CandidateContactPoolState(
            pool_id=pool_id,
            case_no=case_no,
            candidates=tuple(candidates),
            events=tuple(sorted(typed_events, key=lambda item: item.id)),
        )
    finally:
        _close(cursor)
        if owns_connection:
            _close(connection)


_MANUAL_INFORMATION_METHODS = {"phone", "in_person", "paper", "other"}


def _manual_information_preview(
    state: CandidateContactPoolState,
    candidate_id: Any,
    info_type: Any,
    confirmation_method: Any,
    reason: Any,
    actor: Any,
) -> dict[str, Any]:
    candidate_id = _positive_int(candidate_id, "candidate_id")
    if info_type not in {1, 2}:
        raise ValueError("info_type_invalid")
    confirmation_method = _required_text(
        confirmation_method, "confirmation_method", 30
    )
    if confirmation_method not in _MANUAL_INFORMATION_METHODS:
        raise ValueError("confirmation_method_invalid")
    reason = _required_text(reason, "reason", 500, allow_empty=True)
    actor = _required_text(actor, "actor", 100)
    candidate = next(
        (item for item in state.candidates if item.id == candidate_id),
        None,
    )
    if candidate is None:
        raise ValueError("candidate_contact_not_found")
    if candidate.status != "active":
        raise ValueError("candidate_contact_is_read_only")
    information = (
        candidate.information.information_1
        if info_type == 1
        else candidate.information.information_2
    )
    current_status = information.status if information is not None else None
    if current_status in {"sent", "manually_confirmed"}:
        raise ValueError("candidate_information_already_confirmed")
    expected_version = max((event.id for event in state.events), default=0)
    payload = {
        "case_no": state.case_no,
        "pool_id": state.pool_id,
        "candidate_id": candidate.id,
        "staff_id": candidate.staff_id,
        "info_type": info_type,
        "confirmation_method": confirmation_method,
        "reason": reason,
        "actor": actor,
        "expected_version": expected_version,
    }
    return {
        **payload,
        "current_status": current_status,
        "preview_fingerprint": fingerprint_payload(payload).value,
        "apply_allowed": True,
    }


def preview_manual_information_confirmation(
    case_no: Any,
    candidate_id: Any,
    info_type: Any,
    confirmation_method: Any,
    reason: Any,
    actor: Any,
) -> dict[str, Any]:
    case_no = _required_text(case_no, "case_no", 50)
    connection = cursor = None
    try:
        connection = get_connection()
        cursor = connection.cursor()
        require_candidate_matching_open(cursor, case_no)
        state = query_pool(case_no, connection=connection)
        return _manual_information_preview(
            state, candidate_id, info_type, confirmation_method, reason, actor
        )
    finally:
        _close(cursor)
        _close(connection)


def apply_manual_information_confirmation(
    case_no: Any,
    candidate_id: Any,
    info_type: Any,
    confirmation_method: Any,
    reason: Any,
    actor: Any,
    expected_version: Any,
    preview_fingerprint: Any,
    event_key: Any,
) -> dict[str, Any]:
    case_no = _required_text(case_no, "case_no", 50)
    candidate_id = _positive_int(candidate_id, "candidate_id")
    actor = _required_text(actor, "actor", 100)
    event_key = _required_text(event_key, "event_key", 100)
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
        raise ValueError("expected_version_invalid")
    preview_fingerprint = _required_text(
        preview_fingerprint, "preview_fingerprint", 64
    )
    if len(preview_fingerprint) != 64 or any(
        char not in "0123456789abcdef" for char in preview_fingerprint
    ):
        raise ValueError("preview_fingerprint_invalid")
    return _run_in_application_uow(
        lambda connection, cursor: _apply_manual_information_confirmation_in_transaction(
            connection,
            cursor,
            case_no,
            candidate_id,
            info_type,
            confirmation_method,
            reason,
            actor,
            expected_version,
            preview_fingerprint,
            event_key,
        )
    )


def _apply_manual_information_confirmation_in_transaction(
    connection: Any,
    cursor: Any,
    case_no: str,
    candidate_id: int,
    info_type: Any,
    confirmation_method: Any,
    reason: Any,
    actor: str,
    expected_version: int,
    preview_fingerprint: str,
    event_key: str,
) -> dict[str, Any]:
    try:
        cursor.execute(
            "SELECT status FROM orders WHERE case_no=%s FOR UPDATE", (case_no,)
        )
        cursor.fetchone()
        state = query_pool(case_no, connection=connection, for_update=True)
        existing = next(
            (event for event in state.events if event.event_key == event_key),
            None,
        )
        confirmation_method = _required_text(
            confirmation_method, "confirmation_method", 30
        )
        if confirmation_method not in _MANUAL_INFORMATION_METHODS:
            raise ValueError("confirmation_method_invalid")
        reason = _required_text(reason, "reason", 500, allow_empty=True)
        payload = {
            "delivery_status": "manually_confirmed",
            "confirmation_method": confirmation_method,
            "reason": reason,
            "preview_fingerprint": preview_fingerprint,
        }
        if existing is not None:
            if (
                existing.candidate_id == candidate_id
                and existing.event_type == f"info_{info_type}_sent"
                and existing.actor == actor
                and existing.payload_fingerprint == fingerprint_payload(payload).value
            ):
                return {
                    "status": "idempotent_replay",
                    "event_id": existing.id,
                    "pool_version": existing.id,
                    "delivery_status": "manually_confirmed",
                    "confirmation_method": confirmation_method,
                }
            raise ValueError("event_key_belongs_to_different_candidate_event")
        preview = _manual_information_preview(
            state, candidate_id, info_type, confirmation_method, reason, actor
        )
        require_candidate_matching_open(cursor, case_no)
        if preview["expected_version"] != expected_version:
            raise ValueError("candidate_contact_pool_version_stale")
        if preview["preview_fingerprint"] != preview_fingerprint:
            raise ValueError("candidate_information_preview_stale")
        candidate = next(item for item in state.candidates if item.id == candidate_id)
        _require_current_candidate(
            case_no,
            candidate.staff_id,
            candidate.service_start_date.isoformat(),
            candidate.service_end_date.isoformat(),
        )
        cursor.execute(
            "INSERT INTO caregiver_candidate_contact_events "
            "(pool_id,candidate_id,event_type,event_key,actor,payload) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (
                state.pool_id,
                candidate_id,
                f"info_{info_type}_sent",
                event_key,
                actor,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            ),
        )
        event_id = _positive_int(cursor.lastrowid, "event_id")
        return {
            "status": "recorded",
            "event_id": event_id,
            "pool_version": event_id,
            "delivery_status": "manually_confirmed",
            "confirmation_method": confirmation_method,
        }
    finally:
        pass


def preview_case_weekly_service(case_no: str, service_dates: tuple[date, ...] | None = None):
    case_no = _required_text(case_no, "case_no", 50)
    connection = get_connection()
    try:
        return MySqlMatchingNotificationRepository(connection).case_weekly_service_preview(case_no, service_dates)
    finally:
        _close(connection)


def preview_case_information(case_no: str, info_type: int):
    case_no = _required_text(case_no, "case_no", 50)
    if info_type not in (1, 2, 3):
        raise ValueError("info_type_invalid")
    connection = get_connection()
    try:
        if info_type == 3:
            from subsystems.orders.order_information import build_weekly_information
            with connection.cursor() as cursor:
                cursor.execute("SELECT start_date FROM orders WHERE case_no=%s", (case_no,))
                row = cursor.fetchone()
                if not isinstance(row, Mapping):
                    raise ValueError("order_information_target_not_found")
                service_dates = load_confirmed_service_dates(cursor, case_no)
                start, _ = effective_preview_period(row["start_date"], None, service_dates)
            weekly = MySqlMatchingNotificationRepository(connection).case_weekly_service_preview(case_no)
            return build_weekly_information(case_no, start, weekly)
        return MySqlOrderInformationRepository(connection).preview_case_information(case_no, info_type)
    finally:
        _close(connection)


def preview_information(case_no: str, candidate_id: int, info_type: int):
    case_no = _required_text(case_no, "case_no", 50)
    candidate_id = _positive_int(candidate_id, "candidate_id")
    if info_type not in (1, 2, 3):
        raise ValueError("info_type_invalid")
    connection = get_connection()
    try:
        return MySqlOrderInformationRepository(connection).preview_candidate_information(case_no, candidate_id, info_type)
    finally:
        _close(connection)


def preview_information_package(case_no: str, candidate_id: int, *, resend: bool = False):
    case_no = _required_text(case_no, "case_no", 50)
    candidate_id = _positive_int(candidate_id, "candidate_id")
    connection = get_connection()
    try:
        preview, _ = _information_package_preview(connection, case_no, candidate_id, resend=resend)
        return preview
    finally:
        _close(connection)


def _information_package_card(connection, case_no, document, reference):
    payload = candidate_contact_information_card(
        case_no, 1, tuple((section.title, section.rows) for section in document.line_sections), reference,
    )
    return configured_message_payload(connection, "card-candidate-information-package", json.loads(payload), {"case_no": case_no})


def _information_package_preview(
    connection, case_no, candidate_id, *, service_period=None,
    reference="preview-only", resend=False,
):
    repository = MySqlOrderInformationRepository(connection)
    options = {"for_update": service_period is not None, "service_period": service_period}
    documents = tuple(repository.preview_candidate_information(case_no, candidate_id, kind, **options) for kind in (1, 2))
    try:
        documents += (repository.preview_candidate_information(
            case_no, candidate_id, 3, require_saved_dates=not resend, **options,
        ),)
    except ValueError as error:
        if str(error) != "candidate_weekly_service_dates_not_ready" or service_period is not None:
            raise
    card = _information_package_card(connection, case_no, documents[0], reference)
    bubble = candidate_action_bubble(card["contents"])
    reply_text = tuple(node["text"] for node in bubble["body"]["contents"])
    reply_actions = tuple(node["action"]["label"] for node in bubble["footer"]["contents"])
    fingerprint = fingerprint_payload({
        "documents": [document.preview_fingerprint for document in documents],
        "reply_text": reply_text,
        "reply_actions": reply_actions,
    }).value if len(documents) == 3 else None
    preview = CandidateInformationPackagePreview(
        case_no, candidate_id, documents[0].staff_name, documents, reply_text, reply_actions, fingerprint,
    )
    return preview, card


def preview_weekly_service(case_no: str, candidate_id: int, service_dates: tuple[date, ...] | None = None):
    case_no = _required_text(case_no, "case_no", 50)
    candidate_id = _positive_int(candidate_id, "candidate_id")
    connection = get_connection()
    try:
        repository = MySqlMatchingNotificationRepository(connection)
        projection = (repository.candidate_weekly_service_preview(case_no, candidate_id)
                      if service_dates is None else
                      repository.candidate_weekly_service_preview(case_no, candidate_id, service_dates))
        rows = projection["rows"]
        required_days = projection["required_service_days"]
        projected_days = projection["projected_service_days"]
        warnings = []
        if required_days is None:
            warnings.append("約定服務天數尚未確認，請先確認需求。")
        elif projected_days != required_days:
            warnings.append(f"目前日期可提供 {projected_days} 天，與約定 {required_days} 天不符；請協調休假／服務日期後重新確認。")
        if projection["date_basis"] == "draft":
            warnings.append("試算日期尚未保存；保存後重新取得檔期提醒。")
            availability = {"conflicts": ()}
        elif projection["date_basis"] == "planned":
            availability = search_candidate_inquiry_availability(
                case_no, [{"staff_id": projection["staff_id"]}], SystemBusinessClock().today().isoformat(),
                segmented_facts_port, filter_policy={key: False for key in (
                    "region", "cooking", "preferred_service_days", "daily_service_hours")},
            )
        else:
            availability = search_segmented_caregiver_availability(
                case_no=case_no, segment_count=1,
                segment_drafts=[{"staff_id": projection["staff_id"]}],
                as_of=SystemBusinessClock().today().isoformat(), facts_port=segmented_facts_port,
                include_candidate_options=False,
                filter_policy={key: False for key in (
                    "region", "cooking", "preferred_service_days", "daily_service_hours")},
            )
        for conflict in availability["conflicts"]:
            if conflict["staff_id"] != projection["staff_id"]:
                continue
            message = {
                "buffer": "七天緩衝期重疊，僅提醒",
                "historical_reservation": "歷史或暫定檔期重疊，僅提醒，可繼續排班",
                "recommended_pending_deposit": "他案已推薦未付訂金，僅提醒，可繼續詢問",
                "candidate_contact_active": "他案候選聯繫中，僅提醒，可繼續詢問",
            }.get(conflict["reason_code"], "服務檔期衝突，請協調日期；正式排班禁止重疊寫入")
            warning = f'{conflict["work_date"]}：{message}。'
            if warning not in warnings:
                warnings.append(warning)
        return {
            "case_no": case_no,
            "candidate_id": candidate_id,
            "required_service_days": required_days,
            "projected_service_days": projected_days,
            "date_basis": projection["date_basis"],
            "warnings": tuple(warnings),
            "rows": tuple(
                {
                    "serial_number": row["serial_number"],
                    "staff_name": row["staff_name"],
                    "week_start_date": row["week_start_date"],
                    "week_end_date": row["week_end_date"],
                    "service_hours_per_day": row["service_hours_per_day"],
                    "weekly_work_days": row["weekly_work_days"],
                    "weekly_hours": row["weekly_hours"],
                    "special_leave_text": row.get("special_leave_text", ""),
                }
                for row in rows
            ),
        }
    finally:
        _close(connection)


def send_information(case_no: Any, candidate_id: Any, actor: Any, event_key: Any, preview_fingerprint: str | None, *,
                     resend: bool = False) -> dict[str, Any]:
    case_no = _required_text(case_no, "case_no", 50)
    candidate_id = _positive_int(candidate_id, "candidate_id")
    actor = _required_text(actor, "actor", 100)
    event_key = _required_text(event_key, "event_key", 100)
    return _run_in_application_uow(
        lambda connection, cursor: _send_information_in_transaction(
            connection, cursor, case_no, candidate_id, actor, event_key, preview_fingerprint, resend
        )
    )


def _candidate_line_recipient(cursor, case_no, entry):
    require_candidate_matching_open(cursor, case_no)
    recipient = entry.get("line_user_id")
    if not isinstance(recipient, str) or not recipient.strip():
        raise ValueError("caregiver_has_no_line_delivery_identity")
    return recipient.strip()


def _send_information_in_transaction(
    connection: Any,
    cursor: Any,
    case_no: str,
    candidate_id: int,
    actor: str,
    event_key: str,
    preview_fingerprint: str | None,
    resend: bool = False,
) -> dict[str, Any]:
    # Use the existing willingness event identity for callbacks and follow-up.
    event_type = "info_1_sent"
    try:
        cursor.execute("SELECT p.id AS pool_id, e.staff_id, e.service_start_date, e.service_end_date, "
                       "e.coverage_fingerprint,"
                       "e.active_marker,e.status AS candidate_status,"
                       "staff_binding.line_user_id,o.status AS order_status,o.start_date AS order_start_date,"
                       "o.end_date AS order_end_date,o.service_days FROM caregiver_candidate_contact_pools p "
                       "JOIN caregiver_candidate_contact_entries e ON e.pool_id=p.id "
                       "JOIN staff s ON s.id=e.staff_id "
                       "LEFT JOIN line_identity_role_bindings staff_binding "
                       "ON staff_binding.subject_type='staff' "
                       "AND staff_binding.subject_reference=CAST(s.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
                       "AND staff_binding.binding_status='bound' "
                       "AND staff_binding.line_user_id=s.line_user_id "
                       "JOIN orders o ON o.case_no=p.case_no "
                       "WHERE p.case_no=%s AND e.id=%s FOR UPDATE", (case_no, candidate_id))
        entry = cursor.fetchone()
        if not isinstance(entry, Mapping): raise ValueError("candidate_contact_not_found")
        cursor.execute("SELECT id,pool_id,candidate_id,event_type,actor,payload FROM caregiver_candidate_contact_events WHERE event_key=%s FOR UPDATE", (event_key,))
        existing = cursor.fetchone()
        if isinstance(existing, Mapping):
            existing_payload = _event_payload(existing.get("payload"))
            if (
                existing.get("pool_id") != entry.get("pool_id")
                or existing.get("candidate_id") != candidate_id
                or existing.get("event_type") != event_type
                or existing.get("actor") != actor
                or existing_payload.get("information_package") is not True
                or existing_payload.get("preview_fingerprint") != preview_fingerprint
                or (existing_payload.get("resend") is True or existing_payload.get("previous_package_event_id") is not None) != resend
            ):
                raise ValueError("candidate_information_idempotency_conflict")
            task_id = existing_payload.get("line_task_id")
            return {
                "status": "idempotent_replay",
                "event_id": existing["id"],
                "line_task_id": _positive_int(task_id, "line_task_id") if task_id is not None else None,
            }
        if entry["active_marker"] != 1 or (not resend and entry["candidate_status"] != "active"):
            raise ValueError("candidate_contact_not_found")
        recipient = _candidate_line_recipient(cursor, case_no, entry)
        if not resend:
            cursor.execute(
                "SELECT id FROM caregiver_candidate_contact_events "
                "WHERE candidate_id=%s AND event_type='info_1_sent' "
                "AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.information_package'))='true' LIMIT 1 FOR UPDATE",
                (candidate_id,),
            )
            if cursor.fetchone() is not None:
                raise ValueError("candidate_information_package_already_queued")
        service_period = _current_service_period(entry, load_confirmed_service_dates(cursor, case_no))
        refresh_period = service_period != (
            entry["service_start_date"], entry["service_end_date"],
        )
        coverage = None
        if not resend or refresh_period:
            coverage = _require_current_candidate(
                case_no, entry["staff_id"], str(service_period[0]), str(service_period[1]),
            )
        reference = hashlib.sha256(event_key.encode("utf-8")).hexdigest()
        preview, card = _information_package_preview(
            connection, case_no, candidate_id, service_period=service_period, reference=reference, resend=resend,
        )
        if preview.preview_fingerprint is None or (
            (not resend or preview_fingerprint is not None)
            and preview_fingerprint != preview.preview_fingerprint
        ):
            raise ValueError("candidate_information_preview_stale")
        delivery_key_str = event_key
        if resend:
            base_key = versioned_delivery_key(
                "candidate-info-package",
                target=f"{case_no}:{candidate_id}",
                version="package",
                content_fingerprint=preview.preview_fingerprint,
            )
            delivery_repo = MySqlLineDeliveryTaskRepository(connection)
            resolved_key, existing_task = resolve_delivery_key(delivery_repo, base_key)
            if existing_task is not None:
                existing_task_id = existing_task.task_id.value
                cursor.execute(
                    "SELECT id FROM caregiver_candidate_contact_events "
                    "WHERE candidate_id=%s AND CAST(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.line_task_id')) AS UNSIGNED)=%s "
                    "ORDER BY id DESC LIMIT 1",
                    (candidate_id, existing_task_id),
                )
                event_row = cursor.fetchone()
                return {
                    "status": "idempotent_replay",
                    "event_id": _positive_int(event_row["id"], "event_id") if event_row is not None else None,
                    "line_task_id": existing_task_id,
                }
            delivery_key_str = resolved_key.value
        refreshed_coverage_fingerprint = (
            _coverage_fingerprint(case_no, coverage)
            if refresh_period
            else None
        )
        if refresh_period and (
            service_period != (entry["service_start_date"], entry["service_end_date"])
            or refreshed_coverage_fingerprint != entry.get("coverage_fingerprint")
        ):
            cursor.execute(
                "UPDATE caregiver_candidate_contact_entries "
                "SET service_start_date=%s,service_end_date=%s,coverage_fingerprint=%s "
                "WHERE id=%s AND service_start_date=%s AND service_end_date=%s",
                (
                    service_period[0],
                    service_period[1],
                    refreshed_coverage_fingerprint,
                    candidate_id,
                    entry["service_start_date"],
                    entry["service_end_date"],
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("candidate_contact_period_conflict")
            cursor.execute(
                "INSERT INTO caregiver_candidate_contact_events "
                "(pool_id,candidate_id,event_type,event_key,actor,payload) "
                "VALUES (%s,%s,'willingness_changed',%s,%s,%s)",
                (
                    entry["pool_id"],
                    candidate_id,
                    f"{event_key}:period",
                    actor,
                    json.dumps(
                        {
                            "response_kind": "candidate_period_refreshed",
                            "before_start_date": str(entry["service_start_date"]),
                            "before_end_date": str(entry["service_end_date"]),
                            "after_start_date": str(service_period[0]),
                            "after_end_date": str(service_period[1]),
                            "before_coverage_fingerprint": str(
                                entry.get("coverage_fingerprint") or ""
                            ),
                            "after_coverage_fingerprint": refreshed_coverage_fingerprint,
                        },
                        sort_keys=True,
                    ),
                ),
            )
        table_documents = tuple(candidate_information_document(
            case_no, document.info_type, tuple((section.title, section.rows) for section in document.line_sections),
        ) for document in preview.documents)
        now = datetime.now(timezone.utc)
        message = canonical_line_payload_json(with_table_images(card, table_documents, delivery_key_str, now, candidate=True))
        delivery = MySqlLineDeliveryTaskRepository(connection).enqueue(
            LineDeliveryRequest(
                LineRecipient(LineRecipientType.USER, LineUserId(recipient)),
                LineMessageKind.FLEX,
                message,
                now,
                IdempotencyKey(delivery_key_str),
                CorrelationId(f"candidate-contact:{delivery_key_str}"),
                "candidate_matching_willingness_card",
                event_key,
            )
        )
        task_id = delivery.task_id.value
        event_payload = {
            "line_task_id": task_id, "delivery_status": "queued",
            "preview_fingerprint": preview_fingerprint, "information_package": True,
        }
        if resend:
            event_payload["resend"] = True
        cursor.execute(
            "INSERT INTO caregiver_candidate_contact_events (pool_id,candidate_id,event_type,event_key,actor,payload) VALUES (%s,%s,%s,%s,%s,%s)",
            (entry["pool_id"], candidate_id, event_type, event_key, actor, json.dumps(event_payload, sort_keys=True)),
        )
        event_id = _positive_int(cursor.lastrowid, "event_id")
        return {"status": "queued", "event_id": event_id, "line_task_id": task_id}
    finally:
        pass


def _current_service_period(
    row: Mapping[str, object], service_dates: tuple[date, ...],
) -> tuple[date, date]:
    start, end = effective_preview_period(
        row.get("order_start_date", row.get("start_date")),
        row.get("order_end_date", row.get("end_date")),
        service_dates,
    )
    if start is None or end is None:
        raise CandidateMatchingError("candidate_inquiry_dates_missing")
    if type(start) is not date or type(end) is not date:
        raise CandidateMatchingError("candidate_inquiry_dates_invalid")
    return candidate_inquiry_period(start, end, max_span_days=matching_max_span_days(row.get("service_days")))


def record_willingness(case_no: Any, candidate_id: Any, willingness: Any, reason: Any, actor: Any, event_key: Any) -> dict[str, Any]:
    case_no = _required_text(case_no, "case_no", 50); candidate_id = _positive_int(candidate_id, "candidate_id")
    actor = _required_text(actor, "actor", 100); event_key = _required_text(event_key, "event_key", 100)
    if willingness not in {"willing", "unwilling"}: raise ValueError("willingness_invalid")
    if not isinstance(reason, str): raise ValueError("reason_invalid")
    reason = _required_text(reason, "reason", 500, allow_empty=True)
    return _run_in_application_uow(
        lambda connection, cursor: _record_willingness_in_transaction(
            connection, cursor, case_no, candidate_id, willingness, reason, actor, event_key
        )
    )


def _record_willingness_in_transaction(
    connection: Any,
    cursor: Any,
    case_no: str,
    candidate_id: int,
    willingness: str,
    reason: str,
    actor: str,
    event_key: str,
) -> dict[str, Any]:
    try:
        cursor.execute(
            "SELECT p.id AS pool_id,o.status AS order_status "
            "FROM caregiver_candidate_contact_pools p "
            "JOIN caregiver_candidate_contact_entries e ON e.pool_id=p.id "
            "JOIN orders o ON o.case_no=p.case_no "
            "WHERE p.case_no=%s AND e.id=%s AND e.active_marker=1 "
            "AND e.status='active' FOR UPDATE",
            (case_no, candidate_id),
        )
        row = cursor.fetchone()
        if not isinstance(row, Mapping): raise ValueError("candidate_contact_not_found")
        require_candidate_matching_open(cursor, case_no)
        payload = {"willingness": willingness, "reason": reason}
        cursor.execute("SELECT id,pool_id,candidate_id,event_type,actor,payload FROM caregiver_candidate_contact_events WHERE event_key=%s FOR UPDATE", (event_key,))
        existing = cursor.fetchone()
        if isinstance(existing, Mapping):
            if (
                existing.get("pool_id") == row["pool_id"]
                and existing.get("candidate_id") == candidate_id
                and existing.get("event_type") == "willingness_changed"
                and existing.get("actor") == actor
                and _event_payload(existing.get("payload")) == payload
            ):
                return {"status":"idempotent_replay", "event_id":existing["id"]}
            raise ValueError("candidate_contact_idempotency_conflict")
        cursor.execute("INSERT INTO caregiver_candidate_contact_events (pool_id,candidate_id,event_type,event_key,actor,payload) VALUES (%s,%s,'willingness_changed',%s,%s,%s)", (row["pool_id"], candidate_id, event_key, actor, json.dumps(payload, ensure_ascii=False, sort_keys=True)))
        event_id = _positive_int(cursor.lastrowid, "event_id")
        return {"status":"recorded", "event_id":event_id}
    finally:
        pass


def _candidate_projection(events: list[dict[str, Any]]):
    willingness, reason = "pending", None
    latest_willingness_event_id: int | None = None
    information: dict[str, dict[str, Any] | None] = {"1": None, "2": None, "3": None}
    relevant_types = {"willingness_changed", "info_1_sent", "info_2_sent", "info_3_sent"}
    for event in events:
        event_type = event["event_type"]
        if event_type not in relevant_types:
            continue
        payload = _event_payload(event["payload"])
        if event_type == "willingness_changed":
            if payload.get("response_kind") == "candidate_period_refreshed" and payload.get("willingness") == "pending":
                information.update({"1": None, "2": None, "3": None})
            if payload.get("willingness") in {"pending", "willing", "unwilling"}:
                willingness, reason = payload["willingness"], payload.get("reason")
                if payload.get("response_kind") == "no_interest":
                    reason = "沒有意願"
                latest_willingness_event_id = _positive_int(
                    event["id"], "latest_willingness_event_id"
                )
            continue
        status = payload["delivery_status"]
        if event.get("current_delivery_status") is not None:
            status = {"pending": "queued", "processing": "pending", "sent": "sent",
                      "retryable_failed": "retryable_failed", "failed": "failed", "cancelled": "cancelled",
                      "outcome_unknown": "outcome_unknown"}[event["current_delivery_status"]]
        occurred_at = event.get("current_sent_at_utc") if status == "sent" else None
        info_dict: dict[str, Any] = {
            "status": status,
            "sent_at": (occurred_at or event["occurred_at"]).isoformat(),
        }
        if "id" in event and event["id"] is not None:
            info_dict["event_id"] = event["id"]
        if payload.get("line_task_id") is not None:
            info_dict["line_task_id"] = payload.get("line_task_id")
        information["package" if payload.get("information_package") is True else event_type[5]] = info_dict
    return willingness, reason, latest_willingness_event_id, information


def _typed_candidate_projection(
    events: list[dict[str, Any]],
) -> tuple[str, str | None, int | None, CandidateInformationState]:
    willingness, reason, latest_willingness_event_id, information = _candidate_projection(events)
    typed_information: dict[str, CandidateInformationDelivery | None] = {
        "1": None,
        "2": None,
        "3": None,
    }
    for key, value in information.items():
        if value is None:
            continue
        sent_at = value["sent_at"]
        if isinstance(sent_at, str):
            sent_at = datetime.fromisoformat(sent_at)
        elif not isinstance(sent_at, datetime):
            raise TypeError("information sent_at must be a datetime value")
        typed_information[key] = CandidateInformationDelivery(
            status=value["status"],
            sent_at=sent_at,
            event_id=_positive_int(value["event_id"], "information_event_id"),
            line_task_id=(
                _positive_int(value["line_task_id"], "information_line_task_id")
                if value.get("line_task_id") is not None else None
            ),
        )
    return (
        willingness,
        reason,
        latest_willingness_event_id,
        CandidateInformationState(
            information_1=typed_information["1"],
            information_2=typed_information["2"],
            information_3=typed_information["3"],
            package=typed_information.get("package"),
        ),
    )


__all__ = [
    "CandidateContactEventState",
    "CandidateContactEntryState",
    "CandidateContactPoolState",
    "CandidateInformationDelivery",
    "CandidateInformationState",
    "add_candidates",
    "query_pool",
    "record_willingness",
    "send_information",
    "apply_manual_information_confirmation",
    "preview_manual_information_confirmation",
]
