"""
File: customer_service_repository.py
Description: 保存客服需求，並僅依 canonical LINE binding 查詢客戶與月嫂身分投影。
"""

from __future__ import annotations

from infrastructure.mysql.effective_case_service_rate import BIRTH_COUNT_JOINS, BIRTH_COUNT_SQL
from infrastructure.mysql.line_order_group_adapters import CURRENT_ACCEPTED_MATCHING_PLAN_PREDICATE
from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans

from typing import Any
from datetime import datetime, timezone

from domains.customer_service.ticket import (
    CustomerServiceCategory,
    CustomerServiceStatus,
    CustomerServiceTicket,
    CustomerServiceTicketNotFoundError,
    CustomerServiceTransitionError,
    CustomerServiceVersionConflictError,
)
from subsystems.customer_service.contracts import (
    CreateCustomerServiceMessage,
    CustomerServiceListQuery,
    CustomerServiceReminder,
    CustomerServiceReminderPage,
    CustomerServiceReminderQuery,
    CustomerServiceReminderSource,
    CustomerServiceReminderSummary,
)


class MySqlCustomerServiceRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def create_or_append(
        self,
        command: CreateCustomerServiceMessage,
    ) -> CustomerServiceTicket:
        existing_event = self._ticket_for_event(command.event_key)
        if existing_event is not None:
            return existing_event
        ticket = self._active_ticket(command.line_user_id, command.category)
        if ticket is None:
            ticket = self._create_ticket(command)
        self._append_event(ticket.ticket_id, command)
        return self.get(ticket.ticket_id)

    def get_by_event_key(self, event_key: str) -> CustomerServiceTicket | None:
        return self._ticket_for_event(event_key)

    def active_matching_assistance(self, line_user_id: str) -> CustomerServiceTicket | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT t.* FROM customer_service_tickets t WHERE t.line_user_id=%s "
                "AND t.status IN ('waiting','handling') AND EXISTS "
                "(SELECT 1 FROM customer_service_ticket_events e WHERE e.ticket_id=t.id "
                "AND (e.event_key LIKE 'matching-assistance:%%' OR e.event_key LIKE 'deposit-assistance:%%' OR e.event_key LIKE 'payment-assistance:%%')) "
                "ORDER BY t.id DESC LIMIT 1 FOR UPDATE",
                (line_user_id,),
            )
            row = cursor.fetchone()
        return _ticket(row) if row else None

    def event_message(self, event_key: str) -> str | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT message_text FROM customer_service_ticket_events WHERE event_key=%s",
                (event_key,),
            )
            row = cursor.fetchone()
        return str(row["message_text"]) if row else None

    def create_or_append_escalation_ticket(self, command: Any) -> CustomerServiceTicket:
        """Resolve an already-created canonical ticket event without guessing LINE identity.

        M4 receives only an opaque source event identity.  A missing event is therefore
        fail-closed; ticket creation remains owned by the LINE Customer Service flow.
        """

        event_identity = getattr(command, "source_event_identity", None)
        if not isinstance(event_identity, str) or not event_identity.strip():
            raise CustomerServiceTicketNotFoundError("客服 escalation 缺少 canonical ticket event")
        ticket = self.get_by_event_key(event_identity)
        if ticket is None:
            raise CustomerServiceTicketNotFoundError(
                "找不到 escalation source 對應的既有客服需求"
            )
        return ticket

    def start_handling_for_escalation(
        self, ticket_id: int, expected_version: int, actor_id: str
    ) -> CustomerServiceTicket:
        admin_id = _admin_user_id(actor_id)
        with self._connection.cursor() as cursor:
            # Resolved tickets never reopen; only waiting/handling can transition to handling.
            cursor.execute(
                "UPDATE customer_service_tickets SET status='handling',"
                "assigned_to_admin_user_id=COALESCE(%s,assigned_to_admin_user_id),"
                "version=version+1 WHERE id=%s AND version=%s AND status IN ('waiting','handling')",
                (admin_id, ticket_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise CustomerServiceVersionConflictError("客服需求已更新或不在可接手狀態")
            cursor.execute(
                _EVENT_INSERT_SQL,
                (
                    ticket_id,
                    f"human-escalation:handling:{ticket_id}:{expected_version}",
                    "status_changed",
                    "human_escalation_handling_started",
                    actor_id,
                ),
            )
        return self.get(ticket_id)

    def resolve_for_escalation(
        self,
        ticket_id: int,
        expected_version: int,
        actor_id: str,
        resolution_code: str,
    ) -> CustomerServiceTicket:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE customer_service_tickets SET status='resolved',"
                "resolved_at_utc=UTC_TIMESTAMP(),version=version+1 "
                "WHERE id=%s AND version=%s AND status='handling'",
                (ticket_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise CustomerServiceVersionConflictError("客服需求已更新或不在處理狀態")
            cursor.execute(
                _EVENT_INSERT_SQL,
                (
                    ticket_id,
                    f"human-escalation:resolve:{ticket_id}:{expected_version}",
                    "status_changed",
                    resolution_code,
                    actor_id,
                ),
            )
        return self.get(ticket_id)

    def resolve_for_requester_resume(
        self,
        ticket_id: int,
        expected_version: int,
        actor_id: str,
        resolution_code: str,
    ) -> CustomerServiceTicket:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE customer_service_tickets SET status='resolved',"
                "resolved_at_utc=UTC_TIMESTAMP(),version=version+1 "
                "WHERE id=%s AND version=%s AND status IN ('waiting','handling')",
                (ticket_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise CustomerServiceVersionConflictError(
                    "客服需求已更新或不在可由申請人恢復 AI 的狀態"
                )
            cursor.execute(
                _EVENT_INSERT_SQL,
                (
                    ticket_id,
                    f"human-escalation:requester-resume:{ticket_id}:{expected_version}",
                    "status_changed",
                    resolution_code,
                    actor_id,
                ),
            )
        return self.get(ticket_id)

    def get(self, ticket_id: int, *, lock: bool = False) -> CustomerServiceTicket:
        suffix = " FOR UPDATE" if lock else ""
        with self._connection.cursor() as cursor:
            cursor.execute(_TICKET_SELECT + " WHERE t.id=%s" + suffix, (ticket_id,))
            row = cursor.fetchone()
        if not row:
            raise CustomerServiceTicketNotFoundError(f"找不到客服需求 #{ticket_id}")
        return _ticket(row)

    def detail(self, ticket_id: int) -> dict[str, Any]:
        ticket = self.get(ticket_id)
        with self._connection.cursor() as cursor:
            cursor.execute(_EVENT_LIST_SQL, (ticket_id,))
            events = list(cursor.fetchall() or ())
        return {"ticket": _ticket_view(ticket), "events": events}

    def summary(self) -> dict[str, int]:
        with self._connection.cursor() as cursor:
            cursor.execute(_SUMMARY_SQL)
            row = cursor.fetchone() or {}
        return {key: int(row.get(key) or 0) for key in ("waiting", "handling", "resolved_today")}

    def list(self, query: CustomerServiceListQuery) -> dict[str, Any]:
        clauses, parameters = _list_filters(query)
        offset = (query.page - 1) * query.page_size
        where = " AND ".join(clauses)
        with self._connection.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) AS total "
                f"FROM customer_service_tickets t WHERE {where}",
                parameters,
            )
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                _TICKET_SELECT
                + f" WHERE {where} ORDER BY t.updated_at_utc DESC,t.id DESC "
                "LIMIT %s OFFSET %s",
                (*parameters, query.page_size, offset),
            )
            items = [_ticket_view(_ticket(row)) for row in cursor.fetchall() or ()]
        return {"items": items, "total": total, "page": query.page, "page_size": query.page_size}

    def list_reminders(self, query: CustomerServiceReminderQuery) -> CustomerServiceReminderPage:
        clauses = ["t.status IN ('waiting','handling')"]
        params: list[Any] = []
        if query.status != "open":
            clauses.append("t.status=%s")
            params.append(query.status)
        if query.source is not None:
            recognized = f"EXISTS (SELECT 1 FROM customer_service_ticket_events e WHERE e.ticket_id=t.id AND ({_REMINDER_SOURCE_CASE}) IS NOT NULL)"
            if query.source is CustomerServiceReminderSource.UNKNOWN:
                clauses.append(f"NOT {recognized}")
            else:
                clauses.append(f"EXISTS (SELECT 1 FROM customer_service_ticket_events e WHERE e.ticket_id=t.id AND ({_REMINDER_SOURCE_CASE})=%s)")
                params.append(query.source.value)
        if query.search and query.search.strip():
            clauses.append("(t.case_no LIKE %s OR CAST(t.id AS CHAR) LIKE %s OR c.name LIKE %s)")
            pattern = f"%{query.search.strip().removeprefix('#')}%"
            params.extend((pattern, pattern, pattern))
        where = " AND ".join(clauses)
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT SUM(status='waiting') AS waiting,SUM(status='handling') AS handling "
                "FROM customer_service_tickets WHERE status IN ('waiting','handling')"
            )
            summary = cursor.fetchone() or {}
            cursor.execute(f"SELECT COUNT(*) AS total FROM customer_service_tickets t LEFT JOIN clients c ON c.id=t.client_id WHERE {where}", tuple(params))
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                "SELECT t.id,c.name AS client_name,t.case_no,t.status,t.version,t.line_user_id,t.created_at_utc AS requested_at,"
                "a.display_name AS assigned_admin_name,t.updated_at_utc AS updated_at,"
                "EXISTS (SELECT 1 FROM customer_service_escalations x WHERE x.ticket_id=t.id "
                "AND x.workflow_status<>'resolved' AND x.urgency='high') AS is_priority "
                "FROM customer_service_tickets t LEFT JOIN clients c ON c.id=t.client_id "
                "LEFT JOIN admin_users a ON a.id=t.assigned_to_admin_user_id "
                f"WHERE {where} ORDER BY is_priority DESC,t.updated_at_utc DESC,t.id DESC LIMIT %s OFFSET %s",
                (*params, query.page_size, (query.page - 1) * query.page_size),
            )
            rows = list(cursor.fetchall() or ())
            source_rows: list[dict[str, Any]] = []
            if rows:
                placeholders = ",".join("%s" for _ in rows)
                cursor.execute(
                    f"SELECT e.ticket_id,e.id,e.event_key,e.event_type,e.message_text,({_REMINDER_SOURCE_CASE}) AS source,"
                    "(SELECT x.trigger_code FROM customer_service_escalations x "
                    "WHERE x.ticket_id=e.ticket_id AND x.source_event_identity=e.event_key "
                    "ORDER BY x.id DESC LIMIT 1) AS trigger_code "
                    f"FROM customer_service_ticket_events e WHERE e.ticket_id IN ({placeholders}) ORDER BY e.id DESC",
                    tuple(int(row["id"]) for row in rows),
                )
                source_rows = list(cursor.fetchall() or ())
        messages_by_ticket: dict[int, list[str]] = {}
        sources_by_ticket: dict[int, list[tuple[CustomerServiceReminderSource, str | None]]] = {}
        for row in source_rows:
            if row.get("event_type") == "customer_message" and str(row.get("event_key", "")).startswith("line-service-help:active-hold:"):
                text = row.get("message_text")
                messages = messages_by_ticket.setdefault(int(row["ticket_id"]), [])
                if isinstance(text, str) and text.strip() and len(messages) < 10:
                    messages.append(text.strip())
            if row["source"] is not None:
                source = CustomerServiceReminderSource(row["source"])
                items = sources_by_ticket.setdefault(int(row["ticket_id"]), [])
                if not any(item[0] is source for item in items):
                    items.append((source, row.get("trigger_code")))
        items = []
        for row in rows:
            sources = sources_by_ticket.get(int(row["id"]), [(CustomerServiceReminderSource.UNKNOWN, None)])
            source, trigger = sources[0]
            reason = _REMINDER_REASONS[source]
            if source is CustomerServiceReminderSource.HANDOFF and trigger == "explicit_wrong_answer":
                reason = "explicit_wrong_answer"
            updated_at = row.get("updated_at")
            if isinstance(updated_at, datetime) and updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            requested_at = row.get("requested_at")
            if isinstance(requested_at, datetime) and requested_at.tzinfo is None:
                requested_at = requested_at.replace(tzinfo=timezone.utc)
            items.append(CustomerServiceReminder(
                ticket_id=int(row["id"]), client_name=row.get("client_name"), case_no=row.get("case_no"),
                status=row["status"], assigned_admin_name=row.get("assigned_admin_name"),
                source=source, sources=tuple(item[0] for item in sources), reason=reason,
                is_priority=bool(row["is_priority"]), updated_at=updated_at,
                version=int(row["version"]), line_user_id=row.get("line_user_id"),
                messages=tuple(messages_by_ticket.get(int(row["id"]), ())),
                requested_at=requested_at,
            ))
        return CustomerServiceReminderPage(
            items=tuple(items), total=total, page=query.page, page_size=query.page_size,
            summary=CustomerServiceReminderSummary(int(summary.get("waiting") or 0), int(summary.get("handling") or 0)),
        )

    def update(self, ticket_id, current_version, status, note, admin_user_id) -> CustomerServiceTicket:
        resolved = "UTC_TIMESTAMP()" if status is CustomerServiceStatus.RESOLVED else "NULL"
        sql = _UPDATE_TICKET_SQL.format(resolved_at=resolved)
        with self._connection.cursor() as cursor:
            cursor.execute(sql, (status.value, note, admin_user_id, ticket_id, current_version))
            if cursor.rowcount != 1:
                raise CustomerServiceVersionConflictError("客服需求已更新，請重新載入")
        return self.get(ticket_id)

    def append_agent_reply(self, ticket_id, event_key, reply_text, actor_id) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_EVENT_INSERT_SQL, (ticket_id, event_key, "agent_reply", reply_text, actor_id))

    def append_management_event(self, ticket_id, event_key, event_type, text, actor_id) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_EVENT_INSERT_SQL, (ticket_id, event_key, event_type, text, actor_id))

    def latest_client_case(self, line_user_id: str) -> dict[str, Any] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_LATEST_CLIENT_CASE_SQL, (line_user_id,))
            return cursor.fetchone()

    def staff_subject(self, line_user_id: str) -> dict[str, Any] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_STAFF_SUBJECT_SQL, (line_user_id,))
            return cursor.fetchone()

    def staff_preview_context(self, staff_id: int) -> dict[str, Any] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_STAFF_PREVIEW_CONTEXT_SQL, (staff_id,))
            row = cursor.fetchone()
        if not row:
            return None
        return {
            "staff_id": int(row["staff_id"]),
            "union_no": row.get("union_no"),
            "staff_name": str(row.get("staff_name") or ""),
            "status": row.get("status"),
            "has_line_user_id": bool(row.get("has_line_user_id")),
            "binding_resolved": bool(row.get("binding_resolved")),
        }

    def staff_orders(self, staff_id: int, keyword: str, closure_filter: str = "all") -> list[dict[str, Any]]:
        pattern = f"%{keyword}%"
        if closure_filter == "all":
            status_clause = ""
        elif closure_filter == "open":
            status_clause = " AND (o.status IS NULL OR o.status IN " + _OPEN_ORDER_STATUSES_SQL + ")"
        elif closure_filter == "closed":
            status_clause = " AND o.status IN " + _CLOSED_ORDER_STATUSES_SQL
        else:
            raise ValueError(f"unsupported closure_filter: {closure_filter}")
        order_by_clause = _OPEN_STAFF_ORDER_SORT_SQL if closure_filter == "open" else _DEFAULT_STAFF_ORDER_SORT_SQL
        sql = _STAFF_ORDER_SQL.format(status_clause=status_clause, order_by_clause=order_by_clause)
        with self._connection.cursor() as cursor:
            cursor.execute(sql, (staff_id, staff_id, pattern, pattern))
            rows = [dict(row) for row in cursor.fetchall() or ()]
            # The list is bounded to 20 visible cases. Only fetch the bound
            # pricing event for rows that actually have an override pointer.
            # Reuse the canonical snapshot loader so we never guess from the
            # scalar first-plan hours or expose private pricing terms.
            for row in rows:
                plans = load_case_ordered_service_plans(cursor, row)
                row.pop("pricing_override_event_id", None)
                if len(plans) > 1:
                    row["service_plan_segments"] = [
                        {"service_days": plan.service_days, "daily_hours": plan.daily_hours}
                        for plan in plans
                    ]
                    row["total_service_hours"] = sum(
                        plan.service_days * plan.daily_hours for plan in plans
                    )
            return rows

    def _ticket_for_event(self, event_key: str) -> CustomerServiceTicket | None:
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT ticket_id FROM customer_service_ticket_events WHERE event_key=%s", (event_key,))
            row = cursor.fetchone()
        return self.get(int(row["ticket_id"])) if row else None

    def _active_ticket(self, line_user_id, category) -> CustomerServiceTicket | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_ACTIVE_TICKET_SQL, (line_user_id, category.value))
            row = cursor.fetchone()
        return _ticket(row) if row else None

    def _latest_ticket(self, line_user_id, category) -> CustomerServiceTicket | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_LATEST_TICKET_SQL, (line_user_id, category.value))
            row = cursor.fetchone()
        return _ticket(row) if row else None

    def _create_ticket(self, command) -> CustomerServiceTicket:
        context = self.latest_client_case(command.line_user_id) or {}
        client_id = command.client_id if command.client_id is not None else context.get("client_id")
        case_no = command.case_no if command.case_no is not None else context.get("case_no")
        with self._connection.cursor() as cursor:
            cursor.execute(_TICKET_INSERT_SQL, (command.line_user_id, client_id, case_no, command.category.value))
            ticket_id = int(cursor.lastrowid)
        return self.get(ticket_id)

    def _append_event(self, ticket_id, command) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE customer_service_tickets SET version=version+1 "
                "WHERE id=%s AND status IN ('waiting','handling')",
                (ticket_id,),
            )
            if cursor.rowcount != 1:
                raise CustomerServiceTransitionError(
                    "cannot append event to resolved or missing customer-service ticket"
                )
            cursor.execute(_EVENT_INSERT_SQL, (ticket_id, command.event_key, "customer_message", command.message, f"line:{command.line_user_id}"))


def _ticket(row: dict[str, Any]) -> CustomerServiceTicket:
    return CustomerServiceTicket(
        ticket_id=int(row["id"]),
        line_user_id=row["line_user_id"],
        category=CustomerServiceCategory(row["category"]),
        status=CustomerServiceStatus(row["status"]),
        version=int(row["version"]),
        client_id=row.get("client_id"),
        case_no=row.get("case_no"),
        client_name=row.get("client_name"),
        client_phone=row.get("client_phone"),
        assigned_admin_user_id=row.get("assigned_to_admin_user_id"),
        internal_note=row.get("internal_note"),
        created_at=row.get("created_at_utc"),
        updated_at=row.get("updated_at_utc"),
    )


def _ticket_view(ticket: CustomerServiceTicket) -> dict[str, Any]:
    return {
        "ticket_id": ticket.ticket_id, "line_user_id": _canonical_line_user_id(ticket.line_user_id),
        "category": ticket.category.value, "status": ticket.status.value, "version": ticket.version,
        "client_id": ticket.client_id, "case_no": ticket.case_no,
        "client_name": ticket.client_name, "client_phone": ticket.client_phone,
        "assigned_admin_user_id": ticket.assigned_admin_user_id, "internal_note": ticket.internal_note,
        "created_at": ticket.created_at, "updated_at": ticket.updated_at,
    }


def _canonical_line_user_id(value: str) -> str:
    return value

def _admin_user_id(actor_id: str) -> int | None:
    if not isinstance(actor_id, str) or not actor_id.startswith("admin:"):
        return None
    raw = actor_id.removeprefix("admin:")
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def _list_filters(
    query: CustomerServiceListQuery,
) -> tuple[list[str], tuple[Any, ...]]:
    clauses: list[str] = ["1=1"]
    parameters: list[Any] = []
    if query.status is not None:
        clauses.append("t.status=%s")
        parameters.append(query.status.value)
    if query.category is not None:
        clauses.append("t.category=%s")
        parameters.append(query.category.value)
    if query.search:
        clauses.append("(t.case_no LIKE %s OR CAST(t.id AS CHAR) LIKE %s OR c.name LIKE %s)")
        pattern = f"%{query.search.strip()}%"
        parameters.extend((pattern, pattern))
    return clauses, tuple(parameters)


# Only canonical event namespaces and linked escalation facts classify a source.
# Message text, ticket category and continuation/agent events are never source evidence.
_REMINDER_SOURCE_CASE = """CASE
WHEN e.event_type<>'customer_message' THEN NULL
WHEN SUBSTR(e.event_key,1,LENGTH('line-complaint:'))='line-complaint:' THEN 'complaint'
WHEN SUBSTR(e.event_key,1,LENGTH('line-feedback-ticket:'))='line-feedback-ticket:' THEN 'feedback'
WHEN SUBSTR(e.event_key,1,LENGTH('line-order-change:'))='line-order-change:'
    OR SUBSTR(e.event_key,1,LENGTH('line-service-help:order-update:'))='line-service-help:order-update:' THEN 'order'
WHEN SUBSTR(e.event_key,1,LENGTH('binding-failure:'))='binding-failure:' THEN 'binding'
WHEN EXISTS (SELECT 1 FROM customer_service_escalations sx WHERE sx.ticket_id=e.ticket_id
    AND sx.source_event_identity=e.event_key AND sx.trigger_code IN ('explicit_human_request','explicit_wrong_answer')) THEN 'handoff'
WHEN SUBSTR(e.event_key,1,LENGTH('line-service-help:profile_update:'))='line-service-help:profile_update:'
    OR SUBSTR(e.event_key,1,LENGTH('start-day-response:'))='start-day-response:'
    OR SUBSTR(e.event_key,1,LENGTH('group-helper-assistance:'))='group-helper-assistance:'
    OR SUBSTR(e.event_key,1,LENGTH('line-service-help:contact_union:'))='line-service-help:contact_union:'
    OR SUBSTR(e.event_key,1,LENGTH('line-service-help:other:'))='line-service-help:other:' THEN 'service'
ELSE NULL END"""
_REMINDER_REASONS = {
    CustomerServiceReminderSource.HANDOFF: "explicit_human_request",
    CustomerServiceReminderSource.COMPLAINT: "complaint",
    CustomerServiceReminderSource.FEEDBACK: "unresolved_feedback",
    CustomerServiceReminderSource.ORDER: "order_change_requested",
    CustomerServiceReminderSource.SERVICE: "service_referral",
    CustomerServiceReminderSource.BINDING: "binding_failure",
    CustomerServiceReminderSource.UNKNOWN: "unknown",
}

_TICKET_SELECT = "SELECT t.*,c.name AS client_name,c.phone AS client_phone FROM customer_service_tickets t LEFT JOIN clients c ON c.id=t.client_id"
_ACTIVE_TICKET_SQL = _TICKET_SELECT + " WHERE t.line_user_id=%s AND t.category=%s AND t.status IN ('waiting','handling') FOR UPDATE"
_LATEST_TICKET_SQL = _TICKET_SELECT + " WHERE t.line_user_id=%s AND t.category=%s ORDER BY t.id DESC LIMIT 1 FOR UPDATE"
_TICKET_INSERT_SQL = "INSERT INTO customer_service_tickets (line_user_id,client_id,case_no,category) VALUES (%s,%s,%s,%s)"
_EVENT_INSERT_SQL = "INSERT INTO customer_service_ticket_events (ticket_id,event_key,event_type,message_text,actor_id) VALUES (%s,%s,%s,%s,%s)"
_EVENT_LIST_SQL = "SELECT id,event_type,message_text,actor_id,created_at_utc AS created_at FROM customer_service_ticket_events WHERE ticket_id=%s ORDER BY id"
_UPDATE_TICKET_SQL = "UPDATE customer_service_tickets SET status=%s,internal_note=%s,assigned_to_admin_user_id=COALESCE(%s,assigned_to_admin_user_id),resolved_at_utc={resolved_at},version=version+1 WHERE id=%s AND version=%s"
_SUMMARY_SQL = "SELECT SUM(status='waiting') waiting,SUM(status='handling') handling,SUM(status='resolved' AND DATE(resolved_at_utc)=UTC_DATE()) resolved_today FROM customer_service_tickets"
_LATEST_CLIENT_CASE_SQL = (
    "SELECT c.id client_id,c.name client_name,o.case_no,o.status,o.start_date,o.end_date "
    "FROM line_identity_role_bindings b "
    "JOIN clients c ON c.id=CAST(b.subject_reference AS UNSIGNED) "
    "LEFT JOIN orders o ON o.client_id=c.id "
    "WHERE b.line_user_id=%s AND b.subject_type='customer' "
    "AND b.binding_status='bound' "
    "ORDER BY o.created_at DESC,o.case_no DESC LIMIT 1"
)
_STAFF_SUBJECT_SQL = (
    "SELECT CAST(b.subject_reference AS UNSIGNED) AS staff_id,s.name AS staff_name "
    "FROM line_identity_role_bindings b "
    "JOIN staff s ON s.id=CAST(b.subject_reference AS UNSIGNED) "
    "WHERE b.line_user_id=%s AND b.subject_type='staff' AND b.binding_status='bound' "
    "LIMIT 1"
)
_STAFF_PREVIEW_CONTEXT_SQL = (
    "SELECT s.id AS staff_id,s.union_no,s.name AS staff_name,s.status,"
    "(s.line_user_id IS NOT NULL AND TRIM(s.line_user_id)<>'') AS has_line_user_id,"
    "EXISTS (SELECT 1 FROM line_identity_role_bindings b "
    "WHERE b.subject_type='staff' AND b.binding_status='bound' "
    "AND CAST(b.subject_reference AS UNSIGNED)=s.id) AS binding_resolved "
    "FROM staff s WHERE s.id=%s LIMIT 1"
)
_OPEN_ORDER_STATUSES_SQL = "('待補件','洽談中','訂單成立','服務中','歷史訂單－服務中')"
_CLOSED_ORDER_STATUSES_SQL = "('訂單完成','訂單取消','成立後未服務','歷史訂單－未服務','歷史訂單－服務完成','歷史訂單－帳務完成')"

_OPEN_STAFF_ORDER_SORT_SQL = (
    "CASE WHEN o.status IN ('服務中','歷史訂單－服務中') THEN 0 ELSE 1 END ASC, "
    "COALESCE(o.actual_start_date,o.start_date) IS NULL ASC, "
    "COALESCE(o.actual_start_date,o.start_date) ASC, o.case_no ASC"
)
_DEFAULT_STAFF_ORDER_SORT_SQL = "COALESCE(o.actual_start_date,o.start_date) DESC,o.case_no DESC"

_STAFF_ORDER_SQL = (
    "WITH visible_cases AS ("
    "SELECT a.case_no FROM case_staff_assignments a "
    "WHERE a.staff_id=%s AND (a.status IS NULL OR a.status<>'cancelled') "
    "UNION "
    "SELECT p.case_no FROM caregiver_matching_plan_segments segment "
    "JOIN caregiver_matching_plans p ON p.id=segment.plan_id "
    "JOIN orders pending_order ON pending_order.case_no=p.case_no "
    "LEFT JOIN scheduling_aggregates g ON g.case_no=p.case_no "
    "WHERE segment.staff_id=%s AND pending_order.status='訂單成立' "
    "AND g.effective_generation_id IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM case_staff_assignments a "
    "WHERE a.case_no=p.case_no AND (a.status IS NULL OR a.status<>'cancelled')) "
    "AND " + CURRENT_ACCEPTED_MATCHING_PLAN_PREDICATE + ") "
    "SELECT o.case_no,c.name client_name,c.phone client_phone,c.city,c.address,"
    "o.status order_status,o.start_date,o.end_date,o.actual_start_date,o.actual_end_date,"
    "o.service_days,o.service_hours_per_day,o.pricing_override_event_id,"
    "c.due_month,c.service_start_date,c.service_time,c.residence_type,c.delivery_type,c.service_type,"
    + BIRTH_COUNT_SQL + " AS multi_birth_count,c.notes "
    "FROM visible_cases v JOIN orders o ON o.case_no=v.case_no JOIN clients c ON c.id=o.client_id"
    + BIRTH_COUNT_JOINS
    + "WHERE (o.case_no LIKE %s OR c.name LIKE %s){status_clause} "
    "ORDER BY {order_by_clause} LIMIT 20"
)


__all__ = ["CustomerServiceTicketNotFoundError", "CustomerServiceVersionConflictError", "MySqlCustomerServiceRepository"]
