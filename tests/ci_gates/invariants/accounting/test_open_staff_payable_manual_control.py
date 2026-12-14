from datetime import date

import pytest

from infrastructure.mysql.open_staff_payable_refresh import refresh_open_staff_payables
from infrastructure.mysql.staff_payable_refresh_writer import (
    write_staff_payable_refresh,
)


class RefreshCursor:
    """In-memory cursor port for two open, unpaid, nonhistorical payables."""

    def __init__(self):
        self.rows = []
        self.writes = []
        self.old_due = date(2027, 1, 15)

    def execute(self, sql, params):
        if sql.startswith("SELECT o.obligation_identity,"):
            self.rows = []
            for key, manual in (("manual", True), ("automatic", False)):
                row = {
                    "obligation_identity": key, "due_date": self.old_due,
                    "payout_history_exists": False, "effective_total": 12000,
                    "funding_not_held": True, "projected_status": None,
                    "net_paid_ntd": 0, "linked": False, "historical": False,
                }
                if " AS principal_controlled" in sql:
                    row["principal_controlled"] = manual and "c.amount_mode='manual'" in sql
                else:
                    row["settlement_base_ntd"] = None
                self.rows.append(row)
        elif sql.startswith("SELECT 1 FROM staff_obligations evidence"):
            self.rows = []
        elif sql.startswith("SELECT funding_kind,"):
            self.rows = [{"funding_kind": "client", "amount_ntd": 12000, "due_date": self.old_due}]
        elif sql.startswith("UPDATE staff_"):
            self.writes.append(params)
        else:
            raise AssertionError(f"Unexpected refresh SQL: {sql}")

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return next(iter(self.rows), None)


def test_refresh_preserves_unpaid_manual_due_dates_without_freezing_peer():
    """03_Payroll_Domain.md §3.2 PAYROLL-DETAIL-FREEZE-01 protects manual roots and legs."""
    cursor = RefreshCursor()
    target = date(2027, 2, 15)
    order = {"case_no": "synthetic-case", "staff_payment_due_date": target}
    assert refresh_open_staff_payables(cursor, order, date(2027, 1, 31), target, dry_run=True) == (
        0, 1, 1, 0, 0,
    )
    assert cursor.writes == []
    assert refresh_open_staff_payables(cursor, order, date(2027, 1, 31), target, dry_run=False) == (
        0, 1, 1, 0, 0,
    )
    assert cursor.writes == [(target, "automatic"), (12000, target, "automatic", "client")]


def test_writer_cannot_update_a_controlled_row_even_if_passed_a_plan():
    """Payroll §3.2: an accidentally planned write cannot bypass principal control."""
    cursor = RefreshCursor()
    with pytest.raises(ValueError, match="^staff_obligation_frozen$"):
        write_staff_payable_refresh(
            cursor, {"obligation_identity": "manual", "principal_controlled": True},
            due_date=date(2027, 2, 15), installments=[(12000, date(2027, 2, 15), "client")], projection=None,
        )
    assert cursor.writes == []
