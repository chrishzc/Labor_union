"""Client Finance read model for an explicitly confirmed late Sinopac receipt."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from collections.abc import Mapping
from typing import Any

from pydantic import TypeAdapter, ValidationError
from pymysql.connections import Connection
from pymysql.cursors import DictCursor

from domains.client_finance.obligation_planning import (
    LateServiceEndReceiptBalance,
    _build_stage_plans,
    build_late_service_end_receipt_balance,
)
from domains.finance_import.cancellation_code import resolve_finance_cancellation_code
from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.client_difference_repository import _refund_due_date, query_completed_refund_payable
from infrastructure.mysql.client_payments_query_repository import (
    query_cancellation_accounting,
    query_case_net_cash,
)
from infrastructure.mysql.original_deposit_read_model import query_original_terminal_deposit
from infrastructure.mysql.order_terms_read_model import (
    find_formal_service_shortening_receipt_id,
    load_calculable_client_finance_facts,
    select_order,
)
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.virtual_account_resolution import resolve_client_virtual_account


@dataclass(frozen=True, slots=True)
class LateReceiptOpenBalance:
    identity: str
    obligation_type: str
    direction: str
    amount_ntd: int
    event_id: int


@dataclass(frozen=True, slots=True)
class ClientServiceEndReceiptPreview:
    row_id: int
    case_no: str
    transaction_date: date
    bank_amount_ntd: int
    service_due_ntd: int
    fee_ntd: int
    account_version: int
    balance: LateServiceEndReceiptBalance
    open_balances: tuple[LateReceiptOpenBalance, ...]
    fingerprint: PreviewFingerprint
    cancellation_event_id: int | None = None
    original_deposit_ntd: int | None = None
    allocation_due_ntd: int | None = None
    refund_deferred: bool = False
    refund_due_date: date | None = None


def preview_client_service_end_receipt(
    connection: Any, *, row_id: int, case_no: str, lock: bool = False,
) -> ClientServiceEndReceiptPreview:
    """Resolve case, earned charges, and cash only; no mutation or auto-posting."""
    suffix = " FOR UPDATE" if lock else ""
    with connection.cursor() as cursor:
        order = select_order(cursor, case_no, lock=lock)
        cursor.execute(
            "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s" + suffix,
            (case_no,),
        )
        account = cursor.fetchone()
        account_version = int(account["aggregate_version"]) if account is not None else None
        if account_version is None and order["status"] != OrderLifecycleStatus.ESTABLISHED_UNSERVED:
            raise ValueError("client_finance_bootstrap_required")
        cursor.execute(
            "SELECT format_id,direction,reconciliation_status,transaction_date,currency,"
            "credit,debit,bank_references,cancellation_code,classification.canonical_fact_version,"
            "classification.classification_type AS effective_classification_type "
            "FROM finance_import_rows bank LEFT JOIN finance_import_classification_events classification "
            "ON classification.id=(SELECT MAX(e.id) FROM finance_import_classification_events e "
            "WHERE e.finance_import_row_id=bank.id) WHERE bank.id=%s" + suffix,
            (row_id,),
        )
        row = cursor.fetchone()
        if row is None or row["format_id"] != "sinopac" or row["direction"] != "incoming":
            raise ValueError("late_service_end_receipt_requires_sinopac_income")
        if row["reconciliation_status"] != "pending" or row["canonical_fact_version"] is None:
            raise ValueError("late_service_end_receipt_not_pending")
        transaction_date = row["transaction_date"]
        if not isinstance(transaction_date, date) or (
            row["currency"] is not None and str(row["currency"]).upper() not in {"TWD", "NTD"}
        ):
            raise ValueError("late_service_end_receipt_bank_facts_invalid")
        amount = Decimal(str(row["credit"] or 0))
        if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value() or row["debit"]:
            raise ValueError("late_service_end_receipt_bank_facts_invalid")
        references = row["bank_references"]
        if isinstance(references, (str, bytes)):
            references = json.loads(references)
        if isinstance(references, Mapping) and references.get("source") == "manual_supplement":
            raise ValueError("late_service_end_receipt_requires_original_bank_source")
        if row["effective_classification_type"] != "client_receipt":
            raise ValueError("late_service_end_receipt_client_purpose_unverified")
        account_code = resolve_finance_cancellation_code({**row, "bank_references": references})["cancellation_code"]
        resolved = resolve_client_virtual_account(cursor, account_code)
        if resolved["result"] != "resolved" or resolved["case_no"] != case_no:
            raise ValueError("late_service_end_receipt_case_not_verified")
        stage_due, fee, end_evidence, cancellation_event_id = _terminal_charge_facts(
            connection, cursor, order, lock=lock, allow_missing_finance_owner=(account_version is None),
        )
        service_due = stage_due
        allocation_due = None
        refund_deferred = False
        refund_due_date = None
        if cancellation_event_id is None:
            refund_due_date = _refund_due_date(order["actual_end_date"])
            payable = query_completed_refund_payable(cursor, case_no, stage_due, lock=lock)
            refund_deferred = payable is None
            if payable is not None:
                service_due = payable.amount_ntd
                if payable.uses_split_self_pay:
                    from infrastructure.mysql.accounting_workspace_repository import query_reconciled_subsidy_evidence

                    # The formal split changes the refund basis while the original stages retain their amounts.
                    prior_receipts = query_reconciled_subsidy_evidence(
                        connection, case_no, for_update=lock,
                    ).customer_received
                    allocation_due = max(0, stage_due - prior_receipts)
        else:
            # Use the already-verified terminal event, not the bank receipt or review date.
            cursor.execute(
                "SELECT cancellation_date FROM order_cancellation_events WHERE case_no=%s AND id=%s" + suffix,
                (case_no, cancellation_event_id),
            )
            cancellation = cursor.fetchone()
            refund_due_date = _refund_due_date(cancellation["cancellation_date"]) if cancellation else None
        effective_account_version = 0 if account_version is None else account_version
        original_deposit = (
            query_original_terminal_deposit(cursor, case_no, cancellation_event_id)
            if order["status"] == OrderLifecycleStatus.ESTABLISHED_UNSERVED and cancellation_event_id is not None
            else None
        )
        cursor.execute(
            "SELECT obligation_identity,obligation_type,direction,amount_due_ntd,current_event_id "
            "FROM client_obligations WHERE case_no=%s AND status='open' AND amount_due_ntd>0 "
            "AND obligation_type<>'subsidy_return' ORDER BY obligation_identity" + suffix,
            (case_no,),
        )
        open_balances = tuple(
            LateReceiptOpenBalance(
                str(item["obligation_identity"]), str(item["obligation_type"]), str(item["direction"]),
                int(item["amount_due_ntd"]), int(item["current_event_id"]),
            )
            for item in cursor.fetchall()
        )
        net_cash = query_case_net_cash(cursor, case_no)

    pending_refund = sum(i.amount_ntd for i in open_balances if i.direction == "payable_to_client")
    balance = build_late_service_end_receipt_balance(
        service_due=MoneyNTD(service_due), authorized_fee=MoneyNTD(fee), net_cash_before=MoneyNTD(net_cash),
        confirmed_bank_receipt=MoneyNTD(int(amount)), existing_pending_refund=MoneyNTD(pending_refund),
        defer_refund=refund_deferred,
    )
    return ClientServiceEndReceiptPreview(
        row_id, case_no, transaction_date, int(amount), service_due, fee, effective_account_version,
        balance, open_balances, fingerprint_payload({
            "row_id": row_id, "case_no": case_no, "transaction_date": transaction_date.isoformat(),
            "canonical_fact_version": int(row["canonical_fact_version"]),
            "account_version": effective_account_version,
            "order_version": int(order["lifecycle_version"]), "service_due": service_due, "fee": fee,
            "end_evidence": end_evidence, "cancellation_event_id": cancellation_event_id, "balance": asdict(balance),
            "refund_due_date": refund_due_date.isoformat() if refund_due_date is not None else None,
            "open_balances": tuple(asdict(i) for i in open_balances),
            **({"original_deposit_ntd": original_deposit} if original_deposit is not None else {}),
            **({"allocation_due_ntd": allocation_due} if allocation_due is not None else {}),
            **({"refund_deferred": True} if refund_deferred else {}),
        }), cancellation_event_id, original_deposit, allocation_due, refund_deferred, refund_due_date,
    )


def _terminal_charge_facts(
    connection: Any, cursor: Any, order: Mapping[str, Any], *, lock: bool,
    allow_missing_finance_owner: bool = False,
) -> tuple[int, int, str, int | None]:
    case_no = str(order["case_no"])
    status = str(order["status"])
    if status == OrderLifecycleStatus.ESTABLISHED_UNSERVED:
        historical = _historical_terminal_charge_facts(
            connection, cursor, case_no, allow_missing_finance_owner=allow_missing_finance_owner,
        )
        if historical is not None:
            return historical
    if allow_missing_finance_owner:
        raise ValueError("client_finance_bootstrap_required")
    if status in {OrderLifecycleStatus.CANCELLED, OrderLifecycleStatus.ESTABLISHED_UNSERVED}:
        settlement = query_cancellation_accounting(connection, case_no)
        if settlement is None or settlement.service_due_ntd != 0:
            raise ValueError("late_service_end_receipt_cancellation_not_verified")
        cursor.execute(
            "SELECT r.cancellation_event_id FROM order_lifecycle_control_state s "
            "JOIN order_cancellation_apply_receipts r ON r.case_no=s.case_no "
            "AND r.cancellation_control_event_id=s.current_event_id WHERE s.case_no=%s "
            "AND s.control_type='cancellation' AND s.control_key='order_cancelled' AND s.state='active'",
            (case_no,),
        )
        active = cursor.fetchone()
        if active is None:
            raise ValueError("late_service_end_receipt_cancellation_not_verified")
        return 0, settlement.fee_ntd, "active_zero_service_cancellation", int(active["cancellation_event_id"])

    if (status != OrderLifecycleStatus.COMPLETED
            or order.get("actual_start_date") is None or order.get("actual_end_date") is None):
        raise ValueError("late_service_end_receipt_completion_not_verified")
    service_days = order.get("service_days")
    if service_days is None:
        raise ValueError("late_service_end_receipt_shortening_not_verified")
    shortening_id = find_formal_service_shortening_receipt_id(cursor, case_no, int(service_days))
    if shortening_id is None:
        raise ValueError("late_service_end_receipt_shortening_not_verified")
    facts, _ = load_calculable_client_finance_facts(cursor, order, lock=lock, allow_planned=False)
    if (facts is None or len(facts.charge_days) != int(service_days)
            or any(not order["actual_start_date"] <= day.service_date <= order["actual_end_date"]
                   for day in facts.charge_days)):
        raise ValueError("late_service_end_receipt_actual_service_not_verified")
    return sum(stage.amount.amount for stage in _build_stage_plans(facts)), 0, f"terms:{shortening_id}", None


def _historical_terminal_charge_facts(
    connection: Connection, cursor: DictCursor, case_no: str, *, allow_missing_finance_owner: bool = False,
) -> tuple[int, int, str, int] | None:
    cursor.execute(
        "SELECT r.id,r.cancellation_event_id,r.cancellation_control_event_id,r.order_version,"
        "r.official_service_day_count,c.official_service_day_count AS event_service_days,"
        "JSON_EXTRACT(e.facts_snapshot,'$.historical_unserved_correction') AS confirmation "
        "FROM order_lifecycle_control_state s "
        "JOIN order_cancellation_apply_receipts r ON r.case_no=s.case_no "
        "AND r.cancellation_control_event_id=s.current_event_id "
        "JOIN order_cancellation_events c ON c.case_no=r.case_no AND c.id=r.cancellation_event_id "
        "JOIN order_lifecycle_state_events e ON e.case_no=r.case_no AND e.id=r.lifecycle_event_id "
        "WHERE s.case_no=%s AND s.control_type='cancellation' "
        "AND s.control_key='order_cancelled' AND s.state='active' "
        "AND r.lifecycle_status=%s AND e.after_status=r.lifecycle_status "
        "AND e.trigger_event='order_cancellation_applied' ORDER BY r.order_version DESC,r.id DESC LIMIT 1",
        (case_no, OrderLifecycleStatus.ESTABLISHED_UNSERVED.value),
    )
    historical = cursor.fetchone()
    if historical is None or historical["confirmation"] in (None, "null", b"null"):
        return None
    raw = historical["confirmation"]
    try:
        confirmation = TypeAdapter(dict[str, object]).validate_python(
            json.loads(raw) if isinstance(raw, (str, bytes)) else raw, strict=True,
        )
    except ValidationError as error:
        raise ValueError("late_service_end_receipt_cancellation_not_verified") from error
    if (
        confirmation.get("confirmed_established") is not True
        or type(confirmation.get("confirmed_actual_service_day_count")) is not int
        or confirmation["confirmed_actual_service_day_count"] != 0
        or historical["official_service_day_count"] != 0
        or historical["event_service_days"] != 0
    ):
        raise ValueError("late_service_end_receipt_cancellation_not_verified")

    event_id = int(historical["cancellation_event_id"])
    if confirmation.get("classification_only") is True:
        cursor.execute(
            "SELECT r.cancellation_event_id FROM order_cancellation_apply_receipts r "
            "JOIN order_cancellation_events c ON c.case_no=r.case_no AND c.id=r.cancellation_event_id "
            "JOIN client_finance_apply_receipts f ON f.case_no=r.case_no "
            "AND JSON_EXTRACT(f.result_snapshot,'$.cancellation_settlement.cancellation_event_id')"
            "=r.cancellation_event_id "
            "WHERE r.case_no=%s AND r.cancellation_control_event_id=%s AND r.order_version<%s "
            "AND r.official_service_day_count=0 AND c.official_service_day_count=0 "
            "ORDER BY f.resulting_account_version DESC,f.id DESC LIMIT 1",
            (case_no, historical["cancellation_control_event_id"], historical["order_version"]),
        )
        prior = cursor.fetchone()
        if prior is None:
            raise ValueError("late_service_end_receipt_finance_settlement_missing")
        event_id = int(prior["cancellation_event_id"])
    settlement = query_cancellation_accounting(connection, case_no, cancellation_event_id=event_id)
    if settlement is None:
        if allow_missing_finance_owner and confirmation.get("classification_only") is not True:
            return 0, 0, f"historical_zero_service:{historical['id']}", event_id
        raise ValueError("late_service_end_receipt_finance_settlement_missing")
    if settlement.service_due_ntd != 0:
        raise ValueError("late_service_end_receipt_cancellation_not_verified")
    return 0, settlement.fee_ntd, f"historical_zero_service:{historical['id']}", event_id
