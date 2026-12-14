"""MySQL writer for staff payable maintenance within the caller's transaction."""

from collections.abc import Mapping
from datetime import date
from typing import Any

from infrastructure.mysql.accounting_freeze import staff_principal_control_predicate
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    selectable_staff_obligation,
    staff_obligation_funding_not_held,
)


def lock_staff_payable_refresh_roots(cursor: Any, case_no: str) -> tuple[Mapping[str, Any], ...]:
    """Load the owner rows and the common principal-control fact under lock."""
    cursor.execute(
        "SELECT o.obligation_identity,o.due_date,o.payout_history_exists,"
        f"{effective_staff_obligation_amount('o')} AS effective_total,"
        f"{staff_obligation_funding_not_held('o')} AS funding_not_held,"
        f"COALESCE({staff_principal_control_predicate('c')},0) AS principal_controlled,"
        "p.obligation_amount_ntd,p.net_paid_ntd,p.balance_ntd,p.status AS projected_status,"
        "EXISTS(SELECT 1 FROM staff_payout_obligation_links l WHERE l.obligation_identity=o.obligation_identity) AS linked,"
        "EXISTS(SELECT 1 FROM historical_staff_payout_projections h "
        "WHERE h.obligation_identity=o.obligation_identity) AS historical "
        "FROM staff_obligations o "
        "LEFT JOIN payroll_amount_controls c ON c.obligation_identity=o.obligation_identity "
        "LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
        f"WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status='open' AND {selectable_staff_obligation('o')} "
        "ORDER BY o.obligation_identity FOR UPDATE",
        (case_no,),
    )
    return tuple(cursor.fetchall())


def staff_payable_refresh_is_protected(row: Mapping[str, Any]) -> bool:
    return bool(row["principal_controlled"] or row["historical"] or row["projected_status"] == "completed")


def write_staff_payable_refresh(
    cursor: Any, row: Mapping[str, Any], *, due_date: date | None,
    installments: list[tuple[int, date | None, str]], projection: tuple[int, int, str] | None,
) -> None:
    """Apply a maintenance plan from locked facts, without committing or moving cash."""
    if staff_payable_refresh_is_protected(row):
        raise ValueError("staff_obligation_frozen")
    identity = row["obligation_identity"]
    if due_date is not None:
        cursor.execute("UPDATE staff_obligations SET due_date=%s WHERE obligation_identity=%s", (due_date, identity))
    for amount, due, kind in installments:
        cursor.execute(
            "UPDATE staff_obligation_installments SET amount_ntd=%s,due_date=%s "
            "WHERE obligation_identity=%s AND funding_kind=%s",
            (amount, due, identity, kind),
        )
    if projection is not None:
        cursor.execute(
            "UPDATE staff_payable_projections SET obligation_amount_ntd=%s,balance_ntd=%s,status=%s "
            "WHERE obligation_identity=%s", (*projection, identity),
        )
