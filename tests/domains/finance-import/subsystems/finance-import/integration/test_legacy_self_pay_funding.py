"""22A §2.2: ambiguous or protected cash cannot become refundable funding."""
import re
import sqlite3

import pytest

from infrastructure.mysql.accounting_freeze import has_only_verified_self_pay_funding


@pytest.mark.parametrize(
    ("mutation", "allowed"),
    [
        ("", True),
        ("UPDATE finance_import_rows SET format_id='taishin'", False),
        ("UPDATE finance_import_rows SET memo='臺新舊轉帳'", False),
        ("UPDATE finance_import_rows SET source_bank_account='Taishin'", False),
        ("UPDATE finance_import_rows SET classification_type='staff_legacy_subsidy'", False),
        ("UPDATE finance_import_rows SET classification_reason='taishin_staff_subsidy_identity_pending_preflight'", False),
        ("""INSERT INTO finance_import_classification_events VALUES(2,'staff_payout','canonical','["taishin_staff_subsidy_identity_pending_preflight"]')""", False),
        ("UPDATE finance_import_rows SET classification_type='pending'", False),
        ("UPDATE finance_import_rows SET reconciliation_status='excluded'", False),
        ("UPDATE finance_import_rows SET direction='incoming'", False),
        ("UPDATE finance_import_rows SET summary='人工補登'", False),
        ("UPDATE staff_payout_events SET event_type='reversal'", False),
        ("UPDATE staff_payout_events SET staff_id=2", False),
        ("UPDATE staff_obligations SET amount_due_ntd=35999", False),
        ("UPDATE staff_payout_events SET amount_ntd=36001", False),
        ("UPDATE staff_payout_events SET amount_ntd=35970", True),
        ("INSERT INTO finance_case_accounting_markers VALUES('test-582')", False),
        ("INSERT INTO payroll_amount_controls VALUES('same','manual',36000,NULL)", False),
        ("INSERT INTO client_ledger_entries VALUES('test-582','subsidy_return')", False),
        ("INSERT INTO client_ledger_entries VALUES('test-582','subsidy_return_reversal')", False),
        ("INSERT INTO staff_payout_obligation_links VALUES(1,'other',1)", False),
        ("INSERT INTO historical_staff_payout_events VALUES('test-582')", False),
    ],
)
def test_legacy_self_pay_requires_verified_formal_lineage(monkeypatch, mutation, allowed):
    from infrastructure.mysql import holiday_repricing

    # Run the real guard SQL against local tables. Only MySQL-only holiday JSON-table
    # expansion is stubbed; its freeze is tested independently via the source port.
    monkeypatch.setattr(holiday_repricing, "load_frozen_holiday_case_total", lambda *_: None)
    with sqlite3.connect(":memory:") as db:
        db.create_function("CONCAT_WS", -1, lambda sep, *parts: sep.join(p for p in parts if p is not None))
        db.create_function("regexp", 2, lambda pattern, value: bool(re.search(pattern, value)))
        db.create_function("JSON_CONTAINS_PATH", -1, lambda *_: 0)
        db.create_function("JSON_UNQUOTE", 1, lambda value: value)
        db.executescript("""
            CREATE TABLE staff_obligations (
                obligation_identity TEXT, case_no TEXT, staff_id INT, status TEXT, direction TEXT,
                obligation_kind TEXT, amount_due_ntd INT, payout_history_exists INT,
                source_obligation_identity TEXT
            );
            INSERT INTO staff_obligations VALUES
                ('same','test-582',1,'open','payable_to_staff','service_pay',36000,1,NULL),
                ('other','test-other',1,'open','payable_to_staff','service_pay',1,0,NULL);
            CREATE TABLE staff_payout_events (
                id INT, finance_import_row_id INT, event_type TEXT, staff_id INT, amount_ntd INT
            );
            INSERT INTO staff_payout_events VALUES (1,2,'payout',1,36000);
            CREATE TABLE staff_payout_obligation_links (
                payout_event_id INT, obligation_identity TEXT, allocated_amount_ntd INT
            );
            INSERT INTO staff_payout_obligation_links VALUES (1,'same',36000);
            CREATE TABLE finance_import_rows (
                id INT, format_id TEXT, classification_type TEXT, direction TEXT, reconciliation_status TEXT,
                summary TEXT, memo TEXT, source_bank_account TEXT, classification_reason TEXT
            );
            INSERT INTO finance_import_rows VALUES (2,'legacy','staff_salary','outgoing','reconciled',NULL,NULL,NULL,NULL);
            CREATE TABLE finance_import_classification_events (
                finance_import_row_id INT, classification_type TEXT, reason TEXT, evidence TEXT
            );
            CREATE TABLE order_terms_apply_receipts (id INTEGER PRIMARY KEY, case_no TEXT,result_snapshot TEXT);
            CREATE TABLE admin_command_receipts (id INTEGER PRIMARY KEY, command_family TEXT, result_snapshot TEXT);
            CREATE TABLE payroll_amount_controls (
                obligation_identity TEXT,amount_mode TEXT,effective_ntd INT,settlement_base_ntd INT
            );
            CREATE TABLE client_finance_amount_controls (obligation_identity TEXT,amount_mode TEXT);
            CREATE TABLE client_obligations (obligation_identity TEXT,case_no TEXT,status TEXT);
            CREATE TABLE client_ledger_entries (case_no TEXT,entry_type TEXT);
            CREATE TABLE finance_case_accounting_markers (case_no TEXT);
            CREATE TABLE historical_staff_payout_events (case_no TEXT);
            CREATE TABLE historical_staff_payout_projections (obligation_identity TEXT);
            CREATE TABLE historical_staff_payout_obligation_links (obligation_identity TEXT);
        """)
        if mutation:
            db.execute(mutation)

        class SqlAdapter:
            def execute(self, sql, parameters):
                self.result = db.execute(sql.removesuffix(" FOR UPDATE").replace("%s", "?").replace("%%", "%"), parameters)

            def fetchone(self):
                return self.result.fetchone()

        assert has_only_verified_self_pay_funding(SqlAdapter(), 'test-582', lock=True, require_paid=True) is allowed
