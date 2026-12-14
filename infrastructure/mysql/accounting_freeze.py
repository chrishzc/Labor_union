"""Shared MySQL predicates for accounting history and manual intervention."""
from __future__ import annotations

from pymysql.cursors import DictCursor

from infrastructure.mysql.staff_payable_correction_sql import effective_staff_obligation_amount
from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER


_CLIENT_MANUAL_OVERRIDE = (
    "SELECT 1 FROM client_finance_amount_controls c "
    "JOIN client_obligations o ON o.obligation_identity=c.obligation_identity "
    "WHERE o.case_no=%s AND o.status<>'cancelled' AND c.amount_mode='manual' LIMIT 1"
)
_STAFF_MANUAL_OVERRIDE = (
    "SELECT 1 FROM payroll_amount_controls c "
    "JOIN staff_obligations o ON o.obligation_identity=c.obligation_identity "
    "WHERE o.case_no=%s AND o.status<>'cancelled' AND c.amount_mode='manual' LIMIT 1"
)
_STAFF_PAYOUT_LINK = (
    "SELECT 1 FROM staff_payout_obligation_links l "
    "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
    "WHERE o.case_no=%s LIMIT 1"
)
_STAFF_PAYOUT_HISTORY = (
    "SELECT 1 FROM staff_obligations WHERE case_no=%s AND payout_history_exists=1 LIMIT 1"
)
_HISTORICAL_STAFF_PAYOUT = (
    "SELECT 1 FROM historical_staff_payout_events WHERE case_no=%s LIMIT 1"
)
_PAID_SUBSIDY_INSTALLMENT = (
    "SELECT 1 FROM staff_obligation_installments i "
    "JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity "
    "LEFT JOIN staff_payout_obligation_links l ON l.obligation_identity=o.obligation_identity "
    "WHERE o.case_no=%s AND o.status<>'cancelled' AND i.funding_kind='subsidy' AND i.amount_ntd>0 "
    "AND (o.payout_history_exists=1 OR l.obligation_identity IS NOT NULL) LIMIT 1"
)


def _case_has_fact(cursor: DictCursor, case_no: str, sql: str, *, lock: bool) -> bool:
    cursor.execute(sql + (" FOR UPDATE" if lock else ""), (case_no,))
    return cursor.fetchone() is not None


def has_client_manual_override(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(cursor, case_no, _CLIENT_MANUAL_OVERRIDE, lock=lock)


def has_staff_manual_override(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(cursor, case_no, _STAFF_MANUAL_OVERRIDE, lock=lock)


def staff_principal_control_predicate(alias: str) -> str:
    """Use only a trusted, static SQL alias supplied by the caller."""
    return f"({alias}.amount_mode='manual' OR {alias}.settlement_base_ntd IS NOT NULL)"


def has_staff_principal_control(cursor: DictCursor, obligation_identity: str, *, lock: bool) -> bool:
    """Re-read and lock controls for the exact obligation about to be changed."""
    cursor.execute(
        "SELECT c.amount_mode,c.settlement_base_ntd FROM payroll_amount_controls c "
        "WHERE c.obligation_identity=%s" + (" FOR UPDATE" if lock else ""),
        (obligation_identity,),
    )
    control = cursor.fetchone()
    return control is not None and (control["amount_mode"] == "manual" or control["settlement_base_ntd"] is not None)


def has_staff_payout_history(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Include historical evidence and links even if the balance was reversed."""
    return any(_case_has_fact(cursor, case_no, sql, lock=lock) for sql in (
        _STAFF_PAYOUT_LINK, _STAFF_PAYOUT_HISTORY, _HISTORICAL_STAFF_PAYOUT,
    ))


def has_paid_subsidy_installment(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(cursor, case_no, _PAID_SUBSIDY_INSTALLMENT, lock=lock)


def is_case_accounting_intervened(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Protect the full case after either side receives payment or a manual override."""
    from infrastructure.mysql.holiday_repricing import (
        load_frozen_holiday_amounts,
        load_frozen_holiday_case_total,
    )

    return (
        load_frozen_holiday_amounts(cursor, case_no, lock=lock) is not None
        or load_frozen_holiday_case_total(cursor, case_no) is not None
        or has_staff_manual_override(cursor, case_no, lock=lock)
        or has_client_manual_override(cursor, case_no, lock=lock)
        or has_paid_subsidy_installment(cursor, case_no, lock=lock)
    )


def is_staff_payroll_accounting_frozen(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Protect staff payroll without treating customer cash or overrides as staff history."""
    from infrastructure.mysql.holiday_repricing import load_frozen_holiday_case_total

    return (
        has_staff_payout_history(cursor, case_no, lock=lock)
        or has_staff_manual_override(cursor, case_no, lock=lock)
        or load_frozen_holiday_case_total(cursor, case_no) is not None
    )


def _subsidy_plan_hard_freeze(cursor: DictCursor, case_no: str, *, lock: bool) -> bool:
    from infrastructure.mysql.holiday_repricing import load_frozen_holiday_case_total

    return (
        load_frozen_holiday_case_total(cursor, case_no) is not None
        or _case_has_fact(
            cursor, case_no,
            "SELECT 1 FROM order_terms_apply_receipts "
            "WHERE case_no=%s AND JSON_EXTRACT(result_snapshot,'$.accounting_freeze_reminder') IS NOT NULL "
            "AND NOT JSON_CONTAINS_PATH(result_snapshot,'one','$.split_shortening_coverage_target') "
            "LIMIT 1",
            lock=lock,
        )
        or has_staff_manual_override(cursor, case_no, lock=lock)
        or has_client_manual_override(cursor, case_no, lock=lock)
    )


def is_subsidy_plan_accounting_frozen(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Retain the broad freeze for rewriting any existing payroll or plan."""
    return (
        _subsidy_plan_hard_freeze(cursor, case_no, lock=lock)
        or _case_has_fact(cursor, case_no, _STAFF_PAYOUT_LINK, lock=lock)
        or _case_has_fact(cursor, case_no, _HISTORICAL_STAFF_PAYOUT, lock=lock)
        or _case_has_fact(
            cursor, case_no,
            "SELECT 1 FROM staff_obligations "
            "WHERE case_no=%s AND status<>'cancelled' AND payout_history_exists=1 LIMIT 1",
            lock=lock,
        )
    )


_STAFF_SELF_PAY_BANK_EVIDENCE = (
    "FROM staff_payout_obligation_links l "
    "JOIN staff_payout_events e ON e.id=l.payout_event_id "
    "LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
)

# A legacy import is not itself a bank identity. Require a formal ordinary staff
# payout classification, same root allocation, and no conflicting purpose.
_LEGACY_SELF_PAY = (
    "b.format_id='legacy' AND b.classification_type IN ('staff_payout','staff_salary') "
    "AND o.status<>'cancelled' AND o.direction='payable_to_staff' "
    "AND o.obligation_kind='service_pay' "
    "AND LOWER(CONCAT_WS(' ',b.source_bank_account,b.summary,b.memo,b.classification_reason)) "
    "NOT REGEXP 'taishin|staff_legacy_subsidy|台新|臺新|補助|p台|r台' "
    "AND NOT EXISTS (SELECT 1 FROM finance_import_classification_events origin "
    "WHERE origin.finance_import_row_id=b.id "
    "AND LOWER(CONCAT_WS(' ',origin.reason,origin.evidence)) "
    "REGEXP 'taishin|staff_legacy_subsidy|台新|臺新|補助|p台|r台') "
    # A transfer fee may make the bank cash less than the credited amount, never more.
    "AND e.amount_ntd <= (SELECT SUM(credited.allocated_amount_ntd) "
    "FROM staff_payout_obligation_links credited WHERE credited.payout_event_id=e.id) "
    "AND (SELECT SUM(paid.allocated_amount_ntd) FROM staff_payout_obligation_links paid "
    "JOIN staff_payout_events paid_event ON paid_event.id=paid.payout_event_id "
    "WHERE paid.obligation_identity=o.obligation_identity AND paid_event.event_type='payout') "
    f"<= {effective_staff_obligation_amount('o')}"
)

_CONFIRMED_SELF_PAY = (
    "e.event_type='payout' AND e.staff_id=o.staff_id AND (b.format_id='sinopac' OR ("
    + _LEGACY_SELF_PAY + ")) "
    "AND b.direction='outgoing' AND b.reconciliation_status<>'excluded' "
    "AND COALESCE(b.summary,'')<>'人工補登' "
    "AND NOT EXISTS (SELECT 1 FROM staff_payout_obligation_links other "
    "JOIN staff_obligations other_owner ON other_owner.obligation_identity=other.obligation_identity "
    "WHERE other.payout_event_id=e.id AND other_owner.case_no<>o.case_no)"
)


def has_settled_subsidy_return(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Include prior subsidy events even when a later reversal netted them to zero."""
    return _case_has_fact(
        cursor, case_no,
        "SELECT 1 FROM client_ledger_entries WHERE case_no=%s AND "
        "entry_type IN ('subsidy_return','subsidy_advance','subsidy_return_reversal',"
        "'subsidy_advance_reversal') LIMIT 1",
        lock=lock,
    )


def has_self_pay_staff_payout(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    return _case_has_fact(
        cursor, case_no,
        "SELECT 1 " + _STAFF_SELF_PAY_BANK_EVIDENCE
        + " JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
        "WHERE o.case_no=%s AND o.status<>'cancelled' AND (" + _CONFIRMED_SELF_PAY + ") LIMIT 1",
        lock=lock,
    )


def has_only_verified_self_pay_funding(
    cursor: DictCursor, case_no: str, *, lock: bool, require_paid: bool,
) -> bool:
    """Certify no protected subsidy lineage; do not infer never paid from a zero net."""
    if _subsidy_plan_hard_freeze(cursor, case_no, lock=lock):
        return False
    blockers = (
        "SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s LIMIT 1",
        _HISTORICAL_STAFF_PAYOUT,
        "SELECT 1 FROM historical_staff_payout_projections p JOIN staff_obligations o "
        "ON o.obligation_identity=p.obligation_identity WHERE o.case_no=%s LIMIT 1",
        "SELECT 1 FROM historical_staff_payout_obligation_links l JOIN staff_obligations o "
        "ON o.obligation_identity=l.obligation_identity WHERE o.case_no=%s LIMIT 1",
        "SELECT 1 " + _STAFF_SELF_PAY_BANK_EVIDENCE
        + " JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
        "WHERE o.case_no=%s AND NOT COALESCE((" + _CONFIRMED_SELF_PAY + "), FALSE) LIMIT 1",
        "SELECT 1 FROM staff_obligations o WHERE o.case_no=%s AND o.payout_history_exists=1 "
        "AND NOT EXISTS (SELECT 1 FROM staff_payout_obligation_links l "
        "WHERE l.obligation_identity=o.obligation_identity) LIMIT 1",
    )
    if has_settled_subsidy_return(cursor, case_no, lock=lock):
        return False
    if any(_case_has_fact(cursor, case_no, sql, lock=lock) for sql in blockers):
        return False
    return not require_paid or has_self_pay_staff_payout(cursor, case_no, lock=lock)


__all__ = [
    "ACCOUNTING_FREEZE_REMINDER",
    "has_client_manual_override",
    "has_paid_subsidy_installment",
    "has_staff_manual_override",
    "has_staff_principal_control",
    "staff_principal_control_predicate",
    "has_only_verified_self_pay_funding",
    "has_staff_payout_history",
    "has_self_pay_staff_payout",
    "has_settled_subsidy_return",
    "is_case_accounting_intervened",
    "is_staff_payroll_accounting_frozen",
    "is_subsidy_plan_accounting_frozen",
]
