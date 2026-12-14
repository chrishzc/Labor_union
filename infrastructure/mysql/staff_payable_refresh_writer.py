"""MySQL writer for staff payable maintenance within the caller's transaction."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from domains.payroll.installments import PayrollInstallment
from infrastructure.mysql.accounting_freeze import (
    StaffDetailMutability, StaffObligationMutability, classify_staff_obligation_mutability,
)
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


def permits_unpaid_controlled_funding_repair(
    principal: StaffDetailMutability, portion: StaffDetailMutability,
) -> bool:
    return principal.reason_code == portion.reason_code == "payroll_amount_controlled"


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
            kind not in portions or not (
                portions[kind].decision.mutable
                or permits_unpaid_controlled_funding_repair(principal, portions[kind].decision)
                and due == portions[kind].due_date
            )
            for _, due, kind in installments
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

    def apply_funding(
        self, identity: str, portions: Sequence[PayrollInstallment], *,
        preserve_off_cycle: bool = False, closed_in_transaction: bool = False,
    ) -> None:
        """Apply the complete installment diff to one existing principal."""
        if not portions:
            return
        prior = {part.funding_kind: part for part in self.mutability.installments.get(identity, ())}
        proposed = {part.funding_kind: part for part in portions}
        if len(proposed) != len(portions):
            raise SettlementReviewRequired("staff_installment_funding_ambiguous")
        status = "cancelled" if closed_in_transaction else "open"
        self.cursor.execute(
            f"SELECT {effective_staff_obligation_amount('o')} AS effective_total "
            "FROM staff_obligations o WHERE o.obligation_identity=%s AND o.status=%s FOR UPDATE", (identity, status),
        )
        root = self.cursor.fetchone()
        if (root is None or identity not in self.mutability.obligations
                or closed_in_transaction and (
                    not self.mutability.decision(identity).mutable
                    or int(root["effective_total"]) != 0
                    or any(part.amount != 0 or part.funding_kind not in prior for part in portions)
                )):
            raise SettlementReviewRequired("staff_obligation_frozen")
        staged = {kind: part.amount_ntd for kind, part in prior.items()}
        writes = []
        for kind, part in proposed.items():
            old = prior.get(kind)
            due_date = part.due_date
            if old is not None and preserve_off_cycle and old.due_date is not None and old.due_date.day != 15:
                due_date = old.due_date
            if old is not None and (old.amount_ntd, old.due_date) == (part.amount, due_date):
                continue
            decision = old.decision if old is not None else self.mutability.decision(identity)
            if not decision.mutable:
                raise SettlementReviewRequired("staff_obligation_frozen")
            staged[kind] = part.amount
            writes.append((identity, kind, part.amount, due_date))
        if not writes:
            return
        if sum(staged.values()) != int(root["effective_total"]):
            raise SettlementReviewRequired("staff_installment_total_mismatch")
        self.cursor.executemany(
            "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
            "VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE amount_ntd=VALUES(amount_ntd),due_date=VALUES(due_date)",
            tuple(writes),
        )


_PROJECTION_UPSERT_SQL = (
    "INSERT INTO staff_payable_projections "
    "(obligation_identity,staff_id,obligation_amount_ntd,net_paid_ntd,"
    "balance_ntd,status,aggregate_version,current_event_id) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
    "ON DUPLICATE KEY UPDATE "
    "staff_id=VALUES(staff_id),"
    "obligation_amount_ntd=VALUES(obligation_amount_ntd),"
    "net_paid_ntd=VALUES(net_paid_ntd),"
    "balance_ntd=VALUES(balance_ntd),status=VALUES(status),"
    "aggregate_version=VALUES(aggregate_version),"
    "current_event_id=VALUES(current_event_id)"
)

def write_posted_staff_payable_projection(cursor: Any, values: tuple[Any, ...]) -> None:
    """Project new immutable payout evidence under the payout owner's locks."""
    cursor.execute(_PROJECTION_UPSERT_SQL, values)


_OPEN_STAFF_OBLIGATION_INSERT_SQL = (
    "INSERT INTO staff_obligations "
    "(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
    "direction,source_obligation_identity,amount_due_ntd,due_date,status,"
    "current_event_id,payroll_version,payout_history_exists) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'open',%s,%s,0)"
)


def insert_open_staff_obligation(
    cursor: Any, identity: str, assignment_id: int, case_no: str, staff_id: int,
    kind: str, direction: str, source_identity: str | None, amount: int, due_date: date | None,
    event_id: int, payroll_version: int,
) -> None:
    """Project one already-appended owner event; this entry never overwrites a root."""
    cursor.execute(_OPEN_STAFF_OBLIGATION_INSERT_SQL, (
        identity, assignment_id, case_no, staff_id, kind, direction, source_identity,
        amount, due_date, event_id, payroll_version,
    ))
