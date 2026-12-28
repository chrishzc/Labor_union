"""CF ledger / deposit projection guard: both receipt exits must preserve exact allocation."""
from datetime import date
from types import SimpleNamespace

import pytest

from domains.client_finance.obligation_planning import build_late_service_end_receipt_balance
from infrastructure.mysql import client_service_end_receipt_writer as terminal
from infrastructure.mysql.client_deposit_reversal_repository import MySqlClientDepositReversalRepository
from infrastructure.mysql.client_service_end_receipt_preview import (
    ClientServiceEndReceiptPreview, LateReceiptOpenBalance,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, IdempotencyKey
from shared_kernel.money import MoneyNTD


class Cursor:
    lastrowid = 15
    rowcount = 1

    def __init__(self, nominal=2600, cash=2600):
        self.writes = []
        self.nominal = nominal
        self.cash = cash

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, args):
        self.writes.append((sql, args))

    def fetchall(self):
        return [{"obligation_identity": "case:deposit", "amount_ntd": self.cash}]

    def fetchone(self):
        return ({"nominal": self.nominal} if "client_obligation_events" in self.writes[-1][0]
                else {"amount_ntd": self.cash})


def test_deposit_reversal_appends_exact_original_allocation():
    cursor = Cursor()
    repository = MySqlClientDepositReversalRepository(SimpleNamespace(cursor=lambda: cursor))
    repository.bind_apply_request(SimpleNamespace(
        actor=ActorContext("synthetic"), reason="confirmed reversal", idempotency_key=IdempotencyKey("reversal"),
    ))
    candidate = SimpleNamespace(
        case_no="case", reversal_amount_ntd=2000, reversal_occurred_on=date(2026, 8, 15),
        reversed_settlement_identity=PreviewFingerprint("a"*64), original_ledger_entry_id=8,
        deposit_obligation_identity="case:deposit",
    )
    repository.append_reversal_ledger_entry(candidate)
    assert len(cursor.writes) == 2
    sql, args = cursor.writes[-1]
    assert sql.startswith("INSERT INTO client_ledger_obligation_allocations")
    assert args == (15, candidate.deposit_obligation_identity, 2000, 1)


@pytest.mark.parametrize("stage,bank,expect_settled", [
    ("deposit", 2000, True),
    ("deposit", 1000, False),
    ("first", 2000, False),
])
def test_terminal_receipt_updates_deposit_projection_only_when_fully_settled(monkeypatch, stage, bank, expect_settled):
    cursor = Cursor()
    connection = SimpleNamespace(cursor=lambda: cursor)
    preview = ClientServiceEndReceiptPreview(
        32, "case", date(2026, 8, 15), bank, 2600, 0, 2,
        build_late_service_end_receipt_balance(
            service_due=MoneyNTD(2600), authorized_fee=MoneyNTD(0), net_cash_before=MoneyNTD(600),
            confirmed_bank_receipt=MoneyNTD(bank), existing_pending_refund=MoneyNTD(0),
        ),
        (LateReceiptOpenBalance("case:deposit", stage, "receivable_from_client", 2000, 8),),
        PreviewFingerprint("a"*64),
    )
    monkeypatch.setattr(terminal, "preview_client_service_end_receipt", lambda *_args, **kwargs: preview)
    result = terminal.apply_client_service_end_receipt(
        connection, expected=preview, key=IdempotencyKey("late"), actor=ActorContext("synthetic"), reason="verified",
    )
    projections = [args for sql, args in cursor.writes if sql.startswith("INSERT INTO client_deposit_settlement_projection")]
    if expect_settled:
        assert len(projections) == 1
        assert projections[0][:4] == ("case", "case:deposit", 2600, 2600)
        assert projections[0][-2:] == (result.account_version, result.ledger_entry_id)
    else:
        assert projections == []



def test_terminal_receipt_rejects_legacy_missing_reversal_allocation_not_double_nominal(monkeypatch):
    # Legacy reversal had no allocation. The ledger cash is 0 before this
    # receipt, but two positive allocations would incorrectly total 4000.
    cursor = Cursor(nominal=2000, cash=4000)
    connection = SimpleNamespace(cursor=lambda: cursor)
    preview = ClientServiceEndReceiptPreview(
        32, "case", date(2026, 8, 15), 2000, 2000, 0, 2,
        build_late_service_end_receipt_balance(
            service_due=MoneyNTD(2000), authorized_fee=MoneyNTD(0), net_cash_before=MoneyNTD(0),
            confirmed_bank_receipt=MoneyNTD(2000), existing_pending_refund=MoneyNTD(0),
        ),
        (LateReceiptOpenBalance("case:deposit", "deposit", "receivable_from_client", 2000, 8),),
        PreviewFingerprint("a"*64),
    )
    monkeypatch.setattr(terminal, "preview_client_service_end_receipt", lambda *_args, **kwargs: preview)
    with pytest.raises(ValueError, match="late_service_end_receipt_deposit_projection_requires_review"):
        terminal.apply_client_service_end_receipt(
            connection, expected=preview, key=IdempotencyKey("late-legacy"), actor=ActorContext("synthetic"), reason="verified",
        )
    assert not any(sql.startswith("INSERT INTO client_deposit_settlement_projection") for sql, _ in cursor.writes)

def test_general_receipt_query_and_preview_exclude_pure_deposit():
    import sqlite3
    from infrastructure.mysql.client_refund_reversal_repository import (
        _load_reversal_target_rows, _query_reversal_targets,
    )
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType, build_client_reversal_candidate
    from subsystems.client_finance.client_refund_reversal_workflow import ClientRefundReversalSelection

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE client_ledger_entries(id INTEGER,case_no TEXT,entry_type TEXT,amount_ntd INT,occurred_on TEXT,reversal_of_entry_id INT);
        CREATE TABLE client_obligations(obligation_identity TEXT,obligation_type TEXT);
        CREATE TABLE client_ledger_obligation_allocations(ledger_entry_id INTEGER,obligation_identity TEXT,amount_ntd INTEGER,allocation_ordinal INTEGER);
        INSERT INTO client_ledger_entries VALUES(1,'case','receipt',2000,'2026-08-01',NULL),(2,'case','receipt',1000,'2026-08-02',NULL);
        INSERT INTO client_obligations VALUES('case:deposit','deposit'),('case:first','first');
        INSERT INTO client_ledger_obligation_allocations VALUES(1,'case:deposit',2000,1),(2,'case:first',1000,1);
    """)
    class Adapter:
        def execute(self, sql, args):
            self.cursor = db.execute(sql.replace("%s", "?"), args)
        def fetchall(self):
            return [dict(row) for row in self.cursor.fetchall()]
    cursor = Adapter()
    try:
        assert [row["id"] for row in _query_reversal_targets(cursor, "case", "receipt")] == [2]
        selection = ClientRefundReversalSelection(
            "case", ClientFinanceCorrectionType.REVERSAL, reversal_target_identities=("1",),
            reversal_occurred_on="2026-08-10",
        )
        targets = _load_reversal_target_rows(cursor, selection, False)
        with pytest.raises(ValueError, match="deposit_receipt_requires_deposit_reversal_workflow"):
            build_client_reversal_candidate("case", targets)
    finally:
        db.close()


@pytest.mark.parametrize("earlier_cash", [0, 500])
def test_composite_deposit_reversal_keeps_current_nominal_and_remaining_cash(earlier_cash):
    import json
    import sqlite3
    from domains.client_finance.client_refund_reversal import (
        ClientLedgerAllocationFact, ClientReversalTarget, build_client_reversal_candidate,
    )
    from infrastructure.mysql.client_refund_reversal_repository import (
        _load_composite_deposit_reversal, _reopen_composite_receivables, _reverse_composite_deposit_projection,
    )
    from shared_kernel.identities import ExpectedVersion

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE orders(case_no TEXT,status TEXT,actual_start_date TEXT);
        CREATE TABLE client_obligation_events(
            id INTEGER PRIMARY KEY, obligation_identity TEXT, case_no TEXT, obligation_type TEXT, direction TEXT,
            event_type TEXT,before_amount_ntd INT,after_amount_ntd INT,before_due_date TEXT,after_due_date TEXT,
            source_event_identity TEXT,source_obligation_identity TEXT,expected_account_version INT,
            idempotency_key TEXT,actor TEXT,reason TEXT,
            CHECK(before_amount_ntd<>after_amount_ntd OR before_due_date<>after_due_date));
        CREATE TABLE client_obligations(
            obligation_identity TEXT,case_no TEXT,obligation_type TEXT,direction TEXT,status TEXT,amount_due_ntd INT,
            due_date TEXT,source_obligation_identity TEXT,current_event_id INT,projection_version INT);
        CREATE TABLE client_ledger_entries(id INTEGER,case_no TEXT,entry_type TEXT,reconciliation_reference TEXT,reversal_of_entry_id INT);
        CREATE TABLE client_ledger_obligation_allocations(ledger_entry_id INT,obligation_identity TEXT,amount_ntd INT);
        CREATE TABLE client_deposit_settlement_projection(
            case_no TEXT,deposit_obligation_identity TEXT,settlement_state TEXT,contracted_amount_ntd INT,
            allocated_net_amount_ntd INT,settlement_identity TEXT,source_fingerprint TEXT,
            projection_version INT,latest_ledger_entry_id INT);
        CREATE TABLE client_finance_outbox(case_no TEXT,intent_type TEXT,intent_key TEXT,payload_snapshot TEXT);
        INSERT INTO orders VALUES('case','服務中','2026-08-01');
        INSERT INTO client_obligation_events(id,after_amount_ntd,before_amount_ntd) VALUES(1,2000,0),(2,3000,0);
        INSERT INTO client_obligations VALUES
            ('dep','case','deposit','receivable_from_client','settled',0,'2026-08-01',NULL,1,1),
            ('first','case','first','receivable_from_client','settled',0,'2026-08-01',NULL,2,1);
        INSERT INTO client_ledger_entries VALUES(1,'case','receipt','settlement',NULL),(2,'case','receipt','settlement',NULL);
        INSERT INTO client_deposit_settlement_projection VALUES('case','dep','settled',2000,2000,'settlement','source',1,2);
    """)
    db.executemany("INSERT INTO client_ledger_obligation_allocations VALUES(?,?,?)",
                   [(1, "dep", earlier_cash), (2, "dep", 2000-earlier_cash), (2, "first", 3000)])
    class Adapter:
        def execute(self, sql, args):
            self.cursor = db.execute(sql.replace("%s", "?").replace(" FOR UPDATE", ""), args)
        def fetchone(self):
            row = self.cursor.fetchone()
            return dict(row) if row is not None else None
        def fetchall(self):
            return [dict(row) for row in self.cursor.fetchall()]
        @property
        def lastrowid(self):
            return self.cursor.lastrowid
        @property
        def rowcount(self):
            return self.cursor.rowcount

    cursor = Adapter()
    target = ClientReversalTarget("2", "case", "receipt", MoneyNTD(5000-earlier_cash), MoneyNTD(0), "2026-08-02", (
        ClientLedgerAllocationFact("dep", MoneyNTD(2000-earlier_cash), "deposit"),
        ClientLedgerAllocationFact("first", MoneyNTD(3000), "first"),
    ))
    candidate = build_client_reversal_candidate("case", (target,))
    deposit = _load_composite_deposit_reversal(cursor, "case", (target,), True)
    db.execute("INSERT INTO client_ledger_entries VALUES (3,'case','reversal','result',2)")
    db.executemany("INSERT INTO client_ledger_obligation_allocations VALUES(?,?,?)",
                   [(3, "dep", 2000-earlier_cash), (3, "first", 3000)])
    totals = {"dep": 2000-earlier_cash, "first": 3000}
    request = SimpleNamespace(expected_account_version=ExpectedVersion(1), actor=ActorContext("synthetic"),
                              idempotency_key=IdempotencyKey("mixed"), reason="verified")
    _reopen_composite_receivables(cursor, request, candidate, totals, 2)
    _reverse_composite_deposit_projection(cursor, request, candidate, deposit,
                                       {candidate.entries[0].identity: 3}, totals, 2)
    assert tuple(db.execute("SELECT settlement_state,allocated_net_amount_ntd,settlement_identity,projection_version,latest_ledger_entry_id FROM client_deposit_settlement_projection").fetchone()) == (
        "unsettled", earlier_cash, None, 2, 3,
    )
    assert [tuple(r) for r in db.execute("SELECT o.obligation_identity,o.amount_due_ntd,e.after_amount_ntd FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id ORDER BY o.obligation_identity")] == [
        ("dep", 2000-earlier_cash, 2000), ("first", 3000, 3000),
    ]
    outbound = {row[0]: json.loads(row[1]) for row in db.execute("SELECT intent_type,payload_snapshot FROM client_finance_outbox")}
    assert set(outbound) == {"orders_deposit_reversed", "anomaly_review_required"}
    assert outbound["orders_deposit_reversed"]["preserve_service_state"] is True
    db.close()


def test_receipt_allocation_total_rejects_foreign_or_mismatched_reversal_evidence():
    import sqlite3
    from infrastructure.mysql.client_ledger_allocation_sql import current_receipt_allocation_total

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE client_ledger_entries(id INTEGER,case_no TEXT,entry_type TEXT,reversal_of_entry_id INT);
        CREATE TABLE client_ledger_obligation_allocations(ledger_entry_id INT,obligation_identity TEXT,amount_ntd INT);
        INSERT INTO client_ledger_entries VALUES
          (1,'case','receipt',NULL),
          (2,'case','reversal',1),
          (3,'other','receipt',NULL),
          (4,'case','reversal',3),
          (5,'case','receipt',NULL),
          (6,'case','reversal',5),
          (7,'case','refund',NULL);
        INSERT INTO client_ledger_obligation_allocations VALUES
          (1,'dep',2000),(2,'dep',600),(3,'dep',7000),(4,'dep',7000),
          (5,'first',3000),(6,'dep',3000),(7,'dep',500);
    """)
    class Adapter:
        def execute(self, sql, args):
            self.cursor = db.execute(sql.replace("%s", "?"), args)
        def fetchone(self):
            return self.cursor.fetchone()
    try:
        # Only the case's own receipt and its valid source allocation reverse.
        assert current_receipt_allocation_total(Adapter(), "case", "dep") == 1400
    finally:
        db.close()
