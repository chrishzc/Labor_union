"""Signing date save and the LINE reminder worker share the persisted deposit due date."""

from datetime import date, datetime, timezone
from pathlib import Path
import json
import runpy
from types import SimpleNamespace

import pytest

from domains.line.configuration import LineConfigurationKind
from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.contract_signing_date_repository import MySqlContractSigningDateRepository
from infrastructure.mysql.deposit_payment_query_repository import MySqlDepositPaymentQueryRepository
from infrastructure.mysql.deposit_notification_repository import MySqlDepositNotificationRepository
from infrastructure.mysql.line_delivery_task_repository import MySqlLineDeliveryTaskRepository
from infrastructure.mysql.line_receipt_outbox_audit import MySqlLineAuditRepository, MySqlLineIdempotencyReceiptRepository
from infrastructure.mysql.payment_reminder_notification_repository import MySqlPaymentReminderNotificationRepository
from infrastructure.mysql.overdue_payment_query_repository import MySqlOverduePaymentQueryRepository
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from shared_kernel.identities import ActorContext, CorrelationId
from subsystems.contract_signing.signing_date_workflow import ContractSigningDateWorkflow
from subsystems.line.deposit_notifications import DepositNotificationApplication, REMINDER
from subsystems.line.payment_reminder_notifications import INITIAL, FOLLOWUP, PaymentReminderNotificationWorker
from subsystems.line import service_start_messages


_CASE = "126000123"
_IDENTITY = "deposit:" + _CASE


@pytest.fixture()
def runtime(monkeypatch):
    support = runpy.run_path(str(Path(__file__).resolve().parents[3] / "integration/test_contract_signing_date_and_versions.py"))
    db = support["sqlite_db"].__wrapped__()
    db.executescript("""
        CREATE TABLE finance_case_subsidy_plan_events(case_no TEXT,version INTEGER,scheme TEXT);
        CREATE TABLE finance_case_arrangement_events(case_no TEXT,version INTEGER,action TEXT);
        CREATE TABLE order_terms_apply_receipts(id INTEGER,case_no TEXT,result_snapshot TEXT);
        CREATE TABLE finance_case_accounting_markers(case_no TEXT,accounting_snapshot TEXT);
        CREATE TABLE line_inbox_events(source_type TEXT,source_identity TEXT,event_type TEXT,occurred_at_utc TEXT);
        ALTER TABLE line_command_receipts ADD COLUMN correlation_id TEXT;
        ALTER TABLE line_command_receipts ADD COLUMN result_snapshot TEXT;
    """)
    support["_seed_case"](db, _CASE, signing_date="2026-12-15", deposit_due_date="2026-12-17", planned_start="2026-12-26")
    db.execute("UPDATE clients SET name='Synthetic signing date customer'")
    db.commit()

    class Cursor(support["_Cursor"]):
        def execute(self, sql, params=()):
            # Only the unseeded Root-closed branch uses MySQL JSON_TABLE; use
            # SQLite's JSON row iterator for this same predicate in the fixture.
            for alias in ("o", "d"):
                sql = sql.replace(
                    root_obligation_is_open_sql(f"{alias}.case_no", f"{alias}.obligation_identity", include_legacy=True),
                    f"""NOT EXISTS (SELECT 1 FROM finance_case_accounting_markers m
                    WHERE m.case_no={alias}.case_no AND
                    (JSON_EXTRACT(m.accounting_snapshot,'$.line_settlement_recorded') IS NULL OR EXISTS
                    (SELECT 1 FROM json_each(m.accounting_snapshot,'$.amounts') j
                    WHERE JSON_EXTRACT(j.value,'$.identity')={alias}.obligation_identity
                    AND CAST(JSON_EXTRACT(j.value,'$.root_settled_ntd') AS INTEGER)>0)))""",
                )
            super().execute(sql, params)

    class Connection(support["_Connection"]):
        def cursor(self):
            return Cursor(self.raw)

    conn = Connection(db)

    # Ensure no anything except the disposable connection is opened even when
    # the card's bank display helper resolves the synthetic case.
    def refuse_real_database():
        raise AssertionError("unexpected external DB access")
    monkeypatch.setattr(mysql_adapter, "get_connection", refuse_real_database)
    real_bank_info = service_start_messages.resolve_case_bank_account_info

    def bank_info(_cursor, case_no):
        with conn.cursor() as cursor:
            return real_bank_info(cursor, case_no)

    monkeypatch.setattr(service_start_messages, "resolve_case_bank_account_info", bank_info)

    class Unit(support["_Uow"]):
        def __init__(self):
            super().__init__(db)
            self.deposit_payments = MySqlDepositPaymentQueryRepository(conn)
            self.deposit_notifications = MySqlDepositNotificationRepository(conn)
            self.payment_reminder_notifications = MySqlPaymentReminderNotificationRepository(conn)
            self.delivery_tasks = MySqlLineDeliveryTaskRepository(conn)
            self.audit = MySqlLineAuditRepository(conn)
            self.receipts = MySqlLineIdempotencyReceiptRepository(conn)
            self.configurations = SimpleNamespace(get=lambda kind: SimpleNamespace(
                revision=SimpleNamespace(value=1),
                definition_json=json.dumps({} if kind is LineConfigurationKind.MESSAGE_SCHEDULES else {"templates": []}),
            ))

    signing = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(conn), Unit)
    clock = [datetime(2026, 12, 17, 1, tzinfo=timezone.utc)]
    deposit = DepositNotificationApplication(Unit, lambda: clock[0], liff_id="synthetic-liff", bank_code="807")
    worker = PaymentReminderNotificationWorker(Unit, lambda: clock[0], deposit)
    try:
        yield SimpleNamespace(db=db, conn=conn, signing=signing, worker=worker, clock=clock)
    finally:
        db.close()


def _save(rt, signing_date, *, sync=True):
    return rt.signing.update(_CASE, contract_signing_date=signing_date, sync_deposit_due_date=sync,
                             actor=ActorContext("synthetic"), correlation_id=CorrelationId("synthetic-date"))


def _dates(rt):
    return tuple(rt.db.execute(
        "SELECT o.contract_signing_date,t.deposit_due_date,d.due_date,d.projection_version "
        "FROM orders o JOIN client_payment_terms t ON t.case_no=o.case_no "
        "JOIN client_obligations d ON d.case_no=o.case_no AND obligation_type='deposit' "
        "WHERE o.case_no=?", (_CASE,),
    ).fetchone())


def _tasks(rt, source=None):
    query = "SELECT * FROM line_delivery_tasks"
    return [dict(row) for row in rt.db.execute(
        query + (" WHERE source_aggregate_type=?" if source else "") + " ORDER BY id",
        (source,) if source else (),
    )]


def _at(rt, day, hour=2, minute=0):
    rt.clock[0] = datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def _private_card_text(row, day):
    # Actual composed/serialized Flex snapshot, not a mock call.
    payload = json.loads(row["payload_snapshot"])
    text = json.dumps(payload, ensure_ascii=False)
    assert day in text and row["recipient_type"] == "user" and row["recipient_identity"] == f"U-{_CASE}"


def test_signing_date_changes_initial_card_and_only_unattempted_followup_after_new_due_date(runtime):
    rt = runtime
    assert rt.worker._queue(_IDENTITY) == 1
    initial_old, = _tasks(rt, INITIAL)
    _private_card_text(initial_old, "2026-12-17")
    # The other legacy/manual deposit task is retryable but never attempted.
    rt.db.execute(
        "INSERT INTO line_delivery_tasks(source_aggregate_type,source_aggregate_identity,idempotency_key,"
        "processing_status,completed_attempts,next_attempt_at_utc,lease_owner) VALUES(?,?,?,"
        "'retryable_failed',0,'2026-12-17 03:00:00','old-lease')",
        (REMINDER, _CASE + ":old", "synthetic-legacy-old"),
    )
    rt.db.commit()
    result = _save(rt, date(2026, 12, 21))
    assert result.deposit_due_date_updated and result.cancelled_line_reminder_count == 2
    assert _dates(rt) == ("2026-12-21", "2026-12-23", "2026-12-23", 2)
    assert rt.signing.query(_CASE).deposit_due_date == date(2026, 12, 23)
    for task in _tasks(rt):
        assert task["processing_status"] == "cancelled"
        assert task["completed_attempts"] == 0
        assert task["error_code"] == "superseded_by_signing_date"
        assert task["next_attempt_at_utc"] is None and task["lease_owner"] is None

    assert rt.worker._queue(_IDENTITY) == 1 and rt.worker._queue(_IDENTITY) == 0
    old, new = _tasks(rt, INITIAL)
    assert old["id"] == initial_old["id"] and old["processing_status"] == "cancelled"
    _private_card_text(new, "2026-12-23")
    assert "2026-12-17" not in new["payload_snapshot"]
    rt.db.execute("UPDATE line_delivery_tasks SET processing_status='sent',completed_attempts=1,sent_at_utc=? WHERE id=?",
                  ("2026-12-17 01:30:00", new["id"]))
    rt.db.commit()
    overdue = MySqlOverduePaymentQueryRepository(rt.conn)
    assert overdue.list(date(2026, 12, 23), 1, 25)[1] == 0
    payments, total = overdue.list(date(2026, 12, 24), 1, 25)
    assert total == 1 and payments[0].due_date == date(2026, 12, 23)
    _at(rt, 23)
    assert rt.worker._queue(_IDENTITY) == 0
    _at(rt, 24, 1, 59)  # 09:59 Taipei
    assert rt.worker._queue(_IDENTITY) == 0
    _at(rt, 24)
    assert rt.worker._queue(_IDENTITY) == 1
    followup_old, = _tasks(rt, FOLLOWUP)
    _private_card_text(followup_old, "2026-12-23")
    rt.db.execute("UPDATE line_delivery_tasks SET processing_status='retryable_failed',next_attempt_at_utc=? WHERE id=?",
                  ("2026-12-24 03:00:00", followup_old["id"]))
    rt.db.commit()

    # A second signing change caps 12/25+2 at planned start 12/26.
    result = _save(rt, date(2026, 12, 25))
    assert result.deposit_due_date_updated and result.cancelled_line_reminder_count == 1
    assert _dates(rt) == ("2026-12-25", "2026-12-26", "2026-12-26", 3)
    cancelled, = _tasks(rt, FOLLOWUP)
    assert cancelled["processing_status"] == "cancelled" and cancelled["error_code"] == "superseded_by_signing_date"
    assert cancelled["next_attempt_at_utc"] is None
    assert _tasks(rt, INITIAL)[1]["processing_status"] == "sent"
    assert overdue.list(date(2026, 12, 24), 1, 25)[1] == 0
    _at(rt, 26)
    assert rt.worker._queue(_IDENTITY) == 0 and len(_tasks(rt, FOLLOWUP)) == 1
    _at(rt, 27)
    assert rt.worker._queue(_IDENTITY) == 1
    stale, replacement = _tasks(rt, FOLLOWUP)
    assert stale["id"] == cancelled["id"] and replacement["idempotency_key"] != stale["idempotency_key"]
    _private_card_text(replacement, "2026-12-26")
    assert "2026-12-23" not in replacement["payload_snapshot"]
    assert rt.worker._queue(_IDENTITY) == 0 and len(_tasks(rt, FOLLOWUP)) == 2
    # Another cause cancels the replacement: the earlier signing-date
    # supersession must not reopen it, even if signing date changes again.
    rt.db.execute("UPDATE line_delivery_tasks SET processing_status='cancelled',error_code='other_cancellation' WHERE id=?",
                  (replacement["id"],))
    rt.db.commit()
    _save(rt, date(2026, 12, 23))
    assert _dates(rt) == ("2026-12-23", "2026-12-25", "2026-12-25", 4)
    assert rt.worker._queue(_IDENTITY) == 0 and len(_tasks(rt, FOLLOWUP)) == 2


@pytest.mark.parametrize("reason", ["settled", "service_started", "sync_disabled"])
def test_protected_signing_change_does_not_alter_due_date_or_cancel_reminder(runtime, reason):
    rt = runtime
    assert rt.worker._queue(_IDENTITY) == 1
    if reason == "settled":
        rt.db.execute("UPDATE client_obligations SET status='settled',amount_due_ntd=0 WHERE obligation_identity=?", (_IDENTITY,))
    elif reason == "service_started":
        rt.db.execute("UPDATE orders SET status='服務中' WHERE case_no=?", (_CASE,))
    rt.db.commit()
    before = _tasks(rt)
    result = _save(rt, date(2026, 12, 21), sync=reason != "sync_disabled")
    assert not result.deposit_due_date_updated and result.cancelled_line_reminder_count == 0
    assert _dates(rt) == ("2026-12-21", "2026-12-17", "2026-12-17", 1)
    assert _tasks(rt) == before


@pytest.mark.parametrize("state,attempts,error", [
    ("sent", 1, None),
    ("retryable_failed", 1, None),
    ("cancelled", 0, "other_cancellation"),
    ("cancelled", 1, "superseded_by_signing_date"),
])
def test_followup_with_provider_attempt_or_other_cancellation_is_not_replaced(runtime, state, attempts, error):
    rt = runtime
    assert rt.worker._queue(_IDENTITY) == 1
    initial, = _tasks(rt, INITIAL)
    rt.db.execute("UPDATE line_delivery_tasks SET processing_status='sent',completed_attempts=1,sent_at_utc=? WHERE id=?",
                  ("2026-12-17 01:00:00", initial["id"]))
    rt.db.commit()
    _at(rt, 18)
    assert rt.worker._queue(_IDENTITY) == 1
    followup, = _tasks(rt, FOLLOWUP)
    rt.db.execute("UPDATE line_delivery_tasks SET processing_status=?,completed_attempts=?,error_code=? WHERE id=?",
                  (state, attempts, error, followup["id"]))
    rt.db.commit()
    result = _save(rt, date(2026, 12, 21))
    assert result.cancelled_line_reminder_count == 0
    _at(rt, 24)
    assert rt.worker._queue(_IDENTITY) == 0
    assert len(_tasks(rt, FOLLOWUP)) == 1


def test_reply_after_original_send_preserves_handoff_after_signing_date_supersession(runtime):
    rt = runtime
    assert rt.worker._queue(_IDENTITY) == 1
    initial, = _tasks(rt, INITIAL)
    rt.db.execute("UPDATE line_delivery_tasks SET processing_status='sent',completed_attempts=1,sent_at_utc=? WHERE id=?",
                  ("2026-12-17 01:00:00", initial["id"]))
    rt.db.commit()
    _at(rt, 18)
    assert rt.worker._queue(_IDENTITY) == 1
    assert _save(rt, date(2026, 12, 21)).cancelled_line_reminder_count == 1
    rt.db.execute("INSERT INTO line_inbox_events VALUES('user',?,'message','2026-12-20 00:00:00')", (f"U-{_CASE}",))
    rt.db.commit()
    _at(rt, 24)
    assert rt.worker._queue(_IDENTITY) == 0
    assert rt.db.execute("SELECT result_reference FROM line_command_receipts").fetchone()[0] == "payment_reminder:manual"
    rt.db.execute("DELETE FROM line_inbox_events")
    rt.db.commit()
    assert rt.worker._queue(_IDENTITY) == 0
    assert len(_tasks(rt, FOLLOWUP)) == 1
