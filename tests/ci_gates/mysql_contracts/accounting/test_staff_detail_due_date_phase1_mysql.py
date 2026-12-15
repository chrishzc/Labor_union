"""Payroll §3.2: batch due-date maintenance protects controlled payables, not their peers."""
import os
from argparse import Namespace
from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
from uuid import uuid4

import pymysql
import pytest

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates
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


def _post_for_first_caregiver(config, *, reversed_payout):
    with closing(pymysql.connect(**config)) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.obligation_identity,o.staff_id FROM staff_obligations o "
            "JOIN case_staff_assignments a ON a.id=o.assignment_id "
            "WHERE o.case_no=%s AND a.assignment_sequence=1", (_CASE,),
        )
        payee = cursor.fetchone()
        identity, staff_id = payee["obligation_identity"], payee["staff_id"]
        cursor.execute("DELETE FROM payroll_amount_controls WHERE obligation_identity=%s", (identity,))
        bank_hash = sha256(identity.encode()).hexdigest()
        cursor.execute(
            "INSERT INTO staff_payout_events(staff_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,"
            "reconciliation_reference,idempotency_key,actor,reason) "
            "VALUES(%s,'payout',%s,%s,%s,%s,%s,'fixture','synthetic partial payout')",
            (staff_id, 3600, _OLD, bank_hash, f"{_CASE}:wire", f"{_CASE}:paid"),
        )
        original = cursor.lastrowid
        ids = [original]
        if reversed_payout:
            cursor.execute(
                "INSERT INTO staff_payout_events(staff_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,"
                "reversal_of_event_id,reconciliation_reference,idempotency_key,actor,reason) "
                "VALUES(%s,'reversal',%s,%s,%s,%s,%s,%s,'fixture','synthetic full reversal')",
                (staff_id, 3600, _OLD + timedelta(days=1), bank_hash, original, f"{_CASE}:rev", f"{_CASE}:reverse"),
            )
            ids.append(cursor.lastrowid)
        cursor.executemany(
            "INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,"
            "allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,3600,1)",
            [(event_id, identity) for event_id in ids],
        )
        # Intentionally leave payout_history_exists false: actual links, not a
        # derived flag, must protect this payable and its unidentified funding.
        connection.commit()


def _payout_readback(config):
    with closing(pymysql.connect(**config)) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT e.id,e.event_type,e.reversal_of_event_id,l.obligation_identity,l.allocated_amount_ntd "
            "FROM staff_payout_events e JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
            "JOIN staff_obligations o USING(obligation_identity) WHERE o.case_no=%s ORDER BY e.id",
            (_CASE,),
        )
        return tuple(cursor.fetchall())


@pytest.mark.parametrize("protection", ["manual", "partial", "zero_net_reversal"])
@pytest.mark.parametrize("refresh_projections", [False, True], ids=["date-sync", "refresh"])
def test_staff_date_maintenance_protects_original_detail_not_unpaid_peer(
    disposable_database, protection, refresh_projections,
):
    """03_Payroll_Domain §3.2 PAYROLL-DETAIL-FREEZE-01: posted and controlled details are immutable."""
    _seed_unpaid_pair(disposable_database, adjustment=0)
    if protection != "manual":
        _post_for_first_caregiver(disposable_database, reversed_payout=protection == "zero_net_reversal")
    before = _readback(disposable_database)
    postings = _payout_readback(disposable_database)
    assert len(before) == 2
    assert all(row["principal_due"] == row["installment_due"] == _OLD for row in before)
    assert not any(row["payout_history_exists"] for row in before)
    assert [row["event_type"] for row in postings] == {
        "manual": [], "partial": ["payout"], "zero_net_reversal": ["payout", "reversal"],
    }[protection]

    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        result = sync_unpaid_case_due_dates(
            cursor, _CASE, completed=True, projected_root_due=_NEW,
            include_refunds=False, refresh_payable_projections=refresh_projections,
        )
        assert (result.staff_obligations, result.installments) == (1, 1)
        connection.commit()

    assert _readback(disposable_database) == (
        before[0],
        {**before[1], "principal_due": _NEW, "installment_due": _NEW},
    )
    assert _payout_readback(disposable_database) == postings
