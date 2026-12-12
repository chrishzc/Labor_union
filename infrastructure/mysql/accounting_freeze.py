"""Shared MySQL predicates for accounting history and manual intervention."""
from __future__ import annotations

from pymysql.cursors import DictCursor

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


def is_subsidy_plan_accounting_frozen(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Protect cross-owner subsidy changes after a prior freeze or intervention."""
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
        or _case_has_fact(cursor, case_no, _STAFF_PAYOUT_LINK, lock=lock)
        or _case_has_fact(cursor, case_no, _HISTORICAL_STAFF_PAYOUT, lock=lock)
        or _case_has_fact(
            cursor, case_no,
            "SELECT 1 FROM staff_obligations "
            "WHERE case_no=%s AND status<>'cancelled' AND payout_history_exists=1 LIMIT 1",
            lock=lock,
        )
    )


__all__ = [
    "ACCOUNTING_FREEZE_REMINDER",
    "has_client_manual_override",
    "has_paid_subsidy_installment",
    "has_staff_manual_override",
    "has_staff_payout_history",
    "is_case_accounting_intervened",
    "is_staff_payroll_accounting_frozen",
    "is_subsidy_plan_accounting_frozen",
]
