"""Global §2.3: root version compare-and-swap rejects stale owner writes.

The local port evaluates the actual root UPDATE against SQLite. Unrelated reads
and event/projection writes are synthetic; the paired disposable MySQL suite
exercises the same roots and complete owner transactions with real tables.
"""
from datetime import date
import sqlite3

import pytest

from domains.client_finance.difference_resolution import ClientDifferenceConflict
from domains.payroll.amount_correction import PayrollAmountConflict
from infrastructure.mysql import client_difference_repository as client
from infrastructure.mysql import order_terms_read_model
from infrastructure.mysql import payroll_amount_correction_repository as payroll
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from subsystems.payroll.amount_correction import HistoricalUnpaidPayableCommand, PayrollAmountApplication


class _OwnerPort:
    def __init__(self, table, stale):
        self.table = table
        self.stale = stale
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute(f"CREATE TABLE {table}(case_no TEXT PRIMARY KEY, aggregate_version INTEGER)")
        self.db.execute(f"INSERT INTO {table} VALUES('fixture', 3)")
        self.db.execute("CREATE TABLE mutations(sql TEXT)")
        self.db.commit()
        self.rowcount = 0
        self.lastrowid = 0

    def begin(self):
        self.db.execute("BEGIN")

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, sql, parameters=()):
        if sql.startswith(f"UPDATE {self.table} SET aggregate_version="):
            if self.stale:
                # A mismatched current root at the final write: do not conflate
                # this injected conflict with a concurrent MySQL lock race.
                self.db.execute(f"UPDATE {self.table} SET aggregate_version=8")
            result = self.db.execute(sql.replace("%s", "?"), parameters)
            self.rowcount = result.rowcount
            self._rows = []
        elif sql.startswith(f"SELECT aggregate_version FROM {self.table} "):
            self._rows = self.db.execute(f"SELECT aggregate_version FROM {self.table}").fetchall()
        elif sql.startswith("SELECT status FROM orders"):
            self._rows = [{"status": "歷史訂單－服務完成"}]
        elif sql.startswith("SELECT "):
            self._rows = []
        else:
            self._rows = []
            result = self.db.execute("INSERT INTO mutations VALUES(?)", (sql,))
            self.rowcount = 1
            self.lastrowid = result.lastrowid

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return tuple(self._rows)

    def snapshot(self):
        return (
            self.db.execute(f"SELECT aggregate_version FROM {self.table}").fetchone()[0],
            tuple(row[0] for row in self.db.execute("SELECT sql FROM mutations ORDER BY rowid")),
        )


@pytest.mark.parametrize("stale", [False, True])
def test_subsidy_refund_root_cas(monkeypatch, stale):
    port = _OwnerPort("client_finance_accounts", stale)
    monkeypatch.setattr(client, "query_unpaid_subsidy_return_adjustment", lambda *_a, **_kw: {
        "case_no": "fixture", "obligation_identity": "refund", "current_event_id": 17,
        "nominal": 1000, "due_date": date(2027, 1, 1),
    })

    def apply():
        with MySqlUnitOfWork(port) as work:
            with port.cursor() as cursor:
                client.correct_unpaid_subsidy_return(cursor, "fixture", "refund", 900, 17, "key", "synthetic")
            work.commit()

    if stale:
        with pytest.raises(ClientDifferenceConflict, match="subsidy_return_adjustment_stale"):
            apply()
        assert port.snapshot() == (3, ())
    else:
        apply()
        version, mutations = port.snapshot()
        assert version == 4
        assert len(mutations) == 3
        assert "client_finance_outbox" in mutations[-1]


@pytest.mark.parametrize("stale", [False, True])
def test_historical_unpaid_accounting_repair_root_cas(monkeypatch, stale):
    port = _OwnerPort("payroll_case_accounts", stale)
    monkeypatch.setattr(order_terms_read_model, "select_scheduling_aggregate", lambda *_a, **_kw: None)
    monkeypatch.setattr(order_terms_read_model, "select_current_assignments", lambda *_a: [
        {"id": 7, "staff_id": 8},
    ])
    command = HistoricalUnpaidPayableCommand(
        "fixture", 8, None, None, 900, date(2027, 1, 1), "synthetic evidence", "key", "synthetic",
    )
    app = PayrollAmountApplication(payroll.MySqlPayrollAmountRepository(port), lambda: MySqlUnitOfWork(port))
    if stale:
        with pytest.raises(PayrollAmountConflict, match="payroll_amount_stale"):
            app.record_historical_unpaid(command)
        assert port.snapshot() == (3, ())
    else:
        app.record_historical_unpaid(command)
        version, mutations = port.snapshot()
        assert version == 4
        assert any("staff_obligation_events" in sql for sql in mutations)
        assert any("staff_obligations" in sql for sql in mutations)
        assert "payroll_outbox" in mutations[-1]
