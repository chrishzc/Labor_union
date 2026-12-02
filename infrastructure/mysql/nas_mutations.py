"""
File: nas_mutations.py
Description: 定義與調用受控 NAS 刪除與替換預存程序，並提供資料庫程序同步與檢查。
"""
from __future__ import annotations

import hashlib
import json
import re

from infrastructure.mysql.registry_case_deletion import nas_case_deletion_body


# Identifiers are project-owned constants, never request parameters.
RELATIONS = {
    "staff_regions": ("region_name", "custom_region_detail"),
    "staff_time_slots": ("slot_name", "custom_slot_detail"),
    "staff_cooking_skills": ("skill_name", "custom_skill_detail"),
    "staff_holiday_availability": ("holiday_name", "custom_holiday_detail"),
    "staff_weekly_rest": ("rest_type", "custom_rest_detail"),
    "staff_baby_types": ("baby_type", "custom_baby_detail"),
    "staff_certifications": ("certification_type", None),
    "staff_transportation": ("vehicle_type", None),
}

CONTRACT_SIGNBACK_PURGE_PROCEDURE = "lu_nas_purge_contract_signback_v1"
CONTRACT_SIGNBACK_DELETE_ROWS = (
    ("orders_domain_outbox", "completion_outbox_id"),
    ("order_contract_completion_apply_receipts", "completion_receipt_id"),
    ("order_lifecycle_state_events", "completion_lifecycle_id"),
    ("order_contract_flow_events", "completion_id"),
    ("contract_signing_command_receipts", "archive_receipt_id"),
)


def _contract_signback_purge_body() -> str:
    statements = ["""
    DECLARE v_bound_row_id BIGINT UNSIGNED;
    IF NOT EXISTS (
      SELECT 1 FROM contract_signback_purge_operations
      WHERE rematch_event_id=p_event AND case_no=p_case AND connection_id=CONNECTION_ID()
        AND sealed_at_utc IS NULL AND rematch_event_id=@contract_signback_purge_event
    ) THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='contract_signback_purge_scope_changed'; END IF;
    """]
    for table, column in CONTRACT_SIGNBACK_DELETE_ROWS:
        statements.append(f"""
    SET v_bound_row_id=(SELECT `{column}` FROM contract_signback_purge_operations WHERE rematch_event_id=p_event);
    IF v_bound_row_id IS NOT NULL THEN
      DELETE FROM `{table}` WHERE id=v_bound_row_id AND case_no=p_case;
      IF ROW_COUNT()<>1 THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='contract_signback_purge_scope_changed'; END IF;
    END IF;
    """)
    return "".join(statements)


def _staff_guard() -> str:
    return """IF p_staff IS NULL OR p_staff <= 0 THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_invalid_staff';
    END IF;
    IF NOT EXISTS(SELECT id FROM staff WHERE id=p_staff FOR UPDATE) THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_staff_not_found';
    END IF;"""


_DELETE_LINE_BINDING_PARAMETERS = (
    "IN p_user VARCHAR(191), IN p_role VARCHAR(20), IN p_version BIGINT UNSIGNED, IN p_updated DATETIME(6)"
)
_DELETE_REVOKED_LINE_BINDING = """
        DECLARE v_menu VARCHAR(32);
        SET v_menu=CASE p_role WHEN 'customer' THEN 'customer_menu' WHEN 'staff' THEN 'staff_menu'
          WHEN 'admin' THEN 'union_staff_menu' END;
        IF v_menu IS NULL OR NOT EXISTS(
          SELECT 1 FROM line_identity_role_bindings
          WHERE line_user_id=p_user AND subject_type=p_role AND binding_status='revoked'
            AND aggregate_version=p_version AND updated_at_utc=p_updated FOR UPDATE
        ) THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='line_identity_binding_version_conflict'; END IF;
        DELETE job FROM line_domain_outbox job JOIN line_identity_revocation_requests r
          ON job.aggregate_identity=CAST(r.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci
          WHERE job.intent_type='line.identity.revocation.menu_reset' AND job.aggregate_type='line_identity_revocation'
            AND r.line_user_id=p_user AND r.subject_type=p_role;
        DELETE FROM line_domain_outbox
          WHERE intent_type='line.rich_menu.bind' AND aggregate_type='line_identity' AND aggregate_identity=p_user
            AND idempotency_identity NOT LIKE 'line-menu-command:%'
            AND JSON_UNQUOTE(JSON_EXTRACT(payload_snapshot,'$.menu_definition_id'))=v_menu;
        DELETE FROM line_identity_revocation_requests WHERE line_user_id=p_user AND subject_type=p_role;
        DELETE FROM line_identity_role_binding_events WHERE line_user_id=p_user AND subject_type=p_role;
        DELETE FROM line_identity_role_bindings WHERE line_user_id=p_user AND subject_type=p_role;
        IF p_role IN ('customer','staff') THEN
          UPDATE line_platform_users SET selected_identity_role=NULL,aggregate_version=aggregate_version+1
            WHERE line_user_id=p_user AND selected_identity_role=p_role;
        END IF;
        """


# name -> (SQL parameters, body, allowed execution profiles).
PROCEDURES = {
    CONTRACT_SIGNBACK_PURGE_PROCEDURE: (
        "IN p_case VARCHAR(50), IN p_event BIGINT UNSIGNED",
        _contract_signback_purge_body(), ("management",),
    ),
    "lu_nas_delete_revoked_line_binding_v1": (
        _DELETE_LINE_BINDING_PARAMETERS, _DELETE_REVOKED_LINE_BINDING, ("management",)),
    "lu_nas_delete_revoked_line_binding_v2": (
        _DELETE_LINE_BINDING_PARAMETERS,
        _DELETE_REVOKED_LINE_BINDING.replace(
            "binding_status='revoked'", "binding_status IN ('revoked','revocation_pending')",
        ),
        ("management",)),
    "lu_nas_delete_pending_line_review_v1": (
        "IN p_id BIGINT, IN p_version BIGINT", """
        DELETE FROM line_review_requests
          WHERE id=p_id AND review_status='pending' AND aggregate_version=p_version;
        IF ROW_COUNT()<>1 THEN SIGNAL SQLSTATE '45000'
          SET MESSAGE_TEXT='line_review_version_conflict'; END IF;
        """, ("management",)),
    "lu_nas_delete_pending_line_pairing_v1": (
        "IN p_id BIGINT, IN p_version BIGINT", """
        IF NOT EXISTS(SELECT id FROM provisional_client_registrations
          WHERE id=p_id AND status='submitted' AND application_version=p_version FOR UPDATE)
          THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='line_provisional_registration_stale'; END IF;
        DELETE FROM provisional_registration_conflicts WHERE registration_id=p_id;
        DELETE FROM provisional_client_registrations WHERE id=p_id;
        """, ("management",)),
    # Fixed case-owned cascade; only the root-gated management caller can invoke it.
    "lu_nas_delete_unsigned_case_v2": (
        "IN p_case VARCHAR(50), IN p_version BIGINT, IN p_client BIGINT, IN p_client_version BIGINT, IN p_command_key VARCHAR(191)",
        nas_case_deletion_body(), ("management",)),
    "lu_nas_delete_order_group_history_v1": (
        "IN p_case VARCHAR(50), IN p_version BIGINT UNSIGNED, IN p_command_key VARCHAR(191)", """
        DECLARE EXIT HANDLER FOR SQLEXCEPTION BEGIN
          SET @line_group_history_delete_key=NULL,@line_group_history_delete_case=NULL;
          RESIGNAL;
        END;
        IF NOT EXISTS(SELECT 1 FROM line_order_group_bindings WHERE case_no=p_case
          AND aggregate_version=p_version AND group_id IS NULL AND binding_status='unbound' FOR UPDATE)
          OR NOT EXISTS(SELECT 1 FROM application_command_claims WHERE idempotency_key=p_command_key
            AND command_family='line_order_group_history_delete/v1' AND aggregate_identity=CONCAT('case:',p_case))
          OR EXISTS(SELECT 1 FROM admin_command_receipts WHERE idempotency_key=p_command_key
            AND command_family='line_order_group_history_delete/v1') THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='line_order_group_history_conflict';
        END IF;
        SET @line_group_history_delete_key=p_command_key,@line_group_history_delete_case=p_case;
        DELETE FROM line_order_group_runtime_events WHERE case_no=p_case;
        DELETE FROM line_order_group_binding_events WHERE case_no=p_case;
        DELETE FROM line_order_group_participants WHERE case_no=p_case;
        SET @line_group_history_delete_key=NULL,@line_group_history_delete_case=NULL;
        """, ("management",)),
    "lu_nas_delete_holiday_v1": (
        "IN p_date DATE", """
        IF p_date IS NULL THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_invalid_date'; END IF;
        DELETE FROM holidays WHERE holiday_date=p_date;
        """, ("management",)),
    "lu_nas_trim_preferences_v1": (
        "IN p_staff BIGINT, IN p_version BIGINT, IN p_kept JSON",
        _staff_guard() + """
        IF p_kept IS NULL OR JSON_TYPE(p_kept)<>'ARRAY' OR NOT EXISTS(
          SELECT staff_id FROM staff_matching_preference_profiles
          WHERE staff_id=p_staff AND version=p_version FOR UPDATE
        ) THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_preference_version_conflict'; END IF;
        IF EXISTS(SELECT 1 FROM JSON_TABLE(p_kept,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) k
          LEFT JOIN staff_matching_preference_definitions d ON d.id=k.id AND d.status='active'
          WHERE d.id IS NULL) THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_invalid_preference';
        END IF;
        DELETE v FROM staff_matching_preference_values v WHERE v.staff_id=p_staff
          AND NOT EXISTS(SELECT 1 FROM JSON_TABLE(p_kept,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) k
                         WHERE k.id=v.definition_id);
        """, ("management",)),
    "lu_nas_replace_case_account_v1": (
        "IN p_case VARCHAR(191), IN p_expected JSON, IN p_account VARCHAR(50), IN p_digest CHAR(64), IN p_actor VARCHAR(100)",
        """
        IF p_case IS NULL OR p_case='' OR p_account IS NULL OR p_account='' OR
          p_expected IS NULL OR JSON_TYPE(p_expected)<>'ARRAY' THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_invalid_case_account';
        END IF;
        IF NOT EXISTS(SELECT case_no FROM orders WHERE case_no=p_case FOR UPDATE) THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_case_not_found'; END IF;
        IF JSON_LENGTH(p_expected)<>(SELECT COUNT(*) FROM client_legacy_virtual_accounts WHERE case_no=p_case)
          OR EXISTS(SELECT 1 FROM client_legacy_virtual_accounts m WHERE m.case_no=p_case
            AND NOT EXISTS(SELECT 1 FROM JSON_TABLE(p_expected,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) e WHERE e.id=m.id))
          THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_case_account_stale'; END IF;
        IF EXISTS(SELECT id FROM client_legacy_virtual_accounts
          WHERE virtual_account=p_account AND case_no<>p_case FOR UPDATE) THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_case_account_collision'; END IF;
        DELETE FROM client_legacy_virtual_accounts WHERE case_no=p_case;
        INSERT INTO client_legacy_virtual_accounts(case_no,virtual_account,source_content_digest,source_row,created_by)
          VALUES(p_case,p_account,p_digest,2,p_actor);
        """, ("management",)),
    "lu_nas_replace_case_account_v2": (
        "IN p_case VARCHAR(191), IN p_expected JSON, IN p_account VARCHAR(50), IN p_digest CHAR(64), "
        "IN p_actor VARCHAR(100), IN p_source_row INT, IN p_transfer_expected JSON",
        """
        DECLARE v_cancelled_occupants INT;
        IF p_case IS NULL OR p_case NOT REGEXP '^A[0-9]{6}$'
          OR BINARY LEFT(p_case,1)<>'A' OR SUBSTRING(p_case,2,3)>='116'
          OR p_account IS NULL OR p_account NOT REGEXP '^99781699[0-9]{6}$'
          OR p_source_row IS NULL OR p_source_row<2
          OR p_expected IS NULL OR JSON_TYPE(p_expected)<>'ARRAY'
          OR p_transfer_expected IS NULL OR JSON_TYPE(p_transfer_expected)<>'ARRAY' THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_invalid_case_account';
        END IF;
        IF NOT EXISTS(SELECT case_no FROM orders WHERE case_no=p_case FOR UPDATE) THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_case_not_found'; END IF;
        IF JSON_LENGTH(p_expected)<>(SELECT COUNT(*) FROM client_legacy_virtual_accounts WHERE case_no=p_case FOR UPDATE)
          OR EXISTS(SELECT 1 FROM client_legacy_virtual_accounts m WHERE m.case_no=p_case
            AND NOT EXISTS(SELECT 1 FROM JSON_TABLE(p_expected,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) e WHERE e.id=m.id)
            FOR UPDATE)
          THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_case_account_stale'; END IF;
        IF JSON_LENGTH(p_transfer_expected)<>(SELECT COUNT(*) FROM client_legacy_virtual_accounts
          WHERE virtual_account=p_account AND case_no<>p_case FOR UPDATE)
          OR EXISTS(SELECT 1 FROM client_legacy_virtual_accounts m WHERE m.virtual_account=p_account AND m.case_no<>p_case
            AND NOT EXISTS(SELECT 1 FROM JSON_TABLE(p_transfer_expected,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) e WHERE e.id=m.id)
            FOR UPDATE)
          THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_case_account_stale'; END IF;
        SELECT COUNT(*) INTO v_cancelled_occupants FROM client_legacy_virtual_accounts m
          JOIN orders o ON o.case_no=m.case_no
          JOIN order_lifecycle_control_state c ON c.case_no=m.case_no
            AND c.control_type='cancellation' AND c.control_key='order_cancelled'
          WHERE m.virtual_account=p_account AND m.case_no<>p_case
            AND o.status='訂單取消' AND c.state='active' FOR UPDATE;
        IF v_cancelled_occupants<>JSON_LENGTH(p_transfer_expected)
          THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_case_account_collision'; END IF;
        DELETE FROM client_legacy_virtual_accounts WHERE virtual_account=p_account AND case_no<>p_case;
        DELETE FROM client_legacy_virtual_accounts WHERE case_no=p_case;
        INSERT INTO client_legacy_virtual_accounts(case_no,virtual_account,source_content_digest,source_row,created_by)
          VALUES(p_case,p_account,p_digest,p_source_row,p_actor);
        """, ("management",)),
    "lu_nas_cancel_occupancy_v1": (
        "IN p_case VARCHAR(191), IN p_generation BIGINT", """
        IF NOT EXISTS(SELECT id FROM scheduling_generations WHERE id=p_generation
          AND case_no=p_case AND status='effective' AND effective_marker=1 FOR UPDATE) THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_generation_conflict'; END IF;
        DELETE FROM scheduling_effective_occupancy WHERE generation_id=p_generation;
        """, ("management",)),
    "lu_nas_remove_current_issue_v1": (
        "IN p_key CHAR(67), IN p_domain VARCHAR(191), IN p_root VARCHAR(191), IN p_snapshot VARCHAR(191)", """
        IF p_key IS NULL OR p_key='' OR p_domain IS NULL OR p_root IS NULL OR p_snapshot IS NULL THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_invalid_issue'; END IF;
        DELETE FROM current_anomaly_issues WHERE issue_key=p_key AND owner_domain=p_domain
          AND owner_root_type=p_root AND owner_snapshot_token=p_snapshot;
        IF ROW_COUNT()<>1 THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_issue_stale'; END IF;
        """, ("management", "maintenance")),
    "lu_nas_archive_audits_v1": (
        "IN p_ids JSON", """
        IF p_ids IS NULL OR JSON_TYPE(p_ids)<>'ARRAY' THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_invalid_audit_batch'; END IF;
        IF EXISTS(SELECT a.id FROM admin_audit_logs a JOIN
          JSON_TABLE(p_ids,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) e ON e.id=a.id
          WHERE a.created_at>=DATE_SUB(UTC_TIMESTAMP(),INTERVAL 2 YEAR)) THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_audit_not_expired'; END IF;
        INSERT IGNORE INTO admin_audit_log_archive
          (source_audit_id,admin_user_id,action,resource_type,resource_id,request_path,http_method,result_status,ip_address,details_json,created_at)
          SELECT a.id,a.admin_user_id,a.action,a.resource_type,a.resource_id,a.request_path,a.http_method,a.result_status,a.ip_address,a.details_json,a.created_at
          FROM admin_audit_logs a JOIN JSON_TABLE(p_ids,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) e ON e.id=a.id
          WHERE a.created_at<DATE_SUB(UTC_TIMESTAMP(),INTERVAL 2 YEAR);
        IF EXISTS(SELECT a.id FROM admin_audit_logs a JOIN
          JSON_TABLE(p_ids,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) e ON e.id=a.id
          LEFT JOIN admin_audit_log_archive b ON b.source_audit_id=a.id
          WHERE b.source_audit_id IS NULL OR NOT(a.admin_user_id<=>b.admin_user_id)
            OR NOT(a.action<=>b.action) OR NOT(a.resource_type<=>b.resource_type)
            OR NOT(a.resource_id<=>b.resource_id) OR NOT(a.request_path<=>b.request_path)
            OR NOT(a.http_method<=>b.http_method) OR NOT(a.result_status<=>b.result_status)
            OR NOT(a.ip_address<=>b.ip_address) OR NOT(a.details_json<=>b.details_json)
            OR NOT(a.created_at<=>b.created_at)) THEN
          SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_audit_archive_conflict'; END IF;
        DELETE a FROM admin_audit_logs a JOIN JSON_TABLE(p_ids,'$[*]' COLUMNS(id BIGINT PATH '$' ERROR ON ERROR)) e ON e.id=a.id
          JOIN admin_audit_log_archive b ON b.source_audit_id=a.id
          WHERE a.created_at<DATE_SUB(UTC_TIMESTAMP(),INTERVAL 2 YEAR);
        """, ("maintenance",)),
    "lu_nas_purge_knowledge_request_v1": (
        "IN p_id BIGINT, IN p_state VARCHAR(50), IN p_occurred DATETIME(6), IN p_receipt BIGINT, IN p_source BIGINT, IN p_job BIGINT", """
        IF p_receipt IS NULL OR p_source IS NULL OR p_job IS NULL
          OR NOT EXISTS(SELECT id FROM knowledge_answer_requests WHERE id=p_id
          AND request_status=p_state AND request_status IN ('answered','unsupported','failed')
          AND COALESCE(completed_at_utc,created_at_utc)=p_occurred FOR UPDATE)
          OR p_receipt<>(SELECT COALESCE(MAX(id),0) FROM knowledge_answer_receipts WHERE answer_request_id=p_id)
          OR p_source<>(SELECT COALESCE(MAX(s.id),0) FROM knowledge_answer_sources s JOIN knowledge_answer_receipts r
                        ON r.id=s.answer_receipt_id WHERE r.answer_request_id=p_id)
          OR p_job<>(SELECT COALESCE(MAX(id),0) FROM knowledge_jobs WHERE answer_request_id=p_id)
          THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_knowledge_request_stale'; END IF;
        DELETE s FROM knowledge_answer_sources s JOIN knowledge_answer_receipts r ON r.id=s.answer_receipt_id WHERE r.answer_request_id=p_id;
        DELETE FROM knowledge_answer_receipts WHERE answer_request_id=p_id;
        DELETE FROM knowledge_jobs WHERE answer_request_id=p_id;
        DELETE FROM knowledge_answer_requests WHERE id=p_id;
        """, ("management", "maintenance")),
    "lu_nas_purge_knowledge_job_v1": (
        "IN p_id BIGINT, IN p_state VARCHAR(50), IN p_occurred DATETIME(6), IN p_attempt BIGINT", """
        DELETE FROM knowledge_jobs WHERE id=p_id AND answer_request_id IS NULL
          AND processing_status=p_state AND processing_status IN ('completed','failed')
          AND COALESCE(completed_at_utc,created_at_utc)=p_occurred AND attempt_count=p_attempt;
        IF ROW_COUNT()<>1 THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_knowledge_job_stale'; END IF;
        """, ("management", "maintenance")),
    "lu_nas_purge_knowledge_index_v1": (
        "IN p_version BIGINT, IN p_state VARCHAR(50), IN p_occurred DATETIME(6)", """
        IF NOT EXISTS(SELECT id FROM knowledge_indexes WHERE index_version=p_version AND index_status=p_state
          AND COALESCE(built_at_utc,created_at_utc)=p_occurred FOR UPDATE)
          OR (p_state NOT IN ('failed','stale') AND NOT(p_state='ready' AND p_version<(
            SELECT COALESCE(MAX(index_version),0) FROM knowledge_indexes WHERE index_status='ready')))
          THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_knowledge_index_stale'; END IF;
        DELETE FROM knowledge_indexes WHERE index_version=p_version;
        """, ("management", "maintenance")),
}

for _table, (_value, _detail) in RELATIONS.items():
    _detail_match = f" AND `{_detail}`<=>p_detail" if _detail else ""
    PROCEDURES[f"lu_nas_remove_{_table}_v1"] = (
        "IN p_staff BIGINT, IN p_value VARCHAR(191), IN p_detail VARCHAR(100)",
        _staff_guard() + f"""
        IF p_value IS NULL OR p_value='' THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_invalid_relation'; END IF;
        DELETE FROM `{_table}` WHERE staff_id=p_staff AND `{_value}`=p_value{_detail_match};
        IF ROW_COUNT()<>1 THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_relation_stale'; END IF;
        """, ("management",))
    _columns = [_value] + ([_detail] if _detail else [])
    _entries = ",".join(f"`{col}` VARCHAR(191) PATH '$.{col}' NULL ON EMPTY" for col in _columns)
    _matches = " AND ".join(f"r.`{col}`<=>(e.`{col}` COLLATE utf8mb4_unicode_ci)" for col in _columns)
    PROCEDURES[f"lu_nas_replace_{_table}_v1"] = (
        "IN p_staff BIGINT, IN p_expected JSON",
        _staff_guard() + f"""
        IF p_expected IS NULL OR JSON_TYPE(p_expected)<>'ARRAY'
          OR JSON_LENGTH(p_expected)<>(SELECT COUNT(*) FROM `{_table}` WHERE staff_id=p_staff)
          OR EXISTS(SELECT 1 FROM `{_table}` r WHERE r.staff_id=p_staff AND NOT EXISTS(
            SELECT 1 FROM JSON_TABLE(p_expected,'$[*]' COLUMNS({_entries})) e WHERE {_matches}))
          THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_import_relation_stale'; END IF;
        DELETE FROM `{_table}` WHERE staff_id=p_staff;
        """, ("management",))

PROCEDURES["lu_nas_replace_staff_banks_v1"] = (
    "IN p_staff BIGINT, IN p_expected JSON", _staff_guard() + """
    IF p_expected IS NULL OR JSON_TYPE(p_expected)<>'ARRAY'
      OR JSON_LENGTH(p_expected)<>(SELECT COUNT(*) FROM staff_bank_accounts WHERE staff_id=p_staff)
      OR EXISTS(SELECT 1 FROM staff_bank_accounts r WHERE r.staff_id=p_staff AND NOT EXISTS(
        SELECT 1 FROM JSON_TABLE(p_expected,'$[*]' COLUMNS(
          bank_code VARCHAR(10) PATH '$.bank_code', branch_code VARCHAR(10) PATH '$.branch_code',
          account_no VARCHAR(50) PATH '$.account_no', is_primary INT PATH '$.is_primary')) e
        WHERE r.bank_code<=>(e.bank_code COLLATE utf8mb4_unicode_ci)
          AND r.branch_code<=>(e.branch_code COLLATE utf8mb4_unicode_ci)
          AND r.account_no<=>(e.account_no COLLATE utf8mb4_unicode_ci) AND r.is_primary<=>e.is_primary))
      THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='nas_import_bank_stale'; END IF;
    DELETE FROM staff_bank_accounts WHERE staff_id=p_staff;
    """, ("management",))


def collated_signature(signature: str) -> str:
    """Pin string parameters to the table collation, independent of the database default."""
    return re.sub(r"\b((?:VAR)?CHAR\(\d+\))", r"\1 CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci", signature)


def call_mutation(cursor, name: str, *arguments) -> None:
    if name not in PROCEDURES:
        raise ValueError("unknown NAS mutation")
    placeholders = ",".join(["%s"] * len(arguments))
    cursor.execute(f"CALL `{name}`({placeholders})", arguments)
    # CALL adds an empty result set. Drain it before the next statement/commit.
    while cursor.nextset():
        pass


def relation_snapshot(values, columns) -> str:
    return json.dumps([dict(zip(columns, row)) for row in sorted(values, key=str)],
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))


CASE_DELETION_PROCEDURE = "lu_nas_delete_unsigned_case_v2"
# Exact bodies compiled from published revisions' code and fresh schema.
# Register the current body too so the next graph change retains its predecessor.
_CASE_DELETION_PREDECESSOR_SHA256 = frozenset({
    # 0f5c10ad15fbbe28192f0f23dcaa778a1f7da37b
    "53baa97fcab6e4fd24fd9aa71e301303c8ad9ad3c962ad7ea35a6b4e19b67192",
    # b0d487a94de7d811fd42ef630260655ff1000e27
    "be4df02013ccf0c1d2d81643354fa2693b3843d44aff91b46cf7ef165889026c",
    # 59b63777917bb0dcd7ad559a2778669bb393d4a4
    "e2c3ec258717fc4cfc3fe1fc5e43c69374a6bef4e68aed5a81db09835df3f0e5",
    # cdf1350b6da5cad6f4d8b2819f4e57701f29cc41
    "5b12d660c2468e5341b8c8c988a65f98a0345fbddaa9e32d1636554684eb38cf",
})


def case_deletion_body_state(body: str | None) -> str:
    """Recognize only the current body or an exact approved historical body."""
    normalized = (body or "").strip().replace("\r\n", "\n")
    if normalized == "BEGIN\n" + PROCEDURES[CASE_DELETION_PROCEDURE][1].strip() + "\nEND":
        return "exact"
    if hashlib.sha256(normalized.encode("utf-8")).hexdigest() in _CASE_DELETION_PREDECESSOR_SHA256:
        return "replace"
    raise ValueError("NAS security procedure drift; no changes applied")


def ensure_nas_procedures(connection, *, force: bool = False) -> list[str]:
    """Ensure all declared NAS procedures exist in the current database.

    Creates any missing procedures with SQL SECURITY DEFINER and MODIFIES SQL DATA.
    Upgrades the approved case-deletion predecessor, preserving its definer and grants.
    Unknown case-deletion bodies are refused even with force=True.
    If force=True, recreates the other declared procedures to match current definitions.
    Returns the list of procedure names that were created or updated.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT routine_name AS name,routine_definition AS body,definer AS definer,"
            "security_type AS security_type,sql_data_access AS sql_data_access "
            "FROM information_schema.routines "
            "WHERE routine_schema = DATABASE() AND routine_type = 'PROCEDURE'"
        )
        existing = {
            (row.get("name") or row.get("NAME") or row.get("routine_name") or row.get("ROUTINE_NAME")): row
            for row in cursor.fetchall()
            if isinstance(row, dict)
        }
        # Rebuild routines created while the database default collation differed
        # from the tables (e.g. a restored utf8mb4_0900_ai_ci database).
        cursor.execute(
            "SELECT DISTINCT specific_name AS name FROM information_schema.parameters "
            "WHERE specific_schema = DATABASE() AND collation_name IS NOT NULL "
            "AND collation_name <> 'utf8mb4_unicode_ci'"
        )
        stale_collation = {
            row.get("name") or row.get("NAME") or row.get("specific_name") or row.get("SPECIFIC_NAME")
            for row in cursor.fetchall()
            if isinstance(row, dict)
        }
        case_state = None
        case_definer = None
        case_grants = []
        if CASE_DELETION_PROCEDURE in existing:
            current = existing[CASE_DELETION_PROCEDURE]
            case_state = case_deletion_body_state(current.get("body"))
            cursor.execute(
                "SELECT parameter_mode AS mode,parameter_name AS parameter,dtd_identifier AS type "
                "FROM information_schema.parameters WHERE specific_schema=DATABASE() "
                "AND specific_name=%s ORDER BY ordinal_position", (CASE_DELETION_PROCEDURE,))
            parameters = [(row["mode"] + " " + row["parameter"] + " " + row["type"]).lower()
                          for row in cursor.fetchall()]
            signature = PROCEDURES[CASE_DELETION_PROCEDURE][0]
            if (current.get("security_type") != "DEFINER"
                    or current.get("sql_data_access") != "MODIFIES SQL DATA"
                    or parameters != [part.strip().lower() for part in signature.split(",")]):
                raise ValueError("NAS security procedure drift; no changes applied")
            if case_state == "replace" or force or CASE_DELETION_PROCEDURE in stale_collation:
                definer = current.get("definer", "")
                if "@" not in definer:
                    raise ValueError("NAS security procedure drift; no changes applied")
                case_definer = tuple(definer.rsplit("@", 1))
                cursor.execute(
                    "SELECT User AS user,Host AS host,Proc_priv AS privileges "
                    "FROM mysql.procs_priv WHERE Db=DATABASE() "
                    "AND Routine_name=%s AND Routine_type='PROCEDURE'", (CASE_DELETION_PROCEDURE,))
                for grant in cursor.fetchall():
                    privileges = set(grant["privileges"].split(","))
                    if (not isinstance(grant["user"], str) or not isinstance(grant["host"], str)
                            or not privileges <= {"Execute", "Alter Routine", "Grant"}
                            or not privileges & {"Execute", "Alter Routine"}):
                        raise ValueError("NAS security procedure grants drift; no changes applied")
                    for privilege in ("Execute", "Alter Routine"):
                        if privilege in privileges:
                            case_grants.append((privilege.upper(), grant["user"], grant["host"],
                                                "YES" if "Grant" in privileges else "NO"))
        modified = []
        for name, (signature, body, _) in sorted(PROCEDURES.items()):
            if force or name not in existing or name in stale_collation or (name == CASE_DELETION_PROCEDURE and case_state == "replace"):
                if name in existing:
                    cursor.execute(f"DROP PROCEDURE IF EXISTS `{name}`")
                create = "CREATE DEFINER=%s@%s PROCEDURE" if name == CASE_DELETION_PROCEDURE and case_definer else "CREATE PROCEDURE"
                sql = (
                    f"{create} `{name}`({collated_signature(signature)})\n"
                    f"SQL SECURITY DEFINER\n"
                    f"MODIFIES SQL DATA\n"
                    f"BEGIN\n{body.strip()}\nEND"
                )
                if name == CASE_DELETION_PROCEDURE and case_definer:
                    cursor.execute(sql, case_definer)
                    for privilege, user, host, grantable in case_grants:
                        option = " WITH GRANT OPTION" if grantable == "YES" else ""
                        cursor.execute(f"GRANT {privilege} ON PROCEDURE `{name}` TO %s@%s{option}", (user, host))
                else:
                    cursor.execute(sql)
                modified.append(name)
        return modified
