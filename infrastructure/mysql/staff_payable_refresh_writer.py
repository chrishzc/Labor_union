"""MySQL writer for staff payable maintenance within the caller's transaction."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from infrastructure.mysql.accounting_freeze import StaffObligationMutability, classify_staff_obligation_mutability
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    selectable_staff_obligation,
    staff_obligation_funding_not_held,
)


class SettlementReviewRequired(ValueError):
    """A proposed write would conflict with formal settlement evidence."""


def lock_staff_payable_refresh_roots(
    cursor: Any, case_no: str,
) -> tuple[tuple[Mapping[str, Any], ...], StaffObligationMutability]:
    cursor.execute("SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
    cursor.fetchone()
    mutability = classify_staff_obligation_mutability(cursor, case_no, lock=True)
    cursor.execute(
        "SELECT o.obligation_identity,o.due_date,"
        f"{effective_staff_obligation_amount('o')} AS effective_total,"
        f"{staff_obligation_funding_not_held('o')} AS funding_not_held,"
        "p.obligation_amount_ntd,p.net_paid_ntd,p.balance_ntd,p.status AS projected_status "
        "FROM staff_obligations o "
        "LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
        f"WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status='open' AND {selectable_staff_obligation('o')} "
        "ORDER BY o.obligation_identity FOR UPDATE",
        (case_no,),
    )
    return tuple(cursor.fetchall()), mutability


class StaffObligationWriter:
    """Apply a maintenance plan from locked owner facts, without committing."""

    def __init__(self, cursor: Any, mutability: StaffObligationMutability) -> None:
        self.cursor = cursor
        self.mutability = mutability

    def maintain(
        self, row: Mapping[str, Any], *, due_date: date | None,
        installments: Sequence[tuple[int, date | None, str]],
        projection: tuple[int, int, str] | None = None, dry_run: bool = False,
    ) -> None:
        identity = row["obligation_identity"]
        principal = self.mutability.decision(identity)
        if (due_date is not None or projection is not None) and not principal.mutable:
            raise SettlementReviewRequired("staff_obligation_frozen")
        portions = {part.funding_kind: part for part in self.mutability.installments.get(identity, ())}
        changed = {kind: amount for amount, _, kind in installments}
        if (len(changed) != len(installments) or any(
            kind not in portions or not portions[kind].decision.mutable for kind in changed
        )):
            raise SettlementReviewRequired("staff_obligation_frozen")
        if installments and sum(
            changed.get(kind, part.amount_ntd) for kind, part in portions.items()
        ) != int(row["effective_total"]):
            raise SettlementReviewRequired("staff_installment_total_mismatch")
        if dry_run:
            return
        if due_date is not None:
            self.cursor.execute("UPDATE staff_obligations SET due_date=%s WHERE obligation_identity=%s", (due_date, identity))
        for amount, due, kind in installments:
            self.cursor.execute(
                "UPDATE staff_obligation_installments SET amount_ntd=%s,due_date=%s "
                "WHERE obligation_identity=%s AND funding_kind=%s",
                (amount, due, identity, kind),
            )
        if projection is not None:
            self.cursor.execute(
                "UPDATE staff_payable_projections SET obligation_amount_ntd=%s,balance_ntd=%s,status=%s "
                "WHERE obligation_identity=%s", (*projection, identity),
            )
