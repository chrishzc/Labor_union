import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from subsystems.client_finance import accounting_source_query as projection


class FakeCursor:
    def __init__(self):
        self.calls = []
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))
        if "FROM orders o" in sql:
            self._result = {
                "status": "服務中", "service_days": 20, "service_hours_per_day": 9,
                "floor_fee": 900,
                "start_date": "2026-05-01", "end_date": "2026-05-20",
                "actual_start_date": "2026-05-01", "actual_end_date": "2026-05-20",
                "deposit_service_days": 5, "deposit_due_date": "2026-04-26",
                "client_id": 3, "client_name": "王小明", "identity_status": "一般市民",
                "client_phone": "0912", "client_city": "台中市", "client_address": "中區",
                "service_time": "9小時", "service_type": "週日休", "beclass_query_no": "115000001",
                "refund_bank_code": "812", "refund_account_no": "00123", "survey_details": {"身分證字號": "A123"},
            }
        elif "FROM case_staff_assignments" in sql:
            self._result = [{
                "assignment_id": 9, "case_no": "115000001", "staff_id": 7,
                "assignment_sequence": 1, "planned_hours": 180, "actual_hours": 175,
                "hourly_rate": 350, "floor_fee_allocated": 900, "status": "completed",
                "staff_name": "林月嫂", "staff_identity_card": "B234", "staff_phone": "0922",
                "staff_city": "台中市", "staff_address": "西區",
            }]
        else:
            self._result = [{"staff_id": 7, "bank_code": "807", "branch_code": "001", "account_no": "12345"}]

    def fetchone(self):
        return self._result

    def fetchall(self):
        return self._result


class FakeConnection:
    def __init__(self):
        self.cursor_instance = FakeCursor()
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


def test_projects_raw_source_tables_and_explicit_gaps():
    connection = FakeConnection()

    result = projection.load_case_accounting_source("115000001", lambda: connection)

    assert result["case_no"] == "115000001"
    assert result["client"]["client_name"] == "王小明"
    assert result["client"]["identity_status"] == "一般市民"
    assert "clients.identity_status" not in result["order"]
    assert result["beclass"]["refund_account_no"] == "00123"
    assert result["staff_assignments"][0]["actual_hours"] == 175
    assert result["staff_primary_bank_accounts"][0]["account_no"] == "12345"
    assert result["collection_schedule"] == {
        "deposit_service_days": 5,
        "deposit_due_date": "2026-04-26",
    }
    assert result["missing_terms"] == []
    queries = "\n".join(sql for sql, _params in connection.cursor_instance.calls)
    assert "terms.deposit_service_days" in queries
    assert "terms.deposit_due_date" in queries
    assert "LEFT JOIN client_payment_terms terms ON terms.case_no = o.case_no" in queries
    assert "client_payments" not in queries
    assert "v_order_details" not in queries.lower()
    assert "order_id" not in queries.lower()
    assert "o.clients.identity_status" not in queries
    assert "c.identity_status" in queries
    assert connection.closed is True


def test_missing_assignment_rate_is_reported():
    connection = FakeConnection()
    original_execute = connection.cursor_instance.execute

    def execute_without_rate(sql, params):
        original_execute(sql, params)
        if "FROM case_staff_assignments" in sql:
            connection.cursor_instance._result[0]["hourly_rate"] = None

    connection.cursor_instance.execute = execute_without_rate

    result = projection.load_case_accounting_source("115000001", lambda: connection)

    assert "assignment:9:hourly_rate" in result["missing_terms"]


def test_missing_collection_terms_are_reported_without_defaults():
    connection = FakeConnection()
    original_execute = connection.cursor_instance.execute

    def execute_without_schedule_terms(sql, params):
        original_execute(sql, params)
        if "FROM orders o" in sql:
            connection.cursor_instance._result["deposit_service_days"] = None
            connection.cursor_instance._result["deposit_due_date"] = None
            connection.cursor_instance._result["actual_start_date"] = None

    connection.cursor_instance.execute = execute_without_schedule_terms

    result = projection.load_case_accounting_source("115000001", lambda: connection)

    assert result["collection_schedule"] == {
        "deposit_service_days": None,
        "deposit_due_date": None,
    }
    assert result["missing_terms"] == [
        "client_payment_terms.deposit_service_days",
        "client_payment_terms.deposit_due_date",
        "orders.actual_start_date",
    ]


def test_cursor_core_reuses_caller_transaction_without_owning_lifecycle(monkeypatch):
    cursor = FakeCursor()
    result = projection.load_case_accounting_source_with_cursor(cursor, "115000001")

    assert result["case_no"] == "115000001"
    assert len(cursor.calls) == 3


class _SqliteCursor:
    def __init__(self, db):
        self.cursor = db.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.cursor.close()

    def execute(self, sql, params=()):
        self.cursor.execute(sql.replace("%s", "?").removesuffix(" FOR UPDATE"), params)

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]


@pytest.mark.parametrize("owner_case_no", [None, "SYNTH-OLDER-CASE"])
@pytest.mark.parametrize("reader", ["source", "deposit"])
def test_accounting_source_and_deposit_skip_use_order_client_id(owner_case_no, reader):
    from infrastructure.mysql.client_deposit_skip_repository import MySqlClientDepositSkipRepository
    from subsystems.client_finance.deposit_skip_workflow import DepositSkipSelection

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE clients(id INTEGER PRIMARY KEY,case_no TEXT,name TEXT,identity_status TEXT,
                phone TEXT,city TEXT,address TEXT,service_time TEXT,service_type TEXT);
            CREATE TABLE orders(case_no TEXT PRIMARY KEY,client_id INTEGER,status TEXT,service_days INTEGER,
                service_hours_per_day INTEGER,floor_fee INTEGER,start_date TEXT,end_date TEXT,
                actual_start_date TEXT,actual_end_date TEXT);
            CREATE TABLE beclass_records(bound_case_no TEXT,query_no TEXT,refund_bank_code TEXT,
                refund_account_no TEXT,survey_details TEXT);
            CREATE TABLE client_payment_terms(case_no TEXT,deposit_service_days INTEGER,
                deposit_due_date TEXT,current_event_id INTEGER);
            CREATE TABLE client_finance_accounts(case_no TEXT,aggregate_version INTEGER);
            CREATE TABLE client_payment_terms_events(id INTEGER,case_no TEXT,source_event_identity TEXT);
            CREATE TABLE client_obligations(case_no TEXT,obligation_identity TEXT,obligation_type TEXT,current_event_id INTEGER);
            CREATE TABLE client_obligation_events(id INTEGER,after_amount_ntd INTEGER);
            CREATE TABLE client_ledger_obligation_allocations(obligation_identity TEXT,ledger_entry_id INTEGER,amount_ntd INTEGER);
            CREATE TABLE client_ledger_entries(id INTEGER,entry_type TEXT);
            CREATE TABLE staff(id INTEGER,name TEXT,identity_card TEXT,phone TEXT,city TEXT,address TEXT);
            CREATE TABLE case_staff_assignments(id INTEGER,case_no TEXT,staff_id INTEGER,assignment_sequence INTEGER,
                assigned_start_date TEXT,assigned_end_date TEXT,planned_hours INTEGER,actual_hours INTEGER,
                hourly_rate INTEGER,floor_fee_allocated INTEGER,status TEXT);
            CREATE TABLE staff_bank_accounts(id INTEGER,staff_id INTEGER,bank_code TEXT,branch_code TEXT,account_no TEXT,is_primary INTEGER);
            INSERT INTO clients(id,case_no,name,identity_status) VALUES(1,'SYNTH-NEW','Wrong legacy owner','未分類');
            INSERT INTO orders(case_no,client_id,status,service_days,service_hours_per_day,floor_fee)
                VALUES('SYNTH-NEW',2,'訂單成立',20,8,0);
            INSERT INTO client_payment_terms VALUES('SYNTH-NEW',5,'2027-01-01',1);
            INSERT INTO client_finance_accounts VALUES('SYNTH-NEW',3);
            INSERT INTO client_payment_terms_events VALUES(1,'SYNTH-NEW','deposit-gate-override:synthetic');
            INSERT INTO client_obligations VALUES('SYNTH-NEW','SYNTH-NEW:deposit','deposit',1);
            INSERT INTO client_obligation_events VALUES(1,12000);
        """)
        db.execute("INSERT INTO clients(id,case_no,name,identity_status) VALUES(2,?,'Canonical owner','補助市民')",
                   (owner_case_no,))
        connection = SimpleNamespace(cursor=lambda: _SqliteCursor(db))
        if reader == "source":
            with connection.cursor() as cursor:
                result = projection.load_case_accounting_source_with_cursor(cursor, "SYNTH-NEW")
            assert result["client"]["client_id"] == 2
            assert result["client"]["client_name"] == "Canonical owner"
            assert result["client"]["identity_status"] == "補助市民"
        else:
            deposit = MySqlClientDepositSkipRepository(connection).load(DepositSkipSelection("SYNTH-NEW"), for_update=False)
            assert deposit.identity_status == "補助市民"
            assert deposit.account_version == 3
            assert deposit.deposit_required_ntd == 12_000
            assert deposit.override_active is True
