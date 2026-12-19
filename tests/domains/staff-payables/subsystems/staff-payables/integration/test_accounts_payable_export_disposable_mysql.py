import os
import re
from dataclasses import replace
from datetime import date

import pymysql
import pytest

from infrastructure.mysql.accounts_payable_export_sources import (
    _STAFF_PAYABLES_SQL,
    MySqlStaffPayableExportSource,
    MySqlClientRefundExportSource,
    _staff_fact,
)
from scripts.bootstrap_disposable_mysql_schema import PROJECT_ROOT
from shared_kernel.money import MoneyNTD
from subsystems.staff_payables.accounts_payable_export import aggregate_accounts_payable_rows


DATABASE_BASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")
DATABASE = f"{DATABASE_BASE}_ap_export"
pytestmark = pytest.mark.skipif(
    not DATABASE_BASE and os.getenv("ACCOUNTS_PAYABLE_EXPORT_MYSQL_REQUIRED") != "1",
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)


@pytest.fixture(scope="module", autouse=True)
def require_disposable_mysql() -> None:
    if re.fullmatch(r"lu_test_[A-Za-z0-9_]+", DATABASE_BASE or "") is None or len(DATABASE) > 64:
        pytest.fail("accounts-payable export requires a valid disposable lu_test_* MySQL database name")
    if os.getenv("LABOR_UNION_TEST_MYSQL_HOST") not in {"localhost", "127.0.0.1", "::1"}:
        pytest.fail("accounts-payable export fixtures require a loopback MySQL server")


def test_formal_staff_payable_and_exact_historical_settlement_use_one_mysql_contract():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO staff(id,name,identity_card) VALUES (7,'月嫂甲','A123456789')"
            )
            cursor.execute(
                "INSERT INTO orders(case_no,staff_payment_due_date) VALUES ('CASE-1','2026-10-15')"
            )
            cursor.execute(
                "INSERT INTO staff_bank_accounts(id,staff_id,is_primary,bank_code,account_no) "
                "VALUES (1,7,1,'012','1234567890')"
            )
            cursor.execute(
                "INSERT INTO staff_obligations("
                "obligation_identity,case_no,staff_id,amount_due_ntd,due_date,direction,"
                "status,payroll_version) VALUES ("
                "'service:CASE-1:assignment:7','CASE-1',7,42000,'2026-10-15',"
                "'payable_to_staff','open',1)"
            )
            cursor.execute(_STAFF_PAYABLES_SQL, ("2026-10-01", "2026-10-31"))
            rows = cursor.fetchall()
            assert len(rows) == 1
            assert rows[0]["export_amount_ntd"] == 42_000

            cursor.execute(
                "INSERT INTO historical_staff_payout_projections("
                "obligation_identity,amount_snapshot_ntd,obligation_payroll_version,"
                "confirmation_kind) VALUES ("
                "'service:CASE-1:assignment:7',42000,1,'settled')"
            )
            cursor.execute(_STAFF_PAYABLES_SQL, ("2026-10-01", "2026-10-31"))
            rows = cursor.fetchall()
            assert len(rows) == 1
            assert rows[0]["export_amount_ntd"] == 42_000
            assert rows[0]["historical_confirmation_kind"] == "settled"

        case_items = MySqlStaffPayableExportSource(connection).load_case(
            "CASE-1", date(2026, 11, 15)
        )
        assert len(case_items) == 1
        assert case_items[0].disposition == "paid_or_settled"
        balance = case_items[0].balance
        assert balance is not None and balance.amount == 0
        assert case_items[0].effective_due_date == date(2026, 10, 15)

        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE staff_obligations SET amount_due_ntd=43000,payroll_version=2 "
                "WHERE obligation_identity='service:CASE-1:assignment:7'"
            )
            cursor.execute(_STAFF_PAYABLES_SQL, ("2026-10-01", "2026-10-31"))
            rows = cursor.fetchall()
            assert len(rows) == 1
            assert rows[0]["export_amount_ntd"] == 43_000
    finally:
        connection.close()
        _drop_database()


def test_partial_staff_balance_is_included_by_mysql_without_relisting_paid_or_blocked_items():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(id,name,identity_card) VALUES (7,'月嫂甲',''),(8,'月嫂乙','')")
            cursor.execute("INSERT INTO orders(case_no,staff_payment_due_date) VALUES ('CASE-P','2026-10-15')")
            cursor.execute(
                "INSERT INTO staff_bank_accounts(id,staff_id,is_primary,bank_code,account_no) "
                "VALUES (1,7,1,'012','TEST-ACCOUNT')"
            )
            rows = (
                ("partial", 7, "2026-10-15", "open", 1500, "partially_paid"),
                ("other-month", 7, "2026-09-15", "open", 1500, "partially_paid"),
                ("cancelled", 7, "2026-10-15", "cancelled", 1500, "partially_paid"),
                ("completed", 7, "2026-10-15", "open", 0, "completed"),
                ("zero-balance", 7, "2026-10-15", "open", 0, "partially_paid"),
                ("anomaly", 7, "2026-10-15", "open", 1500, "anomaly"),
                ("recovery", 7, "2026-10-15", "open", 1500, "recovery_required"),
                ("missing-account", 8, "2026-10-15", "open", 1500, "partially_paid"),
                ("payable", 7, "2026-10-15", "open", 1000, "payable"),
            )
            for identity, staff_id, due, state, balance, payout_status in rows:
                cursor.execute(
                    "INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,"
                    "due_date,direction,status,payroll_version) VALUES (%s,'CASE-P',%s,20000,%s,'payable_to_staff',%s,1)",
                    (identity, staff_id, due, state),
                )
                cursor.execute("INSERT INTO staff_payable_projections(obligation_identity,balance_ntd,status,net_paid_ntd) VALUES (%s,%s,%s,%s)",
                               (identity, balance, payout_status, 20000 - balance))
            cursor.execute(_STAFF_PAYABLES_SQL, (date(2026, 10, 1), date(2026, 10, 31)))
            result = cursor.fetchall()
            assert {row["obligation_identity"] for row in result} == {
                "partial", "completed", "zero-balance", "anomaly", "recovery", "missing-account", "payable",
            }
            exported = aggregate_accounts_payable_rows(tuple(_staff_fact(row) for row in result), ())
            assert len(exported) == 1
            assert exported[0].amount.amount == 80_000
            assert exported[0].obligation_identities == ("completed", "partial", "payable", "zero-balance")

            cursor.execute("UPDATE staff_payable_projections SET balance_ntd=500,net_paid_ntd=19500 WHERE obligation_identity='partial'")
            cursor.execute(_STAFF_PAYABLES_SQL, (date(2026, 10, 1), date(2026, 10, 31)))
            result = cursor.fetchall()
            exported = aggregate_accounts_payable_rows(tuple(_staff_fact(row) for row in result), ())
            assert exported[0].amount.amount == 80_000

            cursor.execute("UPDATE staff_payable_projections SET balance_ntd=0,net_paid_ntd=20000,status='completed' WHERE obligation_identity='partial'")
            cursor.execute(_STAFF_PAYABLES_SQL, (date(2026, 10, 1), date(2026, 10, 31)))
            result = cursor.fetchall()
            exported = aggregate_accounts_payable_rows(tuple(_staff_fact(row) for row in result), ())
            assert exported[0].amount.amount == 80_000
            assert exported[0].obligation_identities == ("completed", "partial", "payable", "zero-balance")
            cursor.execute("SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity='partial'")
            obligation = cursor.fetchone()
            assert obligation is not None and obligation["amount_due_ntd"] == 20_000
    finally:
        connection.close()
        _drop_database()


def test_payable_readers_and_export_use_adjusted_amount_with_or_without_a_prior_projection():
    from infrastructure.mysql.finance_import_repository import _load_client_and_staff_obligations
    from subsystems.finance_import.identity_maps import _staff_payout_candidates
    from infrastructure.mysql.staff_payout_repository import _query_obligation_rows
    from infrastructure.mysql.staff_payout_self_service_query_repository import _OBLIGATIONS_SQL

    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        _create_client_refund_schema(connection)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(id,name,identity_card) VALUES (7,'月嫂甲','A123456789')")
            cursor.execute("INSERT INTO orders(case_no,staff_payment_due_date) VALUES ('CASE-RATE','2026-10-15')")
            cursor.execute(
                "INSERT INTO staff_bank_accounts(id,staff_id,is_primary,bank_code,account_no) "
                "VALUES(1,7,1,'012','TEST-ACCOUNT')"
            )
            cursor.execute(
                "INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,"
                "due_date,direction,status,payroll_version) VALUES "
                "('rate-adjusted','CASE-RATE',7,18000,'2026-10-15','payable_to_staff','open',1)"
            )
            cursor.execute("INSERT INTO payroll_amount_controls VALUES ('rate-adjusted',NULL,15600)")
        due = date(2026, 10, 15)
        source = MySqlStaffPayableExportSource(connection)
        for paid, expected in ((0, 15600), (3000, 12600)):
            if paid:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "INSERT INTO staff_payable_projections VALUES ('rate-adjusted',15000,'partially_paid',18000,3000)"
                    )
            assert [row.amount.amount for row in source.load(due)] == [15600]
            audit = source.load_case("CASE-RATE", due)
            assert len(audit) == 1
            assert audit[0].amount_due == MoneyNTD(15600)
            assert audit[0].balance == MoneyNTD(expected)
            with connection.cursor() as cursor:
                rows = _query_obligation_rows(cursor, 7)
                assert len(rows) == 1
                assert (int(rows[0]['amount_due_ntd']), rows[0]['balance_ntd']) == (15600, expected)
                cursor.execute(_OBLIGATIONS_SQL, (7,))
                row = cursor.fetchone()
                assert row is not None
                assert (row['total_payable_ntd'], row['balance_ntd']) == (15600, expected)
                assert [candidate['amount_due_ntd'] for candidate in _staff_payout_candidates(cursor)] == [expected]
                [target] = _load_client_and_staff_obligations(cursor, ('rate-adjusted',), False)
                assert target.remaining_amount == MoneyNTD(expected)
        with connection.cursor() as cursor:
            # Original projections may still show a balance after a valid owner
            # amount change. Zero effective amount is not selectable, even then.
            cursor.execute("UPDATE staff_payable_projections SET net_paid_ntd=15600 WHERE obligation_identity='rate-adjusted'")
            assert _staff_payout_candidates(cursor) == ()
            assert _load_client_and_staff_obligations(cursor, ('rate-adjusted',), False) == ()
            cursor.execute("SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity='rate-adjusted'")
            assert cursor.fetchone() == {"amount_due_ntd": 18000}
    finally:
        connection.close()
        _drop_database()


def test_monthly_refunds_include_month_end_and_overdue_remaining_with_staff_payables():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        _create_client_refund_schema(connection)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients VALUES ('REFUND-1','Synthetic customer')")
            for identity, due, amount, scheduled, status in (
                ('overdue', '2026-09-30', 300, 300, 'open'),
                ('midmonth', '2026-10-16', 600, 600, 'open'),
                ('monthend', '2026-10-31', 1800, 3000, 'open'),
                ('nextmonth', '2026-11-01', 900, 900, 'open'),
                ('paid', '2026-10-15', 0, 700, 'settled'),
            ):
                _insert_client_refund_obligation(
                    cursor, identity, 'REFUND-1', 'refund', amount, scheduled, due, status,
                )
                cursor.execute("INSERT INTO client_refund_recipient_snapshots VALUES (%s,'004','000000000001')", (identity,))
            cursor.execute("INSERT INTO client_ledger_entries VALUES (1,'refund')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (1,'monthend',1200)")
            cursor.execute("INSERT INTO staff(id,name,identity_card) VALUES (7,'Synthetic caregiver','')")
            cursor.execute("INSERT INTO staff_bank_accounts(id,staff_id,is_primary,bank_code,branch_code,account_no) VALUES (1,7,1,'012','0345','synthetic-staff')")
            cursor.execute(
                "INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,"
                "due_date,direction,status,payroll_version) VALUES ('staff:1','STAFF-1',7,4200,'2026-10-15','payable_to_staff','open',1)"
            )
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        staff = MySqlStaffPayableExportSource(connection).load(date(2026, 10, 15))
        assert {item.obligation_identity for item in refunds} == {'midmonth', 'monthend', 'paid'}
        assert staff[0].bank_code == '0120345'
        assert {row.payment_type for row in aggregate_accounts_payable_rows(staff, refunds)} == {'staff_payable', 'client_refund'}
        assert sum(item.amount.amount for item in refunds) == 4300
        with connection.cursor() as cursor:
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=0,status='settled' WHERE obligation_identity='monthend'")
        settled_month = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        assert {item.obligation_identity for item in settled_month} == {'midmonth', 'monthend', 'paid'}
        assert sum(item.amount.amount for item in settled_month) == 4300
    finally:
        connection.close()
        _drop_database()



def test_mysql_export_separates_incomplete_refund_from_invalid_account():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        _create_client_refund_schema(connection)
        with connection.cursor() as cursor:
            for identity, case_no, account in (
                ("incomplete", "MISSING-RECIPIENT", ""),
                ("invalid", "INVALID-RECIPIENT", "synthetic-account"),
            ):
                cursor.execute("INSERT INTO clients VALUES (%s,'Synthetic customer')", (case_no,))
                _insert_client_refund_obligation(
                    cursor, identity, case_no, "refund", 1800, 3000, "2026-10-31", "open",
                )
                cursor.execute(
                    "INSERT INTO client_refund_recipient_snapshots VALUES (%s,'004',%s)",
                    (identity, account),
                )
            cursor.execute("INSERT INTO client_ledger_entries VALUES (1,'refund')")
            cursor.execute(
                "INSERT INTO client_ledger_obligation_allocations VALUES "
                "(1,'incomplete',1200),(1,'invalid',1200)"
            )
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        facts = {fact.obligation_identity: fact for fact in refunds}
        assert set(facts) == {"incomplete", "invalid"}
        assert facts["incomplete"].recipient_incomplete and not facts["incomplete"].payable
        assert facts["invalid"].anomaly and not facts["invalid"].recipient_incomplete
        rows = aggregate_accounts_payable_rows((), refunds)
        assert len(rows) == 1
        assert rows[0].case_numbers == ("MISSING-RECIPIENT",)
        assert rows[0].recipient_incomplete
        assert rows[0].bank_account == ""
        assert rows[0].amount.amount == 1800
    finally:
        connection.close()
        _drop_database()


def test_historical_accounting_marker_excludes_only_the_marked_case_from_mysql_export() -> None:
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        _create_client_refund_schema(connection)
        due = date(2026, 10, 15)
        cases = ("MARKED", "UNMARKED")
        refund_amounts = {"client_refund": 1200, "client_subsidy_return": 2400}
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(id,name,identity_card) VALUES (7,'Synthetic caregiver','')")
            cursor.execute("INSERT INTO staff_bank_accounts(id,staff_id,is_primary,bank_code,account_no) VALUES (1,7,1,'012','TEST-ACCOUNT')")
            cursor.execute("INSERT INTO orders(case_no) VALUES ('MARKED'),('UNMARKED')")
            cursor.execute(
                "INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,"
                "due_date,direction,status,payroll_version) VALUES "
                "('staff:marked','MARKED',7,4200,'2026-10-15','payable_to_staff','open',1),"
                "('staff:unmarked','UNMARKED',7,900,'2026-10-15','payable_to_staff','open',1)"
            )
            for case_no in cases:
                cursor.execute("INSERT INTO clients VALUES (%s, 'Synthetic customer')", (case_no,))
                for obligation_type, amount in (
                    ("refund", refund_amounts["client_refund"]),
                    ("subsidy_return", refund_amounts["client_subsidy_return"]),
                ):
                    identity = f"{case_no}:{obligation_type}"
                    _insert_client_refund_obligation(
                        cursor, identity, case_no, obligation_type, amount, amount, due, 'open',
                    )
                    cursor.execute(
                        "INSERT INTO client_refund_recipient_snapshots VALUES (%s,'004','000000000001')",
                        (identity,),
                    )
        source = MySqlStaffPayableExportSource(connection)
        refunds = MySqlClientRefundExportSource(connection)
        assert {item.case_no: item.amount.amount for item in source.load(due)} == {
            "MARKED": 4200, "UNMARKED": 900,
        }
        assert {
            (row.case_numbers, row.payment_type): row.amount.amount
            for row in aggregate_accounts_payable_rows((), refunds.load(due))
        } == {((case_no,), kind): amount for case_no in cases for kind, amount in refund_amounts.items()}

        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers"
                "(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
                "VALUES ('MARKED','Synthetic historical marker','fixture','{}','{}','export-marker')"
            )

        exported = aggregate_accounts_payable_rows(source.load(due), ())
        assert len(exported) == 1
        assert exported[0].case_numbers == ("MARKED", "UNMARKED")
        assert exported[0].obligation_identities == ("staff:marked", "staff:unmarked")
        assert exported[0].amount.amount == 5100
        assert {
            (row.case_numbers, row.payment_type): row.amount.amount
            for row in aggregate_accounts_payable_rows((), refunds.load(due))
        } == {((case_no,), kind): amount for case_no in cases for kind, amount in refund_amounts.items()}
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,amount_due_ntd FROM staff_obligations WHERE obligation_identity='staff:marked'")
            assert cursor.fetchone() == {"status": "open", "amount_due_ntd": 4200}
    finally:
        connection.close()
        _drop_database()


def _create_minimum_schema(connection):
    statements = (
        "CREATE TABLE staff(id BIGINT PRIMARY KEY,name VARCHAR(100),identity_card VARCHAR(20),union_no VARCHAR(50))",
        "CREATE TABLE orders(case_no VARCHAR(50) PRIMARY KEY,staff_payment_due_date DATE NULL,status VARCHAR(50) DEFAULT '訂單完成')",
        "CREATE TABLE scheduling_aggregates(case_no VARCHAR(50) PRIMARY KEY,aggregate_version BIGINT,generation_counter BIGINT,effective_generation_id BIGINT)",
        "CREATE TABLE case_staff_assignments(id BIGINT PRIMARY KEY,case_no VARCHAR(50),staff_id BIGINT,assignment_sequence INT,"
        "assigned_start_date DATE,assigned_end_date DATE,status VARCHAR(30),generation_id BIGINT)",
        "CREATE TABLE historical_order_adoption_receipts(id BIGINT PRIMARY KEY,case_no VARCHAR(50),outcome VARCHAR(30))",
        "CREATE TABLE historical_order_pairing_evidence(receipt_id BIGINT,assignment_id BIGINT,staff_id BIGINT)",
        "CREATE TABLE historical_service_day_projections(case_no VARCHAR(50) PRIMARY KEY,current_event_id BIGINT)",
        "CREATE TABLE historical_service_day_items(event_id BIGINT,assignment_id BIGINT,staff_id BIGINT)",
        "CREATE TABLE order_lifecycle_state_events(id BIGINT PRIMARY KEY,case_no VARCHAR(50),"
        "trigger_event VARCHAR(100),facts_snapshot JSON)",
        "CREATE TABLE staff_obligations("
        "obligation_identity VARCHAR(191) PRIMARY KEY,case_no VARCHAR(50),staff_id BIGINT,assignment_id BIGINT,"
        "amount_due_ntd INT,due_date DATE,direction VARCHAR(50),status VARCHAR(30),"
        "payroll_version INT,current_event_id BIGINT,source_obligation_identity VARCHAR(191))",
        "CREATE TABLE staff_obligation_installments(obligation_identity VARCHAR(191),"
        "funding_kind VARCHAR(20),amount_ntd INT,due_date DATE,PRIMARY KEY(obligation_identity,funding_kind))",
        "CREATE TABLE payroll_amount_controls(obligation_identity VARCHAR(191) PRIMARY KEY,"
        "settlement_base_ntd INT,effective_ntd INT)",
        "CREATE TABLE staff_payable_projections("
        "obligation_identity VARCHAR(191) PRIMARY KEY,balance_ntd INT,status VARCHAR(30),"
        "obligation_amount_ntd INT,net_paid_ntd INT)",
        "CREATE TABLE historical_staff_payout_projections("
        "id BIGINT AUTO_INCREMENT PRIMARY KEY,obligation_identity VARCHAR(191),"
        "amount_snapshot_ntd INT,obligation_payroll_version INT,"
        "confirmation_kind VARCHAR(30))",
        "CREATE TABLE staff_bank_accounts("
        "id BIGINT PRIMARY KEY,staff_id BIGINT,is_primary TINYINT,"
        "bank_code VARCHAR(10),branch_code VARCHAR(10) DEFAULT NULL,account_no VARCHAR(50))",
    )
    with connection.cursor() as cursor:
        marker_schema = PROJECT_ROOT / "db" / "schema_parts" / "241_finance_case_accounting_markers.sql"
        cursor.execute(marker_schema.read_text(encoding="utf-8"))
        for statement in statements:
            cursor.execute(statement)


def _create_client_refund_schema(connection):
    statements = (
        "CREATE TABLE clients(case_no VARCHAR(50) PRIMARY KEY,name VARCHAR(100))",
        "CREATE TABLE client_obligation_events(id BIGINT AUTO_INCREMENT PRIMARY KEY,after_amount_ntd INT)",
        "CREATE TABLE client_obligations(obligation_identity VARCHAR(191) PRIMARY KEY,case_no VARCHAR(50),"
        "obligation_type VARCHAR(30),amount_due_ntd INT,due_date DATE,direction VARCHAR(30),status VARCHAR(30),"
        "current_event_id BIGINT)",
        "CREATE TABLE client_refund_recipient_snapshots(refund_obligation_identity VARCHAR(191),"
        "bank_code VARCHAR(10),bank_account VARCHAR(50))",
        "CREATE TABLE client_ledger_entries(id BIGINT PRIMARY KEY,entry_type VARCHAR(40))",
        "CREATE TABLE client_ledger_obligation_allocations(ledger_entry_id BIGINT,"
        "obligation_identity VARCHAR(191),amount_ntd INT)",
    )
    with connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


def _insert_client_refund_obligation(
    cursor,
    identity: str,
    case_no: str,
    obligation_type: str,
    amount_due: int,
    scheduled_amount: int,
    due_date: str | date,
    status: str,
) -> None:
    cursor.execute("INSERT INTO client_obligation_events(after_amount_ntd) VALUES (%s)", (scheduled_amount,))
    event_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_obligations VALUES (%s,%s,%s,%s,%s,'payable_to_client',%s,%s)",
        (identity, case_no, obligation_type, amount_due, due_date, status, event_id),
    )


def _admin_connection():
    return pymysql.connect(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def _create_database():
    connection = _admin_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE `{DATABASE}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    finally:
        connection.close()


def _drop_database():
    connection = _admin_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{DATABASE}`")
    finally:
        connection.close()


def _connection():
    return pymysql.connect(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        database=DATABASE,
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def test_partial_refund_write_then_export_lists_remaining_once_and_reversal_reopens():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        with connection.cursor() as cursor:
            _create_client_refund_schema(connection)
            cursor.execute("INSERT INTO clients VALUES ('REFUND-W','Synthetic customer')")
            _insert_client_refund_obligation(
                cursor, 'refund-w', 'REFUND-W', 'refund', 3000, 3000, '2026-10-15', 'open',
            )
            cursor.execute("INSERT INTO client_refund_recipient_snapshots VALUES ('refund-w','004','000000000001')")
            # Partial refund write: ledger allocation 1200, writer keeps amount_due at the 1800 remainder.
            cursor.execute("INSERT INTO client_ledger_entries VALUES (1,'refund')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (1,'refund-w',1200)")
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=1800 WHERE obligation_identity='refund-w'")
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        assert [(item.obligation_identity, item.amount.amount) for item in refunds] == [('refund-w', 3000)]
        # Full refund write settles the obligation; monthly export still keeps its scheduled amount.
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO client_ledger_entries VALUES (2,'refund')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (2,'refund-w',1800)")
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=0,status='settled' WHERE obligation_identity='refund-w'")
        assert [(item.obligation_identity, item.amount.amount) for item in MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))] == [('refund-w', 3000)]
        # Reversal keeps the scheduled 3000 in the monthly export.
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO client_ledger_entries VALUES (3,'refund_reversal')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (3,'refund-w',500)")
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=500,status='open' WHERE obligation_identity='refund-w'")
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        assert [(item.obligation_identity, item.amount.amount) for item in refunds] == [('refund-w', 3000)]
    finally:
        connection.close()
        _drop_database()


def test_full_subsidy_direct_scheme_staff_payable_never_reaches_export_rows():
    from domains.staff_payables.subsidy_handoff import SubsidyHandoffFacts, decide_subsidy_handoff

    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(id,name,identity_card) VALUES (7,'月嫂甲',''),(8,'月嫂乙','')")
            cursor.execute("INSERT INTO orders(case_no,staff_payment_due_date) VALUES ('CASE-FULL','2026-10-15'),('CASE-CITIZEN','2026-10-15')")
            cursor.execute("INSERT INTO staff_bank_accounts(id,staff_id,is_primary,bank_code,account_no) VALUES (1,7,1,'012','synthetic-a'),(2,8,1,'012','synthetic-b')")
            cursor.execute("INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,due_date,direction,status,payroll_version) VALUES ('staff:full','CASE-FULL',7,12000,'2026-10-15','payable_to_staff','open',1)")
            cursor.execute("INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,due_date,direction,status,payroll_version) VALUES ('staff:citizen','CASE-CITIZEN',8,30000,'2026-10-15','payable_to_staff','open',1)")
        citizen_facts = SubsidyHandoffFacts(
            manual_scheme="direct",
            historical_scheme="unknown",
            historical_conflict=False,
            order_status="訂單完成",
            total_ntd=30000,
            subsidy_ntd=12000,
            customer_amount_ntd=30000,
            customer_paid_ntd=30000,
            staff_paid_ntd=0,
            staff_subsidy_paid_ntd=0,
            customer_subsidy_paid_ntd=0,
            government_received_ntd=0,
            has_customer_subsidy_payable=False,
            confirmation_source="manual",
        )
        full_subsidy_facts = replace(
            citizen_facts,
            total_ntd=12000,
            customer_amount_ntd=0,
            customer_paid_ntd=0,
            full_subsidy_order=True,
        )
        handoffs = {
            "CASE-FULL": decide_subsidy_handoff(full_subsidy_facts),
            "CASE-CITIZEN": decide_subsidy_handoff(citizen_facts),
        }
        staff = MySqlStaffPayableExportSource(connection, case_query=handoffs.__getitem__).load(date(2026, 10, 15))
        exported = aggregate_accounts_payable_rows(staff, ())
        assert [(row.obligation_identities, row.amount.amount, row.outgoing_bank) for row in exported] == [(('staff:citizen',), 30000, '31')]
    finally:
        connection.close()
        _drop_database()


def _bootstrap_formal_schema():
    from argparse import Namespace
    from scripts.bootstrap_disposable_mysql_schema import bootstrap

    _drop_database()
    bootstrap(Namespace(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        database=DATABASE, confirm_database=DATABASE,
    ))


def _seed_formal_case(cursor, case_no, identity="補助市民"):
    cursor.execute(
        "INSERT INTO clients(case_no,name,identity_status,service_type,created_at) "
        "VALUES(%s,'Synthetic Export Client',%s,'連續服務','2026-10-01')", (case_no, identity))
    client_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,service_days,"
        "service_hours_per_day,floor_fee,requires_cooking,service_start_time,service_end_time,"
        "service_end_day_offset) VALUES(%s,%s,'訂單完成',0,'2026-10-01',20,8,0,0,'09:00:00','17:00:00',0)",
        (case_no, client_id))
    cursor.execute(
        "INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) VALUES(%s,'admin_manual',%s)",
        (case_no, '{"特殊計費:胎數":"單胞胎"}'))
    return client_id


def test_formal_refund_writeoff_and_return_drive_export_amounts():
    import json
    from uuid import uuid4

    from api.dependencies.client_refund_reversal import ClientRefundReversalApplication
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType
    from infrastructure.mysql.client_refund_reversal_repository import (
        ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
    )
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
    )

    _bootstrap_formal_schema()
    connection = _connection()
    case_no = "AP-REFUND-1"
    identity = "refund:" + case_no
    try:
        with connection.cursor() as cursor:
            _seed_formal_case(cursor, case_no)
            cursor.execute(
                "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,"
                "event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,"
                "expected_account_version,idempotency_key,actor,reason) VALUES(%s,%s,'refund',"
                "'payable_to_client','established',0,3000,'2026-10-15',%s,0,%s,'synthetic','formal refund')",
                (identity, case_no, identity, identity))
            cursor.execute(
                "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,"
                "amount_due_ntd,due_date,status,current_event_id,projection_version) VALUES(%s,%s,'refund',"
                "'payable_to_client',3000,'2026-10-15','open',%s,0)", (identity, case_no, cursor.lastrowid))
            cursor.execute(
                "INSERT INTO client_refund_recipient_snapshots(refund_obligation_identity,case_no,bank_code,"
                "bank_account,source_kind) VALUES(%s,%s,'004','0000007004','amount_correction')",
                (identity, case_no))

            def bank_row(debit, credit, direction, classification, day):
                cursor.execute(
                    "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,credit,"
                    "direction,bank_references,warnings,raw_payload,classification_type,reconciliation_status,"
                    "currency) VALUES(%s,'legacy',%s,%s,%s,%s,%s,'[]','{}',%s,'pending','TWD')",
                    (uuid4().hex + uuid4().hex, day, debit, credit, direction,
                     json.dumps({"transaction_reference": "0000007004"}), classification))
                return cursor.lastrowid

            partial_row = bank_row(1200, 0, "outgoing", "client_refund", "2026-10-16")
            remainder_row = bank_row(1800, 0, "outgoing", "client_refund", "2026-10-17")
            return_row = bank_row(0, 1200, "incoming", "client_refund_return", "2026-10-18")
        connection.commit()

        repository = MySqlClientRefundReversalRepository(connection)
        application = ClientRefundReversalApplication(
            repository, ClientRefundReversalWorkflow(
                repository, lambda: ClientRefundReversalMySqlUnitOfWork(connection)))

        def apply(selection, key):
            preview = application.preview(selection, CorrelationId(key))
            return application.apply(ClientRefundReversalApplyRequest(
                selection, ExpectedVersion(preview.account_version), preview.fingerprint,
                IdempotencyKey(key), ActorContext("synthetic"), "formal refund write-off", CorrelationId(key)))

        def exported():
            return [(item.obligation_identity, item.amount.amount)
                    for item in MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))]

        assert exported() == [(identity, 3000)]
        apply(ClientRefundReversalSelection(
            case_no, ClientFinanceCorrectionType.REFUND,
            bank_fact_identities=(str(partial_row),), obligation_identities=(identity,), allow_partial_refund_recovery=True), case_no + ":partial")
        assert exported() == [(identity, 3000)]
        apply(ClientRefundReversalSelection(
            case_no, ClientFinanceCorrectionType.REFUND,
            bank_fact_identities=(str(remainder_row),), obligation_identities=(identity,)), case_no + ":remainder")
        assert exported() == [(identity, 3000)]
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM client_ledger_entries WHERE case_no=%s AND entry_type='refund' ORDER BY id ASC",
                (case_no,))
            refund_entry = cursor.fetchone()
            assert refund_entry is not None, "formal refund must create a ledger entry"
            refund_entry_id = refund_entry["id"]
        apply(ClientRefundReversalSelection(
            case_no, ClientFinanceCorrectionType.REFUND_RETURN,
            bank_fact_identities=(str(return_row),), reversal_target_identities=(str(refund_entry_id),)),
            case_no + ":return")
        assert exported() == [(identity, 3000)]
    finally:
        connection.close()
        _drop_database()


def test_saved_direct_scheme_from_database_drives_formal_staff_export():
    import json

    from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff

    _bootstrap_formal_schema()
    connection = _connection()
    try:
        seeded = {}
        with connection.cursor() as cursor:
            for case_no, identity_status, hours, cap in (
                ("AP-FULL-1", "補助市民", 80, 120),
                ("AP-CITIZEN-1", "一般市民", 80, 120),
            ):
                _seed_formal_case(cursor, case_no, identity_status)
                cursor.execute(
                    "UPDATE orders SET status='歷史訂單－服務完成',service_days=%s,actual_end_date='2026-10-20',"
                    "end_date='2026-10-20',lifecycle_version=1,pricing_policy_id=NULL,pricing_override_event_id=NULL "
                    "WHERE case_no=%s", (hours // 8, case_no))
                cursor.execute("INSERT INTO client_finance_accounts(case_no) VALUES(%s)", (case_no,))
                cursor.execute("INSERT INTO staff(name) VALUES('Synthetic Export Staff')")
                staff_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,assigned_start_date,"
                    "assigned_end_date,status) VALUES(%s,%s,1,'2026-10-01','2026-10-20','completed')",
                    (case_no, staff_id))
                assignment_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,"
                    "actor,business_date,expected_version,idempotency_key,facts_snapshot) VALUES(%s,"
                    "'historical_order_adoption','洽談中','歷史訂單－服務完成','synthetic','2026-10-20',0,%s,'{}')",
                    (case_no, case_no + ":lifecycle"))
                lifecycle_event = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO historical_order_adoption_receipts(idempotency_key,command_fingerprint,"
                    "source_event_identity,source_fingerprint,preview_fingerprint,case_no,outcome,expected_version,"
                    "resulting_version,lifecycle_event_id,assignment_count,result_snapshot,actor,reason,"
                    "correlation_id) VALUES(%s,%s,%s,%s,%s,%s,'adopted',0,1,%s,1,'{}','synthetic',"
                    "'historical accounting query fixture',%s)",
                    (case_no + ":adopt", "a" * 64, case_no + ":source", "b" * 64, "c" * 64,
                     case_no, lifecycle_event, case_no + ":correlation"))
                cursor.execute(
                    "INSERT INTO historical_order_pairing_evidence(receipt_id,caregiver_ordinal,staff_name,staff_id,"
                    "resolution,source_start_date,source_end_date,assignment_id,issue_codes) VALUES(%s,1,"
                    "'Synthetic Export Staff',%s,'assignment_candidate','2026-10-01','2026-10-20',%s,'[]')",
                    (cursor.lastrowid, staff_id, assignment_id))
                payload = {"identity_name": identity_status,
                           "rule": "social" if identity_status == "補助市民" else "citizen",
                           "subsidy_hours": cap, "client": {"covered": 350, "excess": 300},
                           "payroll": {"covered": 350, "excess": 300}}
                cursor.execute(
                    "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,"
                    "created_at_utc) VALUES(%s,1,%s,'synthetic','bound historical limit',UTC_TIMESTAMP(6))",
                    (case_no, json.dumps(payload)))
                cursor.execute(
                    "UPDATE orders SET pricing_override_event_id=%s,pricing_revision=1 WHERE case_no=%s",
                    (cursor.lastrowid, case_no))
                cursor.execute(
                    "INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) "
                    "VALUES(%s,1,'direct','synthetic',%s)", (case_no, case_no + ":direct"))
                cursor.execute(
                    "INSERT INTO staff_bank_accounts(staff_id,is_primary,bank_code,account_no) VALUES(%s,1,'012',%s)",
                    (staff_id, "synthetic-" + case_no))
                cursor.execute("INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES(%s,1)", (case_no,))
                obligation = case_no + ":formal-staff"
                cursor.execute(
                    "INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,"
                    "obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,due_date,"
                    "payroll_fingerprint,expected_payroll_version,resulting_payroll_version,idempotency_key,actor,"
                    "reason) VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,28000,"
                    "'2026-10-15',%s,0,1,%s,'synthetic','original unpaid amount')",
                    (obligation, assignment_id, case_no, staff_id, "d" * 64, obligation + ":event"))
                cursor.execute(
                    "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
                    "direction,amount_due_ntd,due_date,status,current_event_id,payroll_version) VALUES(%s,%s,%s,%s,"
                    "'service_pay','payable_to_staff',28000,'2026-10-15','open',%s,1)",
                    (obligation, assignment_id, case_no, staff_id, cursor.lastrowid))
                seeded[case_no] = obligation
        connection.commit()

        staff = MySqlStaffPayableExportSource(
            connection, case_query=lambda case_no: query_subsidy_payable_handoff(connection, case_no),
        ).load(date(2026, 10, 15))
        exported = aggregate_accounts_payable_rows(staff, ())
        assert [(row.obligation_identities, row.amount.amount, row.outgoing_bank) for row in exported] == [
            ((seeded["AP-CITIZEN-1"],), 28000, "31")]
    finally:
        connection.close()
        _drop_database()


def test_closed_refund_missing_recipient_at_mysql_source_keeps_nominal_only():
    from domains.staff_payables.subsidy_handoff import SubsidyPayableHandoff

    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        _create_client_refund_schema(connection)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients VALUES ('HIST-MY-01','Synthetic only')")
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers"
                "(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
                "VALUES ('HIST-MY-01','Synthetic only','fixture','{}','{}','synthetic-hist-my-01')"
            )
            _insert_client_refund_obligation(
                cursor, 'hist:my:ordinary', 'HIST-MY-01', 'refund', 3200, 3200, '2026-10-15', 'open',
            )
            _insert_client_refund_obligation(
                cursor, 'hist:my:subsidy', 'HIST-MY-01', 'subsidy_return', 0, 3200, '2026-10-15', 'settled',
            )
            cursor.execute("INSERT INTO client_ledger_entries VALUES (1,'subsidy_return')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (1,'hist:my:subsidy',3200)")
        source = MySqlClientRefundExportSource(
            connection, case_query=lambda _: SubsidyPayableHandoff("advance", True, True, 3200, False, confirmed=True),
        )
        facts = source.load(date(2026, 10, 15))
        assert {f.obligation_identity for f in facts} == {"hist:my:ordinary", "hist:my:subsidy"}
        assert all(f.recipient_incomplete and not f.payable and not f.anomaly and f.amount.amount == 3200 for f in facts)
    finally:
        connection.close()
        _drop_database()
