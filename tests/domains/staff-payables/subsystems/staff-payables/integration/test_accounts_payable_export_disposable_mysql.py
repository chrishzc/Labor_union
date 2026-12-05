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
from domains.staff_payables.subsidy_handoff import SubsidyHandoffFacts, decide_subsidy_handoff
from subsystems.staff_payables.accounts_payable_export import aggregate_accounts_payable_rows


DATABASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")
pytestmark = pytest.mark.skipif(
    re.fullmatch(r"lu_test_[A-Za-z0-9_]+", DATABASE or "") is None,
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)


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
        assert case_items[0].balance.amount == 0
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
                    "INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,due_date,direction,status,payroll_version) VALUES (%s,'CASE-P',%s,20000,%s,'payable_to_staff',%s,1)",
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
            assert cursor.fetchone()["amount_due_ntd"] == 20_000
    finally:
        connection.close()
        _drop_database()


def test_monthly_refunds_include_month_end_and_overdue_remaining_with_staff_payables():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        with connection.cursor() as cursor:
            for statement in (
                'CREATE TABLE clients(case_no VARCHAR(50) PRIMARY KEY,name VARCHAR(100))',
                'CREATE TABLE client_obligations(obligation_identity VARCHAR(191) PRIMARY KEY,case_no VARCHAR(50),obligation_type VARCHAR(30),amount_due_ntd INT,due_date DATE,direction VARCHAR(30),status VARCHAR(30))',
                'CREATE TABLE client_refund_recipient_snapshots(refund_obligation_identity VARCHAR(191),bank_code VARCHAR(10),bank_account VARCHAR(50))',
                'CREATE TABLE client_ledger_entries(id BIGINT PRIMARY KEY,entry_type VARCHAR(40))',
                'CREATE TABLE client_ledger_obligation_allocations(ledger_entry_id BIGINT,obligation_identity VARCHAR(191),amount_ntd INT)',
            ):
                cursor.execute(statement)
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
            cursor.execute("INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,due_date,direction,status,payroll_version) VALUES ('staff:1','STAFF-1',7,4200,'2026-10-15','payable_to_staff','open',1)")
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        staff = MySqlStaffPayableExportSource(connection).load(date(2026, 10, 15))
        assert {item.obligation_identity for item in refunds} == {'overdue', 'midmonth', 'monthend'}
        assert {row.payment_type for row in aggregate_accounts_payable_rows(staff, refunds)} == {'staff_payable', 'client_refund'}
        assert sum(item.amount.amount for item in refunds) == 2700
        # A later refund clears only its remaining amount; a return reopens that amount.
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


def _create_client_refund_tables(cursor):
    for statement in (
        'CREATE TABLE clients(case_no VARCHAR(50) PRIMARY KEY,name VARCHAR(100))',
        'CREATE TABLE client_obligations(obligation_identity VARCHAR(191) PRIMARY KEY,case_no VARCHAR(50),obligation_type VARCHAR(30),amount_due_ntd INT,due_date DATE,direction VARCHAR(30),status VARCHAR(30))',
        'CREATE TABLE client_refund_recipient_snapshots(refund_obligation_identity VARCHAR(191),bank_code VARCHAR(10),bank_account VARCHAR(50))',
        'CREATE TABLE client_ledger_entries(id BIGINT PRIMARY KEY,entry_type VARCHAR(40))',
        'CREATE TABLE client_ledger_obligation_allocations(ledger_entry_id BIGINT,obligation_identity VARCHAR(191),amount_ntd INT)',
    ):
        cursor.execute(statement)


def test_partial_refund_write_then_export_lists_remaining_once_and_reversal_reopens():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        with connection.cursor() as cursor:
            _create_client_refund_tables(cursor)
            cursor.execute("INSERT INTO clients VALUES ('REFUND-W','Synthetic customer')")
            cursor.execute("INSERT INTO client_obligations VALUES ('refund-w','REFUND-W','refund',3000,'2026-10-15','payable_to_client','open')")
            cursor.execute("INSERT INTO client_refund_recipient_snapshots VALUES ('refund-w','004','synthetic-account')")
            # Partial refund write: ledger allocation 1200, writer keeps amount_due at the 1800 remainder.
            cursor.execute("INSERT INTO client_ledger_entries VALUES (1,'refund')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (1,'refund-w',1200)")
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=1800 WHERE obligation_identity='refund-w'")
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        assert [(item.obligation_identity, item.amount.amount) for item in refunds] == [('refund-w', 1800)]
        # Full refund write settles the obligation; it leaves the export.
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO client_ledger_entries VALUES (2,'refund')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (2,'refund-w',1800)")
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=0,status='settled' WHERE obligation_identity='refund-w'")
        assert MySqlClientRefundExportSource(connection).load(date(2026, 10, 15)) == ()
        # Reversal reopens only the reversed 500.
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO client_ledger_entries VALUES (3,'refund_reversal')")
            cursor.execute("INSERT INTO client_ledger_obligation_allocations VALUES (3,'refund-w',500)")
            cursor.execute("UPDATE client_obligations SET amount_due_ntd=500,status='open' WHERE obligation_identity='refund-w'")
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        assert [(item.obligation_identity, item.amount.amount) for item in refunds] == [('refund-w', 500)]
    finally:
        connection.close()
        _drop_database()


def test_full_subsidy_direct_scheme_staff_payable_never_reaches_export_rows():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(id,name,identity_card) VALUES (7,'月嫂甲',''),(8,'月嫂乙','')")
            cursor.execute("INSERT INTO orders(case_no,staff_payment_due_date) VALUES ('CASE-FULL','2026-10-15'),('CASE-CITIZEN','2026-10-15')")
            cursor.execute("INSERT INTO staff_bank_accounts VALUES (1,7,1,'012','synthetic-a'),(2,8,1,'012','synthetic-b')")
            cursor.execute("INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,due_date,direction,status,payroll_version) VALUES ('staff:full','CASE-FULL',7,12000,'2026-10-15','payable_to_staff','open',1)")
            cursor.execute("INSERT INTO staff_obligations(obligation_identity,case_no,staff_id,amount_due_ntd,due_date,direction,status,payroll_version) VALUES ('staff:citizen','CASE-CITIZEN',8,30000,'2026-10-15','payable_to_staff','open',1)")
        base = dict(manual_scheme='direct', historical_scheme='unknown', historical_conflict=False,
                    order_status='訂單完成', staff_paid_ntd=0, staff_subsidy_paid_ntd=0,
                    customer_subsidy_paid_ntd=0, government_received_ntd=0,
                    has_customer_subsidy_payable=False, confirmation_source='manual')
        handoffs = {
            'CASE-FULL': decide_subsidy_handoff(SubsidyHandoffFacts(
                **base, total_ntd=12000, subsidy_ntd=12000, customer_amount_ntd=0,
                customer_paid_ntd=0, full_subsidy_order=True)),
            'CASE-CITIZEN': decide_subsidy_handoff(SubsidyHandoffFacts(
                **base, total_ntd=30000, subsidy_ntd=12000, customer_amount_ntd=30000,
                customer_paid_ntd=30000)),
        }
        staff = MySqlStaffPayableExportSource(connection, case_query=handoffs.__getitem__).load(date(2026, 10, 15))
        exported = aggregate_accounts_payable_rows(staff, ())
        assert [(row.obligation_identities, row.amount.amount, row.outgoing_bank) for row in exported] == [(('staff:citizen',), 30000, '31')]
    finally:
        connection.close()
        _drop_database()


def test_historical_marker_excludes_client_and_subsidy_refunds_from_export():
    _create_database()
    connection = _connection()
    try:
        _create_minimum_schema(connection)
        with connection.cursor() as cursor:
            _create_client_refund_tables(cursor)
            cursor.execute("INSERT INTO clients VALUES ('CASE-MARKED','Synthetic marked'),('CASE-OPEN','Synthetic open')")
            for identity, case_no, obligation_type in (
                ('marked-refund', 'CASE-MARKED', 'refund'),
                ('marked-subsidy', 'CASE-MARKED', 'subsidy_return'),
                ('open-refund', 'CASE-OPEN', 'refund'),
                ('open-subsidy', 'CASE-OPEN', 'subsidy_return'),
            ):
                cursor.execute("INSERT INTO client_obligations VALUES (%s,%s,%s,1000,'2026-10-15','payable_to_client','open')",
                               (identity, case_no, obligation_type))
                cursor.execute("INSERT INTO client_refund_recipient_snapshots VALUES (%s,'004','synthetic-account')", (identity,))
            cursor.execute("INSERT INTO finance_case_accounting_markers(case_no,reason,actor) VALUES ('CASE-MARKED','歷史案件查無銀行銷帳佐證，人工確認結案','admin_user_id:1')")
        refunds = MySqlClientRefundExportSource(connection).load(date(2026, 10, 15))
        assert {item.obligation_identity for item in refunds} == {'open-refund', 'open-subsidy'}
    finally:
        connection.close()
        _drop_database()


def _create_minimum_schema(connection):
    statements = (
        "CREATE TABLE staff(id BIGINT PRIMARY KEY,name VARCHAR(100),identity_card VARCHAR(20),union_no VARCHAR(50) NULL)",
        "CREATE TABLE orders(case_no VARCHAR(50) PRIMARY KEY,staff_payment_due_date DATE NULL,status VARCHAR(50) DEFAULT '訂單完成')",
        "CREATE TABLE scheduling_aggregates(case_no VARCHAR(50) PRIMARY KEY,aggregate_version BIGINT,generation_counter BIGINT,effective_generation_id BIGINT)",
        "CREATE TABLE case_staff_assignments(id BIGINT PRIMARY KEY,case_no VARCHAR(50),staff_id BIGINT,assignment_sequence INT,"
        "assigned_start_date DATE,assigned_end_date DATE,status VARCHAR(30),generation_id BIGINT)",
        "CREATE TABLE historical_order_adoption_receipts(id BIGINT PRIMARY KEY,case_no VARCHAR(50),outcome VARCHAR(30))",
        "CREATE TABLE historical_order_pairing_evidence(receipt_id BIGINT,assignment_id BIGINT,staff_id BIGINT)",
        "CREATE TABLE historical_service_day_projections(case_no VARCHAR(50),current_event_id BIGINT)",
        "CREATE TABLE historical_service_day_items(event_id BIGINT,assignment_id BIGINT,staff_id BIGINT)",
        "CREATE TABLE staff_obligations("
        "obligation_identity VARCHAR(191) PRIMARY KEY,case_no VARCHAR(50),staff_id BIGINT,"
        "amount_due_ntd INT,due_date DATE,direction VARCHAR(50),status VARCHAR(30),"
        "payroll_version INT,source_obligation_identity VARCHAR(191) NULL,current_event_id BIGINT NULL)",
        "CREATE TABLE payroll_amount_controls("
        "obligation_identity VARCHAR(191) PRIMARY KEY,settlement_base_ntd INT NULL,effective_ntd INT NULL)",
        "CREATE TABLE staff_obligation_installments("
        "obligation_identity VARCHAR(191),funding_kind VARCHAR(30),amount_ntd INT,due_date DATE NULL)",
        "CREATE TABLE order_lifecycle_state_events("
        "id BIGINT AUTO_INCREMENT PRIMARY KEY,case_no VARCHAR(50),trigger_event VARCHAR(80),facts_snapshot JSON NULL)",
        "CREATE TABLE staff_payable_projections("
        "obligation_identity VARCHAR(191) PRIMARY KEY,balance_ntd INT,status VARCHAR(30),obligation_amount_ntd INT NULL,net_paid_ntd INT DEFAULT 0)",
        "CREATE TABLE historical_staff_payout_projections("
        "id BIGINT AUTO_INCREMENT PRIMARY KEY,obligation_identity VARCHAR(191),"
        "amount_snapshot_ntd INT,obligation_payroll_version INT,"
        "confirmation_kind VARCHAR(30))",
        "CREATE TABLE staff_bank_accounts("
        "id BIGINT PRIMARY KEY,staff_id BIGINT,is_primary TINYINT,"
        "bank_code VARCHAR(10),account_no VARCHAR(50))",
        "CREATE TABLE finance_case_accounting_markers("
        "case_no VARCHAR(50) PRIMARY KEY,reason VARCHAR(200),actor VARCHAR(100),"
        "source_versions TEXT,operation_key VARCHAR(100),accounting_snapshot TEXT,"
        "created_at DATETIME DEFAULT CURRENT_TIMESTAMP)",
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
    _drop_database()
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
