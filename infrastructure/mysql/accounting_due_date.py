"""Shared effective end-date and protected payout-evidence SQL."""

from __future__ import annotations

import re
from datetime import date
from typing import Any


def _identifier(alias: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias) is None:
        raise ValueError("invalid_sql_alias")
    return alias


def effective_end_date_sql(order_alias: str = "o") -> str:
    order = _identifier(order_alias)
    return (
        f"COALESCE({order}.actual_end_date, "
        "(SELECT MAX(due_work.work_date) FROM staff_schedule due_work "
        f"WHERE due_work.case_no={order}.case_no AND due_work.effective_marker=1 "
        f"AND due_work.is_work_day=1), {order}.end_date)"
    )


def staff_payout_evidence_sql(obligation_alias: str) -> str:
    row = _identifier(obligation_alias)
    return (
        f"({row}.status='settled' OR {row}.payout_history_exists=1 "
        "OR EXISTS (SELECT 1 FROM staff_payout_obligation_links due_link "
        f"WHERE due_link.obligation_identity={row}.obligation_identity) "
        "OR EXISTS (SELECT 1 FROM historical_staff_payout_projections due_historical "
        f"WHERE due_historical.obligation_identity={row}.obligation_identity) "
        "OR EXISTS (SELECT 1 FROM payroll_amount_controls due_control "
        f"WHERE due_control.obligation_identity={row}.obligation_identity "
        "AND due_control.settlement_base_ntd IS NOT NULL))"
    )


def select_effective_end_date(cursor: Any, case_no: str) -> date | None:
    cursor.execute(
        f"SELECT {effective_end_date_sql()} AS effective_end_date FROM orders o WHERE o.case_no=%s",
        (case_no,),
    )
    row = cursor.fetchone()
    return row["effective_end_date"] if row is not None else None
