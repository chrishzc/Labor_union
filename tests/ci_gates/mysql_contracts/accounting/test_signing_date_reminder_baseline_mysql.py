"""Full-schema MySQL signing-date save + notification queue, all synthetic, provider never called."""

from argparse import Namespace
from contextlib import closing
from datetime import date, datetime, timezone
import json
import os
from uuid import uuid4

import pymysql
import pytest

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.contract_signing_date_repository import MySqlContractSigningDateRepository
from infrastructure.mysql.line_unit_of_work import LineMySqlUnitOfWork
from infrastructure.mysql.overdue_payment_query_repository import MySqlOverduePaymentQueryRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from shared_kernel.identities import ActorContext, CorrelationId
from subsystems.contract_signing.signing_date_workflow import ContractSigningDateWorkflow
from subsystems.contract_signing.external_signing_contracts import ExternalSigningTypedError
from subsystems.line.deposit_notifications import DepositNotificationApplication
from subsystems.line.payment_reminder_notifications import INITIAL, FOLLOWUP, PaymentReminderNotificationWorker


@pytest.fixture()
def signing_database(monkeypatch):
    config = mysql_adapter._database_config_from_environment()
    assert os.environ.get("APP_ENV") == "test"
    assert config["host"] in {"127.0.0.1", "localhost"}
    assert config["database"].startswith("lu_test_")
    server = {key: config[key] for key in ("host", "port", "user", "password")}
    database = f"lu_test_signing_reminder_{uuid4().hex[:12]}"
    bootstrap(Namespace(**server, database=database, confirm_database=database))
    owned = {**config, "database": database, "cursorclass": pymysql.cursors.DictCursor, "autocommit": False}
    # The card bank-account helper can open a separate read-only connection;
    # that too must stay inside this disposable schema.
    monkeypatch.setattr(mysql_adapter, "get_connection", lambda: pymysql.connect(**owned))
    try:
        with closing(pymysql.connect(**owned)) as conn:
            yield conn, owned
    finally:
        with closing(pymysql.connect(**server, autocommit=True)) as admin, admin.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")


def _seed(conn, case_no, identity, user, *, precontract=False, with_deposit=True, first_due="2026-12-26"):
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clients(case_no,name,identity_status,created_at,line_user_id) "
            "VALUES(%s,'Synthetic signing customer','一般市民','2026-12-01',%s)", (case_no, user),
        )
        client_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO orders(case_no,client_id,status,start_date,end_date,contract_identity,contract_signing_date,"
            "service_days,service_hours_per_day) VALUES(%s,%s,%s,'2026-12-26',%s,"
            "'synthetic-contract','2026-12-15',15,8)",
            (case_no, client_id, "洽談中" if precontract else "訂單成立",
             "2027-01-09" if precontract else "2027-01-10"),
        )
        if precontract:
            cursor.execute("UPDATE clients SET service_type='連續服務' WHERE id=%s", (client_id,))
        else:
            cursor.execute(
                "INSERT INTO order_contract_flow_events(case_no,contract_identity,event_type,actor,reason,idempotency_key) "
                "VALUES(%s,'synthetic-contract','contract_completed','synthetic','signed fixture','synthetic-contract-complete')", (case_no,),
            )
        cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,1)", (case_no,))
        cursor.execute(
            "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
            "deposit_due_date,first_payment_due_date,second_payment_due_date,expected_account_version,source_event_identity,"
            "idempotency_key,actor,reason) VALUES(%s,'synthetic',300,3,'2026-12-17',%s,'2027-01-10',"
            "0,'synthetic-terms','synthetic-terms','synthetic','seed expected dates')", (case_no, first_due),
        )
        event_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
            "deposit_due_date,first_payment_due_date,second_payment_due_date,current_event_id) "
            "VALUES(%s,'synthetic',300,3,'2026-12-17',%s,'2027-01-10',%s)", (case_no, first_due, event_id),
        )
        if with_deposit:
            cursor.execute(
                "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
                "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
                "idempotency_key,actor,reason) VALUES(%s,%s,'deposit','receivable_from_client','established',0,12000,"
                "'2026-12-17','synthetic-deposit',0,'synthetic-deposit','synthetic','seed obligation')", (identity, case_no),
            )
            cursor.execute(
                "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
                "due_date,status,current_event_id,projection_version) VALUES(%s,%s,'deposit','receivable_from_client',"
                "12000,'2026-12-17','open',%s,1)", (identity, case_no, cursor.lastrowid),
            )
        cursor.execute("INSERT INTO line_platform_users(line_user_id,friend_status) VALUES(%s,'active')", (user,))
        cursor.execute(
            "INSERT INTO line_identity_role_bindings(line_user_id,subject_type,subject_reference,binding_status) "
            "VALUES(%s,'customer',%s,'bound')", (user, str(client_id)),
        )
    conn.commit()


def test_signing_date_save_requeues_initial_then_replaces_only_never_attempted_followup(signing_database):
    conn, owned = signing_database
    case_no = "126000123"
    identity = case_no + ":deposit"
    user = "U" + uuid4().hex
    _seed(conn, case_no, identity, user)
    clock = [datetime(2026, 12, 17, 1, tzinfo=timezone.utc)]
    def units():
        return LineMySqlUnitOfWork(conn)

    workflow = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(conn), lambda: MySqlUnitOfWork(conn))
    deposit = DepositNotificationApplication(units, lambda: clock[0], liff_id="synthetic-liff", bank_code="807")
    worker = PaymentReminderNotificationWorker(units, lambda: clock[0], deposit)

    def save(value):
        return workflow.update(case_no, contract_signing_date=value, sync_deposit_due_date=True,
                               actor=ActorContext("synthetic"), correlation_id=CorrelationId("synthetic-date"))

    def tasks(source):
        # Fresh connections prove the queue and dates were committed, not just
        # the writer's own uncommitted view.
        with closing(pymysql.connect(**owned)) as reader, reader.cursor() as cursor:
            cursor.execute("SELECT * FROM line_delivery_tasks WHERE source_aggregate_type=%s ORDER BY id", (source,))
            return tuple(cursor.fetchall())

    def read_dates():
        with closing(pymysql.connect(**owned)) as reader, reader.cursor() as cursor:
            cursor.execute(
                "SELECT o.contract_signing_date,t.deposit_due_date,d.due_date,d.projection_version "
                "FROM orders o JOIN client_payment_terms t ON t.case_no=o.case_no "
                "JOIN client_obligations d ON d.case_no=o.case_no AND d.obligation_type='deposit' WHERE o.case_no=%s", (case_no,),
            )
            return cursor.fetchone()

    def card_has_date(task, expected):
        assert expected in json.dumps(json.loads(task["payload_snapshot"]), ensure_ascii=False)
        assert task["recipient_type"] == "user" and task["recipient_identity"] == user

    assert worker._queue(identity) == 1
    initial, = tasks(INITIAL)
    card_has_date(initial, "2026-12-17")
    changed = save(date(2026, 12, 21))
    assert changed.deposit_due_date_updated and changed.cancelled_line_reminder_count == 1
    assert read_dates() == {"contract_signing_date": date(2026, 12, 21), "deposit_due_date": date(2026, 12, 23),
                           "due_date": date(2026, 12, 23), "projection_version": 2}
    assert worker._queue(identity) == 1 and worker._queue(identity) == 0
    cancelled, new = tasks(INITIAL)
    assert cancelled["processing_status"] == "cancelled" and cancelled["error_code"] == "superseded_by_signing_date"
    card_has_date(new, "2026-12-23")
    # Synthetic original-send fact only; no real provider, message or credential.
    with conn.cursor() as cursor:
        cursor.execute(
            "UPDATE line_delivery_tasks SET processing_status='sent',completed_attempts=1,sent_at_utc='2026-12-17 01:30:00' "
            "WHERE id=%s", (new["id"],),
        )
    conn.commit()
    clock[0] = datetime(2026, 12, 24, 2, tzinfo=timezone.utc)
    assert worker._queue(identity) == 1
    old_followup, = tasks(FOLLOWUP)
    card_has_date(old_followup, "2026-12-23")
    with conn.cursor() as cursor:
        cursor.execute(
            "UPDATE line_delivery_tasks SET processing_status='retryable_failed',next_attempt_at_utc='2026-12-24 03:00:00' "
            "WHERE id=%s", (old_followup["id"],),
        )
    conn.commit()
    changed = save(date(2026, 12, 25))
    assert changed.deposit_due_date_updated and changed.cancelled_line_reminder_count == 1
    assert read_dates() == {"contract_signing_date": date(2026, 12, 25), "deposit_due_date": date(2026, 12, 26),
                           "due_date": date(2026, 12, 26), "projection_version": 3}
    stale, = tasks(FOLLOWUP)
    assert stale["processing_status"] == "cancelled" and stale["error_code"] == "superseded_by_signing_date"
    assert stale["completed_attempts"] == 0 and stale["next_attempt_at_utc"] is None
    with closing(pymysql.connect(**owned)) as reader:
        query = MySqlOverduePaymentQueryRepository(reader)
        assert query.list(date(2026, 12, 26), 1, 25)[1] == 0
        result, total = query.list(date(2026, 12, 27), 1, 25)
        assert total == 1 and result[0].due_date == date(2026, 12, 26)
    clock[0] = datetime(2026, 12, 26, 2, tzinfo=timezone.utc)
    assert worker._queue(identity) == 0
    clock[0] = datetime(2026, 12, 27, 2, tzinfo=timezone.utc)
    assert worker._queue(identity) == 1 and worker._queue(identity) == 0
    stale, replacement = tasks(FOLLOWUP)
    assert stale["id"] == old_followup["id"] and stale["idempotency_key"] != replacement["idempotency_key"]
    assert replacement["processing_status"] == "pending"
    card_has_date(replacement, "2026-12-26")
    assert tasks(INITIAL)[1]["processing_status"] == "sent"

def test_signing_date_guard_preserves_committed_finance_and_line_on_mysql(signing_database):
    conn, owned = signing_database
    case_no = "126000124"
    identity = case_no + ":deposit"
    _seed(conn, case_no, identity, "U" + uuid4().hex, precontract=True)
    with conn.cursor() as cursor:
        cursor.execute("INSERT INTO staff(name) VALUES('Synthetic matching worker')")
        staff_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by) "
            "VALUES(%s,1,'proposed',1,'2026-12-26','2027-01-02','synthetic')", (case_no,),
        )
        cursor.execute(
            "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
            "VALUES(%s,1,%s,'2026-12-26','2027-01-02')", (cursor.lastrowid, staff_id),
        )
        # Historical pending reminder seeded explicitly: a fresh precontract
        # case is not eligible to queue a real deposit reminder.
        cursor.execute(
            "INSERT INTO line_delivery_tasks(recipient_type,recipient_identity,message_kind,payload_snapshot,"
            "payload_fingerprint,scheduled_at_utc,source_aggregate_type,source_aggregate_identity,idempotency_key,"
            "correlation_id,processing_status,completed_attempts) VALUES('user','synthetic','text',"
            "'{\"type\":\"text\",\"text\":\"synthetic\"}',%s,'2026-12-17 01:00:00',"
            "'client_deposit_reminder',%s,'synthetic-pending-reminder','synthetic','pending',0)",
            ("a" * 64, case_no + ":old"),
        )
    conn.commit()

    def durable_rows():
        with closing(pymysql.connect(**owned)) as reader, reader.cursor() as cursor:
            rows = []
            for table in (
                "orders", "client_finance_accounts", "client_payment_terms", "client_payment_terms_events",
                "client_obligations", "client_obligation_events", "line_delivery_tasks",
            ):
                cursor.execute(f"SELECT * FROM {table}")
                rows.append(tuple(cursor.fetchall()))
            return tuple(rows)

    workflow = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(conn), lambda: MySqlUnitOfWork(conn))

    def save(value):
        return workflow.update(case_no, contract_signing_date=value, sync_deposit_due_date=True,
                               actor=ActorContext("synthetic"), correlation_id=CorrelationId("synthetic-date"))

    before = durable_rows()
    with pytest.raises(ExternalSigningTypedError) as rejected:
        save(date(2026, 12, 25))
    assert rejected.value.category == "conflict"
    assert rejected.value.code == "contract_signing_matching_plan_stale"
    assert durable_rows() == before
    cleared = save(None)
    assert cleared.state.contract_signing_date is None
    assert not cleared.deposit_due_date_updated
    assert cleared.cancelled_line_reminder_count == 0
    after = durable_rows()
    assert after[0][0]["contract_signing_date"] is None
    assert after[1:] == before[1:]
    # Clearing the historical signing date does not itself align a stale plan.
    with pytest.raises(ExternalSigningTypedError, match="請先對齊媒合方案"):
        save(date(2026, 12, 25))
    assert durable_rows() == after


@pytest.mark.parametrize("mode", ["receipt_reversed", "manual", "noncash"])
def test_signing_date_mysql_frozen_deposit_history_keeps_all_finance_projections(signing_database, mode):
    conn, owned = signing_database
    case_no = "126000125"
    identity = case_no + ":deposit"
    _seed(conn, case_no, identity, "U" + uuid4().hex)
    with conn.cursor() as cursor:
        if mode == "receipt_reversed":
            cursor.execute(
                "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
                "idempotency_key,actor,reason) VALUES(%s,'receipt',12000,'2026-12-17','synthetic','receipt','synthetic','fixture')",
                (case_no,),
            )
            receipt_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
                "VALUES(%s,%s,12000,1)", (receipt_id, identity),
            )
            cursor.execute(
                "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
                "reversal_of_entry_id,idempotency_key,actor,reason) "
                "VALUES(%s,'reversal',12000,'2026-12-18','synthetic',%s,'reverse','synthetic','fixture')",
                (case_no, receipt_id),
            )
            cursor.execute(
                "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
                "VALUES(%s,%s,12000,1)", (cursor.lastrowid, identity),
            )
            reason = "deposit_payment_history_exists"
        elif mode == "manual":
            cursor.execute(
                "INSERT INTO client_finance_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
                "VALUES(%s,%s,'manual',12000,12000)", (identity, case_no),
            )
            reason = "deposit_manual_override"
        else:
            cursor.execute(
                "INSERT INTO client_finance_noncash_events(case_no,target_identity,target_kind,action,original_ntd,"
                "amount_ntd,before_remaining_ntd,after_remaining_ntd,operation_key,command_digest,actor,reason,confirmed_on) "
                "VALUES(%s,%s,'obligation','loss',12000,100,12000,11900,'synthetic-loss',%s,'synthetic','fixture','2026-12-17')",
                (case_no, identity, "f" * 64),
            )
            reason = "deposit_noncash_disposition"
    conn.commit()
    def snapshots():
        with closing(pymysql.connect(**owned)) as reader, reader.cursor() as cursor:
            results = []
            for table in ("client_finance_accounts", "client_payment_terms", "client_payment_terms_events",
                          "client_obligations", "client_obligation_events", "client_finance_outbox", "line_delivery_tasks"):
                cursor.execute(f"SELECT * FROM {table}")
                results.append(tuple(cursor.fetchall()))
            return results
    before = snapshots()
    workflow = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(conn), lambda: MySqlUnitOfWork(conn))
    state = workflow.query(case_no)
    assert state.deposit_due_date_frozen and state.deposit_freeze_reason == reason
    result = workflow.update(case_no, contract_signing_date=date(2026, 12, 20), sync_deposit_due_date=True,
                             actor=ActorContext("synthetic"), correlation_id=CorrelationId("synthetic-frozen"))
    assert result.state.contract_signing_date == date(2026, 12, 20)
    assert result.state.deposit_due_date == date(2026, 12, 17)
    assert not result.deposit_due_date_updated
    assert snapshots() == before


def test_signing_date_mysql_preserves_override_at_all_readers_and_single_root_version(signing_database):
    from infrastructure.mysql.client_deposit_skip_repository import MySqlClientDepositSkipRepository, UnitOfWork
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms, query_case_payment_terms_batch
    from infrastructure.mysql.order_terms_read_model import _select_client_payment_terms
    from infrastructure.mysql.orders_stage_projection_repository import MySqlOrdersStageProjectionRepository
    from subsystems.client_finance.deposit_skip_workflow import DepositSkipSelection, DepositSkipApplyRequest, DepositSkipWorkflow
    from shared_kernel.identities import ExpectedVersion, IdempotencyKey

    conn, owned = signing_database
    case_no = "126000126"
    _seed(conn, case_no, case_no + ":deposit", "U" + uuid4().hex, first_due="2026-12-23")
    repository = MySqlClientDepositSkipRepository(conn)
    skip = DepositSkipWorkflow(repository, lambda: UnitOfWork(conn))
    selection = DepositSkipSelection(case_no)
    candidate = skip.preview(selection)
    receipt = skip.apply(DepositSkipApplyRequest(
        selection, ExpectedVersion(candidate.expected_account_version), candidate.fingerprint,
        IdempotencyKey("synthetic-override"), ActorContext("synthetic"), "確認免訂金後補簽約日",
        CorrelationId("synthetic-override"),
    ))
    assert receipt.account_version == 2 and receipt.unpaid_progression_allowed
    with conn.cursor() as cursor:
        cursor.execute("SELECT e.created_at FROM client_payment_terms t JOIN client_payment_terms_events e "
                       "ON t.current_event_id=e.id WHERE t.case_no=%s", (case_no,))
        override_at = cursor.fetchone()["created_at"]
    workflow = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(conn), lambda: MySqlUnitOfWork(conn))
    result = workflow.update(case_no, contract_signing_date=date(2026, 12, 25), sync_deposit_due_date=True,
                             actor=ActorContext("synthetic"), correlation_id=CorrelationId("synthetic-capped"))
    assert result.deposit_due_date_updated
    assert result.state.deposit_due_date == result.state.first_payment_due_date == date(2026, 12, 23)
    with closing(pymysql.connect(**owned)) as reader, reader.cursor() as cursor:
        assert MySqlClientDepositSkipRepository(reader).load(selection, for_update=False).override_active
        assert _select_client_payment_terms(cursor, case_no, False)["deposit_gate_override_active"]
        assert query_case_payment_terms(reader, case_no).deposit_gate_override_active
        assert query_case_payment_terms_batch(reader, (case_no,))[case_no].deposit_gate_override_active
        row, = MySqlOrdersStageProjectionRepository(reader).fetch_page(
            after_case_no=None, page_size=1, case_nos=(case_no,),
        )
        assert row["deposit_gate_override_active"] and row["deposit_gate_override_at"] == override_at
        cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s", (case_no,))
        assert cursor.fetchone()["aggregate_version"] == 3
        cursor.execute(
            "SELECT expected_account_version,source_event_identity FROM client_payment_terms_events "
            "WHERE case_no=%s ORDER BY id", (case_no,),
        )
        terms_events = tuple(cursor.fetchall())
        assert [r["expected_account_version"] for r in terms_events] == [0, 1, 2]
        assert terms_events[1]["source_event_identity"].startswith("deposit-gate-override:")
        assert terms_events[2]["source_event_identity"].startswith("contract_signing_date:")
        cursor.execute("SELECT expected_account_version,before_amount_ntd,after_amount_ntd FROM client_obligation_events "
                       "WHERE case_no=%s AND event_type='adjusted'", (case_no,))
        assert cursor.fetchone() == {"expected_account_version": 2, "before_amount_ntd": 12000, "after_amount_ntd": 12000}
        cursor.execute("SELECT payload_snapshot FROM client_finance_outbox WHERE case_no=%s AND intent_type='projection_refresh'", (case_no,))
        versions = sorted(json.loads(row["payload_snapshot"])["account_version"] for row in cursor.fetchall())
        assert versions == [2, 3]


def test_signing_date_mysql_terms_only_advances_root_and_outbox(signing_database):
    conn, owned = signing_database
    case_no = "126000127"
    _seed(conn, case_no, case_no + ":deposit", "U" + uuid4().hex, with_deposit=False)
    workflow = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(conn), lambda: MySqlUnitOfWork(conn))
    result = workflow.update(case_no, contract_signing_date=date(2026, 12, 20), sync_deposit_due_date=True,
                             actor=ActorContext("synthetic"), correlation_id=CorrelationId("synthetic-terms-only"))
    assert result.deposit_due_date_updated
    with closing(pymysql.connect(**owned)) as reader, reader.cursor() as cursor:
        cursor.execute(
            "SELECT a.aggregate_version,t.deposit_due_date,e.expected_account_version FROM client_finance_accounts a "
            "JOIN client_payment_terms t ON t.case_no=a.case_no JOIN client_payment_terms_events e ON e.id=t.current_event_id "
            "WHERE a.case_no=%s", (case_no,),
        )
        assert cursor.fetchone() == {"aggregate_version": 2, "deposit_due_date": date(2026, 12, 22), "expected_account_version": 1}
        cursor.execute("SELECT COUNT(*) n FROM client_obligation_events WHERE case_no=%s", (case_no,))
        assert cursor.fetchone()["n"] == 0
        cursor.execute("SELECT payload_snapshot FROM client_finance_outbox WHERE case_no=%s", (case_no,))
        row, = cursor.fetchall()
        assert json.loads(row["payload_snapshot"])["account_version"] == 2
