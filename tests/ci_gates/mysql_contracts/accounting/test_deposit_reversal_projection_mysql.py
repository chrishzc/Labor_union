"""CF deposit and receipt reversal: ledger allocations, balance, and settlement survive replay."""

from argparse import Namespace
from contextlib import closing
from datetime import date
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pymysql
import pytest

from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType
from domains.client_finance.obligation_planning import build_late_service_end_receipt_balance
from domains.client_finance.reconciliation import PaymentStage
from infrastructure.mysql import mysql_adapter, client_service_end_receipt_writer as terminal
from infrastructure.mysql.client_deposit_reversal_repository import (
    ClientDepositReversalMySqlUnitOfWork, MySqlClientDepositReversalRepository,
)
from infrastructure.mysql.client_deposit_skip_repository import MySqlClientDepositSkipRepository
from infrastructure.mysql.client_difference_repository import MySqlClientDifferenceRepository, _cash
from infrastructure.mysql.client_finance_terms_writer import _update_projection
from infrastructure.mysql.client_refund_reversal_repository import (
    ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository, _query_reversal_targets,
)
from infrastructure.mysql.client_service_end_receipt_preview import ClientServiceEndReceiptPreview, LateReceiptOpenBalance
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.deposit_reversal_workflow import (
    DepositReversalApplyRequest, DepositReversalSelection, DepositReversalWorkflow,
)
from subsystems.client_finance.deposit_skip_workflow import DepositSkipSelection
from subsystems.client_finance.client_refund_reversal_workflow import (
    ClientRefundReversalApplyRequest, ClientRefundReversalError,
    ClientRefundReversalSelection, ClientRefundReversalWorkflow,
)

CASE = "126000001"
DEPOSIT = CASE + ":deposit"
FIRST = CASE + ":first"
ACTOR = ActorContext("synthetic")
CORRELATION = CorrelationId("synthetic-deposit-reversal")


@pytest.fixture
def database():
    config = mysql_adapter._database_config_from_environment()
    assert os.environ.get("APP_ENV") == "test"
    assert config["host"] in {"localhost", "127.0.0.1"}
    assert config["database"].startswith("lu_test_")
    server = {key: config[key] for key in ("host", "port", "user", "password")}
    name = f"lu_test_deposit_reversal_{uuid4().hex[:12]}"
    bootstrap(Namespace(**server, database=name, confirm_database=name))
    try:
        with closing(pymysql.connect(**server, database=name, cursorclass=pymysql.cursors.DictCursor, autocommit=False)) as connection:
            yield connection
    finally:
        with closing(pymysql.connect(**server, autocommit=True)) as admin, admin.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{name}`")


def _order(cursor, status):
    cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic','一般市民')", (CASE,))
    cursor.execute(
        "INSERT INTO orders(case_no,client_id,status,actual_start_date,service_days) VALUES(%s,%s,%s,%s,20)",
        (CASE, cursor.lastrowid, status, date(2026, 8, 1) if status in {"服務中", "訂單完成"} else None),
    )
    cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,1)", (CASE,))
    cursor.execute(
        "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,expected_account_version,source_event_identity,idempotency_key,actor,reason) "
        "VALUES(%s,'synthetic',300,1,'2026-08-01','2026-08-03',0,'synthetic-terms','synthetic-terms','synthetic','fixture')",
        (CASE,),
    )
    cursor.execute(
        "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,current_event_id) VALUES(%s,'synthetic',300,1,'2026-08-01','2026-08-03',%s)",
        (CASE, cursor.lastrowid),
    )


def _obligation(cursor, identity, stage, nominal, remaining):
    cursor.execute(
        "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
        "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason) "
        "VALUES(%s,%s,%s,'receivable_from_client','established',0,%s,'2026-08-01',%s,0,%s,'synthetic','fixture')",
        (identity, CASE, stage, nominal, identity, identity),
    )
    event_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,"
        "status,current_event_id,projection_version) VALUES(%s,%s,%s,'receivable_from_client',%s,'2026-08-01',%s,%s,1)",
        (identity, CASE, stage, remaining, "open" if remaining else "settled", event_id),
    )
    return event_id


def _receipt(cursor, allocations, key):
    cursor.execute(
        "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason) "
        "VALUES(%s,'receipt',%s,'2026-08-01',%s,%s,'synthetic','fixture')",
        (CASE, sum(amount for _, amount in allocations), "a"*64, key),
    )
    ledger = cursor.lastrowid
    for ordinal, (identity, amount) in enumerate(allocations, 1):
        cursor.execute(
            "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
            "VALUES(%s,%s,%s,%s)", (ledger, identity, amount, ordinal),
        )
    return ledger


def _projection(cursor, ledger):
    cursor.execute(
        "INSERT INTO client_deposit_settlement_projection(case_no,deposit_obligation_identity,settlement_state,"
        "contracted_amount_ntd,allocated_net_amount_ntd,settlement_identity,source_fingerprint,projection_version,latest_ledger_entry_id) "
        "VALUES(%s,%s,'settled',2000,2000,%s,%s,1,%s)", (CASE, DEPOSIT, "a"*64, "a"*64, ledger),
    )


def _general(connection):
    repository = MySqlClientRefundReversalRepository(connection)
    return repository, ClientRefundReversalWorkflow(repository, lambda: ClientRefundReversalMySqlUnitOfWork(connection))


def _general_selection(ledger):
    return ClientRefundReversalSelection(
        CASE, ClientFinanceCorrectionType.REVERSAL, reversal_target_identities=(str(ledger),),
        reversal_occurred_on="2026-08-04",
    )


def _read_projection(cursor):
    cursor.execute(
        "SELECT settlement_state,allocated_net_amount_ntd,settlement_identity,projection_version,latest_ledger_entry_id "
        "FROM client_deposit_settlement_projection WHERE case_no=%s", (CASE,),
    )
    return cursor.fetchone()


def test_pure_deposit_uses_dedicated_reversal_and_keeps_all_balance_readers_equal(database):
    connection = database
    with connection.cursor() as cursor:
        _order(cursor, "訂單成立")
        _obligation(cursor, DEPOSIT, "deposit", 2000, 0)
        ledger = _receipt(cursor, ((DEPOSIT, 2000),), "original")
        _projection(cursor, ledger)
    connection.commit()

    repository, workflow = _general(connection)
    selection = _general_selection(ledger)
    with pytest.raises(ClientRefundReversalError) as blocked:
        workflow.preview(selection, CORRELATION)
    assert blocked.value.error.code == "deposit_receipt_requires_deposit_reversal_workflow"
    with connection.cursor() as cursor:
        assert _query_reversal_targets(cursor, CASE, "receipt") == ()
        assert _cash(cursor, DEPOSIT) == 2000
        assert _read_projection(cursor)["settlement_state"] == "settled"

    selection = DepositReversalSelection(CASE, ledger, date(2026, 8, 4))
    repository = MySqlClientDepositReversalRepository(connection)
    workflow = DepositReversalWorkflow(repository, lambda: ClientDepositReversalMySqlUnitOfWork(connection))
    preview = workflow.preview(selection)
    request = DepositReversalApplyRequest(
        selection, ExpectedVersion(1), preview.fingerprint, IdempotencyKey("pure-reversal"), ACTOR, "verified", CORRELATION,
    )
    repository.bind_apply_request(request)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    repository.clear_apply_request()
    connection.rollback()
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM client_ledger_entries WHERE reversal_of_entry_id=%s", (ledger,))
        reversal = cursor.fetchone()["id"]
        cursor.execute(
            "SELECT obligation_identity,amount_ntd,allocation_ordinal FROM client_ledger_obligation_allocations "
            "WHERE ledger_entry_id=%s", (reversal,),
        )
        assert cursor.fetchall() == [{"obligation_identity": DEPOSIT, "amount_ntd": 2000, "allocation_ordinal": 1}]
        assert _cash(cursor, DEPOSIT) == 0
        assert _read_projection(cursor) == {
            "settlement_state": "unsettled", "allocated_net_amount_ntd": 0, "settlement_identity": None,
            "projection_version": 2, "latest_ledger_entry_id": reversal,
        }
    target = next(i for i in MySqlClientDifferenceRepository(connection).query(CASE).items if i.identity == DEPOSIT)
    assert target.expected_ntd == 2000
    assert MySqlClientDepositSkipRepository(connection).load(DepositSkipSelection(CASE), for_update=False).deposit_net_received_ntd == 0
    # Same current charge through the real projection writer after an authorized
    # due-date event still leaves the entire amount open; the old signed total
    # incorrectly considered the full amount already received.
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,source_event_identity,expected_account_version,"
            "idempotency_key,actor,reason) VALUES(%s,%s,'deposit','receivable_from_client','adjusted',2000,2000,"
            "'2026-08-01','2026-08-02','due-date-test',2,'due-date-test','synthetic','isolated projection test')",
            (DEPOSIT, CASE),
        )
        event = cursor.lastrowid
        _update_projection(cursor, SimpleNamespace(candidate=SimpleNamespace(
            cancellation_settlement=False, resulting_account_version=3, case_no=CASE,
        )), SimpleNamespace(payment_stage=PaymentStage.DEPOSIT, obligation_identity=DEPOSIT,
                             after_amount=MoneyNTD(2000), after_due_date=date(2026, 8, 2)), event)
        cursor.execute("SELECT status,amount_due_ntd FROM client_obligations WHERE obligation_identity=%s", (DEPOSIT,))
        assert cursor.fetchone() == {"status": "open", "amount_due_ntd": 2000}
    connection.rollback()


@pytest.mark.parametrize("previous_cash,status", [(0, "訂單成立"), (500, "服務中")])
def test_composite_receipt_reversal_updates_deposit_projection_and_lifecycle_once(database, previous_cash, status):
    connection = database
    with connection.cursor() as cursor:
        _order(cursor, status)
        _obligation(cursor, DEPOSIT, "deposit", 2000, 0)
        _obligation(cursor, FIRST, "first", 3000, 0)
        if previous_cash:
            _receipt(cursor, ((DEPOSIT, previous_cash),), "previous")
        ledger = _receipt(cursor, ((DEPOSIT, 2000-previous_cash), (FIRST, 3000)), "mixed")
        _projection(cursor, ledger)
    connection.commit()
    repository, workflow = _general(connection)
    selection = _general_selection(ledger)
    preview = workflow.preview(selection, CORRELATION)
    request = ClientRefundReversalApplyRequest(
        selection, ExpectedVersion(1), preview.fingerprint, IdempotencyKey("mixed-reversal"), ACTOR, "verified", CORRELATION,
    )
    repository.bind_apply_request(request)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    repository.clear_apply_request()
    connection.rollback()
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM client_ledger_entries WHERE reversal_of_entry_id=%s", (ledger,))
        reversal = cursor.fetchone()["id"]
        assert _read_projection(cursor) == {
            "settlement_state": "unsettled", "allocated_net_amount_ntd": previous_cash, "settlement_identity": None,
            "projection_version": 2, "latest_ledger_entry_id": reversal,
        }
        assert _cash(cursor, DEPOSIT) == previous_cash
        assert _cash(cursor, FIRST) == 0
        cursor.execute(
            "SELECT o.obligation_type,o.status,o.amount_due_ntd,e.after_amount_ntd,e.event_type FROM client_obligations o "
            "JOIN client_obligation_events e ON e.id=o.current_event_id ORDER BY o.obligation_type",
        )
        assert cursor.fetchall() == [
            {"obligation_type": "deposit", "status": "open", "amount_due_ntd": 2000-previous_cash,
             "after_amount_ntd": 2000, "event_type": "reversed"},
            {"obligation_type": "first", "status": "open", "amount_due_ntd": 3000,
             "after_amount_ntd": 3000, "event_type": "reversed"},
        ]
        cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s", (CASE,))
        assert cursor.fetchone()["aggregate_version"] == 2
        cursor.execute("SELECT intent_type,payload_snapshot FROM client_finance_outbox ORDER BY intent_type")
        outbound = {row["intent_type"]: json.loads(row["payload_snapshot"]) for row in cursor.fetchall()}
        assert set(outbound) == ({"orders_deposit_reversed", "projection_refresh", "anomaly_review_required"} if status == "服務中"
                                 else {"orders_deposit_reversed", "projection_refresh"})
        assert outbound["orders_deposit_reversed"]["reversed_settlement_identity"] == "a"*64
        assert outbound["orders_deposit_reversed"]["preserve_service_state"] == (status == "服務中")
        cursor.execute("SELECT status FROM orders WHERE case_no=%s", (CASE,))
        assert cursor.fetchone()["status"] == status


def test_composite_reversal_without_authoritative_deposit_settlement_does_not_write(database):
    connection = database
    with connection.cursor() as cursor:
        _order(cursor, "訂單成立")
        _obligation(cursor, DEPOSIT, "deposit", 2000, 500)
        _obligation(cursor, FIRST, "first", 3000, 0)
        ledger = _receipt(cursor, ((DEPOSIT, 1500), (FIRST, 3000)), "partial")
    connection.commit()
    repository, workflow = _general(connection)
    with pytest.raises(ClientRefundReversalError) as blocked:
        workflow.preview(_general_selection(ledger), CORRELATION)
    assert blocked.value.error.code == "composite_deposit_reversal_requires_review"
    with connection.cursor() as cursor:
        assert _read_projection(cursor) is None
        assert _cash(cursor, DEPOSIT) == 1500
        cursor.execute("SELECT COUNT(*) AS n FROM client_ledger_entries")
        assert cursor.fetchone()["n"] == 1
        cursor.execute("SELECT COUNT(*) AS n FROM client_finance_outbox")
        assert cursor.fetchone()["n"] == 0


def test_late_receipt_settles_deposit_projection_with_prior_partial_money(database, monkeypatch):
    connection = database
    with connection.cursor() as cursor:
        _order(cursor, "訂單完成")
        event = _obligation(cursor, DEPOSIT, "deposit", 2600, 2000)
        _receipt(cursor, ((DEPOSIT, 600),), "previous")
        cursor.execute(
            "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,currency,"
            "bank_references,warnings,raw_payload,classification_type) "
            "VALUES(%s,'sinopac','2026-08-04','incoming',2000,0,'TWD','{}','[]','{}','client_receipt')",
            ("d"*64,),
        )
        bank_row = cursor.lastrowid
    connection.commit()
    # Probe the actual terminal writer with its verified preview port. Only the
    # proof/selection calculation is substituted; transactions, SQL, FKs and
    # projection readback are the real full-schema disposable MySQL contract.
    preview = ClientServiceEndReceiptPreview(
        bank_row, CASE, date(2026, 8, 4), 2000, 2600, 0, 1,
        build_late_service_end_receipt_balance(
            service_due=MoneyNTD(2600), authorized_fee=MoneyNTD(0), net_cash_before=MoneyNTD(600),
            confirmed_bank_receipt=MoneyNTD(2000), existing_pending_refund=MoneyNTD(0),
        ),
        (LateReceiptOpenBalance(DEPOSIT, "deposit", "receivable_from_client", 2000, event),),
        PreviewFingerprint("b"*64),
    )
    monkeypatch.setattr(terminal, "preview_client_service_end_receipt", lambda *_args, **kwargs: preview)
    result = terminal.apply_client_service_end_receipt(
        connection, expected=preview, key=IdempotencyKey("late"), actor=ACTOR, reason="verified",
    )
    connection.commit()
    with connection.cursor() as cursor:
        assert _cash(cursor, DEPOSIT) == 2600
        projection = _read_projection(cursor)
        assert projection["settlement_state"] == "settled"
        assert projection["allocated_net_amount_ntd"] == 2600
        assert projection["projection_version"] == 2
        assert projection["latest_ledger_entry_id"] == result.ledger_entry_id
        cursor.execute("SELECT status,amount_due_ntd FROM client_obligations WHERE obligation_identity=%s", (DEPOSIT,))
        assert cursor.fetchone() == {"status": "settled", "amount_due_ntd": 0}
        cursor.execute("SELECT status FROM orders WHERE case_no=%s", (CASE,))
        assert cursor.fetchone()["status"] == "訂單完成"


def test_late_receipt_legacy_missing_reversal_allocation_rolls_back_entire_transaction(database, monkeypatch):
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork

    connection = database
    with connection.cursor() as cursor:
        _order(cursor, "訂單完成")
        event = _obligation(cursor, DEPOSIT, "deposit", 2000, 2000)
        original = _receipt(cursor, ((DEPOSIT, 2000),), "legacy-original")
        cursor.execute(
            "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
            "idempotency_key,actor,reason,reversal_of_entry_id) "
            "VALUES(%s,'reversal',2000,'2026-08-02',%s,'legacy-reversal','synthetic','missing allocation',%s)",
            (CASE, "a"*64, original),
        )
        reversal = cursor.lastrowid
        cursor.execute(
            "INSERT INTO client_deposit_settlement_projection(case_no,deposit_obligation_identity,settlement_state,"
            "contracted_amount_ntd,allocated_net_amount_ntd,settlement_identity,source_fingerprint,projection_version,"
            "latest_ledger_entry_id) VALUES(%s,%s,'unsettled',2000,0,NULL,%s,1,%s)",
            (CASE, DEPOSIT, "b"*64, reversal),
        )
        cursor.execute(
            "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,currency,"
            "bank_references,warnings,raw_payload,classification_type) "
            "VALUES(%s,'sinopac','2026-08-04','incoming',2000,0,'TWD','{}','[]','{}','client_receipt')",
            ("d"*64,),
        )
        bank_row = cursor.lastrowid
    connection.commit()
    preview = ClientServiceEndReceiptPreview(
        bank_row, CASE, date(2026, 8, 4), 2000, 2000, 0, 1,
        build_late_service_end_receipt_balance(
            service_due=MoneyNTD(2000), authorized_fee=MoneyNTD(0), net_cash_before=MoneyNTD(0),
            confirmed_bank_receipt=MoneyNTD(2000), existing_pending_refund=MoneyNTD(0),
        ),
        (LateReceiptOpenBalance(DEPOSIT, "deposit", "receivable_from_client", 2000, event),),
        PreviewFingerprint("b"*64),
    )
    monkeypatch.setattr(terminal, "preview_client_service_end_receipt", lambda *_args, **kwargs: preview)
    with pytest.raises(ValueError, match="late_service_end_receipt_deposit_projection_requires_review"):
        with MySqlUnitOfWork(connection) as unit:
            terminal.apply_client_service_end_receipt(
                connection, expected=preview, key=IdempotencyKey("late-legacy"),
                actor=ACTOR, reason="verified",
            )
            unit.commit()
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS n FROM client_ledger_entries")
        assert cursor.fetchone()["n"] == 2
        cursor.execute("SELECT COUNT(*) AS n FROM client_ledger_obligation_allocations")
        assert cursor.fetchone()["n"] == 1
        cursor.execute("SELECT status,amount_due_ntd,projection_version FROM client_obligations WHERE obligation_identity=%s",
                       (DEPOSIT,))
        assert cursor.fetchone() == {"status": "open", "amount_due_ntd": 2000, "projection_version": 1}
        cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s", (CASE,))
        assert cursor.fetchone()["aggregate_version"] == 1
        cursor.execute("SELECT reconciliation_status FROM finance_import_rows WHERE id=%s", (bank_row,))
        assert cursor.fetchone()["reconciliation_status"] == "pending"
        assert _read_projection(cursor) == {
            "settlement_state": "unsettled", "allocated_net_amount_ntd": 0, "settlement_identity": None,
            "projection_version": 1, "latest_ledger_entry_id": reversal,
        }
        cursor.execute("SELECT COUNT(*) AS n FROM client_finance_outbox")
        assert cursor.fetchone()["n"] == 0
