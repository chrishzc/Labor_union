"""Read adapter connecting LINE order groups to Orders-owned audience facts."""

from __future__ import annotations

from typing import Any

from domains.line.identities import LineUserId
from subsystems.line.order_group_contracts import LineOrderGroupAudienceNotReady, OrderLineAudience


class MySqlOrdersLineAudienceAdapter:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def get(self, case_no: str) -> OrderLineAudience | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_ORDER_AUDIENCE_SQL, (case_no,))
            order = cursor.fetchone()
            if not order:
                return None
            if str(order["order_status"]) in {"訂單取消", "成立後未服務"}:
                raise RuntimeError("cancelled_order_cannot_bind_line_group")
            if str(order.get("deposit_settlement_state") or "") != "settled":
                raise RuntimeError("settled_deposit_required_for_line_group")
            customer_id = str(order.get("customer_line_user_id") or "").strip()
            cursor.execute(_ASSIGNED_STAFF_SQL, (case_no,))
            staff_rows = tuple(cursor.fetchall() or ())
        staff_ids = tuple(
            sorted(
                {
                    str(row["line_user_id"]).strip()
                    for row in staff_rows
                    if str(row.get("line_user_id") or "").strip()
                }
            )
        )
        if not customer_id:
            raise LineOrderGroupAudienceNotReady("customer" if staff_ids else "both")
        if not staff_ids:
            raise LineOrderGroupAudienceNotReady("staff")
        return OrderLineAudience(
            case_no,
            LineUserId(customer_id),
            tuple(LineUserId(value) for value in staff_ids),
        )

_ORDER_AUDIENCE_SQL = (
    "SELECT o.case_no,o.status AS order_status,binding.line_user_id AS customer_line_user_id,"
    "deposit.settlement_state AS deposit_settlement_state "
    "FROM orders o JOIN clients c ON c.id=o.client_id "
    "LEFT JOIN client_deposit_settlement_projection deposit ON deposit.case_no=o.case_no "
    "LEFT JOIN line_identity_role_bindings binding ON binding.subject_type='customer' "
    "AND binding.subject_reference=CAST(c.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
    "AND binding.binding_status='bound' AND binding.line_user_id=c.line_user_id "
    "WHERE o.case_no=%s FOR UPDATE"
)
# Shared by the group and staff-order reads. The matching plan alias is p.
CURRENT_ACCEPTED_MATCHING_PLAN_PREDICATE = """
    p.is_active=1 AND p.status IN ('proposed','accepted')
    AND (SELECT response.response_value FROM matching_response_events response
         WHERE response.plan_id=p.id AND response.segment_id IS NULL
           AND response.response_type='customer_decision'
         ORDER BY response.occurred_at_utc DESC, response.id DESC LIMIT 1)='accepted'
    AND NOT EXISTS (
        SELECT 1
        FROM caregiver_matching_plan_segments candidate_segment
        WHERE candidate_segment.plan_id=p.id
          AND (SELECT response.response_value FROM matching_response_events response
               WHERE response.plan_id=p.id AND response.segment_id=candidate_segment.id
                 AND response.response_type='caregiver_willingness'
               ORDER BY response.occurred_at_utc DESC, response.id DESC LIMIT 1)='unwilling'
    )
"""

# Use the same staff for invitations and workspace membership. An effective
# generation takes precedence, including when it has no eligible staff.
ORDER_GROUP_STAFF_CTES = f"""
    formal_staff AS (
        SELECT DISTINCT a.case_no, a.staff_id
        FROM scoped_orders o
        JOIN case_staff_assignments a ON a.case_no=o.case_no
        LEFT JOIN scheduling_aggregates g ON g.case_no=o.case_no
        WHERE a.status IN ('planned','active')
          AND (a.generation_id=g.effective_generation_id
               OR (a.generation_id IS NULL AND g.effective_generation_id IS NULL))
    ),
    first_schedule_orders AS (
        SELECT o.case_no, o.staff_id
        FROM scoped_orders o
        LEFT JOIN scheduling_aggregates g ON g.case_no=o.case_no
        WHERE g.effective_generation_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM formal_staff f WHERE f.case_no=o.case_no)
    ),
    order_group_staff AS (
        SELECT case_no, staff_id FROM formal_staff
        UNION ALL
        SELECT DISTINCT p.case_no, segment.staff_id
        FROM first_schedule_orders o
        JOIN caregiver_matching_plans p ON p.case_no=o.case_no
        JOIN caregiver_matching_plan_segments segment ON segment.plan_id=p.id
        WHERE {CURRENT_ACCEPTED_MATCHING_PLAN_PREDICATE}
        UNION ALL
        SELECT o.case_no, o.staff_id
        FROM first_schedule_orders o
        WHERE o.staff_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM caregiver_matching_plans p WHERE p.case_no=o.case_no)
    )
"""

_ASSIGNED_STAFF_SQL = (
    "WITH scoped_orders AS (SELECT case_no, staff_id FROM orders WHERE case_no=%s), "
    + ORDER_GROUP_STAFF_CTES
    + "SELECT DISTINCT binding.line_user_id FROM order_group_staff assigned "
    "JOIN staff s ON s.id=assigned.staff_id "
    "JOIN line_identity_role_bindings binding ON binding.subject_type='staff' "
    "AND binding.subject_reference=CAST(s.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
    "AND binding.binding_status='bound' AND binding.line_user_id=s.line_user_id"
)

__all__ = [
    "CURRENT_ACCEPTED_MATCHING_PLAN_PREDICATE",
    "MySqlOrdersLineAudienceAdapter",
    "ORDER_GROUP_STAFF_CTES",
]
