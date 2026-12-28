"""MySQL repository for contract signing date, deposit due date sync, and LINE reminder cancellation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import uuid4

from infrastructure.mysql.client_ledger_allocation_sql import (
    ALLOCATION_REVERSAL_TYPES_SQL,
)
from infrastructure.mysql.client_finance_due_date_writer import (
    DueDateWriteConflict, persist_client_due_date_changes,
)
from subsystems.contract_signing.external_signing_contracts import ExternalSigningTypedError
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
    first_payment_due_date: date | None = None
    has_deposit_payment_history: bool = False
    has_deposit_manual_override: bool = False
    has_deposit_noncash_event: bool = False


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

            # Lock the finance root before payment terms, obligations and
            # history evidence; reconciliation shares the same root lock.
            if for_update:
                cursor.execute(
                    "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE",
                    (case_no,),
                )
                cursor.fetchone()
            cursor.execute(
                "SELECT deposit_due_date, first_payment_due_date FROM client_payment_terms WHERE case_no=%s" + suffix,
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
                "SELECT settlement_state, latest_ledger_entry_id FROM client_deposit_settlement_projection "
                "WHERE case_no=%s LIMIT 1" + suffix,
                (case_no,),
            )
            deposit_projection = cursor.fetchone()
            projection_settled = bool(deposit_projection and deposit_projection["settlement_state"] == "settled")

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
            # A reversal leaves the append-only history intact even when the
            # net amount is zero. The projection also carries direct ledger
            # evidence for earlier deposit workflows.
            payment_history = bool(
                int(alloc_row.get("alloc_count") or 0)
                or (deposit_projection and deposit_projection["latest_ledger_entry_id"] is not None)
            )
            cursor.execute(
                "SELECT 1 FROM client_finance_amount_controls c "
                "JOIN client_obligations o ON o.obligation_identity=c.obligation_identity "
                "WHERE o.case_no=%s AND o.obligation_type='deposit' "
                "AND o.direction='receivable_from_client' AND c.amount_mode='manual' LIMIT 1" + suffix,
                (case_no,),
            )
            manual_override = cursor.fetchone() is not None
            cursor.execute(
                "SELECT 1 FROM client_finance_noncash_events n "
                "JOIN client_obligations o ON o.obligation_identity=n.target_identity "
                "WHERE n.case_no=%s AND o.case_no=n.case_no AND n.target_kind='obligation' "
                "AND o.obligation_type='deposit' AND o.direction='receivable_from_client' LIMIT 1" + suffix,
                (case_no,),
            )
            noncash_event = cursor.fetchone() is not None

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
            first_payment_due_date=_to_date(terms.get("first_payment_due_date")) if terms else None,
            has_deposit_payment_history=payment_history,
            has_deposit_manual_override=manual_override,
            has_deposit_noncash_event=noncash_event,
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
        """Update signing date and delegate date-only finance mutation in this UOW."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET contract_signing_date=%s WHERE case_no=%s",
                (contract_signing_date, case_no),
            )
            if new_deposit_due_date is None:
                return False, 0

            # Pre-intake orders legitimately have no finance terms yet. In
            # that state recording the signing date itself does not invent
            # payment terms. Existing contradictory finance facts fail closed.
            cursor.execute(
                "SELECT 1 FROM client_payment_terms WHERE case_no=%s FOR UPDATE",
                (case_no,),
            )
            if cursor.fetchone() is None:
                cursor.execute(
                    "SELECT 1 FROM client_obligations WHERE case_no=%s "
                    "AND obligation_type='deposit' AND direction='receivable_from_client' "
                    "AND status='open' LIMIT 1 FOR UPDATE",
                    (case_no,),
                )
                if cursor.fetchone() is None:
                    return False, 0
                raise _finance_date_conflict("client_finance_payment_terms_missing")

            try:
                result = persist_client_due_date_changes(
                    cursor, case_no,
                    due_dates={"deposit": new_deposit_due_date},
                    actor=actor.actor_id,
                    reason="更新簽約日期連動訂金應繳日",
                    mutation_identity=f"contract_signing_date:{correlation_id.value}:{uuid4().hex}",
                )
            except DueDateWriteConflict as error:
                raise _finance_date_conflict(str(error)) from error
            except RuntimeError as error:
                if str(error) != "client_obligation_conflict":
                    raise
                raise _finance_date_conflict(str(error)) from error
        return result.changed, result.cancelled_reminders


def _finance_date_conflict(code: str) -> ExternalSigningTypedError:
    return ExternalSigningTypedError(
        category="conflict",
        code=code,
        message="訂金帳務版本或應收資料已異動，請重新讀取後再儲存簽約日期。",
    )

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
