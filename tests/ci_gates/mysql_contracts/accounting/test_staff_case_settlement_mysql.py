"""Formal staff evidence must keep the accounting projection open per caregiver."""
import json
import os
from argparse import Namespace
from contextlib import closing
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pymysql
import pytest

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.accounts_payable_preflight_repository import load_export_preflight
from infrastructure.mysql.cash_requirements_repository import MySqlCashRequirementsRepository
from infrastructure.mysql.accounting_workspace_repository import (
    build_accounting_workspace,
)
from infrastructure.mysql.case_list_accounting_repository import (
    query_case_list_accounting_batch,
)
from infrastructure.mysql.open_accounting_refresh_repository import (
    MySqlOpenAccountingRefreshRepository,
)
from infrastructure.mysql.staff_case_settlement_repository import (
    query_staff_case_settlement,
    query_staff_case_settlement_batch,
)
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from subsystems.finance_import.staff_case_settlement import staff_settlement_blockers


@pytest.fixture
def connection():
    assert os.environ.get("APP_ENV") == "test"
    assert os.environ.get("DB_HOST") in {"localhost", "127.0.0.1"}
    assert os.environ.get("DB_DATABASE", "").startswith("lu_test_")
    config = mysql_adapter._database_config_from_environment()
    server = {key: config[key] for key in ("host", "port", "user", "password")}
    database = f"lu_test_staff_projection_{uuid4().hex[:10]}"
    bootstrap(Namespace(**server, database=database, confirm_database=database))
    try:
        with closing(pymysql.connect(**server, database=database, cursorclass=pymysql.cursors.DictCursor)) as conn:
            yield conn
    finally:
        with closing(pymysql.connect(**server, autocommit=True)) as conn, conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")


def _seed_principal(cursor, case, generation, ordinal, expected, actual, *, reverse=False):
    cursor.execute("INSERT INTO staff(name) VALUES(%s)", (f"Case settlement caregiver {ordinal}",))
    staff_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,generation_id,status) "
        "VALUES(%s,%s,%s,%s,'completed')", (case, staff_id, ordinal, generation),
    )
    assignment = cursor.lastrowid
    identity = f"staff-obligation:assignment:{assignment}"
    cursor.execute(
        "INSERT INTO staff_schedule(case_no,generation_id,assignment_id,staff_id,work_date,is_work_day,effective_marker) "
        "VALUES(%s,%s,%s,%s,%s,1,1)", (case, generation, assignment, staff_id, f"2026-09-0{ordinal}"),
    )
    cursor.execute(
        "INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
        "direction,event_type,before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,expected_payroll_version,"
        "resulting_payroll_version,idempotency_key,actor,reason) "
        "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,%s,'2026-10-15',%s,0,1,%s,'fixture','fixture')",
        (identity, assignment, case, staff_id, expected, "a" * 64, identity),
    )
    cursor.execute(
        "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,"
        "amount_due_ntd,due_date,status,current_event_id,payroll_version) "
        "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',%s,'2026-10-15','open',%s,1)",
        (identity, assignment, case, staff_id, expected, cursor.lastrowid),
    )
    if actual:
        payout_key = f"{identity}:payout"
        cursor.execute(
            "INSERT INTO staff_payout_events(staff_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,"
            "reconciliation_reference,idempotency_key,actor,reason) "
            "VALUES(%s,'payout',%s,'2026-10-15',%s,%s,%s,'fixture','fixture')",
            (staff_id, actual, "b" * 64, payout_key, payout_key),
        )
        payout_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,allocated_amount_ntd,"
            "allocation_ordinal) VALUES(%s,%s,%s,1)", (payout_id, identity, actual),
        )
        if reverse:
            reverse_key = f"{identity}:reversal"
            cursor.execute(
                "INSERT INTO staff_payout_events(staff_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,"
                "reversal_of_event_id,reconciliation_reference,idempotency_key,actor,reason) "
                "VALUES(%s,'reversal',%s,'2026-10-15',%s,%s,%s,%s,'fixture','fixture')",
                (staff_id, actual, "b" * 64, payout_id, reverse_key, reverse_key),
            )
            payout_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,allocated_amount_ntd,"
                "allocation_ordinal) VALUES(%s,%s,%s,1)", (payout_id, identity, actual),
            )
            actual = 0
        # The production list and drawer reject cash with no corresponding
        # owner projection, independently of the new read-side proof.
        status = (
            "payable" if actual == 0 else "anomaly" if actual > expected
            else "completed" if actual == expected else "partially_paid"
        )
        cursor.execute(
            "INSERT INTO staff_payable_projections(obligation_identity,staff_id,obligation_amount_ntd,net_paid_ntd,"
            "balance_ntd,status,aggregate_version,current_event_id) VALUES(%s,%s,%s,%s,%s,%s,1,%s)",
            (identity, staff_id, expected, actual, expected - actual, status, payout_id),
        )


def test_mysql_projection_keeps_equal_case_total_and_unpaid_caregiver_open(connection):
    """Same query facts for direct and batch, using real persisted payout links."""
    cases = ("115980590", "115980591", "115980592")
    with connection.cursor() as cursor:
        for case, paid_a, paid_b in ((cases[0], 19200, 0), (cases[1], 14400, 4800), (cases[2], 14400, 4800)):
            cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic client','非市民')", (case,))
            cursor.execute(
                "INSERT INTO orders(case_no,client_id,status,start_date,end_date,actual_start_date,actual_end_date,"
                "service_days,service_hours_per_day,floor_fee) "
                "VALUES(%s,%s,'訂單完成','2026-09-01','2026-09-02','2026-09-01','2026-09-02',2,8,0)",
                (case, cursor.lastrowid),
            )
            rates = {"covered": 1200, "excess": 1200}
            cursor.execute(
                "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                "VALUES(%s,1,%s,'fixture','fixture',UTC_TIMESTAMP(6))",
                (case, json.dumps({"identity_name": "非市民", "rule": "non_citizen", "subsidy_hours": 0,
                                   "daily_subsidy_hours": 0, "client": rates, "payroll": rates})),
            )
            cursor.execute("UPDATE orders SET pricing_revision=1,pricing_override_event_id=%s WHERE case_no=%s",
                           (cursor.lastrowid, case))
            cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter) VALUES(%s,1,1)",
                           (case,))
            cursor.execute(
                "INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,status,"
                "effective_marker,created_by,change_reason) VALUES(%s,1,1,'effective',1,'fixture','fixture')", (case,),
            )
            generation = cursor.lastrowid
            cursor.execute("UPDATE scheduling_aggregates SET effective_generation_id=%s WHERE case_no=%s", (generation, case))
            _seed_principal(cursor, case, generation, 1, 14400, paid_a, reverse=case == cases[2])
            _seed_principal(cursor, case, generation, 2, 4800, paid_b)
        cursor.execute(
            "UPDATE staff_schedule SET service_hours_override=4 "
            "WHERE case_no IN (%s,%s,%s) AND work_date='2026-09-01'", cases,
        )
    connection.commit()

    result = query_staff_case_settlement_batch(connection, cases)
    for case in cases:
        assert query_staff_case_settlement(connection, case) == result[case]
        assert result[case].roster_known
        assert sum(line.expected_ntd for line in result[case].lines) == 19200
        assert sum(line.actual_ntd for line in result[case].lines) == (4800 if case == cases[2] else 19200)
    assert {"staff_payroll_overpayment", "staff_payroll_pending"} <= set(staff_settlement_blockers(result[cases[0]]))
    assert staff_settlement_blockers(result[cases[1]]) == ()
    assert "staff_payroll_pending" in staff_settlement_blockers(result[cases[2]])

    # Read the same posted facts through the production list, drawer and
    # post-refresh receipt. Missing client sources still prevent case closure.
    listed = query_case_list_accounting_batch(connection, dict.fromkeys(cases, "訂單完成"))
    drawer = build_accounting_workspace(connection)
    refreshed = MySqlOpenAccountingRefreshRepository(connection).read_settlement_states(cases)
    for state in refreshed:
        detailed = drawer.query(state.case_no)
        assert state.ongoing_completed is detailed.ongoing_completed is listed[state.case_no].accounting.ongoing_completed
        assert state.ongoing_blocking_reasons == detailed.ongoing_blocking_reasons
        assert state.ongoing_blocking_reasons == listed[state.case_no].accounting.ongoing_blocking_reasons
    assert listed[cases[0]].accounting.ongoing_completed is False
    assert "staff_payroll_overpayment" in listed[cases[0]].accounting.ongoing_blocking_reasons
    assert "staff_payroll_pending" in listed[cases[0]].accounting.ongoing_blocking_reasons
    assert "staff_payroll_overpayment" not in listed[cases[1]].accounting.ongoing_blocking_reasons
    assert "staff_payroll_pending" not in listed[cases[1]].accounting.ongoing_blocking_reasons

    preflight = load_export_preflight(connection, date(2026, 10, 15))
    blocked = {item.case_no: item.reason for item in preflight.blocked_settlement_cases}
    assert "超付" in blocked[cases[0]]
    assert "超付" not in blocked.get(cases[1], "")
    cash_cases = {item.case_no: item for item in MySqlCashRequirementsRepository(connection).query_cases(None, 50)}
    assert {cash_cases[case].service_hours for case in cases} == {Decimal("12")}
    assert listed[cases[2]].accounting.ongoing_completed is False
    assert "staff_payroll_pending" in listed[cases[2]].accounting.ongoing_blocking_reasons
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT event.event_type FROM staff_payout_events event "
            "JOIN staff_payout_obligation_links link ON link.payout_event_id=event.id "
            "JOIN staff_obligations obligation ON obligation.obligation_identity=link.obligation_identity "
            "JOIN case_staff_assignments assignment ON assignment.id=obligation.assignment_id "
            "WHERE obligation.case_no=%s AND assignment.assignment_sequence=1 ORDER BY event.id",
            (cases[2],),
        )
        assert [row["event_type"] for row in cursor.fetchall()] == ["payout", "reversal"]
