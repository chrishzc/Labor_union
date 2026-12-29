"""
File: line_identity_management_repository.py
Description: LINE 身分管理讀取模型與現狀事實 adapter，支援角色層級綁定、解除歷程與投影比對。
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Any

from pymysql import MySQLError

from domains.line.identities import LineUserId
from domains.line.identity_binding import LineBindingSubjectType, LineIdentityBindingStatus
from domains.line.platform_user import LineFriendStatus
from infrastructure.mysql.line_configuration_publication_repository import CURRENT_CANONICAL_MENU_PUBLICATION_SQL
from infrastructure.mysql.line_repository_support import aware_utc
from infrastructure.mysql.nas_mutations import call_mutation
from shared_kernel.identities import ExpectedVersion
from subsystems.line.identity_management_contracts import (
    LineIdentityBindingListQuery,
    LineIdentityBindingSort,
    LineIdentityCandidateQuery,
    LineIdentityCandidatePage,
    LineIdentityBindingReminder,
    LineIdentityBindingReminderPage,
    LineIdentitySubjectContext,
    LineIdentityBindingManagementView,
    LineIdentityBindingPage,
    LineIdentityCurrentFactBinding,
    LineIdentityCurrentFactFinding,
    LineIdentityCurrentFactQuery,
    LineIdentityCurrentFactReadback,
    LineIdentityCurrentFactReadbackStatus,
    LineIdentityRevocationRequest,
    LineIdentityRevocationStatus,
    UnboundOrderCandidate,
    UnboundProvisionalCandidate,
    UnboundPairingCandidatesView,
)
from subsystems.line.outbox_contracts import (
    IDENTITY_MENU_RESET_INTENT,
    LineRichMenuSyncStatus,
    RICH_MENU_BINDING_INTENT,
    RICH_MENU_BINDING_VERIFIED,
    RICH_MENU_SYNC_STALE_AFTER,
)


class MySqlLineIdentityManagementRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def binding_reminders(self, query: LineIdentityCandidateQuery) -> LineIdentityBindingReminderPage:
        """Unbound current owners; pending reviews remain in their original queue."""
        if query.subject_type is LineBindingSubjectType.CUSTOMER:
            from domains.orders.lifecycle import OrderLifecycleStatus
            root = 'clients t JOIN orders o ON o.client_id=t.id AND o.case_no=t.case_no'
            case_column = 'o.case_no'
            activity_columns = 'NULL AS last_revocation_event_id,NULL AS last_reactivation_event_id'
            from infrastructure.mysql.order_notification_continuation_query_repository import notification_continuation_eligible_sql
            active = 'o.status IN (%s,%s,%s,%s) AND '+notification_continuation_eligible_sql('o')
            active += (" AND NOT EXISTS (SELECT 1 FROM line_command_receipts dismissed "
                "WHERE dismissed.result_reference=CONCAT('binding-reminder-dismissed:customer:',t.id,':',o.case_no))")
            parameters = [s.value for s in (OrderLifecycleStatus.PENDING_COMPLETION,
                OrderLifecycleStatus.DISCUSSION, OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.IN_SERVICE)]
        elif query.subject_type is LineBindingSubjectType.STAFF:
            root, case_column, parameters = 'staff t', 'NULL', []
            active = ("t.status='active' AND NOT EXISTS (SELECT 1 FROM staff_lifecycle_states lifecycle "
                      "WHERE lifecycle.staff_id=t.id AND lifecycle.lifecycle_state<>'active')")
            activity_columns = (
                "(SELECT MAX(event.id) FROM line_identity_role_binding_events event "
                "WHERE event.subject_type='staff' AND event.action='revoked' "
                "AND event.subject_reference=CAST(t.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci) "
                "AS last_revocation_event_id,"
                "(SELECT MAX(lifecycle.id) FROM staff_lifecycle_events lifecycle "
                "WHERE lifecycle.staff_id=t.id AND lifecycle.event_type='reactivated') AS last_reactivation_event_id"
            )
        else:
            raise ValueError('line_binding_reminder_role_invalid')
        where = (active + " AND (t.line_user_id IS NULL OR t.line_user_id='') "
            "AND NOT EXISTS (SELECT 1 FROM line_identity_role_bindings rb "
            "WHERE rb.subject_type=%s AND rb.subject_reference=CAST(t.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
            "AND rb.binding_status<>'revoked')")
        parameters.append(query.subject_type.value)
        with self._connection.cursor() as cursor:
            cursor.execute(f'SELECT COUNT(*) AS total FROM {root} WHERE {where}', tuple(parameters))
            total = int(cursor.fetchone()['total'])
            cursor.execute(f'SELECT t.id AS subject_reference,t.name AS subject_name,t.phone,{case_column} AS case_no,{activity_columns} '
                f'FROM {root} WHERE {where} ORDER BY t.id LIMIT %s OFFSET %s',
                (*parameters, query.page_size, (query.page - 1) * query.page_size))
            items = tuple(LineIdentityBindingReminder(str(r['subject_reference']), str(r['subject_name'] or ''),
                r['phone'] or None, r['case_no'], r['last_revocation_event_id'], r['last_reactivation_event_id'])
                for r in cursor.fetchall())
        return LineIdentityBindingReminderPage(items, total)

    def lock_customer_reminder_subject(self, subject_reference: int, case_no: str) -> bool:
        """Serialize acknowledgements on the exact customer/case, without changing owner facts."""
        with self._connection.cursor() as cursor:
            cursor.execute('SELECT id FROM clients WHERE id=%s AND case_no=%s FOR UPDATE',
                           (subject_reference, case_no))
            return cursor.fetchone() is not None

    def list_unbound_pairing_candidates(self) -> UnboundPairingCandidatesView:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no, o.client_id, c.name AS client_name, c.phone AS client_phone, "
                "DATE_FORMAT(o.start_date, '%Y-%m-%d') AS start_date, o.status "
                "FROM orders o JOIN clients c ON o.client_id = c.id "
                "WHERE (c.line_user_id IS NULL OR c.line_user_id = '') AND o.status NOT IN ('訂單取消', '成立後未服務') "
                "ORDER BY o.created_at DESC LIMIT 50"
            )
            order_rows = cursor.fetchall() or ()
            orders = tuple(
                UnboundOrderCandidate(
                    case_no=str(r["case_no"]),
                    client_id=int(r["client_id"]),
                    client_name=str(r["client_name"] or "-"),
                    client_phone=str(r["client_phone"] or "-"),
                    start_date=str(r["start_date"]) if r.get("start_date") else None,
                    status=str(r["status"] or "-"),
                )
                for r in order_rows
            )

            cursor.execute(
                "SELECT r.id, "
                "COALESCE(b.name, c.name, '-') AS name, "
                "COALESCE(b.phone, c.phone, '-') AS phone, "
                "COALESCE(r.active_line_user_id, r.line_user_id) AS line_user_id, "
                "r.client_id, r.application_version, "
                "DATE_FORMAT(r.created_at, '%Y-%m-%d %H:%i:%s') AS submitted_at "
                "FROM provisional_client_registrations r "
                "LEFT JOIN beclass_records b ON r.beclass_record_id = b.id "
                "LEFT JOIN clients c ON r.client_id = c.id "
                "WHERE r.status = 'submitted' "
                "ORDER BY r.id DESC LIMIT 50"
            )
            reg_rows = cursor.fetchall() or ()
            provisional = tuple(
                UnboundProvisionalCandidate(
                    registration_id=int(r["id"]),
                    name=str(r["name"] or "-"),
                    phone=str(r["phone"] or "-"),
                    line_user_id=str(r["line_user_id"]),
                    client_id=int(r["client_id"]) if r.get("client_id") is not None else None,
                    submitted_at=str(r["submitted_at"]) if r.get("submitted_at") else None,
                    version=int(r["application_version"]),
                )
                for r in reg_rows
                if r.get("line_user_id")
            )
        return UnboundPairingCandidatesView(orders, provisional)

    def get_order_by_case_no(self, case_no: str) -> dict | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no, o.client_id, c.name AS client_name, c.phone AS client_phone, "
                "c.line_user_id AS client_line_user_id, o.status "
                "FROM orders o JOIN clients c ON o.client_id = c.id "
                "WHERE o.case_no = %s",
                (case_no,),
            )
            return cursor.fetchone()

    def get_provisional_registration(self, registration_id: int) -> dict | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT r.id, r.line_user_id, r.active_line_user_id, r.status, r.client_id, "
                "r.beclass_record_id, COALESCE(b.name, c.name) AS name, COALESCE(b.phone, c.phone) AS phone "
                "FROM provisional_client_registrations r "
                "LEFT JOIN beclass_records b ON r.beclass_record_id = b.id "
                "LEFT JOIN clients c ON r.client_id = c.id "
                "WHERE r.id = %s FOR UPDATE OF r",
                (registration_id,),
            )
            return cursor.fetchone()

    def delete_pending_provisional_registration(self, registration_id: int, version: ExpectedVersion) -> None:
        with self._connection.cursor() as cursor:
            try:
                if os.getenv("DEPLOYMENT_PROFILE") == "nas":
                    call_mutation(cursor, "lu_nas_delete_pending_line_pairing_v1", registration_id, version.value)
                    return
                cursor.execute(
                    "SELECT id FROM provisional_client_registrations WHERE id=%s "
                    "AND status='submitted' AND application_version=%s FOR UPDATE",
                    (registration_id, version.value),
                )
                if cursor.fetchone() is None:
                    raise RuntimeError("line_provisional_registration_stale")
                cursor.execute("DELETE FROM provisional_registration_conflicts WHERE registration_id=%s", (registration_id,))
                cursor.execute("DELETE FROM provisional_client_registrations WHERE id=%s", (registration_id,))
            except MySQLError as error:
                if error.args[0] == 1451:
                    raise RuntimeError("line_provisional_registration_has_history") from error
                if error.args[:2] == (1644, "line_provisional_registration_stale"):
                    raise RuntimeError("line_provisional_registration_stale") from error
                raise

    def consume_provisional_registration(
        self,
        registration_id: int,
        case_no: str,
        client_id: int,
        beclass_record_id: int | None,
    ) -> None:
        with self._connection.cursor() as cursor:
            if beclass_record_id:
                cursor.execute(
                    "UPDATE beclass_records SET query_no=%s, bound_case_no=%s, client_id=%s "
                    "WHERE id=%s",
                    (case_no, case_no, client_id, beclass_record_id),
                )
            cursor.execute(
                "UPDATE provisional_client_registrations "
                "SET status='case_issued', active_line_user_id=NULL, client_id=%s "
                "WHERE id=%s AND status='submitted'",
                (client_id, registration_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("line_provisional_registration_stale")

        if beclass_record_id:
            from infrastructure.mysql.hcm_beclass_reconciliation_adapter import MySqlHcmBeClassReconciliationAdapter

            MySqlHcmBeClassReconciliationAdapter(self._connection).fill_provisional_cooking_requirement(
                case_no, beclass_record_id,
            )

    def backfill_unbound_questionnaire_for_customer(
        self,
        *,
        target_client_id: int,
        target_case_no: str | None = None,
        line_user_id: str | None = None,
        previous_client_id: int | None = None,
    ) -> dict[str, Any]:
        resolved_case_no = str(target_case_no or "").strip() or None
        with self._connection.cursor() as cursor:
            if resolved_case_no is None:
                cursor.execute(
                    "SELECT o.case_no FROM orders o "
                    "WHERE o.client_id=%s AND o.case_no IS NOT NULL AND o.case_no<>'' "
                    "ORDER BY CASE WHEN o.status IN ('訂單取消','成立後未服務','歷史訂單－未服務') THEN 1 ELSE 0 END ASC,"
                    "o.created_at DESC, o.case_no DESC LIMIT 1",
                    (target_client_id,),
                )
                order_row = cursor.fetchone()
                resolved_case_no = str(order_row["case_no"]).strip() if order_row and order_row.get("case_no") else None
            if resolved_case_no is None:
                return {"status": "none", "case_no": None, "warning": None}

            predicates: list[str] = ["b.client_id=%s"]
            params: list[Any] = [target_client_id]
            clean_line_uid = str(line_user_id or "").strip() or None
            if clean_line_uid:
                predicates.append("p.line_user_id=%s OR p.active_line_user_id=%s")
                params.extend((clean_line_uid, clean_line_uid))
            if previous_client_id is not None and previous_client_id > 0 and previous_client_id != target_client_id:
                predicates.append("b.client_id=%s OR p.client_id=%s")
                params.extend((previous_client_id, previous_client_id))

            cursor.execute(
                "SELECT b.id FROM beclass_records b "
                "LEFT JOIN provisional_client_registrations p ON p.beclass_record_id=b.id "
                "WHERE b.bound_case_no IS NULL AND (" + " OR ".join(f"({clause})" for clause in predicates) + ") "
                "ORDER BY b.id DESC LIMIT 1 FOR UPDATE",
                tuple(params),
            )
            candidate_row = cursor.fetchone()
            if not candidate_row:
                return {"status": "none", "case_no": resolved_case_no, "warning": None}
            candidate_id = int(candidate_row["id"])

            cursor.execute(
                "SELECT id FROM beclass_records WHERE bound_case_no=%s LIMIT 1 FOR UPDATE",
                (resolved_case_no,),
            )
            existing_bound = cursor.fetchone()
            if existing_bound is not None and int(existing_bound["id"]) != candidate_id:
                warning = (
                    f"案件 {resolved_case_no} 已有既定問卷（#{int(existing_bound['id'])}），"
                    f"未覆蓋原問卷；待關聯問卷（#{candidate_id}）請人工檢視。"
                )
                return {
                    "status": "conflict",
                    "case_no": resolved_case_no,
                    "beclass_record_id": candidate_id,
                    "existing_beclass_record_id": int(existing_bound["id"]),
                    "warning": warning,
                }

            cursor.execute(
                "UPDATE beclass_records "
                "SET bound_case_no=%s, query_no=COALESCE(NULLIF(query_no,''),%s), client_id=%s "
                "WHERE id=%s AND bound_case_no IS NULL",
                (resolved_case_no, resolved_case_no, target_client_id, candidate_id),
            )
            return {
                "status": "backfilled" if cursor.rowcount == 1 else "none",
                "case_no": resolved_case_no,
                "beclass_record_id": candidate_id,
                "warning": None,
            }

    def list(self, query: LineIdentityBindingListQuery) -> LineIdentityBindingPage:
        clauses, parameters = _filters(query)
        where = " AND ".join(clauses)
        count_clauses, count_parameters = _filters(query, include_subject_type=False)
        counts_where = " AND ".join(count_clauses)
        offset = (query.page - 1) * query.page_size
        order_by = _order_by_sql(query.sort)
        role_counts = {
            LineBindingSubjectType.STAFF: 0,
            LineBindingSubjectType.CUSTOMER: 0,
            LineBindingSubjectType.ADMIN: 0,
        }
        with self._connection.cursor() as cursor:
            cursor.execute(_COUNT_SQL.format(where=where), parameters)
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(_ROLE_COUNTS_SQL.format(where=counts_where), count_parameters)
            for row in cursor.fetchall() or ():
                try:
                    role_key = LineBindingSubjectType(str(row["subject_type"]))
                except ValueError:
                    continue
                if role_key in role_counts:
                    role_counts[role_key] = int(row.get("total") or 0)
            cursor.execute(
                _LIST_SQL.format(where=where, order_by=order_by),
                (*parameters, query.page_size, offset),
            )
            items = tuple(_binding_view(row) for row in cursor.fetchall() or ())
        return LineIdentityBindingPage(
            items, total, query.page, query.page_size, role_counts=role_counts
        )

    def detail(self, line_user_id: LineUserId, subject_type=None) -> LineIdentityBindingManagementView:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _DETAIL_SQL + (" AND b.subject_type=%s" if subject_type is not None else ""),
                (line_user_id.value, subject_type.value) if subject_type is not None else (line_user_id.value,),
            )
            rows = tuple(cursor.fetchall() or ())
            active_rows = tuple(
                row for row in rows
                if str(row["binding_status"]) != LineIdentityBindingStatus.REVOKED.value
            )
            candidates = active_rows or rows
            if len(candidates) > 1:
                cursor.execute(_SELECTED_ROLE_SQL, (line_user_id.value,))
                selection = cursor.fetchone() or {}
            else:
                selection = {}
        if not rows:
            raise LookupError("line_identity_binding_not_found")
        if len(candidates) == 1:
            return _binding_view(candidates[0])
        selected_role = selection.get("selected_identity_role")
        if selected_role is None:
            raise RuntimeError("line_identity_role_selection_required")
        selected = tuple(
            row
            for row in candidates
            if str(row["subject_type"]) == str(selected_role)
        )
        if len(selected) != 1:
            raise RuntimeError("line_identity_selected_role_stale")
        return _binding_view(selected[0])

    def current_fact(
        self,
        query: LineIdentityCurrentFactQuery,
    ) -> LineIdentityCurrentFactReadback:
        """Read all role-scoped roots and owner projections without writing."""

        with self._connection.cursor() as cursor:
            cursor.execute(_CURRENT_FACT_SQL, (query.line_user_id.value,) * 4)
            rows = tuple(cursor.fetchall() or ())
        return _current_fact_readback(query.line_user_id, rows)

    def default_menu_publication(self) -> dict[str, Any] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(CURRENT_CANONICAL_MENU_PUBLICATION_SQL, ("default_menu",))
            return cursor.fetchone()

    def staff_menu_publication(self) -> dict[str, Any] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(CURRENT_CANONICAL_MENU_PUBLICATION_SQL, ("staff_menu",))
            return cursor.fetchone()

    def terminal_closure_case(self, case_no: str) -> dict[str, Any] | None:
        """Fresh owner readback used by the LINE consumer; this method never writes Orders."""

        with self._connection.cursor() as cursor:
            cursor.execute(_TERMINAL_CLOSURE_CASE_SQL, (case_no,))
            return cursor.fetchone()

    def active_client_cases(self, line_user_id: LineUserId) -> tuple[dict[str, Any], ...]:
        """Read every customer-role case for this LINE user at the current owner state."""

        with self._connection.cursor() as cursor:
            cursor.execute(_ACTIVE_CLIENT_CASES_SQL, (line_user_id.value,))
            return tuple(cursor.fetchall() or ())

    def replacement_candidates(self, query: LineIdentityCandidateQuery) -> LineIdentityCandidatePage:
        table, id_column, line_column, name_column = _SUBJECT_COLUMNS[query.subject_type]
        reference = _display_reference(query.subject_type, "t")
        clauses = [f"(t.{line_column} IS NULL OR t.{line_column}='')",
                   "NOT EXISTS (SELECT 1 FROM line_identity_role_bindings rb "
                   f"WHERE rb.subject_type=%s AND rb.subject_reference=CAST(t.{id_column} AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
                   "AND rb.binding_status<>'revoked')"]
        parameters: list[Any] = [query.subject_type.value]
        if query.search.strip():
            clauses.append(f"(t.{name_column} LIKE %s OR CAST(t.{id_column} AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci LIKE %s OR {reference} LIKE %s)")
            parameters.extend([f"%{query.search.strip()}%"] * 3)
        where = " AND ".join(clauses)
        with self._connection.cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) AS total FROM {table} t WHERE {where}", tuple(parameters))
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                f"SELECT t.{id_column} AS subject_reference,t.{name_column} AS subject_name,"
                f"{reference} AS subject_display_reference FROM {table} t WHERE {where} "
                f"ORDER BY t.{id_column} DESC LIMIT %s OFFSET %s",
                (*parameters, query.page_size, (query.page - 1) * query.page_size),
            )
            items = tuple(_subject_context(row, query.subject_type) for row in cursor.fetchall() or ())
        return LineIdentityCandidatePage(items, total, query.page, query.page_size)

    def subject_contexts(self, subjects):
        result = {}
        for role in LineBindingSubjectType:
            references = sorted({reference for subject_type, reference in subjects if subject_type == role and reference})
            if not references:
                continue
            table, id_column, _, name_column = _SUBJECT_COLUMNS[role]
            placeholders = ",".join("%s" for _ in references)
            with self._connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT t.{id_column} AS subject_reference,t.{name_column} AS subject_name,"
                    f"{_display_reference(role, 't')} AS subject_display_reference,"
                    "(SELECT CASE WHEN COUNT(*)=1 THEN MIN(rb.line_user_id) ELSE NULL END "
                    "FROM line_identity_role_bindings rb WHERE rb.subject_type=%s "
                    f"AND rb.subject_reference=CAST(t.{id_column} AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci AND rb.binding_status='bound') AS current_line_user_id "
                    f"FROM {table} t WHERE CAST(t.{id_column} AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci IN ({placeholders})",
                    (role.value, *references),
                )
                for row in cursor.fetchall() or ():
                    context = _subject_context(row, role)
                    result[(role, context.subject_reference)] = context
        return result

    def subject_candidate(
        self,
        subject_type: LineBindingSubjectType,
        subject_reference: str,
    ) -> dict[str, Any] | None:
        table, id_column, line_column, name_column = _SUBJECT_COLUMNS[subject_type]
        statement = (
            f"SELECT {id_column} AS subject_reference,{name_column} AS subject_name,"
            f"{line_column} AS line_user_id FROM {table} WHERE {id_column}=%s"
        )
        with self._connection.cursor() as cursor:
            cursor.execute(statement, (int(subject_reference),))
            return cursor.fetchone()

    def get_request(
        self,
        request_id: int,
        *,
        lock: bool = False,
    ) -> LineIdentityRevocationRequest:
        suffix = " FOR UPDATE" if lock else ""
        with self._connection.cursor() as cursor:
            cursor.execute(_REQUEST_SELECT_SQL + suffix, (request_id,))
            row = cursor.fetchone()
        if not row:
            raise LookupError("line_identity_revocation_not_found")
        return _revocation_request(row)

    def delete_revoked_binding(self, line_user_id, subject_type, expected_version, expected_updated_at, menu_definition_id):
        params = (line_user_id.value, subject_type.value)
        with self._connection.cursor() as cursor:
            if os.getenv("DEPLOYMENT_PROFILE") == "nas":
                try:
                    call_mutation(
                        cursor, "lu_nas_delete_revoked_line_binding_v2",
                        *params, expected_version.value, expected_updated_at,
                    )
                except MySQLError as error:
                    if error.args[:2] == (1644, "line_identity_binding_version_conflict"):
                        raise RuntimeError("line_identity_binding_version_conflict") from error
                    raise
                return
            cursor.execute(
                "DELETE job FROM line_domain_outbox job JOIN line_identity_revocation_requests r "
                "ON job.aggregate_identity=CAST(r.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
                "WHERE job.intent_type=%s AND job.aggregate_type='line_identity_revocation' "
                "AND r.line_user_id=%s AND r.subject_type=%s",
                (IDENTITY_MENU_RESET_INTENT, *params),
            )
            cursor.execute(
                "DELETE FROM line_domain_outbox WHERE intent_type=%s AND aggregate_type='line_identity' "
                "AND aggregate_identity=%s AND idempotency_identity NOT LIKE 'line-menu-command:%%' "
                "AND JSON_UNQUOTE(JSON_EXTRACT(payload_snapshot,'$.menu_definition_id'))=%s",
                (RICH_MENU_BINDING_INTENT, line_user_id.value, menu_definition_id),
            )
            for table in ("line_identity_revocation_requests", "line_identity_role_binding_events"):
                cursor.execute(f"DELETE FROM {table} WHERE line_user_id=%s AND subject_type=%s", params)
            cursor.execute(
                "DELETE FROM line_identity_role_bindings WHERE line_user_id=%s AND subject_type=%s "
                "AND binding_status IN ('revoked','revocation_pending') AND aggregate_version=%s AND updated_at_utc=%s",
                (*params, expected_version.value, expected_updated_at),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("line_identity_binding_version_conflict")
            if subject_type in (LineBindingSubjectType.CUSTOMER, LineBindingSubjectType.STAFF):
                cursor.execute(
                    "UPDATE line_platform_users SET selected_identity_role=NULL,aggregate_version=aggregate_version+1 "
                    "WHERE line_user_id=%s AND selected_identity_role=%s",
                    params,
                )

    def get_request_by_key(self, key: str) -> LineIdentityRevocationRequest | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_REQUEST_BY_KEY_SQL, (key,))
            row = cursor.fetchone()
        return _revocation_request(row) if row else None

    # Kept cohesive so every immutable saga root field maps through one INSERT/readback.
    def create_request(
        self,
        command,
        pending_binding,
        publication: dict[str, Any],
    ) -> LineIdentityRevocationRequest:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _REQUEST_INSERT_SQL,
                (
                    command.line_user_id.value,
                    pending_binding.subject_type.value,
                    pending_binding.subject_reference,
                    command.expected_version.value,
                    pending_binding.version.value,
                    int(publication["id"]),
                    str(publication["line_rich_menu_id"]),
                    command.actor.actor_id,
                    command.reason,
                    command.idempotency_key.value,
                    command.correlation_id.value,
                ),
            )
            request_id = int(cursor.lastrowid)
        return self.get_request(request_id)

    def mark_failure(
        self,
        request_id: int,
        code: str,
        message: str,
        *,
        terminal: bool,
    ) -> None:
        status = "menu_reset_failed" if terminal else "pending_menu_reset"
        with self._connection.cursor() as cursor:
            cursor.execute(_REQUEST_FAILURE_SQL, (status, code, message, request_id))
            if cursor.rowcount != 1:
                raise RuntimeError("line_identity_revocation_state_conflict")

    def retarget_menu(
        self,
        request_id: int,
        publication: dict[str, Any],
    ) -> LineIdentityRevocationRequest:
        """Point an explicit retry at the canonical publication current at retry time."""

        with self._connection.cursor() as cursor:
            cursor.execute(
                _REQUEST_RETARGET_SQL,
                (
                    int(publication["id"]),
                    str(publication["line_rich_menu_id"]),
                    request_id,
                ),
            )
            changed = cursor.rowcount == 1
        persisted = self.get_request(request_id)
        if not changed and (
            persisted.status
            not in {
                LineIdentityRevocationStatus.MENU_RESET_FAILED,
                LineIdentityRevocationStatus.MANUAL_COMPLETED,
            }
            or persisted.publication_id != int(publication["id"])
            or persisted.provider_menu_id != str(publication["line_rich_menu_id"])
        ):
            raise RuntimeError("line_identity_revocation_state_conflict")
        return persisted

    def mark_manual_menu_repair_failure(
        self,
        request_id: int,
        code: str,
        message: str,
    ) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                _REQUEST_MANUAL_REPAIR_FAILURE_SQL,
                (code, message, request_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("line_identity_revocation_state_conflict")

    def complete_manual_menu_repair(self, request_id: int) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_REQUEST_MANUAL_REPAIR_COMPLETE_SQL, (request_id,))
            if cursor.rowcount != 1:
                raise RuntimeError("line_identity_revocation_state_conflict")

    # Kept cohesive so optimistic request completion and audit fields cannot diverge.
    def complete(
        self,
        request: LineIdentityRevocationRequest,
        completed_version: ExpectedVersion,
        actor_id: str,
        *,
        manual: bool = False,
        reason: str | None = None,
    ) -> None:
        status = "manual_completed" if manual else "completed"
        with self._connection.cursor() as cursor:
            cursor.execute(
                _REQUEST_COMPLETE_SQL,
                (
                    status,
                    completed_version.value,
                    status,
                    actor_id,
                    reason,
                    request.request_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("line_identity_revocation_state_conflict")

def _filters(
    query: LineIdentityBindingListQuery, *, include_subject_type: bool = True
) -> tuple[list[str], tuple[Any, ...]]:
    clauses = ["b.subject_type IS NOT NULL", "b.subject_reference IS NOT NULL"]
    parameters: list[Any] = []
    if query.status is not None:
        clauses.append("b.binding_status=%s")
        parameters.append(query.status.value)
    if include_subject_type and query.subject_type is not None:
        clauses.append("b.subject_type=%s")
        parameters.append(query.subject_type.value)
    if query.search.strip():
        pattern = f"%{query.search.strip()}%"
        clauses.append(
            "(b.line_user_id LIKE %s OR "
            + _SUBJECT_NAME_SQL
            + " LIKE %s OR b.subject_reference LIKE %s "
            "OR (b.subject_type='staff' AND s.union_no LIKE %s) "
            "OR (b.subject_type='customer' AND EXISTS (SELECT 1 FROM orders o WHERE o.client_id=c.id AND o.case_no LIKE %s)))"
        )
        parameters.extend((pattern,) * 5)
    return clauses, tuple(parameters)


_CODE_SORT_EXPR = (
    "CASE "
    "WHEN b.subject_type='staff' THEN COALESCE(NULLIF(s.union_no,''), b.subject_reference) "
    "WHEN b.subject_type='customer' THEN COALESCE("
    "NULLIF((SELECT o.case_no FROM orders o WHERE o.client_id=c.id ORDER BY o.created_at DESC,o.case_no DESC LIMIT 1),''), "
    "b.subject_reference) "
    "ELSE b.subject_reference END"
)


def _order_by_sql(sort: LineIdentityBindingSort) -> str:
    if sort is LineIdentityBindingSort.UPDATED_ASC:
        return "b.updated_at_utc ASC, b.line_user_id ASC"
    if sort in (LineIdentityBindingSort.CODE_ASC, LineIdentityBindingSort.CODE_DESC):
        direction = "ASC" if sort is LineIdentityBindingSort.CODE_ASC else "DESC"
        return (
            f"REGEXP_REPLACE(({_CODE_SORT_EXPR}), '[0-9]+$', '') {direction}, "
            f"CAST(COALESCE(NULLIF(REGEXP_SUBSTR(({_CODE_SORT_EXPR}), '[0-9]+$'), ''), '0') AS UNSIGNED) {direction}, "
            f"({_CODE_SORT_EXPR}) {direction}, "
            "b.updated_at_utc DESC, b.line_user_id ASC"
        )
    return "b.updated_at_utc DESC, b.line_user_id ASC"


# Kept cohesive because this is one database-row-to-typed-view mapping boundary.
def _binding_view(row: dict[str, Any], *, now_utc: datetime | None = None) -> LineIdentityBindingManagementView:
    revocation_status = row.get("request_status")
    menu_error_code = row.get("menu_error_code")
    menu_status = None
    rich_menu_sync_stale = False
    if row["binding_status"] == LineIdentityBindingStatus.BOUND:
        menu_status = LineRichMenuSyncStatus.UNVERIFIED
        if row.get("menu_status") in {"pending", "processing"}:
            menu_status = LineRichMenuSyncStatus.PENDING
            menu_created_at = row.get("menu_created_at_utc")
            if menu_created_at is not None:
                reference_now = now_utc or datetime.now(timezone.utc)
                if reference_now - aware_utc(menu_created_at) >= RICH_MENU_SYNC_STALE_AFTER:
                    rich_menu_sync_stale = True
        elif row.get("menu_status") == "dead" and menu_error_code != "rich_menu_binding_superseded":
            menu_status = LineRichMenuSyncStatus.FAILED
        elif row.get("menu_status") == "completed" and row.get("menu_verified"):
            menu_status = LineRichMenuSyncStatus.SYNCED
    return LineIdentityBindingManagementView(
        line_user_id=str(row["line_user_id"]),
        status=LineIdentityBindingStatus(str(row["binding_status"])),
        version=int(row["aggregate_version"]),
        subject_type=LineBindingSubjectType(str(row["subject_type"])),
        subject_reference=str(row["subject_reference"]),
        subject_name=str(row.get("subject_name") or "-"),
        updated_at=row.get("updated_at_utc"),
        subject_display_reference=row.get("subject_display_reference"),
        revocation_request_id=(
            int(row["revocation_request_id"])
            if row.get("revocation_request_id") is not None
            else None
        ),
        revocation_status=(
            LineIdentityRevocationStatus(str(revocation_status))
            if revocation_status
            else None
        ),
        revoked_at=row.get("revoked_at_utc"),
        rich_menu_sync_status=menu_status,
        rich_menu_sync_error_code=menu_error_code if menu_status is LineRichMenuSyncStatus.FAILED else None,
        rich_menu_sync_stale=rich_menu_sync_stale,
        friend_status=LineFriendStatus(str(row.get("friend_status") or LineFriendStatus.UNKNOWN.value)),
    )


def _revocation_request(row: dict[str, Any]) -> LineIdentityRevocationRequest:
    return LineIdentityRevocationRequest(
        request_id=int(row["id"]),
        line_user_id=LineUserId(str(row["line_user_id"])),
        subject_type=LineBindingSubjectType(str(row["subject_type"])),
        subject_reference=str(row["subject_reference"]),
        status=LineIdentityRevocationStatus(str(row["request_status"])),
        requested_binding_version=ExpectedVersion(int(row["requested_binding_version"])),
        pending_binding_version=ExpectedVersion(int(row["pending_binding_version"])),
        publication_id=int(row["default_menu_publication_id"]),
        provider_menu_id=str(row["provider_menu_id"]),
        requested_by_actor_id=str(row["requested_by_actor_id"]),
        reason=str(row["request_reason"]),
        idempotency_key=str(row["idempotency_key"]),
        correlation_id=str(row["correlation_id"]),
        attempt_count=int(row["attempt_count"]),
        last_error_code=row.get("last_error_code"),
        last_error_message=row.get("last_error_message"),
    )


def _current_fact_readback(
    line_user_id: LineUserId,
    rows: tuple[dict[str, Any], ...],
) -> LineIdentityCurrentFactReadback:
    roots = tuple(row for row in rows if row.get("source_kind") == "root")
    root_bindings = tuple(
        binding
        for binding in (_fact_binding(row) for row in roots)
        if binding is not None
    )
    active_roots = tuple(
        row for row in roots
        if str(row.get("binding_status")) != LineIdentityBindingStatus.REVOKED.value
    )
    active_root_bindings = tuple(
        binding for binding in root_bindings
        if binding.binding_status != LineIdentityBindingStatus.REVOKED
    )
    effective_roots = active_roots or roots
    effective_bindings = active_root_bindings or root_bindings
    root = effective_roots[0] if len(effective_roots) == 1 else None
    root_binding = effective_bindings[0] if len(effective_bindings) == 1 else None
    owner_projections = tuple(
        binding
        for binding in (_fact_binding(row) for row in rows if row.get("source_kind") != "root")
        if binding is not None
    )

    by_type: dict[LineBindingSubjectType, int] = {}
    for projection in owner_projections:
        by_type[projection.subject_type] = by_type.get(projection.subject_type, 0) + 1
    duplicate_type = any(count > 1 for count in by_type.values())
    role_types = set(by_type)
    root_role_types = {binding.subject_type for binding in active_root_bindings}
    legal_dual_role = (
        role_types
        == {
            LineBindingSubjectType.CUSTOMER,
            LineBindingSubjectType.STAFF,
        }
        and root_role_types == role_types
        and not duplicate_type
    )
    root_keys = {_fact_key(binding) for binding in active_root_bindings}
    owner_keys = {_fact_key(projection) for projection in owner_projections}
    projection_mismatch = root_keys != owner_keys

    findings: list[LineIdentityCurrentFactFinding] = []
    manual_actions: list[str] = []
    if legal_dual_role:
        findings.append(LineIdentityCurrentFactFinding.LEGAL_CUSTOMER_STAFF_DUAL_ROLE)
    if duplicate_type:
        findings.append(LineIdentityCurrentFactFinding.SAME_TYPE_MULTIPLE_ACTIVE_BINDING)
        manual_actions.append("review_same_type_multiple_active_bindings")
    if projection_mismatch:
        findings.append(LineIdentityCurrentFactFinding.ROOT_OWNER_PROJECTION_MISMATCH)
        manual_actions.append("reconcile_root_and_owner_projections")
    if not findings:
        findings.append(LineIdentityCurrentFactFinding.CONSISTENT)

    if not roots:
        readback_status = LineIdentityCurrentFactReadbackStatus.ROOT_MISSING
    elif duplicate_type:
        readback_status = LineIdentityCurrentFactReadbackStatus.PROJECTION_MULTIPLE
    elif not owner_projections and active_roots:
        readback_status = LineIdentityCurrentFactReadbackStatus.PROJECTION_MISSING
    elif projection_mismatch:
        readback_status = LineIdentityCurrentFactReadbackStatus.MISMATCH
    else:
        readback_status = LineIdentityCurrentFactReadbackStatus.COMPLETE

    status = None
    version = None
    if root is not None:
        status = LineIdentityBindingStatus(str(root["binding_status"]))
        version = int(root["aggregate_version"])
    return LineIdentityCurrentFactReadback(
        line_user_id=line_user_id.value,
        root_status=status,
        root_version=version,
        root_binding=root_binding,
        owner_projections=owner_projections,
        findings=tuple(findings),
        readback_status=readback_status,
        manual_actions=tuple(dict.fromkeys(manual_actions)),
        root_bindings=effective_bindings,
        dual_role_persistence_supported=True,
    )


def _fact_binding(row: dict[str, Any] | None) -> LineIdentityCurrentFactBinding | None:
    if row is None or not row.get("subject_type") or row.get("subject_reference") is None:
        return None
    return LineIdentityCurrentFactBinding(
        subject_type=LineBindingSubjectType(str(row["subject_type"])),
        subject_reference=str(row["subject_reference"]),
        subject_name=str(row.get("subject_name") or "-"),
        owner_line_user_id=(
            str(row["owner_line_user_id"])
            if row.get("owner_line_user_id") is not None
            else None
        ),
        binding_status=(
            LineIdentityBindingStatus(str(row["binding_status"]))
            if row.get("binding_status") is not None
            else None
        ),
        aggregate_version=(
            int(row["aggregate_version"])
            if row.get("aggregate_version") is not None
            else None
        ),
    )


def _fact_key(binding: LineIdentityCurrentFactBinding | None):
    if binding is None:
        return None
    return (binding.subject_type, binding.subject_reference)


_SUBJECT_NAME_SQL = (
    "COALESCE(c.name,s.name,a.display_name,'-')"
)
_CURRENT_FACT_SQL = (
    "SELECT 'root' AS source_kind,b.line_user_id,b.binding_status,"
    "b.aggregate_version,b.subject_type,b.subject_reference,NULL AS subject_name,"
    "NULL AS owner_line_user_id FROM line_identity_role_bindings b WHERE b.line_user_id=%s "
    "UNION ALL "
    "SELECT 'customer' AS source_kind,c.line_user_id,NULL AS binding_status,"
    "NULL AS aggregate_version,'customer' AS subject_type,"
    "CAST(c.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
    "AS subject_reference,c.name AS subject_name,c.line_user_id AS owner_line_user_id "
    "FROM clients c WHERE c.line_user_id=%s AND c.line_user_id<>'' "
    "UNION ALL "
    "SELECT 'staff' AS source_kind,s.line_user_id,NULL AS binding_status,"
    "NULL AS aggregate_version,'staff' AS subject_type,"
    "CAST(s.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
    "AS subject_reference,s.name AS subject_name,s.line_user_id AS owner_line_user_id "
    "FROM staff s WHERE s.line_user_id=%s AND s.line_user_id<>'' "
    "UNION ALL "
    "SELECT 'admin' AS source_kind,a.linked_line_user_id AS line_user_id,"
    "NULL AS binding_status,NULL AS aggregate_version,'admin' AS subject_type,"
    "CAST(a.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
    "AS subject_reference,a.display_name AS subject_name,"
    "a.linked_line_user_id AS owner_line_user_id FROM admin_users a "
    "WHERE a.linked_line_user_id=%s AND a.linked_line_user_id<>''"
)
_BINDINGS_FROM_SQL = (
    "FROM line_identity_role_bindings b "
    "LEFT JOIN clients c ON b.subject_type='customer' AND c.id=CAST(b.subject_reference AS UNSIGNED) "
    "LEFT JOIN staff s ON b.subject_type='staff' AND s.id=CAST(b.subject_reference AS UNSIGNED) "
    "LEFT JOIN admin_users a ON b.subject_type='admin' AND a.id=CAST(b.subject_reference AS UNSIGNED) "
)
_BASE_SELECT = (
    "SELECT b.line_user_id,b.binding_status,b.aggregate_version,b.subject_type,"
    "b.subject_reference,b.updated_at_utc,COALESCE(platform.friend_status,'unknown') AS friend_status,"
    + _SUBJECT_NAME_SQL
    + " AS subject_name,CASE WHEN b.subject_type='customer' THEN "
    "(SELECT o.case_no FROM orders o WHERE o.client_id=c.id ORDER BY o.created_at DESC,o.case_no DESC LIMIT 1) "
    "ELSE NULL END AS subject_display_reference,r.id AS revocation_request_id,r.request_status,"
    "(SELECT MAX(e.occurred_at_utc) FROM line_identity_role_binding_events e "
    "WHERE e.line_user_id=b.line_user_id AND e.subject_type=b.subject_type "
    "AND e.action='revoked') AS revoked_at_utc,"
    "CASE WHEN menu.intent_type="
    f"'{IDENTITY_MENU_RESET_INTENT}' AND menu.processing_status='completed' "
    "THEN NULL ELSE menu.processing_status END AS menu_status,menu.error_code AS menu_error_code,"
    "menu.created_at_utc AS menu_created_at_utc,"
    "EXISTS(SELECT 1 FROM line_domain_audit_events audit "
    "WHERE audit.aggregate_type='line_domain_outbox' "
    "AND audit.aggregate_identity=CAST(menu.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
    f"AND audit.action='{RICH_MENU_BINDING_VERIFIED}') AS menu_verified "
    + _BINDINGS_FROM_SQL
    + "LEFT JOIN line_platform_users platform ON platform.line_user_id=b.line_user_id "
    "LEFT JOIN line_identity_revocation_requests r ON r.id = ("
    "SELECT r2.id FROM line_identity_revocation_requests r2 "
    "WHERE r2.line_user_id=b.line_user_id AND r2.subject_type=b.subject_type "
    "AND (r2.active_marker=1 OR (b.binding_status IN ('revoked','revocation_pending') "
    "AND r2.request_status IN ('completed','manual_completed','pending_menu_reset','menu_reset_failed'))) "
    "ORDER BY (r2.active_marker IS NOT NULL) DESC, r2.id DESC LIMIT 1) "
    "LEFT JOIN line_domain_outbox menu ON menu.id=("
    "SELECT latest.id FROM line_domain_outbox latest "
    "WHERE (latest.aggregate_type='line_identity' AND latest.aggregate_identity=b.line_user_id "
    f"AND latest.intent_type='{RICH_MENU_BINDING_INTENT}') "
    "OR (latest.aggregate_type='line_identity_revocation' "
    f"AND latest.intent_type='{IDENTITY_MENU_RESET_INTENT}' AND EXISTS("
    "SELECT 1 FROM line_identity_revocation_requests reset "
    "WHERE reset.line_user_id=b.line_user_id "
    "AND latest.aggregate_identity=CAST(reset.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci)) "
    "ORDER BY latest.id DESC LIMIT 1) "
)
_LIST_SQL = _BASE_SELECT + "WHERE {where} ORDER BY {order_by} LIMIT %s OFFSET %s"
_DETAIL_SQL = _BASE_SELECT + "WHERE b.line_user_id=%s"
_SELECTED_ROLE_SQL = (
    "SELECT selected_identity_role FROM line_platform_users WHERE line_user_id=%s"
)
_COUNT_SQL = "SELECT COUNT(*) AS total " + _BINDINGS_FROM_SQL + "WHERE {where}"
_ROLE_COUNTS_SQL = "SELECT b.subject_type, COUNT(*) AS total " + _BINDINGS_FROM_SQL + "WHERE {where} GROUP BY b.subject_type"
_TERMINAL_CLOSURE_CASE_SQL = (
    "SELECT o.case_no,o.status,o.lifecycle_version,c.line_user_id "
    "FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s"
)
_ACTIVE_CLIENT_CASES_SQL = (
    "SELECT o.case_no,o.status,o.lifecycle_version,1 AS owner_readback_verified "
    "FROM orders o JOIN clients c ON c.id=o.client_id "
    "WHERE c.line_user_id=%s AND o.status NOT IN ('訂單完成','訂單取消','成立後未服務') "
    "ORDER BY o.case_no"
)
_REQUEST_SELECT_SQL = (
    "SELECT id,line_user_id,subject_type,subject_reference,request_status,"
    "requested_binding_version,pending_binding_version,"
    "COALESCE(canonical_default_menu_publication_id,default_menu_publication_id) "
    "AS default_menu_publication_id,"
    "provider_menu_id,requested_by_actor_id,request_reason,idempotency_key,"
    "correlation_id,attempt_count,last_error_code,"
    "last_error_message FROM line_identity_revocation_requests WHERE id=%s"
)
_REQUEST_BY_KEY_SQL = _REQUEST_SELECT_SQL.replace("WHERE id=%s", "WHERE idempotency_key=%s")
_REQUEST_INSERT_SQL = (
    "INSERT INTO line_identity_revocation_requests (line_user_id,subject_type,"
    "subject_reference,requested_binding_version,pending_binding_version,"
    "canonical_default_menu_publication_id,provider_menu_id,requested_by_actor_id,"
    "request_reason,idempotency_key,correlation_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_REQUEST_FAILURE_SQL = (
    "UPDATE line_identity_revocation_requests SET request_status=%s,"
    "attempt_count=attempt_count+1,last_error_code=%s,last_error_message=%s "
    "WHERE id=%s AND request_status IN ('pending_menu_reset','menu_reset_failed')"
)
_REQUEST_RETARGET_SQL = (
    "UPDATE line_identity_revocation_requests SET "
    "canonical_default_menu_publication_id=%s,provider_menu_id=%s "
    "WHERE id=%s AND request_status IN ('menu_reset_failed','manual_completed')"
)
_REQUEST_MANUAL_REPAIR_FAILURE_SQL = (
    "UPDATE line_identity_revocation_requests SET attempt_count=attempt_count+1,"
    "last_error_code=%s,last_error_message=%s "
    "WHERE id=%s AND request_status='manual_completed'"
)
_REQUEST_MANUAL_REPAIR_COMPLETE_SQL = (
    "UPDATE line_identity_revocation_requests SET request_status='completed',"
    "attempt_count=attempt_count+1,menu_reset_at_utc=CURRENT_TIMESTAMP(6),"
    "last_error_code=NULL,last_error_message=NULL "
    "WHERE id=%s AND request_status='manual_completed'"
)
_REQUEST_COMPLETE_SQL = (
    "UPDATE line_identity_revocation_requests SET request_status=%s,"
    "completed_binding_version=%s,attempt_count=attempt_count+1,"
    "menu_reset_at_utc=IF(%s='completed',CURRENT_TIMESTAMP(6),menu_reset_at_utc),"
    "completed_at_utc=CURRENT_TIMESTAMP(6),completed_by_actor_id=%s,"
    "completion_reason=%s,last_error_code=NULL,last_error_message=NULL "
    "WHERE id=%s AND request_status IN ('pending_menu_reset','menu_reset_failed')"
)
def _display_reference(role, alias):
    if role is LineBindingSubjectType.CUSTOMER:
        return f"(SELECT o.case_no FROM orders o WHERE o.client_id={alias}.id ORDER BY o.created_at DESC,o.case_no DESC LIMIT 1)"
    return "NULL"


def _subject_context(row, role):
    return LineIdentitySubjectContext(role, str(row["subject_reference"]), str(row.get("subject_name") or "未具名對象"),
                                      row.get("subject_display_reference"), row.get("current_line_user_id"))


_SUBJECT_COLUMNS = {
    LineBindingSubjectType.CUSTOMER: ("clients", "id", "line_user_id", "name"),
    LineBindingSubjectType.STAFF: ("staff", "id", "line_user_id", "name"),
    LineBindingSubjectType.ADMIN: (
        "admin_users",
        "id",
        "linked_line_user_id",
        "display_name",
    ),
}


__all__ = ["MySqlLineIdentityManagementRepository"]
