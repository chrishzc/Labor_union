"""Shared fresh-fact protection for ordinary precontract matching mutations."""

from shared_kernel.clock import SystemBusinessClock


def has_precontract_signing_or_commitment(
    cursor, case_no: str, *, lock: bool, current_plan_id: int | None = None,
) -> bool:
    """Use actual signing evidence; existing ordinary callers stay case-wide.

    The protected same-case rematch may have already retired older plans and
    their commitments. Only the explicit current-plan mode excludes that
    historical evidence, while still guarding any non-superseded session.
    """
    suffix = " FOR UPDATE" if lock else ""
    if current_plan_id is None:
        queries = (
            ("SELECT id FROM precontract_service_commitments WHERE case_no=%s LIMIT 1", (case_no,)),
            ("SELECT id FROM contract_external_signing_sessions WHERE case_no=%s AND session_state<>'superseded' LIMIT 1", (case_no,)),
            ("SELECT id FROM contract_signing_events WHERE case_no=%s AND event_type='signed_received' LIMIT 1", (case_no,)),
        )
    else:
        queries = (
            ("SELECT c.id FROM precontract_service_commitments c WHERE c.case_no=%s AND c.matching_plan_id=%s "
             "AND NOT EXISTS (SELECT 1 FROM precontract_service_commitment_events terminal "
             "WHERE terminal.commitment_id=c.id) LIMIT 1", (case_no, current_plan_id)),
            ("SELECT id FROM contract_external_signing_sessions WHERE case_no=%s AND session_state<>'superseded' LIMIT 1", (case_no,)),
            ("SELECT id FROM contract_signing_events WHERE case_no=%s AND matching_plan_id=%s "
             "AND event_type='signed_received' LIMIT 1", (case_no, current_plan_id)),
            # A partial signed-return row is also signing evidence, even if a
            # later event or receipt is missing.
            ("SELECT id FROM contract_document_versions WHERE case_no=%s AND matching_plan_id=%s "
             "AND document_role='signed_return' LIMIT 1", (case_no, current_plan_id)),
        )
    for sql, params in queries:
        cursor.execute(sql + suffix, params)
        if cursor.fetchone():
            return True
    return False


def has_current_formal_assignment(cursor, case_no: str, *, lock: bool) -> bool:
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT assignment.id FROM case_staff_assignments assignment "
        "LEFT JOIN scheduling_aggregates aggregate ON aggregate.case_no=assignment.case_no "
        "WHERE assignment.case_no=%s AND "
        "(aggregate.effective_generation_id=assignment.generation_id "
        "OR (assignment.generation_id IS NULL AND assignment.status IN ('planned','active','completed'))) "
        "LIMIT 1" + suffix,
        (case_no,),
    )
    return cursor.fetchone() is not None


def ordinary_matching_plan_blocker(cursor, case_no: str) -> str | None:
    """The caller holds the order row lock; specialized R-04/rematch retain their own gates."""
    if has_precontract_signing_or_commitment(cursor, case_no, lock=True):
        return "recommendation_signing_or_commitment_locked"
    cursor.execute(
        "SELECT o.case_no FROM orders o WHERE o.case_no=%s AND "
        "(o.status IN ('服務中','訂單完成') OR o.actual_end_date IS NOT NULL "
        "OR (o.actual_start_date IS NOT NULL AND o.actual_start_date<=%s) "
        "OR EXISTS (SELECT 1 FROM order_service_data_locks WHERE case_no=o.case_no)) "
        "LIMIT 1 FOR UPDATE",
        (case_no, SystemBusinessClock().today()),
    )
    if cursor.fetchone() is not None:
        return "recommendation_service_started"
    if has_current_formal_assignment(cursor, case_no, lock=True):
        return "recommendation_has_assignment"
    return None


ORDINARY_MATCHING_PLAN_BLOCKER_MESSAGES = {
    "recommendation_signing_or_commitment_locked": "本案已進入未作廢外部簽署、已收到簽回契約或已確認服務承諾，不可直接撤銷媒合方案或釋放檔期。",
    "recommendation_service_started": "本案已有正式服務紀錄或服務資料鎖，不可直接撤銷媒合方案或釋放檔期。",
    "recommendation_has_assignment": "本案已有正式指派，請走正式換人或請假代班流程。",
}
