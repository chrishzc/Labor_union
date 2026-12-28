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
    # Identical ownership invariant to Full Contract Preview: every expected
    # date has exactly one owner, and no segment is left without service.
    owners = [tuple(s["id"] for s in segments
                    if s["assigned_start_date"] <= day <= s["assigned_end_date"])
              for day in expected]
    return bool(expected) and all(len(ids) == 1 for ids in owners) and {
        ids[0] for ids in owners
    } == {s["id"] for s in segments}


def _load(cursor, case_no, *, lock):
    from infrastructure.mysql.contract_full_preview_repository import _expected_service_dates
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
        return order, None, (), (), "unchanged", None
    cursor.execute("SELECT id FROM case_staff_assignments WHERE case_no=%s LIMIT 1" + suffix, (case_no,))
    if cursor.fetchone():
        return order, None, (), (), "unchanged", None
    cursor.execute(
        "SELECT id,version,status,communication_version,start_date,end_date,is_active "
        "FROM caregiver_matching_plans WHERE case_no=%s AND is_active=1 "
        "AND status IN ('proposed','accepted')" + suffix, (case_no,),
    )
    plan = cursor.fetchone()
    if not plan:
        return order, None, (), (), "unchanged", None
    cursor.execute(
        "SELECT id,staff_id,assigned_start_date,assigned_end_date FROM caregiver_matching_plan_segments "
        "WHERE plan_id=%s ORDER BY segment_order" + suffix, (plan["id"],),
    )
    segments = tuple(cursor.fetchall())
    expected = _expected_service_dates(order)
    if not expected:
        return order, plan, segments, expected, "manual_required", "訂單服務日期或排休方式尚未完整，請先核對。"
    if _is_covered(expected, segments):
        return order, plan, segments, expected, "unchanged", None
    if len(segments) != 1:
        return order, plan, segments, expected, "manual_required", "媒合方案為多月嫂或缺少區段，請先調整各月嫂服務日期。"
    if order["contract_signing_date"] is not None:
        return order, plan, segments, expected, "manual_required", "本案已登錄簽約日，不可自動變更媒合方案。"
    for sql in (
        "SELECT id FROM precontract_service_commitments WHERE case_no=%s LIMIT 1",
        "SELECT id FROM contract_external_signing_sessions WHERE case_no=%s AND session_state<>'superseded' LIMIT 1",
        "SELECT id FROM contract_signing_events WHERE case_no=%s AND event_type='signed_received' LIMIT 1",
    ):
        cursor.execute(sql + suffix, (case_no,))
        if cursor.fetchone():
            return order, plan, segments, expected, "manual_required", "本案已進入簽約或已確認服務，不可自動更換媒合方案。"
    return order, plan, segments, expected, "stale", "訂單預期服務日期與目前媒合方案區段不一致。"


def _view(plan, segments, expected, status, reason):
    # Historical plan stores inclusive bounds, not historical rest weekdays.
    # Do not invent old working days: report the recorded interval endpoints.
    bounds = tuple(dict.fromkeys(str(day) for s in segments
                                 for day in (s["assigned_start_date"], s["assigned_end_date"])))
    return MatchingPlanSyncResult(
        status, reason, tuple(day.isoformat() for day in expected), bounds,
        status == "stale", int(plan["id"]) if plan else None,
        int(plan["version"]) if plan else None,
        int(segments[0]["id"]) if len(segments) == 1 else None,
    )


def query_precontract_matching_plan(cursor, case_no):
    cursor.execute("SELECT id FROM caregiver_matching_plans WHERE case_no=%s AND is_active=1 "
                   "AND status IN ('proposed','accepted')", (case_no,))
    if not cursor.fetchone():
        return None
    _, plan, segments, expected, status, reason = _load(cursor, case_no, lock=False)
    return None if plan is None else _view(plan, segments, expected, status, reason)


def _key(case_no, operation, prior_plan_id, new_version):
    return fingerprint_payload({"case": case_no, "operation": operation,
                                "prior_plan_id": prior_plan_id, "version": new_version}).value


def sync_precontract_matching_plan_on_order_dates_change(
    connection, case_no, *, actor, expected_order_version=None,
    expected_plan_id=None, expected_plan_version=None,
):
    from subsystems.scheduling.occupancy_mutex import lock_staff_occupancy_mutex
    from subsystems.scheduling.availability_lock_acquisition_workflow import (
        _occupancy_conflicts, _persist_acquired_lock,
    )
    from subsystems.scheduling.availability_lock_release_workflow import (
        _load_deposit_settlement_projection, _release_blockers,
        _load_lock_rows_for_update, _assert_lock_days_active, _persist_released_lock_rows,
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT s.staff_id FROM caregiver_matching_plan_segments s "
            "JOIN caregiver_matching_plans p ON p.id=s.plan_id "
            "WHERE p.case_no=%s AND p.is_active=1 AND p.status IN ('proposed','accepted') ORDER BY s.staff_id",
            (case_no,),
        )
        staff_ids = sorted({int(row["staff_id"]) for row in cursor.fetchall()})
        if staff_ids:
            lock_staff_occupancy_mutex(cursor, staff_ids)
        elif expected_order_version is None:
            # No active plan with staff means no writes are needed. A malformed
            # plan still needs a visible warning (read path examines it).
            cursor.execute("SELECT id FROM caregiver_matching_plans WHERE case_no=%s AND is_active=1 "
                           "AND status IN ('proposed','accepted')", (case_no,))
            if not cursor.fetchone():
                return None
        order, plan, segments, expected, status, reason = _load(cursor, case_no, lock=True)
        view = _view(plan, segments, expected, status, reason)
        if expected_order_version is not None and (
            int(order["lifecycle_version"]) != expected_order_version
            or (view.plan_id, view.plan_version) != (expected_plan_id, expected_plan_version)
        ):
            raise ValueError("matching_plan_sync_version_conflict")
        if status != "stale":
            return None if plan is None else view
        old_segment = segments[0]
        if int(old_segment["staff_id"]) not in staff_ids:
            raise ValueError("matching_plan_sync_staff_conflict")
        cursor.execute(
            "SELECT id FROM caregiver_availability_locks WHERE plan_id=%s "
            "AND status='active' AND is_active=1 FOR UPDATE", (plan["id"],)
        )
        locks = tuple(cursor.fetchall())
        lock_id = None
        lock_days = ()
        if plan["status"] == "accepted":
            if len(locks) != 1:
                return replace(view, status="manual_required", can_align=False,
                               reason="既有檔期鎖紀錄不完整，請先核對。")
            lock_id = int(locks[0]["id"])
            try:
                lock, lock_days = _load_lock_rows_for_update(cursor, lock_id)
                _assert_lock_days_active(lock_days)
                deposit = _load_deposit_settlement_projection(cursor, case_no, connection)
                blockers = _release_blockers(order, deposit, plan, lock)
            except ValueError:
                return replace(view, status="manual_required", can_align=False,
                               reason="訂金或檔期鎖無法安全確認，請先核對。")
            if blockers:
                return replace(view, status="manual_required", can_align=False,
                               reason="已收訂金或檔期鎖受保護，不可自動同步。")
            if any(day["segment_id"] != old_segment["id"] or
                   day["staff_id"] != old_segment["staff_id"] for day in lock_days):
                return replace(view, status="manual_required", can_align=False,
                               reason="檔期鎖與既有區段不一致，請先核對。")
        elif locks:
            return replace(view, status="manual_required", can_align=False, reason="媒合方案與檔期鎖狀態不一致，請先核對。")
        # Current confirmed dates must match the new contract dates before
        # retaining an accepted reservation; missing/old confirmation cannot
        # be silently replaced by a newly asserted human decision.
        if lock_id is not None:
            cursor.execute("SELECT d.service_date FROM confirmed_service_date_versions v "
                           "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
                           "WHERE v.case_no=%s AND v.is_current=1 ORDER BY d.ordinal FOR UPDATE", (case_no,))
            if tuple(row["service_date"] for row in cursor.fetchall()) != expected:
                return replace(view, status="manual_required", can_align=False,
                               reason="已確認的服務日期與新日期不同，請先重新確認服務日期。")
        new_start, new_end = expected[0], expected[-1]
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
                return replace(view, status="manual_required", can_align=False, reason="新服務時段不完整，請先核對。")
            blocking = [row for row in conflicts if row["source_type"] != "buffer"]
            if blocking:
                conflict_dates = "、".join(sorted({str(row["lock_date"]) for row in blocking}))
                return replace(view, status="conflict", can_align=False,
                               reason=f"月嫂新檔期有衝突（{conflict_dates}），請調整媒合方案。")
        cursor.execute("SELECT id,segment_id,response_type,response_value FROM matching_response_events "
                       "WHERE plan_id=%s ORDER BY occurred_at_utc DESC,id DESC FOR UPDATE", (plan["id"],))
        original_responses = {}
        for response in cursor.fetchall():
            original_responses.setdefault((response["response_type"], response["segment_id"]), response)
        if lock_id is not None:
            accepted = original_responses.get(("customer_decision", None))
            if accepted is None or accepted["response_value"] != "accepted":
                return replace(view, status="manual_required", can_align=False,
                               reason="找不到原媒合接受的紀錄，請先核對。")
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
                   "new_expected_dates":[str(day) for day in expected]}
        cursor.execute(
            "INSERT INTO caregiver_matching_plan_events (plan_id,segment_id,event_type,event_key,actor,payload) "
            "VALUES (%s,NULL,'plan_cancelled',%s,%s,%s)",
            (plan["id"],f"sync-plan:{event_ref}",actor,json.dumps(lineage,ensure_ascii=False)),
        )
        if lock_id is not None:
            # Retain the actual accepted reservation, not a synthetic acceptance.
            cursor.execute(
                "INSERT INTO caregiver_availability_lock_events (lock_id,event_type,event_key,actor,reason,payload) "
                "VALUES (%s,'lock_released',%s,%s,%s,%s)",
                (lock_id,f"sync-release:{event_ref}",actor,"媒合方案服務日期同步",json.dumps(lineage,ensure_ascii=False)),
            )
            snapshot["plan_id"] = new_plan_id
            snapshot["segments"][0]["segment_id"] = new_segment_id
            for row in snapshot["lock_rows"]:
                row["segment_id"] = new_segment_id
            _persist_acquired_lock(cursor, {"case_no": case_no, "plan_id":new_plan_id,
                                           "event_key":f"sync-acquire:{event_ref}", "actor":actor},
                                   snapshot, advance_plan=False)
        return MatchingPlanSyncResult("synced", f"已同步更新媒合方案區段至 {new_start}～{new_end}",
                                      tuple(str(day) for day in expected), (str(new_start),str(new_end)),
                                      False,new_plan_id,new_version,new_segment_id)
