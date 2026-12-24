"""Real MySQL attribution apply/replay must synchronize Government without changing posted or manual amounts."""

from argparse import Namespace
from contextlib import closing
from datetime import date
import os
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
from infrastructure.mysql.nas_mutations import ensure_nas_procedures
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from subsystems.orders.official_service_date_correction_workflow import ServiceAttributionChange


@pytest.fixture(scope="module")
def attribution_seed():
    # Use the existing real preview/apply synthetic completed-case fixture, but
    # bind the explicit test case number when seeding and use CI's isolated DB.
    path = Path(__file__).resolve().parents[3] / (
        "domains/orders/subsystems/orders/modules/official-service-date-correction/integration/"
        "test_official_service_date_replacement_sync_mysql.py"
    )
    return runpy.run_path(str(path))


@pytest.fixture()
def completed_case(attribution_seed):
    assert os.environ.get("APP_ENV") == "test"
    assert os.environ.get("DB_HOST") in {"127.0.0.1", "localhost"}
    assert os.environ.get("DB_DATABASE", "").startswith("lu_test_")
    config = mysql_adapter._database_config_from_environment()
    server = {key: config[key] for key in ("host", "port", "user", "password")}
    database = f"lu_test_attribution_gov_{uuid4().hex[:12]}"
    case_no = attribution_seed["_CASE_NO"]
    bootstrap(Namespace(**server, database=database, confirm_database=database))
    try:
        with closing(pymysql.connect(**{**config, "database": database,
                                       "cursorclass": pymysql.cursors.DictCursor, "autocommit": False})) as conn:
            ensure_nas_procedures(conn)
            attribution_seed["_seed"](conn, service_days=5, empty_service_time=False, case_no=case_no)
            attribution_seed["_seed_effective_assignment"](conn, service_days=5, case_no=case_no)
            attribution_seed["_init_completed_case"](
                conn, enabled_holiday=date(2026, 10, 10), disabled_holiday=date(2026, 10, 12),
            )
            yield conn, case_no
    finally:
        with closing(pymysql.connect(**server, autocommit=True)) as conn, conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")


def _storage(conn, case_no):
    with conn.cursor() as cursor:
        cursor.execute("SELECT actual_end_date,service_days,lifecycle_version FROM orders WHERE case_no=%s", (case_no,))
        order = cursor.fetchone()
        cursor.execute(
            "SELECT s.work_date,s.service_hours_override FROM staff_schedule s "
            "JOIN scheduling_aggregates g ON g.effective_generation_id=s.generation_id "
            "WHERE s.case_no=%s AND s.effective_marker=1 AND s.is_work_day=1 ORDER BY s.work_date", (case_no,),
        )
        days = tuple(cursor.fetchall())
        cursor.execute(
            "SELECT amount_mode,computed_ntd,effective_ntd FROM government_subsidy_amount_controls WHERE case_no=%s",
            (case_no,),
        )
        government = cursor.fetchone()
        cursor.execute(
            "SELECT action,before_ntd,after_ntd,computed_ntd FROM government_subsidy_amount_changes "
            "WHERE case_no=%s ORDER BY id", (case_no,),
        )
        changes = tuple(cursor.fetchall())
        cursor.execute("SELECT * FROM client_ledger_entries WHERE case_no=%s ORDER BY id", (case_no,))
        ledger = tuple(cursor.fetchall())
        cursor.execute("SELECT * FROM finance_case_accounting_markers WHERE case_no=%s", (case_no,))
        marker = cursor.fetchone()
        return order, days, government, changes, ledger, marker


@pytest.mark.parametrize("mode,root_closed", [
    ("automatic", False), ("manual", False), ("automatic", True), ("paid", False),
])
def test_attribution_date_swap_synchronizes_real_government_only_if_unclosed(
    completed_case, attribution_seed, mode, root_closed,
):
    conn, case_no = completed_case
    # Explicit seeded policy: ordinary citizen daily subsidy 4h × 5 days × 300/hr.
    assert query_case_subsidy_amount(conn, case_no).amount_ntd == 6000
    existing_amount = 1000
    with conn.cursor() as cursor:
        if mode == "paid":
            # Freeze an already reconciled, historical subsidy amount. The
            # original bank import, receipt and member must not be rewritten;
            # the correction is a distinct balance owned by Government.
            cursor.execute(
                "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,"
                "credit,debit,currency,bank_references,warnings,raw_payload,classification_type) "
                "VALUES(%s,'legacy','2026-11-15','incoming',%s,0,'TWD',JSON_OBJECT(),JSON_ARRAY(),"
                "JSON_OBJECT(),'government_subsidy')",
                (uuid4().hex + uuid4().hex, existing_amount),
            )
            bank_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO government_subsidy_period_entries(period_unit,period_year,period_index,"
                "period_start,period_end,finance_import_row_id,amount_ntd,paid_on,idempotency_key,actor) "
                "VALUES('month',2026,10,'2026-10-01','2026-11-01',%s,%s,'2026-11-15','synthetic-paid','synthetic')",
                (bank_id, existing_amount),
            )
            paid_receipt = cursor.lastrowid
            cursor.execute(
                "INSERT INTO government_subsidy_period_members(receipt_id,case_no,service_end_date,amount_ntd) "
                "VALUES(%s,%s,'2026-10-05',%s)", (paid_receipt, case_no, existing_amount),
            )
        else:
            cursor.execute(
                "INSERT INTO government_subsidy_amount_controls(case_no,period_year,amount_mode,computed_ntd,effective_ntd) "
                "VALUES(%s,2026,%s,%s,%s)", (case_no, mode, existing_amount, existing_amount),
            )
        if root_closed:
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers(case_no,reason,actor,source_versions,"
                "accounting_snapshot,operation_key) VALUES(%s,'synthetic close','synthetic','{}','{}','synthetic-root-close')",
                (case_no,),
            )
    conn.commit()
    before = _storage(conn, case_no)
    if mode == "paid":
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM finance_import_rows WHERE id=%s", (bank_id,))
            paid_bank_before = cursor.fetchone()
            cursor.execute("SELECT * FROM government_subsidy_period_entries WHERE id=%s", (paid_receipt,))
            paid_entry_before = cursor.fetchone()
            cursor.execute("SELECT * FROM government_subsidy_period_members WHERE receipt_id=%s", (paid_receipt,))
            paid_member_before = cursor.fetchone()
    workflow = attribution_seed["_attribution_workflow"](conn)
    assignment = workflow.query(case_no).assignments[0]
    change = ServiceAttributionChange(
        assignment.assignment_id, assignment.staff_id, (date(2026, 10, 5),),
        "實際服務日期更正測試", replacement_dates=(date(2026, 10, 6),),
    )
    preview = workflow.preview_attribution(case_no, change)
    assert _storage(conn, case_no) == before  # Preview never writes.
    request = dict(
        expected_order_version=preview.facts.order_version,
        expected_scheduling_version=preview.facts.scheduling_version,
        preview_fingerprint=preview.fingerprint.value, actor="synthetic",
        reason="正式日期更正", idempotency_key="synthetic-attribution-gov",
        correlation_id="synthetic-attribution-gov",
    )
    receipt = workflow.apply_attribution(case_no, change, **request)
    conn.commit()
    after = _storage(conn, case_no)
    order, dates, government, changes, ledger, marker = after
    assert order["service_days"] == len(dates) == 5
    assert order["actual_end_date"] == date(2026, 10, 6)
    assert order["lifecycle_version"] == receipt.order_version
    assert date(2026, 10, 5) not in {day["work_date"] for day in dates}
    assert ledger == before[4] and marker == before[5]
    if root_closed:
        assert government == before[2] and changes == before[3]
    else:
        after_effective = existing_amount if mode == "manual" else 6000
        assert government == {
            "amount_mode": "automatic" if mode == "paid" else mode,
            "computed_ntd": 6000, "effective_ntd": after_effective,
        }
        assert changes == ({
            "action": "source_update", "before_ntd": existing_amount,
            "after_ntd": after_effective, "computed_ntd": 6000,
        },)
    assert workflow.apply_attribution(case_no, change, **request) == receipt
    assert _storage(conn, case_no) == after  # Replay does not duplicate any writes/events.
    if mode == "paid":
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM finance_import_rows WHERE id=%s", (bank_id,))
            assert cursor.fetchone() == paid_bank_before
            cursor.execute("SELECT * FROM government_subsidy_period_entries WHERE id=%s", (paid_receipt,))
            assert cursor.fetchone() == paid_entry_before
            cursor.execute("SELECT * FROM government_subsidy_period_members WHERE receipt_id=%s", (paid_receipt,))
            assert cursor.fetchone() == paid_member_before
            cursor.execute(
                "SELECT balance_kind,direction,expected_ntd FROM government_subsidy_period_balances "
                "WHERE root_receipt_id=%s AND case_no=%s", (paid_receipt, case_no),
            )
            assert tuple(cursor.fetchall()) == ({
                "balance_kind": "correction", "direction": "receivable", "expected_ntd": 5000,
            },)
