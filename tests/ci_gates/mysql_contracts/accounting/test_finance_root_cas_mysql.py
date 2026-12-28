"""Global §2.3; P2-1 real MySQL root CAS + owner-transaction rollback.

The injected change happens in the same disposable transaction just before the
root write, not in a second concurrent session (the real root is already locked).
This specifically exercises a zero-row CAS and its failure/rollback contract.
"""
from datetime import date
from pathlib import Path
import runpy

import pytest

from domains.client_finance.difference_resolution import ClientDifferenceConflict
from domains.payroll.amount_correction import PayrollAmountConflict
from infrastructure.mysql.client_difference_repository import correct_unpaid_subsidy_return
from infrastructure.mysql.payroll_amount_correction_repository import MySqlPayrollAmountRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from subsystems.payroll.amount_correction import HistoricalUnpaidPayableCommand, PayrollAmountApplication

_DETAIL = runpy.run_path(str(Path(__file__).with_name("test_historical_detail_payroll_mysql.py")))
disposable_database = _DETAIL["disposable_database"]
case_connection = _DETAIL["case_connection"]
historical_seed = _DETAIL["historical_seed"]
_DUE = date(2027, 1, 18)


class _ConflictCursor:
    def __init__(self, cursor, table, case_no):
        self.cursor = cursor
        self.table = table
        self.case_no = case_no

    def __enter__(self):
        self.cursor.__enter__()
        return self

    def __exit__(self, *args):
        return self.cursor.__exit__(*args)

    def __getattr__(self, key):
        return getattr(self.cursor, key)

    def execute(self, sql, parameters=()):
        if sql.startswith(f"UPDATE {self.table} SET aggregate_version="):
            self.cursor.execute(
                f"UPDATE {self.table} SET aggregate_version=aggregate_version+10 WHERE case_no=%s",
                (self.case_no,),
            )
        return self.cursor.execute(sql, parameters)


class _ConflictConnection:
    def __init__(self, connection, table, case_no):
        self.connection = connection
        self.table = table
        self.case_no = case_no

    def __getattr__(self, key):
        return getattr(self.connection, key)

    def cursor(self, *args, **kwargs):
        return _ConflictCursor(self.connection.cursor(*args, **kwargs), self.table, self.case_no)


def _snapshot(connection, case_no, tables, *, staff_id=None):
    result = {}
    with connection.cursor() as cursor:
        for table in tables:
            cursor.execute(f"SELECT * FROM {table} WHERE case_no=%s", (case_no,))
            result[table] = cursor.fetchall()
        if staff_id is not None:
            for table in ("staff_payable_accounts", "staff_payout_events"):
                cursor.execute(f"SELECT * FROM {table} WHERE staff_id=%s", (staff_id,))
                result[table] = cursor.fetchall()
    return result


def _seed_refund(connection, case_no):
    identity = f"cas-refund:{case_no}"
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clients(case_no,name,identity_status,service_type,created_at) "
            "VALUES(%s,'Synthetic refund','一般市民','連續服務','2026-07-01')",
            (case_no,),
        )
        client_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
            "actual_start_date,actual_end_date,service_days,service_hours_per_day,floor_fee,requires_cooking,"
            "service_start_time,service_end_time,service_end_day_offset) "
            "VALUES(%s,%s,'訂單完成',1,'2026-08-01','2026-08-02','2026-08-01','2026-08-02',"
            "2,8,0,0,'09:00:00','17:00:00',0)",
            (case_no, client_id),
        )
        cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,3)", (case_no,))
        cursor.execute(
            "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,"
            "event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,"
            "expected_account_version,idempotency_key,actor,reason) "
            "VALUES(%s,%s,'subsidy_return','payable_to_client','established',0,1000,%s,%s,2,%s,'synthetic','fixture')",
            (identity, case_no, _DUE, identity, identity),
        )
        event = cursor.lastrowid
        cursor.execute(
            "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,"
            "amount_due_ntd,due_date,status,current_event_id,projection_version) "
            "VALUES(%s,%s,'subsidy_return','payable_to_client',1000,%s,'open',%s,3)",
            (identity, case_no, _DUE, event),
        )
    connection.commit()
    return identity, event


@pytest.mark.parametrize("stale", [False, True])
def test_subsidy_refund_cas_owner_transaction(case_connection, stale):
    case_no = f"115990620{int(stale)}"
    identity, event = _seed_refund(case_connection, case_no)
    tables = ("client_finance_accounts", "client_obligation_events", "client_obligations",
              "client_finance_outbox", "client_ledger_entries")
    before = _snapshot(case_connection, case_no, tables)
    case_connection.rollback()
    connection = _ConflictConnection(case_connection, "client_finance_accounts", case_no) if stale else case_connection

    def apply():
        with MySqlUnitOfWork(connection) as work:
            with connection.cursor() as cursor:
                correct_unpaid_subsidy_return(cursor, case_no, identity, 900, event, "key:" + case_no, "synthetic")
            work.commit()

    if stale:
        with pytest.raises(ClientDifferenceConflict, match="subsidy_return_adjustment_stale"):
            apply()
        assert _snapshot(case_connection, case_no, tables) == before
        return

    apply()
    after = _snapshot(case_connection, case_no, tables)
    assert after["client_finance_accounts"][0]["aggregate_version"] == 4
    assert len(after["client_obligation_events"]) == 2
    assert after["client_obligations"][0]["projection_version"] == 4
    assert after["client_obligations"][0]["amount_due_ntd"] == 900
    assert after["client_obligations"][0]["status"] == "open"
    new_event = next(row for row in after["client_obligation_events"] if row["id"] != event)
    assert (new_event["before_amount_ntd"], new_event["after_amount_ntd"], new_event["expected_account_version"]) == (1000, 900, 3)
    assert after["client_obligations"][0]["current_event_id"] == new_event["id"]
    assert len(after["client_finance_outbox"]) == 1
    assert after["client_ledger_entries"] == before["client_ledger_entries"]


@pytest.mark.parametrize("stale", [False, True])
def test_historical_unpaid_accounting_repair_cas_owner_transaction(case_connection, historical_seed, stale):
    case_no = f"115990621{int(stale)}"
    with case_connection.cursor() as cursor:
        _, staff = historical_seed(
            cursor, case_no=case_no, client_name="Synthetic unpaid payroll repair",
            staff_specs=({"name": "CAS Fixture", "identity_card": f"G12345678{int(stale)}",
                          "with_bank_account": False},),
        )
        cursor.execute("INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES(%s,3)", (case_no,))
    case_connection.commit()
    staff_id = staff[0]["staff_id"]
    tables = ("payroll_case_accounts", "staff_obligations", "staff_obligation_events", "payroll_outbox")
    before = _snapshot(case_connection, case_no, tables, staff_id=staff_id)
    case_connection.rollback()
    connection = _ConflictConnection(case_connection, "payroll_case_accounts", case_no) if stale else case_connection
    app = PayrollAmountApplication(MySqlPayrollAmountRepository(connection), lambda: MySqlUnitOfWork(connection))
    command = HistoricalUnpaidPayableCommand(
        case_no, staff_id, None, None, 900, _DUE, "synthetic confirmed evidence", f"key:{case_no}", "synthetic",
    )
    if stale:
        with pytest.raises(PayrollAmountConflict, match="payroll_amount_stale"):
            app.record_historical_unpaid(command)
        assert _snapshot(case_connection, case_no, tables, staff_id=staff_id) == before
        return

    identity = app.record_historical_unpaid(command)
    after = _snapshot(case_connection, case_no, tables, staff_id=staff_id)
    assert after["payroll_case_accounts"][0]["aggregate_version"] == 4
    assert len(after["staff_obligations"]) == len(after["staff_obligation_events"]) == len(after["payroll_outbox"]) == 1
    obligation, = after["staff_obligations"]
    event, = after["staff_obligation_events"]
    assert (obligation["obligation_identity"], obligation["amount_due_ntd"], obligation["payroll_version"]) == (identity, 900, 4)
    assert (event["expected_payroll_version"], event["resulting_payroll_version"], event["id"]) == (3, 4, obligation["current_event_id"])
    assert after["staff_payable_accounts"][0]["aggregate_version"] == before["staff_payable_accounts"][0]["aggregate_version"] + 1
    assert after["staff_payout_events"] == before["staff_payout_events"]
    assert app.record_historical_unpaid(command) == identity
    assert _snapshot(case_connection, case_no, tables, staff_id=staff_id) == after
