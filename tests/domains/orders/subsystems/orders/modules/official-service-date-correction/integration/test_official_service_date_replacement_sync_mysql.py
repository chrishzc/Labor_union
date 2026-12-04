"""Phase 1.1 Disposable MySQL acceptance: service date replacement holiday flags & Client Finance sync."""
from argparse import Namespace
from dataclasses import replace
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

_shared = runpy.run_path(
    str(Path(__file__).resolve().parents[3] / "integration" / "test_order_terms_empty_service_time_disposable_mysql.py")
)
_CASE_NO = "115000498"
_seed, _seed_effective_assignment = (_shared[name] for name in ("_seed", "_seed_effective_assignment"))
_seed.__globals__["_CASE_NO"] = _CASE_NO

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.client_receipt_reconciliation_repository import MySqlClientReceiptReconciliationRepository
from infrastructure.mysql.nas_mutations import ensure_nas_procedures
from infrastructure.mysql.official_service_date_correction_repository import (
    MySqlOfficialServiceDateCorrectionRepository,
)
from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.reconciliation_workflow import (
    ClientReconciliationApplyRequest,
    ClientReconciliationWorkflow,
    ReconciliationSelection,
)
from api.dependencies.client_receipt_reconciliation import ClientReceiptReconciliationApplication
from subsystems.orders.official_service_date_correction_workflow import (
    OfficialServiceDateCorrectionWorkflow,
    ServiceAttributionChange,
)
from subsystems.orders.terms_workflow import OrderTermsApplyRequest, OrderTermsWorkflow

pytestmark = pytest.mark.skipif(os.getenv("ACCOUNTING_SYNC_MYSQL") != "1", reason="opt-in localhost acceptance")


@pytest.fixture
def connection():
    config = mysql_adapter._database_config_from_environment()
    assert config["host"] in {"127.0.0.1", "localhost"}
    assert os.getenv("APP_ENV", "development") == "development"
    name = "lu_test_phase11_date_sync_" + uuid4().hex[:12]
    bootstrap(Namespace(**{key: config[key] for key in ("host", "port", "user", "password")},
                        database=name, confirm_database=name))
    conn = pymysql.connect(**{**config, "database": name, "charset": "utf8mb4",
                              "cursorclass": pymysql.cursors.DictCursor, "autocommit": False})
    try:
        ensure_nas_procedures(conn)
        _seed(conn, service_days=5, empty_service_time=False)
        _seed_effective_assignment(conn, service_days=5)
        yield conn
    finally:
        conn.rollback()
        conn.close()
        server = pymysql.connect(**{key: value for key, value in config.items() if key != "database"})
        try:
            with server.cursor() as cursor:
                cursor.execute(f"DROP DATABASE `{name}`")
        finally:
            server.close()


def _init_completed_case(conn, *, enabled_holiday: date, disabled_holiday: date) -> int:
    terms_wf = OrderTermsWorkflow(
        MySqlOrderTermsRepository(conn),
        lambda: MySqlUnitOfWork(conn),
        FixedBusinessClock(datetime(2026, 11, 9, 12, tzinfo=TAIPEI_TIME_ZONE)),
    )
    current = MySqlOrderTermsRepository(conn).load_for_query(_CASE_NO).registry.order.terms
    proposed = replace(current, floor_fee=MoneyNTD(0))
    preview = terms_wf.preview(_CASE_NO, proposed)
    terms_wf.apply(OrderTermsApplyRequest(
        _CASE_NO, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint,
        IdempotencyKey("phase11-init-terms"), ActorContext("synthetic-accounting"),
        "建立初始帳務", CorrelationId("phase11-init"),
    ))
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO holidays(holiday_date,holiday_name,is_double_pay_default) "
            "VALUES (%s,'國慶日',1),(%s,'未啟用假日',0)",
            (enabled_holiday, disabled_holiday),
        )
        cursor.execute(
            "UPDATE orders SET status='訂單完成',actual_start_date='2026-10-01',"
            "actual_end_date='2026-10-05',staff_payment_due_date='2026-11-15' "
            "WHERE case_no=%s",
            (_CASE_NO,),
        )
        cursor.execute(
            "INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,"
            "after_status,actor,business_date,expected_version,idempotency_key,facts_snapshot) "
            "SELECT case_no,'synthetic_completion','服務中','訂單完成','synthetic','2026-10-06',"
            "lifecycle_version,'phase11-completion','{}' FROM orders WHERE case_no=%s",
            (_CASE_NO,),
        )
        cursor.execute(
            "SELECT id FROM case_staff_assignments WHERE case_no=%s ORDER BY id DESC LIMIT 1",
            (_CASE_NO,),
        )
        assignment_id = int(cursor.fetchone()["id"])
    conn.commit()
    return assignment_id


def _accounting_snapshot(conn) -> dict[str, object]:
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT obligation_identity,obligation_type,direction,amount_due_ntd,due_date,status "
            "FROM client_obligations WHERE case_no=%s ORDER BY obligation_identity",
            (_CASE_NO,),
        )
        client_obligations = cursor.fetchall()
        cursor.execute(
            "SELECT deposit_due_date,first_payment_due_date,second_payment_due_date "
            "FROM client_payment_terms WHERE case_no=%s",
            (_CASE_NO,),
        )
        client_terms = cursor.fetchone()
        cursor.execute(
            "SELECT obligation_identity,staff_id,obligation_kind,direction,amount_due_ntd,due_date,status "
            "FROM staff_obligations WHERE case_no=%s ORDER BY obligation_identity",
            (_CASE_NO,),
        )
        staff_obligations = cursor.fetchall()
        cursor.execute(
            "SELECT a.staff_id,s.work_date,s.is_double_pay "
            "FROM staff_schedule s "
            "JOIN case_staff_assignments a ON a.id=s.assignment_id "
            "JOIN scheduling_aggregates g ON g.effective_generation_id=a.generation_id "
            "WHERE a.case_no=%s AND s.effective_marker=1 ORDER BY s.work_date",
            (_CASE_NO,),
        )
        schedule = cursor.fetchall()
    return {
        "client_total": sum(
            int(row["amount_due_ntd"])
            for row in client_obligations
            if row["status"] != "cancelled" and row["direction"] == "receivable_from_client"
        ),
        "client_obligations": client_obligations,
        "client_terms": client_terms,
        "staff_total": sum(
            int(row["amount_due_ntd"])
            for row in staff_obligations
            if row["status"] != "cancelled" and row["direction"] == "payable_to_staff"
        ),
        "staff_obligations": staff_obligations,
        "schedule": schedule,
    }


def _attribution_workflow(conn) -> OfficialServiceDateCorrectionWorkflow:
    return OfficialServiceDateCorrectionWorkflow(
        MySqlOfficialServiceDateCorrectionRepository(conn),
        lambda: MySqlUnitOfWork(conn),
    )


def _apply_date_swap(conn, workflow, old_day: date, new_day: date, key: str):
    facts = workflow.query(_CASE_NO)
    assignment = facts.assignments[0]
    change = ServiceAttributionChange(
        assignment.assignment_id, assignment.staff_id,
        (old_day,), "實際服務日替換佐證", replacement_dates=(new_day,),
    )
    preview = workflow.preview_attribution(_CASE_NO, change)
    receipt = workflow.apply_attribution(
        _CASE_NO, change,
        expected_order_version=preview.facts.order_version,
        expected_scheduling_version=preview.facts.scheduling_version,
        preview_fingerprint=preview.fingerprint.value,
        actor="synthetic-accounting", reason="服務日替換對齊有效假日",
        idempotency_key=key, correlation_id=key,
    )
    return preview, receipt


def test_standard_service_date_replacement_aligns_schedule_client_and_payroll(connection):
    enabled_holiday = date(2026, 10, 10)
    disabled_holiday = date(2026, 10, 12)
    _init_completed_case(connection, enabled_holiday=enabled_holiday, disabled_holiday=disabled_holiday)
    baseline = _accounting_snapshot(connection)
    assert baseline["client_total"] == 16000
    assert baseline["staff_total"] == 12000
    workflow = _attribution_workflow(connection)

    # 1) 平日 -> 啟用假日
    p1, r1 = _apply_date_swap(connection, workflow, date(2026, 10, 5), enabled_holiday, "swap-to-holiday")
    assert p1.accounting_freeze_reminder is None
    assert r1.accounting_freeze_reminder is None
    after_holiday = _accounting_snapshot(connection)
    assert any(row["work_date"] == enabled_holiday and row["is_double_pay"] == 1 for row in after_holiday["schedule"])
    assert after_holiday["client_total"] > baseline["client_total"]
    assert after_holiday["staff_total"] > baseline["staff_total"]
    assert after_holiday["client_terms"] == baseline["client_terms"]

    # 2) 啟用假日 -> 平日 (回退為標準平日金額，不平移舊假日旗標)
    p2, r2 = _apply_date_swap(connection, workflow, enabled_holiday, date(2026, 10, 6), "swap-back-weekday")
    assert p2.accounting_freeze_reminder is None
    assert r2.accounting_freeze_reminder is None
    after_weekday = _accounting_snapshot(connection)
    assert all(row["is_double_pay"] == 0 for row in after_weekday["schedule"])
    assert after_weekday["client_total"] == baseline["client_total"]
    assert after_weekday["staff_total"] == baseline["staff_total"]
    assert after_weekday["client_terms"] == baseline["client_terms"]

    # 3) 平日 -> 未啟用假日 (不加倍)
    p3, r3 = _apply_date_swap(connection, workflow, date(2026, 10, 6), disabled_holiday, "swap-disabled-holiday")
    assert p3.accounting_freeze_reminder is None
    assert r3.accounting_freeze_reminder is None
    after_disabled = _accounting_snapshot(connection)
    assert any(row["work_date"] == disabled_holiday and row["is_double_pay"] == 0 for row in after_disabled["schedule"])
    assert after_disabled["client_total"] == baseline["client_total"]
    assert after_disabled["staff_total"] == baseline["staff_total"]


def test_intervened_service_date_replacement_preserves_original_ledgers_and_returns_reminder(connection):
    enabled_holiday = date(2026, 10, 10)
    disabled_holiday = date(2026, 10, 12)
    _init_completed_case(connection, enabled_holiday=enabled_holiday, disabled_holiday=disabled_holiday)
    before = _accounting_snapshot(connection)

    repo = MySqlClientReceiptReconciliationRepository(connection)
    app = ClientReceiptReconciliationApplication(repo, ClientReconciliationWorkflow(repo, lambda: MySqlUnitOfWork(connection)))
    obligations = app.query(_CASE_NO)["obligations"]
    target_id = obligations[0]["obligation_identity"]
    amount = int(obligations[0]["amount_due_ntd"])
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT IGNORE INTO client_legacy_virtual_accounts"
            "(case_no,virtual_account,source_content_digest,source_row,created_by) "
            "VALUES (%s,'99781699115498',%s,2,'synthetic')",
            (_CASE_NO, "b" * 64),
        )
        cursor.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) VALUES ('sinopac','phase11',1,1)")
        batch_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,"
            "credit,direction,cancellation_code,bank_references,warnings,raw_payload,classification_type) "
            "VALUES (%s,%s,'sinopac','2026-10-02',%s,'incoming','99781699115498',%s,'[]','{}','client_receipt')",
            (hashlib.sha256(uuid4().bytes).hexdigest(), batch_id, amount, json.dumps({"銷帳編號": "99781699115498"})),
        )
        row_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,"
            "classification_version,canonical_fact_version,classification_type,disposition,"
            "decision_facts_fingerprint,target_identities,evidence,available_actions,actor,reason) "
            "VALUES (%s,%s,1,1,'client_receipt','manual_review',%s,%s,'[]','[]','synthetic','reconcile deposit')",
            (batch_id, row_id, "a" * 64, json.dumps([target_id])),
        )
    connection.commit()

    selection = ReconciliationSelection(_CASE_NO, None, (str(row_id),), (target_id,), allow_partial_receipt=False)
    rec_preview = app.preview(selection)
    app.apply(ClientReconciliationApplyRequest(
        selection, ExpectedVersion(rec_preview.account_version), rec_preview.fingerprint,
        IdempotencyKey("phase11-reconcile-deposit"), ActorContext("synthetic-accounting"),
        "核銷訂金形成已介入案", CorrelationId("phase11-rec"),
    ))
    settled_snapshot = _accounting_snapshot(connection)
    with connection.cursor() as cursor:
        cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s", (_CASE_NO,))
        cf_ver_before = cursor.fetchone()["aggregate_version"]
        cursor.execute("SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s", (_CASE_NO,))
        pr_ver_before = cursor.fetchone()["aggregate_version"]

    workflow = _attribution_workflow(connection)
    preview, receipt = _apply_date_swap(connection, workflow, date(2026, 10, 5), enabled_holiday, "intervened-swap")
    assert preview.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER
    assert receipt.accounting_freeze_reminder == ACCOUNTING_FREEZE_REMINDER

    after = _accounting_snapshot(connection)
    assert any(row["work_date"] == enabled_holiday and row["is_double_pay"] == 1 for row in after["schedule"])
    assert after["client_obligations"] == settled_snapshot["client_obligations"]
    assert after["client_terms"] == settled_snapshot["client_terms"]
    assert after["staff_obligations"] == settled_snapshot["staff_obligations"]
    assert after["client_total"] == settled_snapshot["client_total"]
    assert after["staff_total"] == settled_snapshot["staff_total"]
    assert before["staff_obligations"] == after["staff_obligations"]

    with connection.cursor() as cursor:
        cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s", (_CASE_NO,))
        assert cursor.fetchone()["aggregate_version"] == cf_ver_before
        cursor.execute("SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s", (_CASE_NO,))
        assert cursor.fetchone()["aggregate_version"] == pr_ver_before
        assert preview.funding_review_staff == ()
        assert receipt.funding_review_pending is False
        cursor.execute(
            "SELECT facts_snapshot FROM order_lifecycle_state_events "
            "WHERE case_no=%s AND trigger_event='official_service_attribution_corrected' ORDER BY id DESC LIMIT 1",
            (_CASE_NO,),
        )
        snap = json.loads(cursor.fetchone()["facts_snapshot"])
        assert snap["accounting_freeze_reminder"] == ACCOUNTING_FREEZE_REMINDER
        assert "funding_review" not in snap
