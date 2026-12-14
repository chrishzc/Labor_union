"""Current collection notices require original receipt evidence (Client Finance § stages)."""
import sqlite3

import pytest

from infrastructure.mysql.client_ledger_allocation_sql import current_stage_receipt_total


@pytest.mark.parametrize("stage", ["first", "second"])
@pytest.mark.parametrize("case,kind,stays_current", [
    ("own", "reversal", False),
    ("foreign", "reversal", True),
    ("own", "refund_reversal", True),
])
def test_original_only_reversal_invalidates_both_stages_only_for_valid_origin(stage, case, kind, stays_current):
    class Cursor:
        def __init__(self, db):
            self.db = db

        def execute(self, statement, arguments):
            self.result = self.db.execute(statement.replace("%s", "?"), arguments)

        def fetchall(self):
            return self.result.fetchall()

        def fetchone(self):
            return self.result.fetchone()

    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript(
            "CREATE TABLE client_ledger_entries "
            "(id INT, case_no TEXT, entry_type TEXT, reconciliation_reference TEXT, reversal_of_entry_id INT);"
            "CREATE TABLE client_ledger_obligation_allocations "
            "(ledger_entry_id INT, obligation_identity TEXT, amount_ntd INT);"
            "INSERT INTO client_ledger_entries VALUES (1,'own','receipt','notice',NULL);"
        )
        db.execute("INSERT INTO client_ledger_obligation_allocations VALUES (1,?,500)", (stage,))
        db.execute("INSERT INTO client_ledger_entries VALUES (2,?,?,NULL,1)", (case, kind))
        assert current_stage_receipt_total(Cursor(db), "own", stage, "notice", suffix="") == (
            (500, 500) if stays_current else None
        )
