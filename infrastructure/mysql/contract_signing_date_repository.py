"""MySQL repository for contract signing date, deposit due date sync, and LINE reminder cancellation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import uuid4

from infrastructure.mysql.client_ledger_allocation_sql import (
    ALLOCATION_REVERSAL_TYPES_SQL,
)
from infrastructure.mysql.client_obligation_writer import ClientObligationWriter
from infrastructure.mysql.precontract_matching_plan_sync import (
    prelock_matching_staff,
    query_precontract_matching_plan,
)
from shared_kernel.identities import ActorContext, CorrelationId


@dataclass(frozen=True, slots=True)
class ContractSigningDatePersistenceFacts:
    case_no: str
    order_status: str
    planned_start_date: date | None
    planned_end_date: date | None
    service_days: int | None
    contract_signing_date: date | None
    deposit_due_date: date | None
    deposit_settled: bool
    deposit_allocated_amount_ntd: int
    is_archived: bool
    deposit_line_reminder_sent: bool
    has_payment_terms: bool
    has_open_deposit_obligation: bool
    matching_plan_sync_status: str | None = None


class MySqlContractSigningDateRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def load_facts(
        self, case_no: str, *, for_update: bool = False, check_matching_plan: bool = False
    ) -> ContractSigningDatePersistenceFacts | None:
        if check_matching_plan:
            if not for_update:
                raise ValueError("matching plan guard requires a locked transaction")
            prelock_matching_staff(self._connection, case_no)
        matching_plan_sync_status = None
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT case_no, status, start_date, end_date, service_days, contract_signing_date "
                "FROM orders WHERE case_no=%s" + suffix,
                (case_no,),
            )
            order = cursor.fetchone()
            if order is None:
                return None

            if check_matching_plan and order["status"] == "洽談中":
                matching_plan = query_precontract_matching_plan(cursor, case_no, lock=True)
                if matching_plan is not None:
                    matching_plan_sync_status = matching_plan.status

            cursor.execute(
                "SELECT deposit_due_date FROM client_payment_terms WHERE case_no=%s" + suffix,
                (case_no,),
            )
            terms = cursor.fetchone()

            cursor.execute(
                "SELECT obligation_identity, due_date, status, amount_due_ntd "
                "FROM client_obligations "
                "WHERE case_no=%s AND obligation_type='deposit' "
                "AND direction='receivable_from_client' AND status<>'cancelled' "
                "ORDER BY obligation_identity" + suffix,
                (case_no,),
            )
            obligations = tuple(cursor.fetchall() or ())

            cursor.execute(
                "SELECT 1 FROM client_deposit_settlement_projection "
                "WHERE case_no=%s AND settlement_state='settled' LIMIT 1" + suffix,
                (case_no,),
            )
            projection_settled = cursor.fetchone() is not None

            cursor.execute(
                f"SELECT COALESCE(SUM(CASE WHEN ledger.entry_type IN ({ALLOCATION_REVERSAL_TYPES_SQL}) "
                "THEN -alloc.amount_ntd ELSE alloc.amount_ntd END), 0) AS net_allocated, "
                "COUNT(*) AS alloc_count "
                "FROM client_ledger_obligation_allocations alloc "
                "JOIN client_ledger_entries ledger ON ledger.id=alloc.ledger_entry_id "
                "JOIN client_obligations o ON o.obligation_identity=alloc.obligation_identity "
                "WHERE o.case_no=%s AND o.obligation_type='deposit'",
                (case_no,),
            )
            alloc_row = cursor.fetchone() or {}
            allocated_amount = max(0, int(alloc_row.get("net_allocated") or 0))
            if int(alloc_row.get("alloc_count") or 0) > 0 and allocated_amount == 0:
                # An equal reversal may leave net 0; check active settled/partial state cleanly.
                allocated_amount = 0

            cursor.execute(
                "SELECT 1 FROM contract_signed_archive_versions WHERE case_no=%s LIMIT 1",
                (case_no,),
            )
            has_version_rows = cursor.fetchone() is not None
            cursor.execute(
                "SELECT 1 FROM contract_signing_command_receipts "
                "WHERE case_no=%s AND command_kind='archive_signed_contract' LIMIT 1",
                (case_no,),
            )
            has_archive_receipt = cursor.fetchone() is not None
            cursor.execute(
                "SELECT 1 FROM contract_external_signing_sessions "
                "WHERE case_no=%s AND session_state='completed' LIMIT 1",
                (case_no,),
            )
            has_completed_session = cursor.fetchone() is not None

            cursor.execute(
                "SELECT 1 FROM line_delivery_tasks "
                "WHERE processing_status='sent' "
                "AND ((source_aggregate_type='client_deposit_reminder' "
                "      AND SUBSTRING_INDEX(source_aggregate_identity,':',1)=%s) "
                "     OR (source_aggregate_type IN ('client_payment_initial_reminder','client_payment_automatic_followup') "
                "         AND source_aggregate_identity IN ("
                "             SELECT obligation_identity FROM client_obligations "
                "             WHERE case_no=%s AND obligation_type='deposit'"
                "         ))) "
                "LIMIT 1",
                (case_no, case_no),
            )
            reminder_sent = cursor.fetchone() is not None

        deposit_settled = projection_settled or any(
            str(row.get("status")) == "settled" for row in obligations
        )
        obligation_due = next(
            (_to_date(row.get("due_date")) for row in obligations if row.get("due_date") is not None),
            None,
        )
        terms_due = _to_date(terms.get("deposit_due_date")) if terms is not None else None
        effective_due_date = obligation_due if obligation_due is not None else terms_due

        return ContractSigningDatePersistenceFacts(
            case_no=str(order["case_no"]),
            order_status=str(order.get("status") or ""),
            planned_start_date=_to_date(order.get("start_date")),
            planned_end_date=_to_date(order.get("end_date")),
            service_days=int(order["service_days"]) if order.get("service_days") is not None else None,
            contract_signing_date=_to_date(order.get("contract_signing_date")),
            deposit_due_date=effective_due_date,
            deposit_settled=deposit_settled,
            deposit_allocated_amount_ntd=allocated_amount,
            is_archived=has_version_rows or has_archive_receipt or has_completed_session,
            deposit_line_reminder_sent=reminder_sent,
            has_payment_terms=terms is not None,
            has_open_deposit_obligation=any(str(row.get("status")) == "open" for row in obligations),
            matching_plan_sync_status=matching_plan_sync_status,
        )

    def save_signing_date(
        self,
        case_no: str,
        *,
        contract_signing_date: date | None,
        new_deposit_due_date: date | None,
        actor: ActorContext,
        correlation_id: CorrelationId,
    ) -> tuple[bool, int]:
        """Update contract_signing_date and optionally sync deposit due date & cancel unsent reminders."""
        deposit_due_date_updated = False
        cancelled_reminders = 0
        op_token = uuid4().hex[:16]
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET contract_signing_date=%s WHERE case_no=%s",
                (contract_signing_date, case_no),
            )
            if new_deposit_due_date is None:
                return False, 0

            cursor.execute(
                "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE",
                (case_no,),
            )
            account = cursor.fetchone()
            expected_account_version = int(account["aggregate_version"]) if account is not None else 0
            next_account_version = expected_account_version

            cursor.execute(
                "SELECT policy_version, client_hourly_rate_ntd, deposit_service_days, "
                "deposit_due_date, first_payment_due_date, second_payment_due_date, current_event_id "
                "FROM client_payment_terms WHERE case_no=%s FOR UPDATE",
                (case_no,),
            )
            terms = cursor.fetchone()
            if terms is not None and _to_date(terms.get("deposit_due_date")) != new_deposit_due_date:
                source_identity = f"contract_signing_date:{correlation_id.value}:{op_token}"
                idem_key = f"contract-signing-date:{correlation_id.value}:{op_token}:terms"
                cursor.execute(
                    "INSERT INTO client_payment_terms_events "
                    "(case_no, policy_version, client_hourly_rate_ntd, deposit_service_days, "
                    "deposit_due_date, first_payment_due_date, second_payment_due_date, "
                    "expected_account_version, source_event_identity, idempotency_key, actor, reason) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        case_no,
                        terms["policy_version"],
                        int(terms["client_hourly_rate_ntd"]),
                        int(terms["deposit_service_days"]),
                        new_deposit_due_date,
                        terms["first_payment_due_date"],
                        terms["second_payment_due_date"],
                        expected_account_version,
                        source_identity[:191],
                        idem_key[:191],
                        actor.actor_id,
                        "更新簽約日期連動訂金應繳日",
                    ),
                )
                terms_event_id = int(cursor.lastrowid)
                cursor.execute(
                    "UPDATE client_payment_terms SET deposit_due_date=%s, current_event_id=%s "
                    "WHERE case_no=%s AND current_event_id=%s",
                    (new_deposit_due_date, terms_event_id, case_no, int(terms["current_event_id"])),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("client_finance_payment_terms_conflict")
                deposit_due_date_updated = True

            cursor.execute(
                "SELECT o.obligation_identity, o.due_date, o.current_event_id, o.projection_version, "
                "e.after_amount_ntd "
                "FROM client_obligations o "
                "JOIN client_obligation_events e ON e.id=o.current_event_id "
                "WHERE o.case_no=%s AND o.obligation_type='deposit' "
                "AND o.direction='receivable_from_client' AND o.status='open' "
                "ORDER BY o.obligation_identity FOR UPDATE",
                (case_no,),
            )
            obligations = tuple(cursor.fetchall() or ())
            for idx, row in enumerate(obligations, start=1):
                before_due = _to_date(row.get("due_date"))
                if before_due == new_deposit_due_date:
                    continue
                amount_ntd = int(row["after_amount_ntd"])
                next_account_version = expected_account_version + 1
                source_identity = f"contract_signing_date:{correlation_id.value}:{op_token}:deposit:{idx}"
                idem_key = f"contract-signing-date:{correlation_id.value}:{op_token}:ob:{idx}"
                cursor.execute(
                    "INSERT INTO client_obligation_events "
                    "(obligation_identity, case_no, obligation_type, direction, event_type, "
                    "before_amount_ntd, after_amount_ntd, before_due_date, after_due_date, "
                    "source_event_identity, source_obligation_identity, expected_account_version, "
                    "idempotency_key, actor, reason) "
                    "VALUES (%s,%s,'deposit','receivable_from_client','adjusted',%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s)",
                    (
                        row["obligation_identity"],
                        case_no,
                        amount_ntd,
                        amount_ntd,
                        before_due,
                        new_deposit_due_date,
                        source_identity[:191],
                        expected_account_version,
                        idem_key[:191],
                        actor.actor_id,
                        "更新簽約日期連動訂金應繳日",
                    ),
                )
                event_id = int(cursor.lastrowid)
                ClientObligationWriter(cursor).replace_deposit_due_date(
                    row["obligation_identity"],
                    new_deposit_due_date,
                    event_id,
                    int(row["current_event_id"]),
                )
                expected_account_version = next_account_version
                deposit_due_date_updated = True

            if account is not None and next_account_version != int(account["aggregate_version"]):
                cursor.execute(
                    "UPDATE client_finance_accounts SET aggregate_version=%s WHERE case_no=%s",
                    (next_account_version, case_no),
                )

            if deposit_due_date_updated:
                cursor.execute(
                    "UPDATE line_delivery_tasks "
                    "SET processing_status='cancelled', "
                    "error_code='superseded_by_signing_date', "
                    "error_message='簽約日／訂金應繳日已更新，取消舊版提醒', "
                    "lease_owner=NULL, lease_acquired_at_utc=NULL, lease_expires_at_utc=NULL, "
                    "next_attempt_at_utc=NULL "
                    "WHERE processing_status IN ('pending','retryable_failed') "
                    "AND completed_attempts=0 "
                    "AND ((source_aggregate_type='client_deposit_reminder' "
                    "      AND SUBSTRING_INDEX(source_aggregate_identity,':',1)=%s) "
                    "     OR (source_aggregate_type IN ('client_payment_initial_reminder','client_payment_automatic_followup') "
                    "         AND source_aggregate_identity IN ("
                    "             SELECT obligation_identity FROM client_obligations "
                    "             WHERE case_no=%s AND obligation_type='deposit'"
                    "         )))",
                    (case_no, case_no),
                )
                cancelled_reminders = int(cursor.rowcount or 0)

        return deposit_due_date_updated, cancelled_reminders


def _to_date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


__all__ = [
    "ContractSigningDatePersistenceFacts",
    "MySqlContractSigningDateRepository",
]
