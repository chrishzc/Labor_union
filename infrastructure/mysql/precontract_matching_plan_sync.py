"""Align an unsigned matching plan with the contractual Orders date projection.

The caller owns its transaction. Historical segments and real responses are
immutable; a successor records lineage, not a fabricated response to new dates.
"""
from __future__ import annotations

import json
from dataclasses import replace
from subsystems.scheduling.precontract_matching_plan_sync_contracts import MatchingPlanSyncResult

from shared_kernel.fingerprints import fingerprint_payload


def _is_covered(expected, segments):
    from subsystems.scheduling.precontract_matching_plan_sync_contracts import (
        MatchingPlanDatesStale, allocate_expected_service_dates,
    )
    try:
        return bool(allocate_expected_service_dates(expected, segments))
    except MatchingPlanDatesStale:
        return False


def accepted_alignment(cursor, case_no, plan_id, expected, *, covered, lock):
    # An existing inconsistent confirmation must never silently permit a
    # formal signing just because the historical lock agrees with the formula.
    from infrastructure.mysql.order_terms_read_model import _select_confirmed_service_dates
    confirmed_version, confirmed_dates = _select_confirmed_service_dates(cursor, case_no, lock)
    confirmation_required = "已確認的服務日期與新日期不同，請先重新確認服務日期。"
    if confirmed_version is not None and confirmed_dates != expected:
        return False, confirmation_required
    if covered:
        # Accepted interval coverage alone is insufficient: rest/day edits
        # must release obsolete dates and reserve newly needed dates.
        suffix = " FOR UPDATE" if lock else ""
        cursor.execute("SELECT d.lock_date FROM caregiver_availability_lock_days d "
                       "JOIN caregiver_availability_locks l ON l.id=d.lock_id "
                       "WHERE l.plan_id=%s AND l.status='active' AND l.is_active=1 AND d.active_marker=1 "
                       "ORDER BY d.lock_date" + suffix, (plan_id,))
        covered = tuple(row["lock_date"] for row in cursor.fetchall()) == expected
    if not covered and confirmed_dates != expected:
        return False, confirmation_required
    return covered, None


def _precontract_edit_blocker(cursor, order, *, lock):
    suffix = " FOR UPDATE" if lock else ""
    for sql in (
        "SELECT id FROM precontract_service_commitments WHERE case_no=%s LIMIT 1",
        "SELECT id FROM contract_external_signing_sessions WHERE case_no=%s AND session_state<>'superseded' LIMIT 1",
        "SELECT id FROM contract_signing_events WHERE case_no=%s AND event_type='signed_received' LIMIT 1",
    ):
        cursor.execute(sql + suffix, (order["case_no"],))
        if cursor.fetchone():
            return "本案已進入簽約或已確認服務，不可自動更換媒合方案。"
    return None


def _reconfirmation_required(cursor, order, plan, segments, suggested, reason, *, lock):
    # Only enable the date-choice actions when precontract edits are legal.
    # Actual sync still uses its ordinary occupancy, deposit and version guards.
    blocker = _precontract_edit_blocker(cursor, order, lock=lock)
    return (
        order, {**plan, "requires_date_reconfirmation": blocker is None and bool(suggested)},
        segments, suggested, "manual_required", blocker or reason,
        "signing_or_commitment_locked" if blocker else "confirmed_dates_mismatch",
    )


def _load(cursor, case_no, *, lock, prefer_confirmed_dates=True):
    from infrastructure.mysql.contract_full_preview_repository import (
        resolve_authoritative_precontract_service_dates,
    )
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT o.case_no,o.status,o.lifecycle_version,o.start_date,o.end_date,o.actual_start_date,"
        "o.contract_signing_date,o.service_days,o.custom_rest_dates,c.service_type "
        "FROM orders o JOIN clients c ON c.case_no=o.case_no WHERE o.case_no=%s" + suffix,
        (case_no,),
    )
    order = cursor.fetchone()
    if not order:
        raise ValueError("order_not_found")
    if order["status"] != "洽談中" or order["actual_start_date"] is not None:
        return order, None, (), (), "unchanged", None, None
    cursor.execute("SELECT id FROM case_staff_assignments WHERE case_no=%s LIMIT 1" + suffix, (case_no,))
    if cursor.fetchone():
        return order, None, (), (), "unchanged", None, None
    cursor.execute(
        "SELECT id,version,status,communication_version,start_date,end_date,is_active "
        "FROM caregiver_matching_plans WHERE case_no=%s AND is_active=1 "
        "AND status IN ('proposed','accepted')" + suffix, (case_no,),
    )
    plan = cursor.fetchone()
    if not plan:
        return order, None, (), (), "unchanged", None, None
    cursor.execute(
        "SELECT id,staff_id,assigned_start_date,assigned_end_date FROM caregiver_matching_plan_segments "
        "WHERE plan_id=%s ORDER BY segment_order" + suffix, (plan["id"],),
    )
    segments = tuple(cursor.fetchall())
    from infrastructure.mysql.precontract_date_reconfirmation import requires_precontract_date_reconfirmation
    if requires_precontract_date_reconfirmation(cursor, order, lock=lock):
        suggested = resolve_authoritative_precontract_service_dates(
            cursor, order, lock=lock, prefer_confirmed_dates=False,
        )
        return _reconfirmation_required(
            cursor, order, plan, segments, suggested,
            "排休方式已變更，原確認日期與新建議日期不同，請重新確認服務日期。",
            lock=lock,
        )
    # Explicit profile edits evaluate the new formula above. A retained
    # valid confirmation must not be overwritten on an equivalent alias
    # change or when the new formula agrees; missing/invalid dates fall back.
    expected = resolve_authoritative_precontract_service_dates(
        cursor, order, lock=lock, prefer_confirmed_dates=True,
    )
    if not expected:
        return order, plan, segments, expected, "manual_required", "訂單服務日期或排休方式尚未完整，請先核對。", "order_dates_incomplete"
    covered = _is_covered(expected, segments)
    if plan["status"] == "accepted":
        covered, reason = accepted_alignment(
            cursor, case_no, plan["id"], expected, covered=covered, lock=lock,
        )
        if reason:
            return _reconfirmation_required(
                cursor, order, plan, segments, expected, reason, lock=lock,
            )
    if covered:
        return order, plan, segments, expected, "unchanged", None, None
    if len(segments) != 1:
        return order, plan, segments, expected, "manual_required", "媒合方案為多月嫂或缺少區段，請先調整各月嫂服務日期。", "multi_caregiver_or_missing_segments"
    blocker = _precontract_edit_blocker(cursor, order, lock=lock)
    if blocker:
        return order, plan, segments, expected, "manual_required", blocker, "signing_or_commitment_locked"
    return order, plan, segments, expected, "stale", "訂單預期服務日期與目前媒合方案區段不一致。", "dates_out_of_sync"


def _view(plan, segments, expected, status, reason, reason_code):
    # Historical plan stores inclusive bounds, not historical rest weekdays.
    # Do not invent old working days: report the recorded interval endpoints.
    bounds = tuple(dict.fromkeys(str(day) for s in segments
                                 for day in (s["assigned_start_date"], s["assigned_end_date"])))
    return MatchingPlanSyncResult(
        status, reason, tuple(day.isoformat() for day in expected), bounds,
        status == "stale", int(plan["id"]) if plan else None,
        int(plan["version"]) if plan else None,
        int(segments[0]["id"]) if len(segments) == 1 else None,
        requires_date_reconfirmation=bool(plan and plan.get("requires_date_reconfirmation", False)),
        reason_code=reason_code,
    )


def query_precontract_matching_plan(cursor, case_no, *, lock=False):
    if not lock:
        cursor.execute("SELECT id FROM caregiver_matching_plans WHERE case_no=%s AND is_active=1 "
                       "AND status IN ('proposed','accepted')", (case_no,))
        if not cursor.fetchone():
            return None
    # A caller requiring the current locking read must acquire order/plan
    # locks in the same order as the sync writer, not lock the plan first.
    _, plan, segments, expected, status, reason, reason_code = _load(cursor, case_no, lock=lock)
    return None if plan is None else _view(plan, segments, expected, status, reason, reason_code)


def read_prior_matching_confirmation(cursor, case_no, plan_id, *, lock=False):
    """Return historical evidence, never a synthetic response for current dates."""
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT previous.id AS prior_plan_id,old_segment.id AS prior_segment_id,"
        "old_segment.staff_id,event.payload FROM caregiver_matching_plan_events event "
        "JOIN caregiver_matching_plans previous ON previous.id=event.plan_id "
        "JOIN caregiver_matching_plans successor ON successor.id=%s AND successor.case_no=previous.case_no "
        "JOIN caregiver_matching_plan_segments old_segment ON old_segment.plan_id=previous.id "
        "AND old_segment.id=CAST(JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.prior_segment_id')) AS UNSIGNED) "
        "JOIN caregiver_matching_plan_segments new_segment ON new_segment.plan_id=successor.id "
        "AND new_segment.id=CAST(JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.successor_segment_id')) AS UNSIGNED) "
        "AND new_segment.staff_id=old_segment.staff_id "
        "WHERE previous.case_no=%s AND previous.status='superseded' AND previous.version<successor.version "
        "AND event.event_type='plan_cancelled' "
        "AND JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.source'))='precontract_order_dates_sync' "
        "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.successor_plan_id')) AS UNSIGNED)=successor.id "
        "ORDER BY event.id DESC LIMIT 2" + suffix, (plan_id, case_no),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        return None
    lineage = rows[0]
    value = lineage["payload"]
    payload = json.loads(value) if isinstance(value, str) else value
    response_ids = payload.get("prior_response_ids", [])
    responses = {}
    if response_ids:
        if len(response_ids) > 2 or any(type(item) is not int or item <= 0 for item in response_ids):
            raise ValueError("matching_plan_sync_lineage_invalid")
        placeholders = ",".join(["%s"] * len(response_ids))
        cursor.execute(
            "SELECT response.id,response.segment_id,response.response_type,response.response_value "
            "FROM matching_response_events response "
            "JOIN caregiver_matching_plans original ON original.id=response.plan_id "
            "LEFT JOIN caregiver_matching_plan_segments segment ON segment.id=response.segment_id "
            "WHERE original.case_no=%s AND (response.segment_id IS NULL OR segment.staff_id=%s) "
            f"AND response.id IN ({placeholders})" + suffix,
            (case_no,lineage["staff_id"],*response_ids),
        )
        for row in cursor.fetchall():
            responses[row["response_type"]] = row
    legacy_id = payload.get("prior_legacy_willingness_event_id")
    legacy_willingness = None
    if type(legacy_id) is int and legacy_id > 0:
        cursor.execute("SELECT JSON_UNQUOTE(JSON_EXTRACT(event.payload,'$.willingness')) AS willingness "
                       "FROM caregiver_matching_plan_events event "
                       "JOIN caregiver_matching_plans p ON p.id=event.plan_id "
                       "JOIN caregiver_matching_plan_segments s ON s.id=event.segment_id "
                       "WHERE p.case_no=%s AND s.staff_id=%s AND event.id=%s AND event.event_type='willingness_changed'"
                       + suffix, (case_no,lineage["staff_id"],legacy_id))
        legacy = cursor.fetchone()
        if legacy and legacy["willingness"] in ("willing","unwilling"):
            legacy_willingness = legacy["willingness"]
    return {
        "prior_plan_id": int(lineage["prior_plan_id"]),
        "prior_segment_id": int(lineage["prior_segment_id"]),
        "prior_customer_decision": responses.get("customer_decision", {}).get("response_value"),
        "prior_caregiver_willingness": responses.get("caregiver_willingness", {}).get("response_value",legacy_willingness),
        "legacy_willingness_event_id": legacy_id if legacy_willingness else None,
        "responses": responses,
    }


def _key(case_no, operation, prior_plan_id, new_version):
    return fingerprint_payload({"case": case_no, "operation": operation,
                                "prior_plan_id": prior_plan_id, "version": new_version}).value


def prelock_matching_staff(connection, case_no, *, all_client_cases=False):
    """Same canonical staff-row mutex used by Scheduling, before root writes."""
    from infrastructure.mysql.order_terms_read_model import lock_staff_mutexes
    predicate = "o.client_id=(SELECT client_id FROM orders WHERE case_no=%s)" if all_client_cases else "p.case_no=%s"
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT s.staff_id FROM caregiver_matching_plan_segments s "
            "JOIN caregiver_matching_plans p ON p.id=s.plan_id "
            "JOIN orders o ON o.case_no=p.case_no "
            "WHERE " + predicate + " AND p.is_active=1 AND p.status IN ('proposed','accepted') "
            "AND o.status='洽談中' AND o.actual_start_date IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM case_staff_assignments a WHERE a.case_no=o.case_no) ORDER BY s.staff_id",
            (case_no,),
        )
        staff_ids = tuple(sorted({int(row["staff_id"]) for row in cursor.fetchall()}))
        lock_staff_mutexes(cursor, staff_ids)
        return staff_ids


def sync_precontract_matching_plan_on_order_dates_change(
    connection, case_no, *, actor, expected_order_version=None,
    expected_plan_id=None, expected_plan_version=None, prelocked_staff_ids=None,
    prefer_confirmed_dates=True, sync_client_due_dates=True,
):
    from subsystems.scheduling.availability_lock_acquisition_workflow import (
        _occupancy_conflicts, _persist_acquired_lock,
    )
    from subsystems.scheduling.availability_lock_release_workflow import (
        _load_deposit_settlement_projection, _release_blockers,
        _load_lock_rows_for_update, _assert_lock_days_active, _persist_released_lock_rows,
        _build_release_event_payload,
    )
    staff_ids = tuple(prelocked_staff_ids) if prelocked_staff_ids is not None else prelock_matching_staff(connection, case_no)
    with connection.cursor() as cursor:
        if not staff_ids and expected_order_version is None:
            cursor.execute("SELECT id FROM caregiver_matching_plans WHERE case_no=%s AND is_active=1 "
                           "AND status IN ('proposed','accepted')", (case_no,))
            if not cursor.fetchone():
                return None
        order, plan, segments, expected, status, reason, reason_code = _load(
            cursor, case_no, lock=True, prefer_confirmed_dates=prefer_confirmed_dates,
        )
        view = _view(plan, segments, expected, status, reason, reason_code)
        if expected_order_version is not None and (
            int(order["lifecycle_version"]) != expected_order_version
            or (view.plan_id, view.plan_version) != (expected_plan_id, expected_plan_version)
        ):
            raise ValueError("matching_plan_sync_version_conflict")
        if status != "stale":
            return None if plan is None else view
        old_segment = segments[0]
        if any(int(s["staff_id"]) not in staff_ids for s in segments):
            # Plan changed after preflight: never acquire a new mutex after root.
            raise ValueError("matching_plan_sync_staff_conflict")
        cursor.execute(
            "SELECT id FROM caregiver_availability_locks WHERE plan_id=%s "
            "AND status='active' AND is_active=1 FOR UPDATE", (plan["id"],)
        )
        locks = tuple(cursor.fetchall())
        lock_id = None
        lock_days = ()
        deposit_preserved = False
        if plan["status"] == "accepted":
            if len(locks) != 1:
                return replace(view, status="manual_required", can_align=False,
                               reason="既有檔期鎖紀錄不完整，請先核對。", reason_code="lock_or_plan_inconsistent")
            lock_id = int(locks[0]["id"])
            try:
                lock, lock_days = _load_lock_rows_for_update(cursor, lock_id)
                _assert_lock_days_active(lock_days)
                from infrastructure.mysql.client_receipt_reconciliation_repository import MySqlClientReceiptReconciliationRepository
                deposit = _load_deposit_settlement_projection(
                    cursor, case_no, connection, allow_unconfirmed_missing=True,
                    confirmation_loader=lambda c, case: MySqlClientReceiptReconciliationRepository(c).query_unreceived_deposit(case)
                )
                blockers = _release_blockers(order, deposit, plan, lock)
            except ValueError:
                return replace(view, status="manual_required", can_align=False,
                               reason="訂金或檔期鎖無法安全確認，請先核對。", reason_code="lock_or_plan_inconsistent")
            deposit_blockers = {"deposit_not_zero", "deposit_receipt_unconfirmed"}
            non_deposit_blockers = [blocker for blocker in blockers if blocker not in deposit_blockers]
            if non_deposit_blockers:
                return replace(view, status="manual_required", can_align=False,
                               reason="檔期鎖或媒合方案狀態受保護，不可自動同步。", reason_code="lock_or_plan_inconsistent")
            deposit_preserved = bool(blockers)
            if any(day["segment_id"] != old_segment["id"] or
                   day["staff_id"] != old_segment["staff_id"] for day in lock_days):
                return replace(view, status="manual_required", can_align=False,
                               reason="檔期鎖與既有區段不一致，請先核對。", reason_code="lock_or_plan_inconsistent")
        elif locks:
            return replace(view, status="manual_required", can_align=False, reason="媒合方案與檔期鎖狀態不一致，請先核對。", reason_code="lock_or_plan_inconsistent")
        # Current confirmed dates must match the new contract dates before
        # retaining an accepted reservation; missing/old confirmation cannot
        # be silently replaced by a newly asserted human decision.
        if lock_id is not None:
            cursor.execute("SELECT d.service_date FROM confirmed_service_date_versions v "
                           "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
                           "WHERE v.case_no=%s AND v.is_current=1 ORDER BY d.ordinal FOR UPDATE", (case_no,))
            if tuple(row["service_date"] for row in cursor.fetchall()) != expected:
                return replace(view, status="manual_required", can_align=False,
                               reason="已確認的服務日期與新日期不同，請先重新確認服務日期。",
                               reason_code="confirmed_dates_mismatch", requires_date_reconfirmation=True)
        new_start, new_end = expected[0], expected[-1]
        staff_ids = [int(old_segment["staff_id"])]
        snapshot = {
            "case_no": case_no, "plan_id": int(plan["id"]), "case_start_date": str(new_start),
            "case_end_date": str(new_end), "staff_ids": staff_ids,
            "segments": [{"segment_id": int(old_segment["id"]), "segment_order": 1, "staff_id": int(old_segment["staff_id"]),
                          "assigned_start_date": str(new_start), "assigned_end_date": str(new_end)}],
            "lock_rows": [{"segment_id": int(old_segment["id"]), "staff_id": int(old_segment["staff_id"]),
                           "lock_date": str(day)} for day in expected],
        }
        if lock_id is not None:
            try:
                conflicts = _occupancy_conflicts(cursor, snapshot, ignored_lock_id=lock_id)
            except ValueError:
                return replace(view, status="manual_required", can_align=False, reason="新服務時段不完整，請先核對。", reason_code="order_dates_incomplete")
            blocking = [row for row in conflicts if row["source_type"] != "buffer"]
            if blocking:
                conflict_dates = "、".join(sorted({str(row["lock_date"]) for row in blocking}))
                return replace(view, status="conflict", can_align=False,
                               reason=f"月嫂新檔期有衝突（{conflict_dates}），請調整媒合方案。",
                               reason_code="caregiver_schedule_conflict")
        cursor.execute("SELECT id,segment_id,response_type,response_value FROM matching_response_events "
                       "WHERE plan_id=%s ORDER BY occurred_at_utc DESC,id DESC FOR UPDATE", (plan["id"],))
        original_responses = {}
        for response in cursor.fetchall():
            original_responses.setdefault((response["response_type"], response["segment_id"]), response)
        if plan["version"] > 1:
            prior = read_prior_matching_confirmation(cursor, case_no, plan["id"], lock=True)
            if prior is not None:
                for current_type, previous_response in prior["responses"].items():
                    response_key = (current_type, None if current_type == "customer_decision" else old_segment["id"])
                    original_responses.setdefault(response_key, previous_response)
        if lock_id is not None:
            accepted = original_responses.get(("customer_decision", None))
            if accepted is None or accepted["response_value"] != "accepted":
                return replace(view, status="manual_required", can_align=False,
                               reason="找不到原媒合接受的紀錄，請先核對。", reason_code="lock_or_plan_inconsistent")
        cursor.execute("SELECT id FROM caregiver_matching_plan_events WHERE plan_id=%s AND segment_id=%s "
                       "AND event_type='willingness_changed' ORDER BY occurred_at DESC,id DESC LIMIT 1 FOR UPDATE",
                       (plan["id"],old_segment["id"]))
        legacy_willingness = cursor.fetchone()
        prior_legacy_id = int(legacy_willingness["id"]) if legacy_willingness else (
            prior.get("legacy_willingness_event_id") if plan["version"] > 1 and prior is not None else None)
        cursor.execute("SELECT MAX(version) AS max_version FROM caregiver_matching_plans WHERE case_no=%s", (case_no,))
        new_version = int(cursor.fetchone()["max_version"]) + 1
        event_ref = _key(case_no, "dates", plan["id"], new_version)
        if lock_id is not None:
            _persist_released_lock_rows(cursor, lock_id, plan["id"], actor, len(lock_days))
        cursor.execute(
            "UPDATE caregiver_matching_plans SET status='superseded',is_active=NULL,communication_version=communication_version+1 "
            "WHERE id=%s AND is_active=1 AND communication_version=%s", (plan["id"], plan["communication_version"]),
        )
        if cursor.rowcount != 1:
            raise ValueError("matching_plan_sync_version_conflict")
        cursor.execute("UPDATE matching_line_interactions SET interaction_status='revoked' WHERE plan_id=%s AND interaction_status='active'", (plan["id"],))
        cursor.execute(
            "INSERT INTO caregiver_matching_plans (case_no,version,status,is_active,start_date,end_date,created_by) "
            "VALUES (%s,%s,%s,1,%s,%s,%s)", (case_no,new_version,plan["status"],new_start,new_end,actor),
        )
        new_plan_id = int(cursor.lastrowid)
        cursor.execute(
            "INSERT INTO caregiver_matching_plan_segments (plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
            "VALUES (%s,1,%s,%s,%s)", (new_plan_id,old_segment["staff_id"],new_start,new_end),
        )
        new_segment_id = int(cursor.lastrowid)
        lineage = {"source":"precontract_order_dates_sync","successor_plan_id":new_plan_id,
                   "successor_segment_id":new_segment_id,"prior_segment_id":old_segment["id"],
                   "prior_status":plan["status"],"prior_communication_version":plan["communication_version"],
                   "prior_response_ids": [int(row["id"]) for row in original_responses.values()],
                   "prior_legacy_willingness_event_id": prior_legacy_id,
                   "new_expected_dates":[str(day) for day in expected]}
        cursor.execute(
            "INSERT INTO caregiver_matching_plan_events (plan_id,segment_id,event_type,event_key,actor,payload) "
            "VALUES (%s,NULL,'plan_cancelled',%s,%s,%s)",
            (plan["id"],f"sync-plan:{event_ref}",actor,json.dumps(lineage,ensure_ascii=False)),
        )
        if lock_id is not None:
            # Retain the exact released occupancy and finance evidence in the
            # existing release event shape; lineage describes the supersession.
            from domains.client_finance.reconciliation import UnreceivedDepositConfirmation
            release_reason = "媒合方案服務日期同步"
            prior_snapshot = {
                "case_start_date": str(plan["start_date"]), "case_end_date": str(plan["end_date"]),
                "staff_ids": staff_ids,
                "segments": [{"segment_id":int(old_segment["id"]),"segment_order":1,"staff_id":int(old_segment["staff_id"]),
                              "assigned_start_date":str(old_segment["assigned_start_date"]),
                              "assigned_end_date":str(old_segment["assigned_end_date"])}],
                "lock_rows": [{"segment_id":day["segment_id"],"staff_id":day["staff_id"],"lock_date":str(day["lock_date"])}
                              for day in lock_days],
            }
            release_payload = _build_release_event_payload(
                {"case_no":case_no,"plan_id":plan["id"],"lock_id":lock_id,"actor":actor,"reason":release_reason},
                prior_snapshot, finance_confirmation=deposit if isinstance(deposit, UnreceivedDepositConfirmation) and deposit.confirmed else None,
            )
            release_payload.update(lineage, plan_status="superseded")
            if deposit_preserved:
                release_payload["deposit_preserved_on_date_sync"] = True
            cursor.execute(
                "INSERT INTO caregiver_availability_lock_events (lock_id,event_type,event_key,actor,reason,payload) "
                "VALUES (%s,'lock_released',%s,%s,%s,%s)",
                (lock_id,f"sync-release:{event_ref}",actor,release_reason,json.dumps(release_payload,ensure_ascii=False)),
            )
            snapshot["plan_id"] = new_plan_id
            snapshot["segments"][0]["segment_id"] = new_segment_id
            for row in snapshot["lock_rows"]:
                row["segment_id"] = new_segment_id
            _persist_acquired_lock(cursor, {"case_no": case_no, "plan_id":new_plan_id,
                                           "event_key":f"sync-acquire:{event_ref}", "actor":actor},
                                   snapshot, advance_plan=False)
        from infrastructure.mysql.service_date_confirmation_repository import (
            sync_negotiation_order_service_date_bounds,
        )
        accounting = sync_negotiation_order_service_date_bounds(
            cursor, case_no, expected, actor=actor,
            mutation_identity=f"service-date-due-sync:matching:{event_ref}",
            sync_client_due_dates=sync_client_due_dates,
        )
        return MatchingPlanSyncResult("synced", f"已同步更新媒合方案區段至 {new_start}～{new_end}",
                                      tuple(str(day) for day in expected), (str(new_start),str(new_end)),
                                      False,new_plan_id,new_version,new_segment_id,
                                      accounting_freeze_reminder=accounting.accounting_freeze_reminder,
                                      accounting_due_date_account_version=accounting.accounting_due_date_account_version)
