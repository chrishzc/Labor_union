"""
File: test_government_subsidy_durable_mysql_e2e.py
Description: 驗證舊補助寫入入口退役與 MySQL 沖正背景工作的恢復。
"""

from __future__ import annotations

from argparse import Namespace
import os
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from subsystems.jobs.command_application import DurableJobCommandApplication

from scripts.bootstrap_disposable_mysql_schema import bootstrap
from tests.test_finance_import_disposable_mysql_e2e import _insert_finance_row
from tests.test_staff_payout_durable_mysql_e2e import _apply_assignment_plan
from tests.test_assignment_plan_durable_mysql_e2e import _seed_waiting_lock_case


DATABASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")


@pytest.fixture
def _use_disposable_database(monkeypatch):
    from infrastructure.mysql import mysql_adapter

    settings = {
        "host": os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        "port": int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        "user": os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        "password": os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        "database": DATABASE,
        "charset": "utf8mb4",
    }
    monkeypatch.setattr(mysql_adapter, "DB_CONFIG", settings)


def _arguments() -> Namespace:
    return Namespace(
        host=os.environ["LABOR_UNION_TEST_MYSQL_HOST"],
        port=int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        user=os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        password=os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
        database=DATABASE,
        confirm_database=DATABASE,
    )


def _seed_receiptable_batch() -> tuple[int, int, int]:
    from infrastructure.mysql.mysql_adapter import get_connection

    connection = get_connection()
    try:
        staff_id = _seed_waiting_lock_case(connection)
        _apply_assignment_plan(connection, staff_id)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM case_staff_assignments WHERE case_no=%s AND staff_id=%s",
                ("AP-DURABLE-1", staff_id),
            )
            assignment_id = cursor.fetchone()["id"]
            cursor.execute(
                "INSERT INTO subsidy_claim_batches "
                "(application_year,quarter,revision,status,requested_amount,approved_amount,paid_amount,submitted_at,approved_at) "
                "VALUES (2026,3,1,'approved',4800,4800,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            batch_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO subsidy_claim_batch_items "
                "(batch_id,case_no,assignment_id,staff_id,claimed_hours,unit_price,requested_amount,approved_amount) "
                "VALUES (%s,'AP-DURABLE-1',%s,%s,16,300,4800,4800)",
                (batch_id, assignment_id, staff_id),
            )
            item_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO government_subsidy_batch_accounts "
                "(batch_id,aggregate_version,requested_total_ntd,approved_total_ntd,"
                "net_allocated_ntd,outstanding_ntd,status) "
                "VALUES (%s,1,4800,4800,0,4800,'approved')",
                (batch_id,),
            )
            row_id = _insert_finance_row(cursor, "b", "incoming", "2026-08-03", credit=4800)
            cursor.execute(
                "UPDATE finance_import_rows SET classification_type='government_subsidy' WHERE id=%s",
                (row_id,),
            )
        connection.commit()
        return batch_id, item_id, row_id
    finally:
        connection.close()


@pytest.mark.parametrize(
    "path",
    (
        "claim-batches/apply",
        "claim-batches/1/submit/apply",
        "claim-batches/1/approval/apply",
        "receipts/apply",
    ),
)
def test_retired_government_subsidy_apply_routes_return_period_guidance(path):
    from api.dependencies.jobs import get_durable_job_application
    from api.routes.government_subsidy import router

    app = FastAPI()
    app.include_router(router)
    jobs = Mock()
    app.dependency_overrides[get_durable_job_application] = lambda: jobs

    with TestClient(app) as client:
        response = client.post(f"/api/v1/government-subsidy/{path}", json={})

    assert response.status_code == 410
    error = response.json()["detail"]["error"]
    assert error["code"] == "government_subsidy_period_entry_required"
    assert "核對整期入款" in error["message"]
    assert jobs.mock_calls == []


@pytest.mark.parametrize(
    ("action", "intent"),
    (
        ("claim_plan", {"application_year": 2026, "quarter": 3, "revision": 1}),
        ("claim_submission", {"batch_id": 1}),
        ("claim_approval", {"batch_id": 1, "item_approvals": [{"item_id": 1, "approved_amount_ntd": 4800}]}),
        ("receipt", {
            "finance_import_row_id": 1,
            "batch_id": 1,
            "allocations": [{"target_identity": 1, "amount_ntd": 4800}],
        }),
    ),
    ids=("claim-plan", "claim-submission", "claim-approval", "receipt"),
)
def test_retired_queued_government_subsidy_command_does_not_apply(monkeypatch, action, intent):
    from api.dependencies import government_subsidy
    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql import mysql_adapter
    from shared_kernel.durable_job_queue import TerminalDurableJobError
    from shared_kernel.errors import ErrorCategory

    connection = Mock(spec_set=["close"])
    application = Mock()
    monkeypatch.setattr(mysql_adapter, "get_connection", lambda: connection)
    monkeypatch.setattr(government_subsidy, "build_government_subsidy_application", lambda _: application)
    payload = {
        "action": action,
        "intent": intent,
        "expected_batch_version": 1,
        "preview_fingerprint": "a" * 64,
        "idempotency_key": "historical-subsidy-job",
        "actor": "admin_user_id:1",
        "reason": "historical subsidy command",
        "correlation_id": "historical-subsidy-job",
    }

    with pytest.raises(TerminalDurableJobError) as rejected:
        default_job_handlers()["government_subsidy_apply"](payload)

    assert rejected.value.error.category is ErrorCategory.VALIDATION
    assert rejected.value.error.code == "invalid_government_subsidy_intent"
    assert application.mock_calls == []
    connection.close.assert_called_once_with()


@pytest.mark.skipif(
    not DATABASE,
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)
def test_government_subsidy_reversal_durable_crash_recovery_and_duplicate_apply(_use_disposable_database):
    bootstrap(_arguments())
    from api.dependencies.government_subsidy import build_government_subsidy_application
    from api.routes.government_subsidy import (
        GovernmentSubsidyReversalApplyBody,
        apply_government_subsidy_reversal,
    )
    from api.schemas.government_subsidy import GovernmentSubsidyReversalIntentView
    from domains.government_subsidy.ledger import AllocationIntent, ReceiptIntent, ReversalIntent
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.mysql_adapter import get_connection
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from shared_kernel.money import MoneyNTD
    from subsystems.access.authentication_session import AdminPrincipal
    from subsystems.government_subsidy.ledger_workflow import GovernmentSubsidyReceiptApplyRequest
    from api.dependencies.durable_job_handlers import default_job_handlers
    from subsystems.jobs.durable_job_worker import DurableJobWorker

    batch_id, item_id, receipt_row_id = _seed_receiptable_batch()
    connection = get_connection()
    try:
        application = build_government_subsidy_application(connection)
        receipt_intent = ReceiptIntent(receipt_row_id, batch_id, (AllocationIntent(item_id, MoneyNTD(4800)),))
        receipt_preview = application.preview_receipt(receipt_intent)
        source_receipt = application.apply_receipt(GovernmentSubsidyReceiptApplyRequest(
            receipt_intent, ExpectedVersion(receipt_preview.candidate.expected_batch_version),
            receipt_preview.fingerprint, IdempotencyKey("reversal-source-receipt"),
            ActorContext("durable-test"), "create reversal source", CorrelationId("reversal-source-receipt"),
        ))
        with connection.cursor() as cursor:
            reversal_row_id = _insert_finance_row(cursor, "c", "outgoing", "2026-08-04", debit=4800)
            cursor.execute("UPDATE finance_import_rows SET classification_type='government_subsidy' WHERE id=%s", (reversal_row_id,))
        connection.commit()
        reversal_intent = ReversalIntent(reversal_row_id, source_receipt.transaction_id)
        preview = application.preview_reversal(reversal_intent)
        body = GovernmentSubsidyReversalApplyBody(
            intent=GovernmentSubsidyReversalIntentView(
                finance_import_row_id=reversal_row_id,
                source_receipt_id=source_receipt.transaction_id,
            ),
            expected_batch_version=preview.candidate.expected_batch_version,
            preview_fingerprint=preview.fingerprint.value,
            reason="durable government reversal e2e",
        )
        repository = BackgroundJobRepository(connection)
        kwargs = {
            "body": body,
            "idempotency_key": "government-reversal-durable-apply",
            "correlation_id": "government-reversal-durable-apply",
            "principal": AdminPrincipal(1, "durable-test", "Durable Test", "system_admin"),
            "job_application": DurableJobCommandApplication(repository, connection),
        }
        apply_government_subsidy_reversal(**kwargs)
        response = apply_government_subsidy_reversal(**kwargs)
        job_id = response.data.job_id
        connection.begin()
        assert repository.claim_next_canonical_command("crashed-worker", 60) is not None
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute("UPDATE background_jobs SET lease_expires_at=DATE_SUB(CURRENT_TIMESTAMP(6), INTERVAL 1 SECOND) WHERE job_id=%s", (job_id,))
        connection.commit()
    finally:
        connection.close()

    worker_connection = get_connection()
    try:
        worker = DurableJobWorker(BackgroundJobRepository(worker_connection), worker_connection, default_job_handlers(), "government-reversal-durable-worker", retry_delay_seconds=0)
        assert worker.recover_and_run_once() is True
        assert worker.recover_and_run_once() is False
        stored = BackgroundJobRepository(worker_connection).get_job(job_id)
        assert stored is not None
        assert stored.status == "succeeded"
        assert stored.attempt_count == 2
        with worker_connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS count FROM government_subsidy_transactions")
            assert cursor.fetchone() == {"count": 2}
    finally:
        worker_connection.close()
