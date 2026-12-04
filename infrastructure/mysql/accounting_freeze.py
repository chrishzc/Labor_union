"""Shared MySQL predicate for intervened vs untouched standard accounting cases."""
from __future__ import annotations

from pymysql.cursors import DictCursor

from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER


def is_case_accounting_intervened(cursor: DictCursor, case_no: str, *, lock: bool = False) -> bool:
    """Return True when the case has any cash history, manual override, split, or frozen holiday total."""
    from infrastructure.mysql.holiday_repricing import (
        load_frozen_holiday_amounts,
        load_frozen_holiday_case_total,
    )

    if load_frozen_holiday_amounts(cursor, case_no, lock=lock) is not None:
        return True
    if load_frozen_holiday_case_total(cursor, case_no) is not None:
        return True
    suffix = " FOR UPDATE" if lock else ""
    queries = (
        "SELECT 1 FROM payroll_amount_controls c "
        "JOIN staff_obligations o ON o.obligation_identity=c.obligation_identity "
        "WHERE o.case_no=%s AND o.status<>'cancelled' AND c.amount_mode='manual' LIMIT 1",
        "SELECT 1 FROM client_finance_amount_controls c "
        "JOIN client_obligations o ON o.obligation_identity=c.obligation_identity "
        "WHERE o.case_no=%s AND o.status<>'cancelled' AND c.amount_mode='manual' LIMIT 1",
        "SELECT 1 FROM staff_obligation_installments i "
        "JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity "
        "WHERE o.case_no=%s AND o.status<>'cancelled' AND i.funding_kind='subsidy' AND i.amount_ntd>0 LIMIT 1",
    )
    for sql in queries:
        cursor.execute(sql + suffix, (case_no,))
        if cursor.fetchone() is not None:
            return True
    return False


def is_subsidy_plan_accounting_frozen(
    cursor: DictCursor,
    case_no: str,
    *,
    lock: bool = False,
) -> bool:
    """Return True when a prior freeze, manual edit, or staff payout bars auto-materializing subsidy plans."""
    from infrastructure.mysql.holiday_repricing import load_frozen_holiday_case_total

    if load_frozen_holiday_case_total(cursor, case_no) is not None:
        return True
    suffix = " FOR UPDATE" if lock else ""
    queries = (
        "SELECT 1 FROM order_terms_apply_receipts "
        "WHERE case_no=%s AND JSON_EXTRACT(result_snapshot,'$.accounting_freeze_reminder') IS NOT NULL "
        "LIMIT 1",
        "SELECT 1 FROM payroll_amount_controls c "
        "JOIN staff_obligations o ON o.obligation_identity=c.obligation_identity "
        "WHERE o.case_no=%s AND o.status<>'cancelled' AND c.amount_mode='manual' LIMIT 1",
        "SELECT 1 FROM client_finance_amount_controls c "
        "JOIN client_obligations o ON o.obligation_identity=c.obligation_identity "
        "WHERE o.case_no=%s AND o.status<>'cancelled' AND c.amount_mode='manual' LIMIT 1",
        "SELECT 1 FROM staff_payout_obligation_links l "
        "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
        "WHERE o.case_no=%s LIMIT 1",
        "SELECT 1 FROM staff_obligations "
        "WHERE case_no=%s AND status<>'cancelled' AND payout_history_exists=1 LIMIT 1",
    )
    for sql in queries:
        cursor.execute(sql + suffix, (case_no,))
        if cursor.fetchone() is not None:
            return True
    return False


__all__ = [
    "ACCOUNTING_FREEZE_REMINDER",
    "is_case_accounting_intervened",
    "is_subsidy_plan_accounting_frozen",
]
