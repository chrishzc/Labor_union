"""Observable refund amounts and dates with an isolated SQL fixture."""
import json
import re
import sqlite3
from datetime import date
from types import SimpleNamespace

import pytest

from infrastructure.mysql.accounting_due_date import _sync_general_refunds
from infrastructure.mysql.client_finance_terms_writer import persist_subsidy_return_plan


class SQLiteCursor:
    """Execute adapter SQL, translating only MySQL parameter and lock syntax."""

    def __init__(self, db):
        self.cursor = db.cursor()

    def execute(self, sql, args):
        values = tuple(value.isoformat() if isinstance(value, date) else value for value in args)
        return self.cursor.execute(re.sub(r"\s+FOR UPDATE\b", "", sql).replace("%s", "?"), values)

    def __getattr__(self, name):
        return getattr(self.cursor, name)


@pytest.fixture
def refunds_db():
    with sqlite3.connect(":memory:") as db:
        db.row_factory = lambda cursor, row: dict(zip((col[0] for col in cursor.description), row))
        db.create_function("JSON_UNQUOTE", 1, lambda value: value)
        db.create_function("CONCAT", 2, lambda a, b: a + b)
        db.create_function("JSON_CONTAINS", 2, lambda array, item: bool(
            array and any(
                set(json.loads(item).items()) <= set(row.items()) for row in json.loads(array)
            )
        ))

        db.executescript("""
            CREATE TABLE finance_case_accounting_markers(case_no TEXT);
            CREATE TABLE historical_client_payment_obligation_links(obligation_identity TEXT);
            CREATE TABLE client_finance_accounts(case_no TEXT, aggregate_version INTEGER);
            CREATE TABLE client_finance_apply_receipts(case_no TEXT, result_snapshot TEXT);
            CREATE TABLE client_finance_amount_controls(obligation_identity TEXT, amount_mode TEXT,
                computed_ntd INTEGER, effective_ntd INTEGER);
            CREATE TABLE client_finance_noncash_events(target_identity TEXT, amount_ntd INTEGER, case_no TEXT);
            CREATE TABLE client_obligation_events(id INTEGER PRIMARY KEY, obligation_identity TEXT,
                case_no TEXT, obligation_type TEXT, direction TEXT, event_type TEXT,
                before_amount_ntd INTEGER, after_amount_ntd INTEGER, before_due_date TEXT,
                after_due_date TEXT, source_event_identity TEXT, source_obligation_identity TEXT,
                expected_account_version INTEGER, idempotency_key TEXT, actor TEXT, reason TEXT);
            CREATE TABLE client_obligations(obligation_identity TEXT, case_no TEXT,
                obligation_type TEXT, direction TEXT, source_obligation_identity TEXT, amount_due_ntd INTEGER,
                due_date TEXT, status TEXT, current_event_id INTEGER, projection_version INTEGER);
            CREATE TABLE client_ledger_entries(id INTEGER PRIMARY KEY, entry_type TEXT,
                reversal_of_entry_id INTEGER);
            CREATE TABLE client_ledger_obligation_allocations(
                ledger_entry_id INTEGER, obligation_identity TEXT, amount_ntd INTEGER);
            INSERT INTO client_finance_accounts VALUES ('case-1', 1);
            INSERT INTO client_obligation_events(id, obligation_identity, after_amount_ntd)
                VALUES (1, 'advance:case-1', 1000);
            INSERT INTO client_obligations VALUES ('advance:case-1','case-1','subsidy_return',
                'payable_to_client',NULL,600,NULL,'open',1,1);
        """)
        yield db


def _allocate_advance(db, reversal):
    db.execute("INSERT INTO client_ledger_entries VALUES (1, 'subsidy_advance', NULL)")
    db.execute("INSERT INTO client_ledger_obligation_allocations VALUES (1, 'advance:case-1', 400)")
    if reversal:
        db.execute("INSERT INTO client_ledger_entries VALUES (2, 'subsidy_advance_reversal', 1)")
        db.execute("INSERT INTO client_ledger_obligation_allocations VALUES (2, 'advance:case-1', 400)")


@pytest.mark.parametrize(("reversal", "remaining"), [(True, 1200), (False, 800)])
def test_terms_recalculation_subtracts_net_advance_after_reversal(refunds_db, monkeypatch, reversal, remaining):
    monkeypatch.setattr(
        "infrastructure.mysql.client_receipt_reconciliation_repository._insert_refund_recipient_snapshot",
        lambda *_args, **_kwargs: False,
    )
    _allocate_advance(refunds_db, reversal)
    command = SimpleNamespace(
        candidate=SimpleNamespace(
            case_no="case-1", actions=(), expected_account_version=1, resulting_account_version=2,
            subsidy_return_plan=SimpleNamespace(
                obligation_identity="advance:case-1", amount=SimpleNamespace(amount=1200),
                due_date=date(2026, 12, 15),
            ),
        ),
        actor=SimpleNamespace(actor_id="test"),
        idempotency_key=SimpleNamespace(value="change-1"),
        source_event_family="terms",
        source_event_id="change-1",
        reason="synthetic terms change",
    )

    assert persist_subsidy_return_plan(SQLiteCursor(refunds_db), command)
    assert refunds_db.execute(
        "SELECT amount_due_ntd, status, projection_version FROM client_obligations"
    ).fetchone() == {"amount_due_ntd": remaining, "status": "open", "projection_version": 2}


@pytest.mark.parametrize("history", ["advance", "reversed", "none"])
def test_due_date_repair_preserves_advance_history_even_when_net_is_zero(refunds_db, history):
    if history != "none":
        _allocate_advance(refunds_db, reversal=history == "reversed")

    changes = _sync_general_refunds(
        SQLiteCursor(refunds_db), "case-1", date(2026, 11, 21), cancelled=False,
        only_missing=True, actor="test", dry_run=False, include_subsidy_refunds=True,
    )

    assert refunds_db.execute("SELECT due_date, amount_due_ntd FROM client_obligations").fetchone() == {
        "due_date": "2027-01-15" if history == "none" else None, "amount_due_ntd": 600,
    }
    assert changes == (1 if history == "none" else 0)
