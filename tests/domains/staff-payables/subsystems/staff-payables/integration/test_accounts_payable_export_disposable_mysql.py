import os
import re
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
            cursor.execute(_STAFF_PAYABLES_SQL, ("2026-10-15",))
            rows = cursor.fetchall()
            assert len(rows) == 1
            assert rows[0]["export_amount_ntd"] == 42_000

            cursor.execute(
                "INSERT INTO historical_staff_payout_projections("
                "obligation_identity,amount_snapshot_ntd,obligation_payroll_version,"
                "confirmation_kind) VALUES ("
                "'service:CASE-1:assignment:7',42000,1,'settled')"
            )
            cursor.execute(_STAFF_PAYABLES_SQL, ("2026-10-15",))
            assert not cursor.fetchall()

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
            cursor.execute(_STAFF_PAYABLES_SQL, ("2026-10-15",))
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
                cursor.execute("INSERT INTO staff_payable_projections(obligation_identity,balance_ntd,status) VALUES (%s,%s,%s)",
                               (identity, balance, payout_status))
            cursor.execute(_STAFF_PAYABLES_SQL, (date(2026, 10, 15),))
            result = cursor.fetchall()
            assert {row["obligation_identity"] for row in result} == {"partial", "missing-account", "payable"}
            exported = aggregate_accounts_payable_rows(tuple(_staff_fact(row) for row in result), ())
            assert len(exported) == 1
            assert exported[0].amount.amount == 2500
            assert exported[0].obligation_identities == ("partial", "payable")

            cursor.execute("UPDATE staff_payable_projections SET balance_ntd=500 WHERE obligation_identity='partial'")
            cursor.execute(_STAFF_PAYABLES_SQL, (date(2026, 10, 15),))
            result = cursor.fetchall()
            exported = aggregate_accounts_payable_rows(tuple(_staff_fact(row) for row in result), ())
            assert exported[0].amount.amount == 1500

            cursor.execute("UPDATE staff_payable_projections SET balance_ntd=0,status='completed' WHERE obligation_identity='partial'")
            cursor.execute(_STAFF_PAYABLES_SQL, (date(2026, 10, 15),))
            result = cursor.fetchall()
            exported = aggregate_accounts_payable_rows(tuple(_staff_fact(row) for row in result), ())
            assert exported[0].amount.amount == 1000
            assert exported[0].obligation_identities == ("payable",)
            cursor.execute("SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity='partial'")
            obligation = cursor.fetchone()
            assert obligation is not None and obligation["amount_due_ntd"] == 20_000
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
            for identity, due, amount, status in (
                ('overdue', '2026-09-30', 300, 'open'),
                ('midmonth', '2026-10-16', 600, 'open'),
                ('monthend', '2026-10-31', 1800, 'open'),
                ('nextmonth', '2026-11-01', 900, 'open'),
                ('paid', '2026-10-15', 0, 'settled'),
            ):
                cursor.execute("INSERT INTO client_obligations VALUES (%s,'REFUND-1','refund',%s,%s,'payable_to_client',%s)", (identity, amount, due, status))
                cursor.execute("INSERT INTO client_refund_recipient_snapshots VALUES (%s,'004','synthetic-account')", (identity,))
            cursor.execute("INSERT INTO client_ledger_entries VALUES (1,'refund')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (1,'monthend',1200)")
            cursor.execute("INSERT INTO staff(id,name,identity_card) VALUES (7,'Synthetic caregiver','')")
            cursor.execute("INSERT INTO staff_bank_accounts VALUES (1,7,1,'012','synthetic-staff')")
            cursor.execute(
                "INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,"
                "due_date,direction,status,payroll_version) VALUES ('staff:1','STAFF-1',7,4200,'2026-10-15','payable_to_staff','open',1)"
            )
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        staff = MySqlStaffPayableExportSource(connection).load(date(2026, 10, 15))
        assert {item.obligation_identity for item in refunds} == {'overdue', 'midmonth', 'monthend'}
        assert {row.payment_type for row in aggregate_accounts_payable_rows(staff, refunds)} == {'staff_payable', 'client_refund'}
        assert sum(item.amount.amount for item in refunds) == 2700
        with connection.cursor() as cursor:
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=0,status='settled' WHERE obligation_identity='monthend'")
        assert {item.obligation_identity for item in MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))} == {'overdue', 'midmonth'}
        with connection.cursor() as cursor:
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=500,status='open' WHERE obligation_identity='monthend'")
        reopened = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        assert next(item.amount.amount for item in reopened if item.obligation_identity == 'monthend') == 500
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
            cursor.execute("INSERT INTO staff_bank_accounts VALUES (1,7,1,'012','TEST-ACCOUNT')")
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
                    cursor.execute(
                        "INSERT INTO client_obligations VALUES (%s,%s,%s,%s,%s,'payable_to_client','open')",
                        (identity, case_no, obligation_type, amount, due),
                    )
                    cursor.execute(
                        "INSERT INTO client_refund_recipient_snapshots VALUES (%s,'004','synthetic-account')",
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
        assert exported[0].case_numbers == ("UNMARKED",)
        assert exported[0].obligation_identities == ("staff:unmarked",)
        assert exported[0].amount.amount == 900
        assert {
            (row.case_numbers, row.payment_type): row.amount.amount
            for row in aggregate_accounts_payable_rows((), refunds.load(due))
        } == {(("UNMARKED",), kind): amount for kind, amount in refund_amounts.items()}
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
        "obligation_identity VARCHAR(191) PRIMARY KEY,case_no VARCHAR(50),staff_id BIGINT,"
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
        "bank_code VARCHAR(10),account_no VARCHAR(50))",
    )
    with connection.cursor() as cursor:
        marker_schema = PROJECT_ROOT / "db" / "schema_parts" / "241_finance_case_accounting_markers.sql"
        cursor.execute(marker_schema.read_text(encoding="utf-8"))
        for statement in statements:
            cursor.execute(statement)


def _create_client_refund_schema(connection):
    statements = (
        "CREATE TABLE clients(case_no VARCHAR(50) PRIMARY KEY,name VARCHAR(100))",
        "CREATE TABLE client_obligations(obligation_identity VARCHAR(191) PRIMARY KEY,case_no VARCHAR(50),"
        "obligation_type VARCHAR(30),amount_due_ntd INT,due_date DATE,direction VARCHAR(30),status VARCHAR(30))",
        "CREATE TABLE client_refund_recipient_snapshots(refund_obligation_identity VARCHAR(191),"
        "bank_code VARCHAR(10),bank_account VARCHAR(50))",
        "CREATE TABLE client_ledger_entries(id BIGINT PRIMARY KEY,entry_type VARCHAR(40))",
        "CREATE TABLE client_ledger_obligation_allocations(ledger_entry_id BIGINT,"
        "obligation_identity VARCHAR(191),amount_ntd INT)",
    )
    with connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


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
