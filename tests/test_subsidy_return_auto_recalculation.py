from __future__ import annotations

from contextlib import contextmanager
from datetime import date
import re
import sqlite3
from types import SimpleNamespace

from domains.client_finance.ledger_entry_types import CLIENT_SUBSIDY_PAYOUT_TYPES
from infrastructure.mysql import (
    accounting_workspace_repository,
    client_finance_terms_writer,
    client_receipt_reconciliation_repository,
    government_period_difference_repository,
    open_accounting_refresh_repository as refresh_repo_mod,
    payroll_installments,
    subsidy_confirmation_repository as sub_conf_mod,
)
from infrastructure.mysql.accounts_payable_preflight_repository import load_export_preflight
from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository
from subsystems.finance_import.open_accounting_refresh import refresh_open_accounting
from subsystems.staff_payables.accounts_payable_export import subsidy_return_preflight_blocker


def _create_sqlite_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE orders(
            case_no TEXT PRIMARY KEY,
            status TEXT,
            staff_payment_due_date TEXT,
            actual_end_date TEXT,
            end_date TEXT
        );
        CREATE TABLE client_finance_accounts(
            case_no TEXT PRIMARY KEY,
            aggregate_version INT NOT NULL
        );
        CREATE TABLE client_obligations(
            obligation_identity TEXT PRIMARY KEY,
            case_no TEXT NOT NULL,
            obligation_type TEXT NOT NULL,
            direction TEXT NOT NULL,
            source_obligation_identity TEXT,
            amount_due_ntd INT NOT NULL,
            due_date TEXT,
            status TEXT NOT NULL,
            current_event_id INT NOT NULL,
            projection_version INT NOT NULL
        );
        CREATE TABLE client_obligation_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            obligation_identity TEXT NOT NULL,
            case_no TEXT NOT NULL,
            obligation_type TEXT NOT NULL,
            direction TEXT NOT NULL,
            event_type TEXT NOT NULL,
            before_amount_ntd INT NOT NULL,
            after_amount_ntd INT NOT NULL,
            before_due_date TEXT,
            after_due_date TEXT,
            source_event_identity TEXT,
            source_obligation_identity TEXT,
            expected_account_version INT NOT NULL,
            idempotency_key TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT NOT NULL
        );
        CREATE TABLE client_finance_amount_controls(
            obligation_identity TEXT PRIMARY KEY,
            case_no TEXT NOT NULL,
            amount_mode TEXT NOT NULL,
            computed_ntd INT NOT NULL,
            effective_ntd INT NOT NULL
        );
        CREATE TABLE client_finance_noncash_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_identity TEXT NOT NULL,
            amount_ntd INT NOT NULL
        );
        CREATE TABLE client_ledger_entries(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_type TEXT NOT NULL
        );
        CREATE TABLE client_ledger_obligation_allocations(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            obligation_identity TEXT NOT NULL,
            ledger_entry_id INT NOT NULL,
            amount_ntd INT NOT NULL
        );
        CREATE TABLE client_finance_outbox(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT NOT NULL,
            intent_type TEXT NOT NULL,
            intent_key TEXT NOT NULL,
            payload_snapshot TEXT NOT NULL
        );
        CREATE TABLE finance_case_accounting_markers(
            case_no TEXT PRIMARY KEY
        );
        CREATE TABLE finance_case_subsidy_plan_events(
            case_no TEXT NOT NULL,
            version INT NOT NULL,
            scheme TEXT NOT NULL
        );
        CREATE TABLE staff_obligations(
            case_no TEXT,
            status TEXT,
            obligation_identity TEXT,
            obligation_kind TEXT,
            direction TEXT,
            amount_due_ntd INT,
            staff_id INT,
            source_obligation_identity TEXT,
            assignment_id INT
        );
        CREATE TABLE staff_obligation_installments(
            obligation_identity TEXT,
            amount_ntd INT,
            funding_kind TEXT
        );
        CREATE TABLE payroll_amount_controls(
            obligation_identity TEXT,
            settlement_base_ntd INT,
            effective_ntd INT
        );
        CREATE TABLE scheduling_aggregates(
            case_no TEXT,
            effective_generation_id INT
        );
        CREATE TABLE case_staff_assignments(
            id INT,
            case_no TEXT,
            generation_id INT,
            status TEXT
        );
        CREATE TABLE staff_schedule(
            assignment_id INT,
            generation_id INT,
            effective_marker INT,
            is_work_day INT
        );
        CREATE TABLE staff_payout_events(
            id INT,
            event_type TEXT
        );
        CREATE TABLE staff_payout_obligation_links(
            payout_event_id INT,
            obligation_identity TEXT,
            allocated_amount_ntd INT
        );
        CREATE TABLE order_cancellation_events(
            case_no TEXT
        );
        """
    )
    return conn


class _SqliteMySqlAdapter:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.for_update_tables: list[str] = []

    def begin(self) -> None:
        if not self.db.in_transaction:
            self.db.execute("BEGIN")

    def commit(self) -> None:
        self.db.commit()

    def rollback(self) -> None:
        self.db.rollback()

    @contextmanager
    def cursor(self):
        adapter = self

        class _Cursor:
            def __init__(self) -> None:
                self._result: sqlite3.Cursor | None = None
                self.lastrowid = 0
                self.rowcount = 0

            def execute(self, sql: str, params=()):
                if "FOR UPDATE" in sql.upper():
                    match = re.search(r"\bFROM\s+([a-zA-Z0-9_]+)", sql, re.IGNORECASE)
                    if match:
                        adapter.for_update_tables.append(match.group(1))
                cleaned = re.sub(r"\s+FOR\s+UPDATE\b", "", sql, flags=re.IGNORECASE)
                cleaned = cleaned.replace("%s", "?").replace("%%", "%")
                norm_params = tuple(
                    p.isoformat() if isinstance(p, date) else p for p in params
                )
                self._result = adapter.db.execute(cleaned, norm_params)
                self.lastrowid = int(self._result.lastrowid or 0)
                self.rowcount = int(self._result.rowcount)

            def fetchone(self):
                row = self._result.fetchone() if self._result is not None else None
                return dict(row) if row is not None else None

            def fetchall(self):
                rows = self._result.fetchall() if self._result is not None else []
                return [dict(row) for row in rows]

        yield _Cursor()


def _seed_case(
    db: sqlite3.Connection,
    case_no: str,
    *,
    order_status: str = "訂單完成",
    scheme: str | None = "advance",
    refund_amount_ntd: int | None = 12000,
    due_date: str = "2027-01-15",
    amount_mode: str | None = None,
    paid_ntd: int = 0,
    root_marked: bool = False,
) -> str | None:
    db.execute(
        "INSERT INTO orders VALUES (?,?,?,?,?)",
        (case_no, order_status, "2026-12-15", "2026-11-20", "2026-11-20"),
    )
    db.execute("INSERT INTO client_finance_accounts VALUES (?,?)", (case_no, 1))
    if scheme is not None:
        db.execute("INSERT INTO finance_case_subsidy_plan_events VALUES (?,?,?)", (case_no, 1, scheme))
    if root_marked:
        db.execute("INSERT INTO finance_case_accounting_markers VALUES (?)", (case_no,))
    if refund_amount_ntd is None:
        return None
    identity = f"client-subsidy-return:{case_no}:terminal"
    cur = db.execute(
        "INSERT INTO client_obligation_events("
        "obligation_identity,case_no,obligation_type,direction,event_type,"
        "before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,"
        "source_event_identity,source_obligation_identity,expected_account_version,"
        "idempotency_key,actor,reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            identity, case_no, "subsidy_return", "payable_to_client", "established",
            0, refund_amount_ntd, None, due_date, f"src:{case_no}", None, 0,
            f"seed:{case_no}", "seed", "seed",
        ),
    )
    event_id = int(cur.lastrowid)
    remaining = max(0, refund_amount_ntd - paid_ntd)
    db.execute(
        "INSERT INTO client_obligations VALUES (?,?,?,?,?,?,?,?,?,?)",
        (identity, case_no, "subsidy_return", "payable_to_client", None, remaining, due_date, "open", event_id, 1),
    )
    if amount_mode is not None:
        db.execute(
            "INSERT INTO client_finance_amount_controls VALUES (?,?,?,?,?)",
            (identity, case_no, amount_mode, refund_amount_ntd, refund_amount_ntd),
        )
    if paid_ntd > 0:
        lcur = db.execute("INSERT INTO client_ledger_entries(entry_type) VALUES (?)", (CLIENT_SUBSIDY_PAYOUT_TYPES[0],))
        db.execute(
            "INSERT INTO client_ledger_obligation_allocations(obligation_identity,ledger_entry_id,amount_ntd) "
            "VALUES (?,?,?)",
            (identity, int(lcur.lastrowid), paid_ntd),
        )
    db.commit()
    return identity


def _patch_writer_side_effects(monkeypatch, workspace_cases: dict[str, SimpleNamespace]) -> None:
    monkeypatch.setattr(
        accounting_workspace_repository,
        "build_accounting_workspace",
        lambda _conn, **_kw: SimpleNamespace(query=lambda case_no, **_q: workspace_cases[case_no]),
    )
    monkeypatch.setattr(
        client_receipt_reconciliation_repository,
        "_insert_refund_recipient_snapshot",
        lambda *_a, **_kw: False,
    )
    monkeypatch.setattr(
        client_finance_terms_writer,
        "_persist_payment_terms",
        lambda *_a, **_kw: False,
    )
    monkeypatch.setattr(
        government_period_difference_repository,
        "synchronize_government_case_amount",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        refresh_repo_mod,
        "sync_unpaid_case_due_dates",
        lambda *_a, **_kw: SimpleNamespace(
            orders=0, staff_obligations=0, installments=0, refunds=0,
            rebalanced_installments=0, synced_projections=0,
        ),
    )
    monkeypatch.setattr(
        refresh_repo_mod,
        "MySqlUnsettledAccountingAdjustment",
        lambda _conn: SimpleNamespace(refresh_in_transaction=lambda *_a, **_kw: False),
    )
    monkeypatch.setattr(
        MySqlOpenAccountingRefreshRepository,
        "read_settlement_states",
        lambda self, case_nos: (),
    )


def _fake_case(
    case_no: str,
    *,
    scheme: str = "advance",
    subsidy_ntd: int | None = 9600,
    scheme_conflict: bool = False,
    full_subsidy: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        case_no=case_no,
        scheme=scheme,
        subsidy_ntd=subsidy_ntd,
        scheme_conflict=scheme_conflict,
        full_subsidy=full_subsidy,
        full_subsidy_eligibility=full_subsidy,
        staff_receivable_ntd=19200,
        scheme_case_total_ntd=19200,
        customer_amount_ntd=19200,
        client_items=(),
        staff_items=(),
        historical_marker=None,
        historical_stages=False,
        reconciled_subsidy_evidence=None,
        subsidy_plan=SimpleNamespace(selected_scheme=scheme, version=1),
        subsidy_pending_reason=None,
        collection_progress=None,
    )


def test_advance_stale_unpaid_subsidy_return_recalculates_idempotently_and_preserves_lock_order(monkeypatch):
    db = _create_sqlite_db()
    try:
        identity = _seed_case(db, "115000071", scheme="advance", refund_amount_ntd=12000)
        adapter = _SqliteMySqlAdapter(db)
        _patch_writer_side_effects(monkeypatch, {"115000071": _fake_case("115000071", scheme="advance", subsidy_ntd=9600)})

        repo = MySqlOpenAccountingRefreshRepository(adapter)
        first = refresh_open_accounting(repo, actor="finance-admin")
        assert first.updated_refunds >= 1
        assert first.updated_cases == 1

        row = dict(db.execute("SELECT * FROM client_obligations WHERE obligation_identity=?", (identity,)).fetchone())
        assert row["amount_due_ntd"] == 9600
        assert row["status"] == "open"
        assert row["projection_version"] == 2

        account = dict(db.execute("SELECT * FROM client_finance_accounts WHERE case_no='115000071'").fetchone())
        assert account["aggregate_version"] == 2

        events = [
            dict(r) for r in db.execute(
                "SELECT event_type, before_amount_ntd, after_amount_ntd FROM client_obligation_events "
                "WHERE obligation_identity=? ORDER BY id",
                (identity,),
            ).fetchall()
        ]
        assert events[-1] == {"event_type": "recalculated", "before_amount_ntd": 12000, "after_amount_ntd": 9600}

        # Canonical lock order: orders -> finance_case_accounting_markers -> client_finance_accounts -> client_obligations
        first_idx = {tbl: adapter.for_update_tables.index(tbl) for tbl in (
            "orders", "finance_case_accounting_markers", "client_finance_accounts", "client_obligations"
        )}
        assert (
            first_idx["orders"]
            < first_idx["finance_case_accounting_markers"]
            < first_idx["client_finance_accounts"]
            < first_idx["client_obligations"]
        )

        # Second run is a strict no-op
        second = refresh_open_accounting(repo, actor="finance-admin")
        assert second.updated_refunds == 0
        assert second.updated_cases == 0
        events_after = db.execute(
            "SELECT COUNT(*) AS cnt FROM client_obligation_events WHERE obligation_identity=?",
            (identity,),
        ).fetchone()["cnt"]
        assert events_after == len(events)
    finally:
        db.close()


def test_preview_and_apply_manual_subsidy_plan_updates_stale_open_advance_refund(monkeypatch):
    db = _create_sqlite_db()
    try:
        identity = _seed_case(db, "115000071", scheme="advance", refund_amount_ntd=12000)
        adapter = _SqliteMySqlAdapter(db)
        _patch_writer_side_effects(monkeypatch, {"115000071": _fake_case("115000071", scheme="advance", subsidy_ntd=9600)})
        monkeypatch.setattr(
            accounting_workspace_repository,
            "query_subsidy_payable_handoff",
            lambda *_a, **_kw: SimpleNamespace(
                service_completed=True, client_subsidy_reason=None, staff_subsidy_reason=None,
            ),
        )
        monkeypatch.setattr(
            payroll_installments,
            "query_subsidy_completion_date",
            lambda *_a, **_kw: date(2026, 11, 20),
        )
        monkeypatch.setattr(
            "infrastructure.mysql.root_obligation_settlement.root_obligation_is_open_sql",
            lambda *_a, **_kw: "1",
        )
        monkeypatch.setattr(
            sub_conf_mod,
            "_subsidy_plan_freeze_state",
            lambda *_a, **_kw: False,
        )
        monkeypatch.setattr(
            "infrastructure.mysql.client_difference_repository.reconcile_refund_at_service_completion",
            lambda *_a, **_kw: False,
        )
        monkeypatch.setattr(
            "infrastructure.mysql.accounting_due_date.sync_unpaid_case_due_dates",
            lambda *_a, **_kw: None,
        )

        preview = sub_conf_mod.preview_manual_subsidy_plan(adapter, "115000071", "advance", 1)
        assert preview.blocker is None
        assert preview.refund_plan is not None
        assert preview.refund_plan.obligation_identity == identity
        assert preview.refund_plan.amount.amount == 9600

        sub_conf_mod.apply_manual_subsidy_plan(adapter, preview, "finance-admin", "manual-save-key-1")
        row = dict(db.execute("SELECT amount_due_ntd, projection_version FROM client_obligations WHERE obligation_identity=?", (identity,)).fetchone())
        assert row["amount_due_ntd"] == 9600
        assert row["projection_version"] == 2
    finally:
        db.close()


def test_non_advance_conflict_cancelled_manual_paid_and_root_marked_cases_are_not_mutated(monkeypatch):
    db = _create_sqlite_db()
    try:
        cases = {
            "CASE-SPLIT": _fake_case("CASE-SPLIT", scheme="split", subsidy_ntd=12000),
            "CASE-DIRECT": _fake_case("CASE-DIRECT", scheme="direct", subsidy_ntd=9600),
            "CASE-FULL": _fake_case("CASE-FULL", scheme="advance", subsidy_ntd=9600, full_subsidy=True),
            "CASE-CONFLICT": _fake_case("CASE-CONFLICT", scheme="advance", subsidy_ntd=9600, scheme_conflict=True),
            "CASE-CANCELLED": _fake_case("CASE-CANCELLED", scheme="advance", subsidy_ntd=9600),
            "CASE-MANUAL": _fake_case("CASE-MANUAL", scheme="advance", subsidy_ntd=9600),
            "CASE-PAID": _fake_case("CASE-PAID", scheme="advance", subsidy_ntd=9600),
            "CASE-ROOT": _fake_case("CASE-ROOT", scheme="advance", subsidy_ntd=9600),
        }
        _seed_case(db, "CASE-SPLIT", scheme="split", refund_amount_ntd=None)
        id_direct = _seed_case(db, "CASE-DIRECT", scheme="direct", refund_amount_ntd=12000)
        id_full = _seed_case(db, "CASE-FULL", scheme="advance", refund_amount_ntd=12000)
        id_conflict = _seed_case(db, "CASE-CONFLICT", scheme="advance", refund_amount_ntd=12000)
        id_cancelled = _seed_case(db, "CASE-CANCELLED", order_status="訂單取消", scheme="advance", refund_amount_ntd=12000)
        id_manual = _seed_case(db, "CASE-MANUAL", scheme="advance", refund_amount_ntd=12000, amount_mode="manual")
        id_paid = _seed_case(db, "CASE-PAID", scheme="advance", refund_amount_ntd=12000, paid_ntd=4000)
        id_root = _seed_case(db, "CASE-ROOT", scheme="advance", refund_amount_ntd=12000, root_marked=True)

        adapter = _SqliteMySqlAdapter(db)
        _patch_writer_side_effects(monkeypatch, cases)
        repo = MySqlOpenAccountingRefreshRepository(adapter)

        result = refresh_open_accounting(repo, actor="finance-admin")
        assert result.updated_refunds == 0
        assert result.updated_cases == 0

        # split did not create any subsidy_return
        assert db.execute("SELECT COUNT(*) AS c FROM client_obligations WHERE case_no='CASE-SPLIT'").fetchone()["c"] == 0
        # All existing rows untouched
        for identity, expected_due in (
            (id_direct, 12000),
            (id_full, 12000),
            (id_conflict, 12000),
            (id_cancelled, 12000),
            (id_manual, 12000),
            (id_paid, 8000),
            (id_root, 12000),
        ):
            row = db.execute("SELECT amount_due_ntd FROM client_obligations WHERE obligation_identity=?", (identity,)).fetchone()
            assert row["amount_due_ntd"] == expected_due
            ver = db.execute(
                "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=(SELECT case_no FROM client_obligations WHERE obligation_identity=?)",
                (identity,),
            ).fetchone()["aggregate_version"]
            assert ver == 1
    finally:
        db.close()


def test_export_preflight_blocks_partially_paid_or_conflicted_mismatched_subsidy_return(monkeypatch):
    reason, needs_refresh = subsidy_return_preflight_blocker(
        scheme="advance",
        scheme_conflict=False,
        full_subsidy=False,
        subsidy_ntd=9600,
        obligation_amount_ntd=8000,
        nominal_amount_ntd=12000,
        paid_ntd=4000,
        recovered_ntd=0,
        noncash_ntd=0,
        amount_mode=None,
        lineage_count=1,
    )
    assert reason is not None and "12,000" in reason and "9,600" in reason
    assert not needs_refresh

    # Manual override is respected and not blocked
    assert subsidy_return_preflight_blocker(
        scheme="advance",
        scheme_conflict=False,
        full_subsidy=False,
        subsidy_ntd=9600,
        obligation_amount_ntd=12000,
        nominal_amount_ntd=12000,
        paid_ntd=0,
        recovered_ntd=0,
        noncash_ntd=0,
        amount_mode="manual",
        lineage_count=1,
    ) == (None, False)

    # Integration through load_export_preflight
    db = _create_sqlite_db()
    try:
        _seed_case(db, "CASE-PAID", scheme="advance", refund_amount_ntd=12000, due_date="2027-01-15", paid_ntd=4000)
        _seed_case(db, "CASE-CONFLICT", scheme="advance", refund_amount_ntd=12000, due_date="2027-01-15")
        _seed_case(db, "CASE-MANUAL", scheme="advance", refund_amount_ntd=12000, due_date="2027-01-15", amount_mode="manual")
        _seed_case(db, "CASE-SYNCABLE", scheme="advance", refund_amount_ntd=12000, due_date="2027-01-15")

        workspace_cases = {
            "CASE-PAID": _fake_case("CASE-PAID", scheme="advance", subsidy_ntd=9600),
            "CASE-CONFLICT": _fake_case("CASE-CONFLICT", scheme="advance", subsidy_ntd=9600, scheme_conflict=True),
            "CASE-MANUAL": _fake_case("CASE-MANUAL", scheme="advance", subsidy_ntd=9600),
            "CASE-SYNCABLE": _fake_case("CASE-SYNCABLE", scheme="advance", subsidy_ntd=9600),
        }
        monkeypatch.setattr(
            accounting_workspace_repository,
            "build_accounting_workspace",
            lambda _conn, **_kw: SimpleNamespace(query=lambda case_no, **_q: workspace_cases[case_no]),
        )

        # Stub the staff_obligations CTE query in load_export_preflight while running the real subsidy_return SQL on SQLite
        base_adapter = _SqliteMySqlAdapter(db)

        class _PreflightAdapter(_SqliteMySqlAdapter):
            @contextmanager
            def cursor(self):
                with base_adapter.cursor() as real_cur:
                    class _Wrap:
                        def __init__(self) -> None:
                            self._override: list[dict] | None = None

                        def execute(self, sql: str, params=()):
                            if "WITH candidates AS" in sql:
                                self._override = []
                            else:
                                self._override = None
                                real_cur.execute(sql, params)

                        def fetchall(self):
                            return self._override if self._override is not None else real_cur.fetchall()

                        def fetchone(self):
                            return None if self._override is not None else real_cur.fetchone()

                    yield _Wrap()

        preflight = load_export_preflight(_PreflightAdapter(db), date(2027, 1, 15))
        blocked_map = {item.case_no: item.reason for item in preflight.blocked_settlement_cases}
        assert "CASE-PAID" in blocked_map and "已有出款或核銷紀錄" in blocked_map["CASE-PAID"]
        assert "CASE-CONFLICT" in blocked_map and "衝突" in blocked_map["CASE-CONFLICT"]
        assert "CASE-MANUAL" not in blocked_map
        assert "CASE-SYNCABLE" not in blocked_map
        assert preflight.needs_refresh_count == 1
        assert "待重算金額 1 筆" in preflight.refresh_breakdown
    finally:
        db.close()
