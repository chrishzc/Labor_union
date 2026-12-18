"""MySQL adapter for the canonical staff payout self-service read model."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal

from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    effective_staff_obligation_balance,
)
from subsystems.staff_payables.staff_payout_self_service_query import (
    StaffPayoutItemView,
    StaffPayoutTransactionView,
)


class MySqlStaffPayoutSelfServiceRepository:
    def __init__(self, connection) -> None:
        self._connection = connection

    def query_by_staff_and_payment_month(
        self, staff_id: int, year: int, month: int
    ) -> tuple[StaffPayoutItemView, ...]:
        start = date(year, month, 1)
        end = date(year, month, monthrange(year, month)[1])
        with self._connection.cursor() as cursor:
            units, portion_units = _load_units(cursor, staff_id)
            selected = {
                key: unit for key, unit in units.items()
                if unit["due_date"] is not None and start <= unit["due_date"] <= end
            }
            if not selected:
                return ()
            transactions = _load_transactions(cursor, staff_id, portion_units)
        return _items(selected, transactions)

    def query_unscheduled_by_staff(
        self, staff_id: int
    ) -> tuple[StaffPayoutItemView, ...]:
        with self._connection.cursor() as cursor:
            units, portion_units = _load_units(cursor, staff_id)
            selected = {
                key: unit for key, unit in units.items() if unit["due_date"] is None
            }
            if not selected:
                return ()
            transactions = _load_transactions(cursor, staff_id, portion_units)
        return _items(selected, transactions)


def _load_units(cursor, staff_id):
    """Aggregate payable units by their formed payment date.

    An obligation with formed funding installments is attributed month by
    month through the payout owner's funding-portion projection (the same
    reading the accounts-payable export uses). Only an obligation without
    installments, or whose portions cannot be confirmed against its settled
    links, falls back to the main obligation's due date and projection
    totals, preserving its existing visibility instead of guessing a split.
    """
    from infrastructure.mysql.staff_payout_repository import (
        query_staff_funding_portions,
    )

    cursor.execute(_OBLIGATIONS_SQL, (staff_id,))
    units = {}
    portion_units = {}
    for row in cursor.fetchall():
        identity = str(row["obligation_identity"])
        root_settled = bool(row.get("root_settled"))
        historical_settled = bool(row.get("historical_settled"))
        externally_settled = root_settled or historical_settled
        anomaly = False if externally_settled else str(row["projection_status"]) == "anomaly"
        portions = ()
        if row["has_installments"]:
            portions = query_staff_funding_portions(
                cursor, identity,
                settled_total=int(row["net_paid_ntd"]),
                amount_total=int(row["effective_total_ntd"]),
            )
        if portions and all(portion.remaining_ntd is not None for portion in portions):
            for portion in portions:
                if portion.amount_ntd <= 0:
                    continue
                due_date = _date(portion.due_date) if portion.due_date is not None else None
                key = (int(row["assignment_id"]), str(row["case_no"]), due_date)
                portion_units[(identity, portion.funding_kind)] = key
                paid = portion.amount_ntd if externally_settled else portion.settled_ntd
                remaining = 0 if externally_settled else portion.remaining_ntd
                _add_unit(units, key, row, portion.amount_ntd,
                          paid, remaining, anomaly)
        else:
            due_date = _date(row["due_date"]) if row["due_date"] is not None else None
            key = (int(row["assignment_id"]), str(row["case_no"]), due_date)
            total = int(row["total_payable_ntd"])
            net_paid = int(row["net_paid_ntd"])
            if externally_settled:
                root_settled_ntd = int(row.get("root_settled_ntd") or 0)
                paid = (
                    total
                    if (historical_settled or root_settled_ntd <= 0)
                    else min(total, net_paid + root_settled_ntd)
                )
                remaining = 0
            else:
                paid = net_paid
                remaining = int(row["balance_ntd"])
            _add_unit(units, key, row, total, paid, remaining, anomaly)
    return units, portion_units


def _add_unit(units, key, row, total, paid, remaining, anomaly):
    unit = units.setdefault(key, {
        "assignment_id": key[0],
        "case_no": key[1],
        "staff_id": int(row["staff_id"]),
        "due_date": key[2],
        "total": 0,
        "paid": 0,
        "remaining": 0,
        "anomaly": False,
    })
    unit["total"] += total
    unit["paid"] += paid
    unit["remaining"] += remaining
    unit["anomaly"] = unit["anomaly"] or anomaly


def _load_transactions(cursor, staff_id, portion_units):
    """Attach formal payout events to the unit their funding source owns.

    Bank-format attribution follows the payout owner's settlement reading:
    Sinopac formats settle the client portion, Taishin settles the subsidy
    portion, and a reversal inherits its original event's bank. Events on
    obligations without a confirmed portion split keep the main obligation's
    date key, as before.
    """
    cursor.execute(_TRANSACTIONS_SQL, (staff_id,))
    transactions = {}
    for row in cursor.fetchall():
        identity = str(row["obligation_identity"])
        kind = _funding_kind(row["format_id"])
        key = portion_units.get((identity, kind)) if kind else None
        if key is None:
            due_date = _date(row["due_date"]) if row["due_date"] is not None else None
            key = (int(row["assignment_id"]), str(row["case_no"]), due_date)
        event_type = str(row["event_type"])
        amount = Decimal(str(row["allocated_amount_ntd"]))
        if event_type in {"return", "reversal"}:
            amount = -amount
        transactions.setdefault(key, []).append(
            StaffPayoutTransactionView(
                transaction_type=event_type,
                transaction_status="succeeded",
                amount=amount,
                occurred_at=_date(row["occurred_on"]),
            )
        )
    return transactions


def _funding_kind(format_id):
    if format_id in {"sinopac", "legacy"}:
        return "client"
    if format_id == "taishin":
        return "subsidy"
    return None


def _items(units, transactions):
    ordered = sorted(
        units.values(),
        key=lambda unit: (
            unit["due_date"] is None,
            unit["due_date"] or date.min,
            unit["case_no"],
            unit["assignment_id"],
        ),
    )
    return tuple(_item(unit, transactions) for unit in ordered)


def _item(unit, transactions) -> StaffPayoutItemView:
    key = (unit["assignment_id"], unit["case_no"], unit["due_date"])
    unit_transactions = tuple(transactions.get(key, ()))
    payout_dates = [
        item.occurred_at
        for item in unit_transactions
        if item.transaction_type == "payout"
    ]
    if unit["anomaly"]:
        status = "anomaly"
    elif unit["remaining"] == 0:
        status = "completed"
    elif unit["paid"] > 0:
        status = "partially_paid"
    else:
        status = "payable"
    return StaffPayoutItemView(
        assignment_id=unit["assignment_id"],
        case_no=unit["case_no"],
        staff_id=unit["staff_id"],
        total_payable=Decimal(unit["total"]),
        amount_paid=Decimal(unit["paid"]),
        amount_remaining=Decimal(unit["remaining"]),
        due_date=unit["due_date"],
        paid_at=max(payout_dates) if payout_dates else None,
        payment_status=status,
        transactions=unit_transactions,
    )


def _date(value) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).split(" ", 1)[0])


_SELF_SERVICE_PAYABLE_FILTER = """
obligations.direction = 'payable_to_staff'
  AND obligations.obligation_identity NOT LIKE 'staff-handover:%%'
  AND obligations.status <> 'cancelled'
""".strip()


_OBLIGATIONS_SQL = f"""
SELECT obligations.assignment_id,
       obligations.case_no,
       obligations.staff_id,
       obligations.obligation_identity,
       obligations.due_date,
       {effective_staff_obligation_amount()} AS total_payable_ntd,
       COALESCE(projection.net_paid_ntd, 0) AS net_paid_ntd,
       {effective_staff_obligation_balance()} AS balance_ntd,
       COALESCE(projection.status, 'payable') AS projection_status,
       {effective_staff_obligation_amount("obligations")} AS effective_total_ntd,
       EXISTS(SELECT 1 FROM staff_obligation_installments installments
              WHERE installments.obligation_identity = obligations.obligation_identity) AS has_installments,
       NOT ({root_obligation_is_open_sql("obligations.case_no", "obligations.obligation_identity", include_legacy=True)}) AS root_settled,
       COALESCE((
           SELECT SUM(root_line.settled_ntd)
             FROM finance_case_accounting_markers m,
                  JSON_TABLE(
                    m.accounting_snapshot, '$.amounts[*]' COLUMNS (
                      line_identity VARCHAR(255) PATH '$.identity',
                      settled_ntd BIGINT PATH '$.root_settled_ntd' DEFAULT '0' ON EMPTY
                    )
                  ) root_line
            WHERE m.case_no = obligations.case_no
              AND CAST(root_line.line_identity AS BINARY) = CAST(obligations.obligation_identity AS BINARY)
              AND root_line.settled_ntd > 0
       ), 0) AS root_settled_ntd,
       (historical_confirmation.obligation_identity IS NOT NULL) AS historical_settled
FROM staff_obligations obligations
LEFT JOIN staff_payable_projections projection
  ON projection.obligation_identity = obligations.obligation_identity
LEFT JOIN historical_staff_payout_projections historical_confirmation
  ON historical_confirmation.obligation_identity = obligations.obligation_identity
 AND historical_confirmation.amount_snapshot_ntd = obligations.amount_due_ntd
 AND historical_confirmation.obligation_payroll_version = obligations.payroll_version
WHERE obligations.staff_id = %s
  AND {_SELF_SERVICE_PAYABLE_FILTER}
ORDER BY obligations.due_date ASC, obligations.case_no ASC,
         obligations.assignment_id ASC, obligations.obligation_identity ASC
"""


_TRANSACTIONS_SQL = f"""
SELECT obligations.obligation_identity,
       obligations.assignment_id,
       obligations.case_no,
       obligations.due_date,
       events.id AS payout_event_id,
       events.event_type,
       events.occurred_on,
       COALESCE(bank.format_id, original_bank.format_id) AS format_id,
       SUM(links.allocated_amount_ntd) AS allocated_amount_ntd
FROM staff_obligations obligations
JOIN staff_payout_obligation_links links
  ON links.obligation_identity = obligations.obligation_identity
JOIN staff_payout_events events
  ON events.id = links.payout_event_id
LEFT JOIN finance_import_rows bank
  ON bank.id = events.finance_import_row_id
LEFT JOIN staff_payout_events original
  ON original.id = events.reversal_of_event_id
LEFT JOIN finance_import_rows original_bank
  ON original_bank.id = original.finance_import_row_id
WHERE obligations.staff_id = %s
  AND {_SELF_SERVICE_PAYABLE_FILTER}
GROUP BY obligations.obligation_identity, obligations.assignment_id,
         obligations.case_no, obligations.due_date,
         events.id, events.event_type, events.occurred_on,
         COALESCE(bank.format_id, original_bank.format_id)
ORDER BY events.occurred_on ASC, events.id ASC
"""


__all__ = ["MySqlStaffPayoutSelfServiceRepository"]
