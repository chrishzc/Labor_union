"""Payroll §3.2: batch due-date maintenance protects controlled payables, not their peers."""
import os
from argparse import Namespace
from contextlib import closing
from datetime import date
from uuid import uuid4

import pymysql
import pytest

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.open_staff_payable_refresh import refresh_open_staff_payables
from scripts.bootstrap_disposable_mysql_schema import bootstrap

_OLD = date(2026, 9, 15)
_END = date(2026, 9, 30)
_NEW = date(2026, 10, 15)
_CASE = "115980591"
_NTD = 7200


@pytest.fixture
def disposable_database():
    assert os.environ.get("APP_ENV") == "test"
    assert os.environ.get("DB_HOST") in {"localhost", "127.0.0.1"}
    assert os.environ.get("DB_DATABASE", "").startswith("lu_test_")
    config = mysql_adapter._database_config_from_environment()
    credentials = {key: config[key] for key in ("host", "port", "user", "password")}
    schema = f"lu_test_payable_writer_{uuid4().hex[:12]}"
    bootstrap(Namespace(**credentials, database=schema, confirm_database=schema))
    try:
        yield {**credentials, "database": schema, "cursorclass": pymysql.cursors.DictCursor}
    finally:
        with closing(pymysql.connect(**credentials, autocommit=True)) as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{schema}`")


def _seed_unpaid_pair(config, *, adjustment):
    with closing(pymysql.connect(**config)) as connection, connection.cursor() as cursor:
        cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic client','一般市民')", (_CASE,))
        cursor.execute(
            "INSERT INTO orders(case_no,client_id,status,start_date,end_date,staff_payment_due_date) "
            "VALUES(%s,%s,'訂單完成','2026-09-01',%s,%s)", (_CASE, cursor.lastrowid, _END, _NEW),
        )
        for ordinal, mode in enumerate(("manual", "automatic"), start=1):
            cursor.execute("INSERT INTO staff(name) VALUES(%s)", (f"Synthetic caregiver {ordinal}",))
            staff_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,status) "
                "VALUES(%s,%s,%s,'completed')", (_CASE, staff_id, ordinal),
            )
            assignment_id = cursor.lastrowid
            identity = f"staff-obligation:assignment:{assignment_id}"
            cursor.execute(
                "INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,"
                "obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,"
                "expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) "
                "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,%s,%s,%s,0,1,%s,'fixture','fixture')",
                (identity, assignment_id, _CASE, staff_id, _NTD, _OLD, "a" * 64, identity),
            )
            cursor.execute(
                "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
                "direction,amount_due_ntd,due_date,status,current_event_id,payroll_version) "
                "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',%s,%s,'open',%s,1)",
                (identity, assignment_id, _CASE, staff_id, _NTD, _OLD, cursor.lastrowid),
            )
            cursor.execute(
                "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
                "VALUES(%s,'client',%s,%s)", (identity, _NTD, _OLD),
            )
            if mode == "manual":
                cursor.execute(
                    "INSERT INTO payroll_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
                    "VALUES(%s,%s,'manual',%s,%s)", (identity, _CASE, _NTD, _NTD + adjustment),
                )
                cursor.execute("SELECT amount_mode,settlement_base_ntd FROM payroll_amount_controls WHERE obligation_identity=%s",
                               (identity,))
                assert cursor.fetchone() == {"amount_mode": "manual", "settlement_base_ntd": None}
        connection.commit()


def _readback(config):
    with closing(pymysql.connect(**config)) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.due_date AS principal_due,i.due_date AS installment_due,o.amount_due_ntd,i.amount_ntd,"
            "o.payroll_version,o.current_event_id,o.payout_history_exists "
            "FROM staff_obligations o JOIN staff_obligation_installments i USING(obligation_identity) "
            "JOIN case_staff_assignments a ON a.id=o.assignment_id "
            "WHERE o.case_no=%s ORDER BY a.assignment_sequence", (_CASE,),
        )
        return tuple(cursor.fetchall())


@pytest.mark.parametrize("adjustment", [0, 500], ids=["dates-only", "stale-manual-installment"])
def test_bulk_refresh_repairs_unpaid_manual_funding_and_keeps_manual_dates(disposable_database, adjustment):
    _seed_unpaid_pair(disposable_database, adjustment=adjustment)
    before = _readback(disposable_database)
    assert len(before) == 2
    assert all(row["principal_due"] == row["installment_due"] == _OLD for row in before)
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT * FROM orders WHERE case_no=%s FOR UPDATE", (_CASE,))
        assert refresh_open_staff_payables(cursor, cursor.fetchone(), _END, _NEW, dry_run=False) == (
            0, 1, 1, int(adjustment > 0), 0,
        )
        connection.commit()
    assert _readback(disposable_database) == (
        {**before[0], "amount_ntd": _NTD + adjustment},
        {**before[1], "principal_due": _NEW, "installment_due": _NEW},
    )


def test_funding_replacement_checks_principal_before_writing_any_segment(disposable_database):
    """Payroll §3.2: only a complete split conserving the effective principal may be written."""
    from domains.payroll.installments import PayrollInstallment
    from infrastructure.mysql.staff_payable_refresh_writer import (
        SettlementReviewRequired,
        write_complete_staff_funding_projection,
    )

    _seed_unpaid_pair(disposable_database, adjustment=0)
    before = _readback(disposable_database)
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (_CASE,))
        cursor.execute(
            "SELECT o.obligation_identity FROM staff_obligations o "
            "JOIN case_staff_assignments a ON a.id=o.assignment_id WHERE o.case_no=%s AND a.assignment_sequence=2",
            (_CASE,),
        )
        identity = cursor.fetchone()["obligation_identity"]
        with pytest.raises(SettlementReviewRequired, match="staff_installment_total_mismatch"):
            write_complete_staff_funding_projection(cursor, identity, (
                PayrollInstallment("client", 4200, _NEW),
                PayrollInstallment("subsidy", 2999, _NEW),
            ), replace=True)
        # Read in the failing transaction first: rollback alone could hide a partial mutation.
        cursor.execute(
            "SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments "
            "WHERE obligation_identity=%s", (identity,),
        )
        assert cursor.fetchall() == [{"funding_kind": "client", "amount_ntd": _NTD, "due_date": _OLD}]
        connection.rollback()
    assert _readback(disposable_database) == before

    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (_CASE,))
        write_complete_staff_funding_projection(cursor, identity, (
            PayrollInstallment("client", 4200, _NEW),
            PayrollInstallment("subsidy", 3000, _NEW),
        ), replace=True)
        connection.commit()
        cursor.execute(
            "SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments "
            "WHERE obligation_identity=%s ORDER BY funding_kind", (identity,),
        )
        assert cursor.fetchall() == [
            {"funding_kind": "client", "amount_ntd": 4200, "due_date": _NEW},
            {"funding_kind": "subsidy", "amount_ntd": 3000, "due_date": _NEW},
        ]
