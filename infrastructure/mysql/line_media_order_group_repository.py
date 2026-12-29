"""
File: line_media_order_group_repository.py
Description: 以 MySQL 保存 LINE 媒體與群組綁定，並提供 COUNT/LIMIT/OFFSET 唯讀投影。
"""

from __future__ import annotations

import json
import os
from typing import Any

from pymysql.err import IntegrityError

from domains.line.identities import LineGroupId, LineUserId
from domains.line.media import LineMediaCategory, LineMediaMetadata
from domains.line.order_group import (
    LineOrderGroupBindingSnapshot,
    LineOrderGroupBindingStatus,
    LineOrderGroupBindingConflict,
    LineOrderGroupBindingNotFound,
    validate_invitation_url,
    build_order_group_binding_candidate,
    require_order_group_history_delete,
)
from infrastructure.mysql.admin_command_repository import AdminCommandRepository
from infrastructure.mysql.line_order_group_adapters import ORDER_GROUP_STAFF_CTES
from infrastructure.mysql.nas_mutations import call_mutation
from infrastructure.mysql.line_repository_support import (
    aware_utc,
    database_utc,
    mysql_error_code,
    optional_row,
    source_identity,
)
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ExpectedVersion
from subsystems.line.media_contracts import (
    ArchiveLineMediaResult,
    LineMediaArchiveOutcome,
)
from subsystems.line.order_group_contracts import (
    OpeningGreetingSkip,
    OpeningGreetingSkipPage,
    PaidOrderGroupTodo,
    PaidOrderGroupTodoPage,
    LineOrderGroupInvitationSettings,
    BindLineOrderGroupCommand,
    BindLineOrderGroupResult,
    LineOrderGroupCaseStatus,
    UnbindLineOrderGroupCommand,
    DeleteLineOrderGroupHistoryCommand,
    LineOrderGroupCommandOutcome,
    LineOrderGroupEventPage,
    LineOrderGroupEventRecord,
    LineOrderGroupNumberedPage,
    LineOrderGroupPage,
    OrderLineAudience,
    LineOrderGroupParticipant,
    LineOrderGroupMembershipTarget,
    LineOrderGroupWorkspaceEvent,
    LineOrderGroupWorkspaceRecord,
    LineOrderGroupWorkspacePage,
    LineOrderGroupWorkspaceEventPage,
)
from subsystems.line.service_start_day import GREETING_NO_GROUP_AUDIT, GREETING_SOURCE


class MySqlLineMediaMetadataRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def get(self, provider_media_id: str) -> LineMediaMetadata | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_MEDIA_SELECT_SQL, (provider_media_id,))
            row = optional_row(cursor.fetchone())
        return None if row is None else _media_metadata(row)

    def register(
        self,
        metadata: LineMediaMetadata,
        object_reference: str,
        idempotency_key,
    ) -> ArchiveLineMediaResult:
        try:
            self._insert(metadata, object_reference, idempotency_key.value)
        except IntegrityError as error:
            if mysql_error_code(error) != 1062:
                raise
            return self._existing_registration(metadata, idempotency_key.value)
        return ArchiveLineMediaResult(
            LineMediaArchiveOutcome.CREATED,
            metadata,
            object_reference,
        )

    def _insert(self, metadata, object_reference, idempotency_key):
        source = metadata.source
        with self._connection.cursor() as cursor:
            cursor.execute(
                _MEDIA_INSERT_SQL,
                (
                    metadata.provider_media_id,
                    source.source_type.value,
                    source.source_id,
                    source.user_id.value if source.user_id else None,
                    metadata.content_type,
                    metadata.size_bytes,
                    metadata.content_sha256,
                    database_utc(metadata.received_at),
                    metadata.category.value,
                    metadata.owner_type,
                    metadata.owner_reference,
                    object_reference,
                    idempotency_key,
                ),
            )

    def _existing_registration(self, metadata, idempotency_key):
        with self._connection.cursor() as cursor:
            cursor.execute(_MEDIA_SELECT_BY_KEY_SQL, (idempotency_key,))
            row = optional_row(cursor.fetchone())
        if row is None:
            raise RuntimeError("line_media_duplicate_missing")
        existing = _media_metadata(row)
        if existing != metadata:
            raise RuntimeError("line_media_idempotency_conflict")
        return ArchiveLineMediaResult(
            LineMediaArchiveOutcome.EXISTING,
            existing,
            str(row["object_reference"]),
        )


class MySqlLineOrderGroupBindingRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def paid_uncreated_todos(self, *, page: int, page_size: int) -> PaidOrderGroupTodoPage:
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ValueError('line_group_todo_page_invalid')
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 50:
            raise ValueError('line_group_todo_page_size_invalid')
        source = (
            " FROM orders o JOIN client_deposit_settlement_projection p ON p.case_no=o.case_no "
            "LEFT JOIN line_order_group_bindings g ON g.case_no=o.case_no "
            "WHERE o.status IN ('洽談中','訂單成立','服務中') AND p.settlement_state='settled' "
            "AND p.contracted_amount_ntd>0 AND g.group_id IS NULL"
        )
        with self._connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) AS total' + source, ())
            total = int(cursor.fetchone()['total'])
            cursor.execute(
                'SELECT o.case_no,p.contracted_amount_ntd,p.settlement_identity,'
                "(SELECT MAX(e.id) FROM line_order_group_binding_events e WHERE e.case_no=o.case_no "
                "AND e.action='released') AS last_release_event_id" + source
                + ' ORDER BY o.case_no LIMIT %s OFFSET %s',
                (page_size, (page - 1) * page_size),
            )
            items = tuple(PaidOrderGroupTodo(str(row['case_no']), int(row['contracted_amount_ntd']),
                                           row['settlement_identity'], row['last_release_event_id'])
                          for row in cursor.fetchall())
        return PaidOrderGroupTodoPage(items, page, page_size, total, (total + page_size - 1) // page_size)

    def opening_greeting_skips(self, *, page: int, page_size: int) -> OpeningGreetingSkipPage:
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ValueError('line_group_todo_page_invalid')
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 50:
            raise ValueError('line_group_todo_page_size_invalid')
        source = ' FROM line_domain_audit_events WHERE aggregate_type=%s AND action=%s'
        parameters = (GREETING_SOURCE, GREETING_NO_GROUP_AUDIT)
        with self._connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) AS total' + source, parameters)
            total = int(cursor.fetchone()['total'])
            cursor.execute(
                'SELECT aggregate_identity,occurred_at_utc' + source + ' ORDER BY occurred_at_utc DESC,id DESC LIMIT %s OFFSET %s',
                (*parameters, page_size, (page - 1) * page_size),
            )
            items = tuple(OpeningGreetingSkip(str(row['aggregate_identity']), aware_utc(row['occurred_at_utc']))
                          for row in cursor.fetchall())
        return OpeningGreetingSkipPage(items, page, page_size, total, (total + page_size - 1) // page_size)

    def workspace_list(self, *, search, status, page, page_size) -> LineOrderGroupWorkspacePage:
        conditions = [_WORKSPACE_VISIBLE_SQL]
        parameters = []
        if status:
            conditions.append("g.binding_status=%s")
            parameters.append(status)
        if search:
            conditions.append("g.case_no LIKE %s ESCAPE '='")
            literal = search.replace("=", "==").replace("%", "=%").replace("_", "=_")
            parameters.append(f"%{literal}%")
        where = " WHERE " + " AND ".join(conditions)
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS total FROM line_order_group_bindings g" + where, parameters)
            total = int(cursor.fetchone()["total"])
            cursor.execute(
                _WORKSPACE_RECORD_SQL + where +
                " ORDER BY CASE WHEN g.binding_status='attention' THEN 0 ELSE 1 END,"
                "g.updated_at_utc DESC,g.case_no LIMIT %s OFFSET %s",
                [*parameters, page_size, (page - 1) * page_size],
            )
            rows = tuple(cursor.fetchall())
        return LineOrderGroupWorkspacePage(
            self._workspace_records(rows), page, page_size, total, (total + page_size - 1) // page_size,
        )

    def case_status(self, case_no: str) -> LineOrderGroupCaseStatus | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,g.group_id IS NOT NULL AND "
                "g.binding_status NOT IN ('unbound','released') AS is_bound "
                "FROM orders o LEFT JOIN line_order_group_bindings g ON g.case_no=o.case_no "
                "WHERE o.case_no=%s",
                (case_no,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return LineOrderGroupCaseStatus(str(row["case_no"]), "bound" if row["is_bound"] else "unbound")

    def workspace_get(self, case_no) -> LineOrderGroupWorkspaceRecord | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_WORKSPACE_RECORD_SQL + " WHERE g.case_no=%s AND " + _WORKSPACE_VISIBLE_SQL, (case_no,))
            row = cursor.fetchone()
        return self._workspace_records((row,))[0] if row else None

    def _workspace_people(self, cases):
        slots = ",".join(["%s"] * len(cases))
        identity_customer = (
            " LEFT JOIN line_identity_role_bindings identity_binding ON "
            "identity_binding.subject_type='customer' AND identity_binding.binding_status='bound' "
            "AND identity_binding.subject_reference=CAST(c.id AS CHAR CHARACTER SET utf8mb4) "
            "COLLATE utf8mb4_unicode_ci AND identity_binding.line_user_id=c.line_user_id "
        )
        identity_staff = (
            " LEFT JOIN line_identity_role_bindings identity_binding ON "
            "identity_binding.subject_type='staff' AND identity_binding.binding_status='bound' "
            "AND identity_binding.subject_reference=CAST(s.id AS CHAR CHARACTER SET utf8mb4) "
            "COLLATE utf8mb4_unicode_ci AND identity_binding.line_user_id=s.line_user_id "
        )
        with self._connection.cursor() as cursor:
            cursor.execute(
                "WITH scoped_orders AS (SELECT case_no,client_id,staff_id FROM orders "
                f"WHERE case_no IN ({slots})), " + ORDER_GROUP_STAFF_CTES +
                "SELECT o.case_no,'customer' AS role,c.name,NULL AS staff_union_no,identity_binding.line_user_id "
                "FROM scoped_orders o LEFT JOIN clients c ON c.id=o.client_id " + identity_customer +
                "UNION ALL "
                "SELECT assigned.case_no,'staff' AS role,s.name,s.union_no AS staff_union_no,identity_binding.line_user_id "
                "FROM order_group_staff assigned JOIN staff s ON s.id=assigned.staff_id " + identity_staff +
                "ORDER BY case_no,role,name",
                cases,
            )
            return tuple(cursor.fetchall())

    def _workspace_records(self, rows) -> tuple[LineOrderGroupWorkspaceRecord, ...]:
        if not rows:
            return ()
        cases = tuple(str(row["case_no"]) for row in rows)
        people = self._workspace_people(cases)
        slots = ",".join(["%s"] * len(cases))
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT case_no,line_user_id,event_type FROM ("
                "SELECT e.case_no,e.line_user_id,e.event_type,ROW_NUMBER() OVER ("
                "PARTITION BY e.case_no,e.line_user_id ORDER BY e.occurred_at_utc DESC,e.id DESC) AS rn "
                "FROM line_order_group_runtime_events e JOIN line_order_group_bindings g ON g.case_no=e.case_no " +
                _WORKSPACE_BIND_JOIN +
                f" WHERE e.case_no IN ({slots}) AND e.event_type IN ('member_joined','member_left') "
                "AND e.occurred_at_utc>=latest_binding.occurred_at_utc) ranked WHERE rn=1",
                cases,
            )
            membership = {
                (str(row["case_no"]), str(row["line_user_id"])): str(row["event_type"])
                for row in cursor.fetchall()
            }
            cursor.execute(
                "SELECT case_no,participant_type,line_user_id,invitation_status,joined_at_utc,left_at_utc "
                f"FROM line_order_group_participants WHERE case_no IN ({slots})",
                cases,
            )
            participants = {
                (str(row["case_no"]), str(row["participant_type"]), str(row["line_user_id"])): row
                for row in cursor.fetchall()
            }
            cursor.execute(
                "SELECT * FROM (SELECT events.*,ROW_NUMBER() OVER (PARTITION BY case_no "
                "ORDER BY occurred_at_utc DESC,event_key DESC) AS rn FROM (" +
                _workspace_event_sql(slots) + ") events) ranked WHERE rn=1",
                (*cases, *cases),
            )
            latest = {str(row["case_no"]): _workspace_event(row, people) for row in cursor.fetchall()}
        result = []
        for row in rows:
            case = str(row["case_no"])
            members = []
            bound_at = _workspace_time(row["bound_at_utc"])
            for person in people:
                if str(person["case_no"]) != case:
                    continue
                identity = person["line_user_id"]
                event = membership.get((case, str(identity))) if identity else None
                participant = participants.get((case, str(person["role"]), str(identity))) if identity else None
                if not identity or bound_at is None:
                    state = "unknown"
                else:
                    current = _current_participant_status(participant, bound_at)
                    if current in {None, "pending", "sent"} and event is not None:
                        current = {"member_joined": "joined", "member_left": "left"}.get(event, "pending")
                    state = current if current in {"joined", "left"} else "pending"
                members.append(LineOrderGroupParticipant(
                    person["role"], person["name"], state, person.get("staff_union_no"), bool(identity),
                ))
            invited_at = _workspace_time(row["last_invitation_at_utc"])
            if bound_at is None or invited_at is not None and invited_at < bound_at:
                invited_at = None
            result.append(LineOrderGroupWorkspaceRecord(
                case, LineOrderGroupBindingStatus(row["binding_status"]), row["customer_name"],
                bound_at, invited_at, tuple(members), latest.get(case),
                int(row["aggregate_version"]), bool(row["group_bound"]),
            ))
        return tuple(result)

    def workspace_events(self, case_no, *, page, page_size) -> LineOrderGroupWorkspaceEventPage:
        people = self._workspace_people((case_no,))
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_EVENTS_COUNT_SQL, (case_no, case_no))
            total = int(cursor.fetchone()["total"])
            cursor.execute(
                _workspace_event_sql("%s") + " ORDER BY occurred_at_utc DESC,event_key DESC LIMIT %s OFFSET %s",
                (case_no, case_no, page_size, (page - 1) * page_size),
            )
            events = tuple(_workspace_event(row, people) for row in cursor.fetchall())
        return LineOrderGroupWorkspaceEventPage(events, page, page_size, total, (total + page_size - 1) // page_size)

    def get(self, case_no: str) -> LineOrderGroupBindingSnapshot | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_SELECT_SQL, (case_no,))
            row = optional_row(cursor.fetchone())
        return None if row is None else _group_snapshot(row)

    def get_by_group(self, group_id: str) -> LineOrderGroupBindingSnapshot | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_SELECT_BY_GROUP_SQL, (group_id,))
            row = optional_row(cursor.fetchone())
        return None if row is None else _group_snapshot(row)

    def list(self, *, status: str | None, limit: int) -> LineOrderGroupPage:
        clauses = " WHERE binding_status=%s" if status else ""
        parameters: list[object] = [status] if status else []
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS total FROM line_order_group_bindings" + clauses,
                parameters,
            )
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                f"SELECT case_no,group_id,binding_status,aggregate_version "
                f"FROM line_order_group_bindings{clauses} "
                "ORDER BY updated_at_utc DESC,case_no LIMIT %s",
                [*parameters, limit],
            )
            rows = tuple(cursor.fetchall() or ())
        return LineOrderGroupPage(tuple(_group_snapshot(row) for row in rows), total)

    def list_numbered(
        self,
        *,
        status: str | None,
        page: int,
        page_size: int,
    ) -> LineOrderGroupNumberedPage:
        clauses = " WHERE binding_status=%s" if status else ""
        parameters: list[object] = [status] if status else []
        offset = (page - 1) * page_size
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS total FROM line_order_group_bindings" + clauses,
                parameters,
            )
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                f"SELECT case_no,group_id,binding_status,aggregate_version "
                f"FROM line_order_group_bindings{clauses} "
                "ORDER BY updated_at_utc DESC,case_no LIMIT %s OFFSET %s",
                [*parameters, page_size, offset],
            )
            rows = tuple(cursor.fetchall() or ())
        return LineOrderGroupNumberedPage(
            tuple(_group_snapshot(row) for row in rows),
            page,
            page_size,
            total,
            (total + page_size - 1) // page_size,
        )

    def events(
        self,
        case_no: str,
        *,
        limit: int,
    ) -> tuple[LineOrderGroupEventRecord, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_EVENTS_SQL, (case_no, case_no, limit))
            rows = tuple(cursor.fetchall() or ())
        return tuple(_group_event_record(row) for row in rows)

    def events_numbered(
        self,
        case_no: str,
        *,
        page: int,
        page_size: int,
    ) -> LineOrderGroupEventPage:
        offset = (page - 1) * page_size
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_EVENTS_COUNT_SQL, (case_no, case_no))
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                _GROUP_EVENTS_NUMBERED_SQL,
                (case_no, case_no, page_size, offset),
            )
            rows = tuple(cursor.fetchall() or ())
        return LineOrderGroupEventPage(
            tuple(_group_event_record(row) for row in rows),
            page,
            page_size,
            total,
            (total + page_size - 1) // page_size,
        )

    def get_invitation(self, case_no: str, *, lock: bool = False) -> LineOrderGroupInvitationSettings | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT case_no,group_id,binding_status,aggregate_version,invitation_url "
                "FROM line_order_group_bindings WHERE case_no=%s" + (" FOR UPDATE" if lock else ""),
                (case_no,),
            )
            row = optional_row(cursor.fetchone())
        return None if row is None else LineOrderGroupInvitationSettings(_group_snapshot(row), row.get("invitation_url"))

    def save_invitation_url(self, binding: LineOrderGroupBindingSnapshot, invitation_url: str) -> None:
        validate_invitation_url(invitation_url)
        current = self.get_invitation(binding.case_no, lock=True)
        if current is None or current.binding.group_id != binding.group_id or current.binding.version != binding.version:
            raise LineOrderGroupBindingConflict("line_order_group_binding_conflict")
        if current.invitation_url == invitation_url:
            return
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE line_order_group_bindings SET invitation_url=%s "
                "WHERE case_no=%s AND group_id=%s AND aggregate_version=%s",
                (invitation_url, binding.case_no, binding.group_id.value, binding.version.value),
            )
            if cursor.rowcount != 1:
                raise LineOrderGroupBindingConflict("line_order_group_binding_conflict")

    def bind(
        self,
        command: BindLineOrderGroupCommand,
    ) -> BindLineOrderGroupResult:
        with self._connection.cursor() as cursor:
            existing = self._existing_event(cursor, command.idempotency_key.value)
            if existing is not None:
                return self._existing_result(existing, command)
            snapshot = self._locked_snapshot(cursor, command.case_no)
            candidate = build_order_group_binding_candidate(
                snapshot,
                group_id=command.group_id,
                expected_version=command.expected_version,
                actor=command.actor,
            )
            try:
                cursor.execute(
                    _GROUP_UPDATE_SQL,
                    (
                        command.group_id.value,
                        candidate.resulting_version.value,
                        command.case_no,
                        candidate.expected_version.value,
                    ),
                )
            except IntegrityError as error:
                if mysql_error_code(error) != 1062:
                    raise
                raise RuntimeError("line_group_already_bound_to_another_order") from error
            if cursor.rowcount != 1:
                raise RuntimeError("line_order_group_binding_conflict")
            cursor.execute(
                "UPDATE line_order_group_participants SET invitation_status='pending',"
                "joined_at_utc=NULL,left_at_utc=NULL WHERE case_no=%s",
                (command.case_no,),
            )
            self._append_event(cursor, command, candidate)
        return BindLineOrderGroupResult(LineOrderGroupCommandOutcome.CREATED, candidate)

    def unbind(self, command: UnbindLineOrderGroupCommand) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_SELECT_SQL + " FOR UPDATE", (command.case_no,))
            row = optional_row(cursor.fetchone())
            if row is None:
                raise LineOrderGroupBindingNotFound(command.case_no)
            candidate = build_order_group_binding_candidate(
                _group_snapshot(row), group_id=None,
                expected_version=command.expected_version, actor=command.actor,
            )
            cursor.execute(
                "UPDATE line_order_group_bindings SET group_id=NULL,binding_status='unbound',"
                "invitation_url=NULL,last_invitation_at_utc=NULL,activated_at_utc=NULL,aggregate_version=%s "
                "WHERE case_no=%s AND aggregate_version=%s",
                (candidate.resulting_version.value, command.case_no, candidate.expected_version.value),
            )
            if cursor.rowcount != 1:
                raise LineOrderGroupBindingConflict("LINE order-group binding is stale")
            cursor.execute(
                "UPDATE line_order_group_participants SET invitation_status='pending',"
                "joined_at_utc=NULL,left_at_utc=NULL WHERE case_no=%s",
                (command.case_no,),
            )
            self._append_event(cursor, command, candidate)

    def _locked_snapshot(self, cursor, case_no):
        cursor.execute(
            "INSERT IGNORE INTO line_order_group_bindings (case_no) "
            "SELECT case_no FROM orders WHERE case_no=%s",
            (case_no,),
        )
        cursor.execute(_GROUP_SELECT_SQL + " FOR UPDATE", (case_no,))
        row = optional_row(cursor.fetchone())
        if row is None:
            raise LookupError("line_order_group_not_found")
        return _group_snapshot(row)

    def delete_history(self, command: DeleteLineOrderGroupHistoryCommand) -> int:
        family = "line_order_group_history_delete/v1"
        case_no = command.case_no
        expected = command.expected_version.value
        actor = command.actor.actor_id
        digest = fingerprint_payload({"case_no": case_no, "version": expected, "actor": actor}).value
        key = f"{family}:{digest}"
        receipts = AdminCommandRepository(self._connection)
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_SELECT_SQL + " FOR UPDATE", (case_no,))
            row = optional_row(cursor.fetchone())
            if row is None:
                raise LineOrderGroupBindingNotFound(case_no)
            receipt = receipts.load_receipt(family, key)
            if receipt is not None:
                result = receipt["result_snapshot"]
                if isinstance(result, str):
                    result = json.loads(result)
                return int(result["deleted_events"])

            require_order_group_history_delete(_group_snapshot(row), command.expected_version)
            cursor.execute(_GROUP_EVENTS_COUNT_SQL, (case_no, case_no))
            deleted_events = int(cursor.fetchone()["total"])
            if not deleted_events:
                raise LineOrderGroupBindingConflict("LINE order-group history is already empty")
            cursor.execute(
                "INSERT INTO application_command_claims "
                "(idempotency_key,command_family,aggregate_identity,command_fingerprint,correlation_id) "
                "VALUES (%s,%s,%s,%s,%s)",
                (key, family, f"case:{case_no}", digest, command.correlation_id.value),
            )
            if os.getenv("DEPLOYMENT_PROFILE") == "nas":
                call_mutation(cursor, "lu_nas_delete_order_group_history_v1", case_no, expected, key)
            else:
                cursor.execute(
                    "SET @line_group_history_delete_key=%s,@line_group_history_delete_case=%s", (key, case_no),
                )
                try:
                    cursor.execute("DELETE FROM line_order_group_runtime_events WHERE case_no=%s", (case_no,))
                    cursor.execute("DELETE FROM line_order_group_binding_events WHERE case_no=%s", (case_no,))
                    cursor.execute("DELETE FROM line_order_group_participants WHERE case_no=%s", (case_no,))
                finally:
                    cursor.execute("SET @line_group_history_delete_key=NULL,@line_group_history_delete_case=NULL")
            cursor.execute(
                "UPDATE line_order_group_bindings SET aggregate_version=aggregate_version+1 "
                "WHERE case_no=%s AND group_id IS NULL AND aggregate_version=%s",
                (case_no, expected),
            )
            if cursor.rowcount != 1:
                raise LineOrderGroupBindingConflict("LINE order-group binding is stale")
            receipts.save_receipt(family, key, digest, digest, actor, "", {"deleted_events": deleted_events})
        return deleted_events

    def _existing_event(self, cursor, key):
        cursor.execute(_GROUP_EVENT_SELECT_SQL, (key,))
        return optional_row(cursor.fetchone())

    def _existing_result(self, row, command):
        before_group_id = row.get("before_group_id")
        before_snapshot = LineOrderGroupBindingSnapshot(
            str(row["case_no"]),
            LineGroupId(str(before_group_id)) if before_group_id else None,
            LineOrderGroupBindingStatus.UNBOUND
            if before_group_id is None
            else LineOrderGroupBindingStatus.BOUND,
            ExpectedVersion(int(row["expected_version"])),
        )
        candidate = build_order_group_binding_candidate(
            before_snapshot,
            group_id=command.group_id,
            expected_version=command.expected_version,
            actor=command.actor,
        )
        if str(row["binding_fingerprint"]) != candidate.fingerprint.value:
            raise RuntimeError("line_order_group_idempotency_conflict")
        if str(row["resulting_group_id"]) != command.group_id.value:
            raise RuntimeError("line_order_group_idempotency_conflict")
        return BindLineOrderGroupResult(LineOrderGroupCommandOutcome.EXISTING, candidate)

    def _append_event(self, cursor, command, candidate):
        if candidate.resulting_group_id is None:
            action = "released"
        else:
            action = "bound" if candidate.before_group_id is None else "replaced"
        cursor.execute(
            _GROUP_EVENT_INSERT_SQL,
            (
                command.case_no,
                action,
                candidate.before_group_id.value if candidate.before_group_id else None,
                candidate.resulting_group_id.value if candidate.resulting_group_id else None,
                candidate.expected_version.value,
                candidate.resulting_version.value,
                command.actor.actor_id,
                candidate.fingerprint.value,
                command.idempotency_key.value,
                command.correlation_id.value,
            ),
        )

    def sync_participants(self, audience: OrderLineAudience) -> None:
        targets = (
            LineOrderGroupMembershipTarget("customer", audience.customer_line_user_id),
            *(LineOrderGroupMembershipTarget("staff", user) for user in audience.staff_line_user_ids),
        )
        self.sync_membership_targets(audience.case_no, targets)

    def membership_targets(self, case_no: str) -> tuple[LineOrderGroupMembershipTarget, ...]:
        targets = {
            (str(person["role"]), str(person["line_user_id"]))
            for person in self._workspace_people((case_no,))
            if person["line_user_id"]
        }
        return tuple(LineOrderGroupMembershipTarget(role, LineUserId(user)) for role, user in sorted(targets))

    def sync_membership_targets(self, case_no, targets) -> None:
        with self._connection.cursor() as cursor:
            for target in targets:
                cursor.execute(
                    _GROUP_PARTICIPANT_UPSERT_SQL,
                    (case_no, target.role, target.line_user_id.value, target.line_user_id.value),
                )

    def _bound_at(self, cursor, binding) -> object:
        cursor.execute(
            "SELECT occurred_at_utc FROM line_order_group_binding_events "
            "WHERE case_no=%s AND resulting_group_id=%s AND resulting_version=%s "
            "ORDER BY id DESC LIMIT 1",
            (binding["case_no"], binding["group_id"], binding["aggregate_version"]),
        )
        row = cursor.fetchone()
        return _workspace_time(row["occurred_at_utc"]) if row else None

    def _membership_rows(self, cursor, case_no, *, lock=False):
        cursor.execute(
            "SELECT participant_type,line_user_id,invitation_status,joined_at_utc,left_at_utc "
            "FROM line_order_group_participants WHERE case_no=%s"
            + (" FOR UPDATE" if lock else ""),
            (case_no,),
        )
        return {
            (str(row["participant_type"]), str(row["line_user_id"])): row
            for row in cursor.fetchall()
        }

    def _refresh_locked_membership_status(self, cursor, binding) -> None:
        bound_at = self._bound_at(cursor, binding)
        people = self._workspace_people((str(binding["case_no"]),))
        participants = self._membership_rows(cursor, str(binding["case_no"]))
        membership = {}
        if bound_at is not None:
            cursor.execute(
                "SELECT line_user_id,event_type FROM line_order_group_runtime_events "
                "WHERE case_no=%s AND occurred_at_utc>=%s "
                "AND event_type IN ('member_joined','member_left') "
                "ORDER BY occurred_at_utc,id",
                (binding["case_no"], database_utc(bound_at)),
            )
            membership = {
                str(row["line_user_id"]): row["event_type"]
                for row in cursor.fetchall()
            }
        current_states = []
        for person in people:
            user = person["line_user_id"]
            state = _current_participant_status(participants.get((str(person["role"]), str(user))), bound_at)
            if state in {None, "pending", "sent"} and str(user) in membership:
                state = {"member_joined": "joined", "member_left": "left"}[membership[str(user)]]
            current_states.append(state or "pending")
        all_joined = bool(current_states) and all(status == "joined" for status in current_states)
        any_attention = any(status in {"left", "failed"} for status in current_states)
        invitation_sent = any(status == "sent" for status in current_states)
        cursor.execute(
            _GROUP_STATUS_FROM_MEMBERS_SQL,
            (all_joined, any_attention, invitation_sent, all_joined, binding["case_no"]),
        )

    def refresh_membership_status(self, case_no: str) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_SELECT_SQL + " FOR UPDATE", (case_no,))
            binding = optional_row(cursor.fetchone())
            if binding is not None and binding["group_id"] is not None:
                self._refresh_locked_membership_status(cursor, binding)

    def record_invitation_relay(self, relay, idempotency_key) -> bool:
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_RUNTIME_EVENT_BY_KEY_SQL, (idempotency_key.value,))
            existing = optional_row(cursor.fetchone())
            if existing is not None:
                if (
                    str(existing.get("invitation_fingerprint") or "")
                    != relay.invitation_fingerprint.value
                ):
                    raise RuntimeError("line_group_invitation_idempotency_conflict")
                return False
            cursor.execute(
                _GROUP_RUNTIME_EVENT_INSERT_SQL,
                (
                    relay.case_no,
                    "invitation_relayed",
                    None,
                    relay.invitation_fingerprint.value,
                    relay.actor.actor_id,
                    idempotency_key.value,
                    relay.correlation_id.value,
                ),
            )
            cursor.execute(
                "UPDATE line_order_group_bindings SET last_invitation_at_utc=UTC_TIMESTAMP(6) WHERE case_no=%s",
                (relay.case_no,),
            )
            self.refresh_membership_status(relay.case_no)
        return True

    def record_membership_event(
        self,
        *,
        group_id,
        line_user_id,
        event_type,
        idempotency_key,
        occurred_at,
        expected_version=None,
        only_if_changed=False,
        known_only=False,
        require_joined=False,
    ) -> bool:
        if event_type not in {"member_joined", "member_left"}:
            raise ValueError("LINE group membership event type is invalid")
        with self._connection.cursor() as cursor:
            cursor.execute(_GROUP_SELECT_BY_GROUP_SQL + " FOR UPDATE", (group_id,))
            binding = optional_row(cursor.fetchone())
            if binding is None:
                return False
            if expected_version is not None and int(binding["aggregate_version"]) != expected_version.value:
                return False
            # A webhook received late must never establish membership in a newer binding.
            bound_at = self._bound_at(cursor, binding)
            if bound_at is None or aware_utc(occurred_at) < bound_at:
                return False
            cursor.execute(_GROUP_RUNTIME_EVENT_BY_KEY_SQL, (idempotency_key.value,))
            if cursor.fetchone():
                return False
            case_no = str(binding["case_no"])
            rows = self._membership_rows(cursor, case_no, lock=True)
            participant_rows = [row for (_, user), row in rows.items() if user == line_user_id.value]
            targets = self.membership_targets(case_no)
            current_targets = tuple(target for target in targets if target.line_user_id == line_user_id)
            current_roles = {target.role for target in current_targets}
            if known_only and not current_roles:
                return False
            matched = [row for row in participant_rows if row["participant_type"] in current_roles]
            # Current canonical assignees can change after a group is bound.
            # Absence of a participant projection is not absence of a valid
            # current participant; never use a historical row as authority.
            missing_targets = tuple(
                target for target in current_targets
                if (target.role, target.line_user_id.value) not in rows
            )
            cursor.execute(
                "SELECT event_type,occurred_at_utc FROM line_order_group_runtime_events "
                "WHERE case_no=%s AND line_user_id=%s AND occurred_at_utc>=%s "
                "AND event_type IN ('member_joined','member_left') "
                "ORDER BY occurred_at_utc DESC,id DESC LIMIT 1",
                (case_no, line_user_id.value, database_utc(bound_at)),
            )
            latest = cursor.fetchone()
            statuses = [_current_participant_status(row, bound_at) for row in matched]
            if latest is not None:
                statuses = [
                    {"member_joined": "joined", "member_left": "left"}[latest["event_type"]]
                    if status in {None, "pending", "sent"} else status
                    for status in statuses
                ]
            if require_joined and "joined" not in statuses:
                return False
            participant_status = "joined" if event_type == "member_joined" else "left"
            # Don't let an older observation undo the latest accepted transition.
            dates = [
                aware_utc(row[key]) for row in matched for key in ("joined_at_utc", "left_at_utc")
                if row[key] is not None
            ]
            if latest is not None:
                dates.append(aware_utc(latest["occurred_at_utc"]))
            observed_at = aware_utc(occurred_at)
            if dates and observed_at < max(dates):
                return False
            if missing_targets:
                # Only a current, known LINE identity that passed the time
                # and binding guards may initialize a missing projection.
                self.sync_membership_targets(case_no, missing_targets)
            same_state = only_if_changed and not missing_targets and statuses and all(status == participant_status for status in statuses)
            if same_state:
                # The append-only runtime events retain transition times. The
                # projection's joined/left timestamp is the latest trustworthy
                # evidence for that state, including a later ordinary message.
                # Otherwise an older, delayed absence could undo that evidence
                # merely because no additional joined transition was recorded.
                if not dates or observed_at > max(dates):
                    for role in sorted(current_roles):
                        cursor.execute(
                            _GROUP_PARTICIPANT_MEMBERSHIP_SQL,
                            (participant_status, participant_status, database_utc(occurred_at),
                             participant_status, database_utc(occurred_at), case_no, line_user_id.value, role),
                        )
                return False
            cursor.execute(
                _GROUP_MEMBERSHIP_EVENT_INSERT_SQL,
                (
                    case_no,
                    event_type,
                    line_user_id.value,
                    None,
                    f"line-member:{fingerprint_payload({'line_user_id': line_user_id.value}).value}",
                    idempotency_key.value,
                    idempotency_key.value,
                    database_utc(occurred_at),
                ),
            )
            for role in sorted(current_roles):
                cursor.execute(
                    _GROUP_PARTICIPANT_MEMBERSHIP_SQL,
                    (
                        participant_status,
                        participant_status,
                        database_utc(occurred_at),
                        participant_status,
                        database_utc(occurred_at),
                        case_no,
                        line_user_id.value,
                        role,
                    ),
                )
            if current_roles:
                self._refresh_locked_membership_status(cursor, binding)
        return True


def _media_metadata(row):
    return LineMediaMetadata(
        provider_media_id=str(row["provider_media_id"]),
        source=source_identity(
            str(row["source_type"]),
            str(row["source_identity"]),
            _optional_text(row.get("source_user_id")),
        ),
        content_type=str(row["content_type"]),
        size_bytes=int(row["size_bytes"]),
        content_sha256=str(row["content_sha256"]),
        received_at=aware_utc(row["received_at_utc"]),
        category=LineMediaCategory(str(row["media_category"])),
        owner_type=_optional_text(row.get("owner_type")),
        owner_reference=_optional_text(row.get("owner_reference")),
    )


def _group_snapshot(row):
    group_id = row.get("group_id")
    return LineOrderGroupBindingSnapshot(
        str(row["case_no"]),
        LineGroupId(str(group_id)) if group_id is not None else None,
        LineOrderGroupBindingStatus(str(row["binding_status"])),
        ExpectedVersion(int(row["aggregate_version"])),
    )


def _group_event_record(row):
    return LineOrderGroupEventRecord(
        int(row["event_id"]),
        str(row["case_no"]),
        str(row["event_type"]),
        str(row["actor_id"]),
        aware_utc(row["occurred_at_utc"]),
        _optional_text(row.get("invitation_fingerprint")),
    )


def _optional_text(value):
    return None if value is None else str(value)


def _workspace_time(value):
    return aware_utc(value) if value is not None else None


def _current_participant_status(row, bound_at):
    if row is None:
        return None
    status = str(row["invitation_status"])
    if status in {"joined", "left"}:
        timestamp = row["joined_at_utc" if status == "joined" else "left_at_utc"]
        if timestamp is None or bound_at is not None and aware_utc(timestamp) < bound_at:
            # Old projection may predate a historical rebind; never read it
            # as evidence for the new group.
            return None
    return status


def _workspace_event(row, people) -> LineOrderGroupWorkspaceEvent:
    matches = [person for person in people if person["line_user_id"] is not None
               and str(person["case_no"]) == str(row["case_no"])
               and person["line_user_id"] == row["line_user_id"]]
    person = matches[0] if len(matches) == 1 else None
    return LineOrderGroupWorkspaceEvent(
        str(row["event_key"]), str(row["case_no"]), str(row["event_type"]),
        aware_utc(row["occurred_at_utc"]), person["role"] if person else None, person["name"] if person else None,
        person.get("staff_union_no") if person else None,
    )


def _workspace_event_sql(slots):
    return (
        "SELECT CONCAT('binding:',id) AS event_key,case_no,action AS event_type,"
        "occurred_at_utc,NULL AS line_user_id FROM line_order_group_binding_events "
        f"WHERE case_no IN ({slots}) UNION ALL "
        "SELECT CONCAT('runtime:',id) AS event_key,case_no,event_type,occurred_at_utc,"
        f"line_user_id FROM line_order_group_runtime_events WHERE case_no IN ({slots})"
    )


_WORKSPACE_BIND_JOIN = (
    " LEFT JOIN line_order_group_binding_events latest_binding ON latest_binding.id=("
    "SELECT b.id FROM line_order_group_binding_events b WHERE b.case_no=g.case_no "
    "AND b.resulting_version=g.aggregate_version AND b.resulting_group_id=g.group_id "
    "ORDER BY b.id DESC LIMIT 1) "
)
_WORKSPACE_VISIBLE_SQL = (
    "(g.group_id IS NOT NULL OR EXISTS (SELECT 1 FROM line_order_group_binding_events history "
    "WHERE history.case_no=g.case_no) OR EXISTS (SELECT 1 FROM line_order_group_runtime_events history "
    "WHERE history.case_no=g.case_no))"
)
_WORKSPACE_RECORD_SQL = (
    "SELECT g.case_no,g.binding_status,c.name AS customer_name,"
    "latest_binding.occurred_at_utc AS bound_at_utc,g.last_invitation_at_utc,"
    "g.aggregate_version,g.group_id IS NOT NULL AS group_bound "
    "FROM line_order_group_bindings g LEFT JOIN orders o ON o.case_no=g.case_no "
    "LEFT JOIN clients c ON c.id=o.client_id " + _WORKSPACE_BIND_JOIN
)


_MEDIA_COLUMNS = (
    "provider_media_id,source_type,source_identity,source_user_id,content_type,"
    "size_bytes,content_sha256,received_at_utc,media_category,owner_type,"
    "owner_reference,object_reference"
)
_MEDIA_SELECT_SQL = (
    f"SELECT {_MEDIA_COLUMNS} FROM line_media_records WHERE provider_media_id=%s"
)
_MEDIA_SELECT_BY_KEY_SQL = (
    f"SELECT {_MEDIA_COLUMNS} FROM line_media_records WHERE idempotency_key=%s"
)
_MEDIA_INSERT_SQL = (
    "INSERT INTO line_media_records (provider_media_id,source_type,source_identity,"
    "source_user_id,content_type,size_bytes,content_sha256,received_at_utc,"
    "media_category,owner_type,owner_reference,object_reference,idempotency_key) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_GROUP_SELECT_SQL = (
    "SELECT case_no,group_id,binding_status,aggregate_version "
    "FROM line_order_group_bindings WHERE case_no=%s"
)
_GROUP_SELECT_BY_GROUP_SQL = (
    "SELECT case_no,group_id,binding_status,aggregate_version "
    "FROM line_order_group_bindings WHERE group_id=%s"
)
_GROUP_UPDATE_SQL = (
    "UPDATE line_order_group_bindings SET group_id=%s,binding_status='bound',"
    "invitation_url=NULL,last_invitation_at_utc=NULL,activated_at_utc=NULL,"
    "aggregate_version=%s WHERE case_no=%s AND aggregate_version=%s"
)
_GROUP_EVENT_SELECT_SQL = (
    "SELECT case_no,before_group_id,resulting_group_id,expected_version,"
    "binding_fingerprint FROM line_order_group_binding_events "
    "WHERE idempotency_key=%s"
)
_GROUP_EVENT_INSERT_SQL = (
    "INSERT INTO line_order_group_binding_events (case_no,action,before_group_id,"
    "resulting_group_id,expected_version,resulting_version,actor_id,"
    "binding_fingerprint,idempotency_key,correlation_id) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
_GROUP_PARTICIPANT_UPSERT_SQL = (
    "INSERT INTO line_order_group_participants "
    "(case_no,participant_type,line_user_id,invitation_status) "
    "VALUES (%s,%s,%s,'pending') ON DUPLICATE KEY UPDATE "
    "invitation_status=IF(line_user_id=%s,invitation_status,'pending'),"
    "line_user_id=VALUES(line_user_id)"
)
_GROUP_RUNTIME_EVENT_BY_KEY_SQL = (
    "SELECT invitation_fingerprint FROM line_order_group_runtime_events "
    "WHERE idempotency_key=%s"
)
_GROUP_RUNTIME_EVENT_INSERT_SQL = (
    "INSERT INTO line_order_group_runtime_events "
    "(case_no,event_type,line_user_id,invitation_fingerprint,actor_id,"
    "idempotency_key,correlation_id) VALUES (%s,%s,%s,%s,%s,%s,%s)"
)
_GROUP_MEMBERSHIP_EVENT_INSERT_SQL = (
    "INSERT INTO line_order_group_runtime_events "
    "(case_no,event_type,line_user_id,invitation_fingerprint,actor_id,"
    "idempotency_key,correlation_id,occurred_at_utc) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
)
_GROUP_PARTICIPANT_MEMBERSHIP_SQL = (
    "UPDATE line_order_group_participants SET invitation_status=%s,"
    "joined_at_utc=IF(%s='joined',%s,joined_at_utc),"
    "left_at_utc=IF(%s='left',%s,left_at_utc) "
    "WHERE case_no=%s AND line_user_id=%s AND participant_type=%s"
)
_GROUP_STATUS_FROM_MEMBERS_SQL = (
    "UPDATE line_order_group_bindings SET binding_status=CASE "
    "WHEN %s THEN 'active' WHEN %s THEN 'attention' "
    "WHEN %s OR last_invitation_at_utc IS NOT NULL THEN 'inviting' ELSE 'bound' END,"
    "activated_at_utc=CASE WHEN %s THEN COALESCE(activated_at_utc,UTC_TIMESTAMP(6)) "
    "ELSE activated_at_utc END WHERE case_no=%s AND group_id IS NOT NULL"
)
_GROUP_EVENTS_SQL = (
    "SELECT event_id,case_no,event_type,actor_id,occurred_at_utc,"
    "invitation_fingerprint FROM (SELECT id AS event_id,case_no,action AS "
    "event_type,actor_id,occurred_at_utc,NULL AS invitation_fingerprint FROM "
    "line_order_group_binding_events WHERE case_no=%s UNION ALL SELECT id AS "
    "event_id,case_no,event_type,actor_id,occurred_at_utc,invitation_fingerprint "
    "FROM line_order_group_runtime_events WHERE case_no=%s) events "
    "ORDER BY occurred_at_utc DESC,event_id DESC LIMIT %s"
)
_GROUP_EVENTS_NUMBERED_SQL = _GROUP_EVENTS_SQL + " OFFSET %s"
_GROUP_EVENTS_COUNT_SQL = (
    "SELECT COUNT(*) AS total FROM (SELECT id FROM "
    "line_order_group_binding_events WHERE case_no=%s UNION ALL SELECT id FROM "
    "line_order_group_runtime_events WHERE case_no=%s) events"
)


__all__ = [
    "MySqlLineMediaMetadataRepository",
    "MySqlLineOrderGroupBindingRepository",
]
