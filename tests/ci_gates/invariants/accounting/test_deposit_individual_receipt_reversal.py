"""Individual deposit receipt reversal contracts on the actual owner SQL.

SQLite is used only for the local SQL/transaction and workflow invariant.
The independent disposable MySQL gate exercises native locks and schema.
"""
from datetime import date
import json
import sqlite3

import pytest

from api.routes.client_deposit_reversal import _materialize, _preview_payload
from api.schemas.client_deposit_reversal import (
    DepositReversalCandidatesView, DepositReversalPreviewView, DepositReversalReceiptView,
)
from infrastructure.mysql.client_deposit_reversal_repository import (
    ClientDepositReversalMySqlUnitOfWork, MySqlClientDepositReversalRepository,
)
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.client_finance.deposit_reversal_workflow import (
    DEPOSIT_REVERSAL_STALE, DepositReversalApplyRequest, DepositReversalError,
    DepositReversalSelection, DepositReversalWorkflow,
)

CASE = "case"
DEPOSIT = "deposit"
CURRENT_SETTLEMENT = "a" * 64


class SqlCursor:
    def __init__(self, raw):
        self.raw = raw

    def __enter__(self): return self
    def __exit__(self, *_): self.raw.close()
    def execute(self, sql, args=()):
        return self.raw.execute(sql.replace("%s", "?").replace(" FOR UPDATE", ""), args)
    def _row(self, row):
        if row is None:
            return None
        value = dict(row)
        for field in ("due_date", "occurred_on"):
            if value.get(field):
                value[field] = date.fromisoformat(value[field])
        return value
    def fetchone(self): return self._row(self.raw.fetchone())
    def fetchall(self): return tuple(self._row(row) for row in self.raw.fetchall())
    @property
    def lastrowid(self): return self.raw.lastrowid
    @property
    def rowcount(self): return self.raw.rowcount


class SqlConnection:
    def __init__(self):
        self.raw = sqlite3.connect(":memory:", check_same_thread=False)
        self.raw.row_factory = sqlite3.Row

    def cursor(self): return SqlCursor(self.raw.cursor())
    def begin(self): self.raw.execute("BEGIN")
    def commit(self): self.raw.commit()
    def rollback(self): self.raw.rollback()


@pytest.fixture
def owner():
    connection = SqlConnection()
    db = connection.raw
    db.executescript("""
        CREATE TABLE orders(case_no TEXT PRIMARY KEY,status TEXT,actual_start_date TEXT);
        CREATE TABLE client_finance_accounts(case_no TEXT PRIMARY KEY,aggregate_version INTEGER);
        CREATE TABLE client_obligation_events(
            id INTEGER PRIMARY KEY,obligation_identity TEXT,case_no TEXT,obligation_type TEXT,direction TEXT,
            event_type TEXT,before_amount_ntd INT,after_amount_ntd INT,before_due_date TEXT,after_due_date TEXT,
            source_event_identity TEXT,source_obligation_identity TEXT,expected_account_version INT,
            idempotency_key TEXT,actor TEXT,reason TEXT,
            CHECK(before_amount_ntd<>after_amount_ntd OR before_due_date<>after_due_date));
        CREATE TABLE client_obligations(
            obligation_identity TEXT PRIMARY KEY,case_no TEXT,obligation_type TEXT,direction TEXT,status TEXT,
            amount_due_ntd INT,due_date TEXT,source_obligation_identity TEXT,current_event_id INT,projection_version INT);
        CREATE TABLE client_ledger_entries(
            id INTEGER PRIMARY KEY,case_no TEXT,finance_import_row_id INT,entry_type TEXT,amount_ntd INT,
            occurred_on TEXT,reconciliation_reference TEXT,reversal_of_entry_id INT,idempotency_key TEXT,actor TEXT,reason TEXT);
        CREATE TABLE client_ledger_obligation_allocations(
            ledger_entry_id INT,obligation_identity TEXT,amount_ntd INT,allocation_ordinal INT);
        CREATE TABLE client_deposit_settlement_projection(
            case_no TEXT PRIMARY KEY,deposit_obligation_identity TEXT,settlement_state TEXT,contracted_amount_ntd INT,
            allocated_net_amount_ntd INT,settlement_identity TEXT,source_fingerprint TEXT,
            projection_version INT,latest_ledger_entry_id INT);
        CREATE TABLE order_lifecycle_control_state(
            case_no TEXT,control_type TEXT,control_key TEXT,state TEXT,deposit_settlement_identity_hash TEXT);
        CREATE TABLE client_finance_outbox(case_no TEXT,intent_type TEXT,intent_key TEXT,payload_snapshot TEXT);
        CREATE TABLE client_deposit_reversal_apply_receipts(
            idempotency_key TEXT PRIMARY KEY,command_fingerprint TEXT,preview_fingerprint TEXT,
            case_no TEXT,resulting_account_version INT,result_snapshot TEXT);
        INSERT INTO orders VALUES('case','訂單成立',NULL),('other','訂單成立',NULL),('empty','洽談中',NULL);
        INSERT INTO client_finance_accounts VALUES('case',1);
        INSERT INTO client_obligation_events(id,obligation_identity,case_no,obligation_type,direction,event_type,
            before_amount_ntd,after_amount_ntd,after_due_date) VALUES(1,'deposit','case','deposit','receivable_from_client',
            'established',0,2600,'2026-08-01');
        INSERT INTO client_obligations VALUES('deposit','case','deposit','receivable_from_client','settled',0,'2026-08-01',NULL,1,1);
    """)
    repository = MySqlClientDepositReversalRepository(connection)
    workflow = DepositReversalWorkflow(repository, lambda: ClientDepositReversalMySqlUnitOfWork(connection))
    yield connection, repository, workflow
    db.close()


def _receipts(db, amounts, *, prior_projection=True):
    for index, amount in enumerate(amounts, 1):
        db.execute(
            "INSERT INTO client_ledger_entries(id,case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference) "
            "VALUES(?,'case','receipt',?,'2026-08-01',?)",
            (index, amount, CURRENT_SETTLEMENT),
        )
        db.execute("INSERT INTO client_ledger_obligation_allocations VALUES(?,'deposit',?,1)", (index, amount))
    net = sum(amounts)
    due = 2600 - net
    db.execute("UPDATE client_obligations SET status=?,amount_due_ntd=? WHERE obligation_identity='deposit'",
               ("settled" if due == 0 else "open", due))
    if prior_projection:
        db.execute(
            "INSERT INTO client_deposit_settlement_projection VALUES('case','deposit',?,2600,?,?,?,1,?)",
            ("settled" if due == 0 else "unsettled", net, CURRENT_SETTLEMENT if due == 0 else None,
             CURRENT_SETTLEMENT, len(amounts)),
        )
    db.commit()


def _apply(repository, workflow, selected, key):
    selection = DepositReversalSelection(CASE, selected, date(2026, 8, 4))
    preview = workflow.preview(selection)
    DepositReversalPreviewView.model_validate(_preview_payload(preview))
    request = DepositReversalApplyRequest(
        selection, ExpectedVersion(preview.account_version), preview.fingerprint, IdempotencyKey(key),
        ActorContext("test"), "verified", CorrelationId(key),
    )
    repository.bind_apply_request(request)
    try:
        receipt = workflow.apply(request)
        assert workflow.apply(request) == receipt
    finally:
        repository.clear_apply_request()
    DepositReversalReceiptView.model_validate(_materialize(receipt))
    return preview, receipt, request


@pytest.mark.parametrize("sequence", [(1, 2), (2, 1)])
def test_both_original_receipt_orders_keep_nominal_and_emit_one_lifecycle(owner, sequence):
    connection, repository, workflow = owner
    db = connection.raw
    _receipts(db, (600, 2000))
    loaded = repository.query_candidates(CASE)
    DepositReversalCandidatesView.model_validate(_materialize(loaded))
    assert [item.original_ledger_entry_id for item in loaded.candidates] == [1, 2]
    assert loaded.deposit_nominal_ntd == 2600 and loaded.deposit_settled is True

    amount = (600, 2000)[sequence[0]-1]
    preview, first, _ = _apply(repository, workflow, sequence[0], "first")
    assert preview.candidate.after_amount_due_ntd == amount
    assert first.reversal_amount_ntd == amount
    assert first.lifecycle_intent.value == "deposit_reversed"
    assert repository.query_candidates(CASE).deposit_received_ntd == 2600-amount
    assert [item.original_ledger_entry_id for item in repository.query_candidates(CASE).candidates] == [sequence[1]]
    _, second, _ = _apply(repository, workflow, sequence[1], "second")
    assert second.lifecycle_intent is None
    assert repository.query_candidates(CASE).candidates == ()
    assert tuple(db.execute("SELECT status,amount_due_ntd FROM client_obligations").fetchone()) == ("open",2600)
    assert [r[0] for r in db.execute("SELECT after_amount_ntd FROM client_obligation_events ORDER BY id")] == [2600]*3
    assert tuple(db.execute("SELECT contracted_amount_ntd,allocated_net_amount_ntd,settlement_state,projection_version FROM client_deposit_settlement_projection").fetchone()) == (2600,0,"unsettled",3)
    assert [(row[0],row[1]) for row in db.execute("SELECT entry_type,amount_ntd FROM client_ledger_entries WHERE reversal_of_entry_id IS NULL ORDER BY id")] == [
        ("receipt",600),("receipt",2000),
    ]
    assert [r[0] for r in db.execute("SELECT intent_type FROM client_finance_outbox")] == [
        "orders_deposit_reversed","projection_refresh",
    ]
    assert db.execute("SELECT aggregate_version FROM client_finance_accounts").fetchone()[0] == 3


@pytest.mark.parametrize("prior_projection", [True, False])
def test_already_unsettled_receipt_can_reverse_without_creating_settlement_event(owner, prior_projection):
    connection, repository, workflow = owner
    db = connection.raw
    _receipts(db, (600,), prior_projection=prior_projection)
    loaded = repository.query_candidates(CASE)
    assert loaded.deposit_due_ntd == 2000 and loaded.deposit_settled is False
    preview, receipt, _ = _apply(repository, workflow, 1, "unsettled")
    assert preview.candidate.reversed_settlement_identity is None
    assert receipt.lifecycle_intent is None
    assert tuple(db.execute("SELECT settlement_state,allocated_net_amount_ntd,settlement_identity FROM client_deposit_settlement_projection").fetchone()) == ("unsettled",0,None)
    assert [r[0] for r in db.execute("SELECT intent_type FROM client_finance_outbox")] == ["projection_refresh"]


def test_missing_legacy_reversal_allocation_fails_closed(owner):
    connection, repository, workflow = owner
    db = connection.raw
    _receipts(db, (600,), prior_projection=False)
    db.execute("INSERT INTO client_ledger_entries(id,case_no,entry_type,amount_ntd,occurred_on,reversal_of_entry_id) "
               "VALUES(2,'case','reversal',600,'2026-08-02',1)")
    db.execute("UPDATE client_obligations SET amount_due_ntd=2600")
    db.commit()
    with pytest.raises(ValueError, match="deposit_reversal_source_allocation_requires_review"):
        repository.query_candidates(CASE)
    with pytest.raises(ValueError, match="deposit_reversal_source_allocation_requires_review"):
        workflow.preview(DepositReversalSelection(CASE,1,date(2026,8,4)))
    assert db.execute("SELECT COUNT(*) FROM client_ledger_entries").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM client_finance_outbox").fetchone()[0] == 0


def test_cross_case_selection_stale_and_never_reversed_contract(owner):
    connection, repository, workflow = owner
    db = connection.raw
    _receipts(db, (600,2000))
    db.execute("INSERT INTO client_ledger_entries(id,case_no,entry_type,amount_ntd,occurred_on) VALUES(9,'other','receipt',600,'2026-08-01')")
    db.commit()
    with pytest.raises(ValueError, match="deposit_reversal_target_invalid"):
        workflow.preview(DepositReversalSelection(CASE,9,date(2026,8,4)))
    selection = DepositReversalSelection(CASE,1,date(2026,8,4))
    preview = workflow.preview(selection)
    stale = DepositReversalApplyRequest(
        selection, ExpectedVersion(preview.account_version), preview.fingerprint, IdempotencyKey("stale"),
        ActorContext("test"), "verified", CorrelationId("stale"),
    )
    db.execute("UPDATE client_finance_accounts SET aggregate_version=2")
    db.commit()
    repository.bind_apply_request(stale)
    with pytest.raises(DepositReversalError) as blocked:
        workflow.apply(stale)
    repository.clear_apply_request()
    assert blocked.value.error.code == DEPOSIT_REVERSAL_STALE
    assert db.execute("SELECT COUNT(*) FROM client_ledger_entries").fetchone()[0] == 3
    _apply(repository, workflow, 1, "fresh")
    with pytest.raises(ValueError, match="deposit_reversal_target_invalid"):
        workflow.preview(selection)
    assert repository.query_candidates("empty").candidates == ()
    assert repository.query_candidates("empty").account_version is None


def test_real_admin_route_contract_and_candidate_get_is_read_only(owner):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.dependencies.admin_auth import require_admin
    from api.dependencies.client_deposit_reversal import (
        ClientDepositReversalApplication, get_client_deposit_reversal_application,
    )
    from api.routes.client_deposit_reversal import router
    from subsystems.access.authentication_session import AdminPrincipal

    connection, repository, workflow = owner
    db = connection.raw
    _receipts(db, (600, 2000))
    app = FastAPI()
    app.include_router(router)
    application = ClientDepositReversalApplication(repository, workflow)
    app.dependency_overrides[get_client_deposit_reversal_application] = lambda: application
    path = "/api/v1/orders/case/client-finance/deposit-reversal"
    with TestClient(app) as client:
        assert client.get(path + "/candidates").status_code == 401
        actor = [AdminPrincipal(2, "viewer", "Viewer", "viewer")]
        app.dependency_overrides[require_admin] = lambda: actor[0]
        assert client.get(path + "/candidates").status_code == 403
        actor[0] = AdminPrincipal(1, "synthetic", "Synthetic", "system_admin")
        before = tuple(db.execute("SELECT aggregate_version FROM client_finance_accounts").fetchone())
        listed = client.get(path + "/candidates")
        assert listed.status_code == 200, listed.text
        data = listed.json()["data"]
        assert data["case_no"] == CASE and data["deposit_received_ntd"] == 2600
        assert [item["original_ledger_entry_id"] for item in data["candidates"]] == [1,2]
        assert before == tuple(db.execute("SELECT aggregate_version FROM client_finance_accounts").fetchone())
        assert db.execute("SELECT COUNT(*) FROM client_finance_outbox").fetchone()[0] == 0
        preview_response = client.post(path + "/preview", json={
            "original_ledger_entry_id": 1, "reversal_occurred_on":"2026-08-04",
        })
        assert preview_response.status_code == 200, preview_response.text
        preview = preview_response.json()["data"]
        assert preview["candidate"]["after_amount_due_ntd"] == 600
        command = {
            "original_ledger_entry_id":1, "reversal_occurred_on":"2026-08-04",
            "expected_account_version":preview["account_version"],
            "preview_fingerprint":preview["preview_fingerprint"],"reason":"  verified  ",
        }
        headers = {"Idempotency-Key":"original","X-Correlation-ID":"api-test"}
        before_writes = {
            table: tuple(tuple(row) for row in db.execute(f"SELECT * FROM {table}").fetchall())
            for table in ("client_finance_accounts", "client_ledger_entries",
                          "client_obligations", "client_obligation_events", "client_finance_outbox")
        }
        missing_reason = {field: value for field, value in command.items() if field != "reason"}
        for invalid_command in (missing_reason, {**command, "reason":""},
                                {**command, "reason":"  \t\n"}, {**command, "reason":"x"*501}):
            rejected = client.post(path + "/apply", json=invalid_command, headers=headers)
            assert rejected.status_code == 422, rejected.text
            for table, before_rows in before_writes.items():
                assert tuple(tuple(row) for row in db.execute(f"SELECT * FROM {table}").fetchall()) == before_rows
        applied = client.post(path + "/apply", json=command, headers=headers)
        assert applied.status_code == 200, applied.text
        assert applied.json()["data"]["lifecycle_intent"] == "deposit_reversed"
        assert db.execute("SELECT reason FROM client_ledger_entries WHERE reversal_of_entry_id=1").fetchone()[0] == "verified"
        replay = client.post(path + "/apply", json={**command, "reason":"verified"}, headers=headers)
        assert replay.status_code == 200 and replay.json()["data"] == applied.json()["data"]
        assert db.execute("SELECT COUNT(*) FROM client_ledger_entries WHERE reversal_of_entry_id=1").fetchone()[0] == 1
        listed_again = client.get(path + "/candidates").json()["data"]
        assert listed_again["deposit_settled"] is False and listed_again["deposit_due_ntd"] == 600
        assert [item["original_ledger_entry_id"] for item in listed_again["candidates"]] == [2]
        assert client.get("/api/v1/orders/other/client-finance/deposit-reversal/candidates").json()["data"]["candidates"] == []
        assert client.post(path + "/preview", json={"original_ledger_entry_id":1,"reversal_occurred_on":"2026-08-04"}).status_code == 422
