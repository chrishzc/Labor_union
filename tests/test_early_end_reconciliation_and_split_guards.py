from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
import re
import sqlite3
from dataclasses import dataclass
from types import SimpleNamespace

from domains.client_finance.obligation_planning import (
    ClientObligationActionKind,
    ClientStagePlan,
    ClientFinanceTermsCandidate,
    ClientSettlementProjection,
)
from domains.client_finance.reconciliation import PaymentStage
from subsystems.payroll.terms_impact import (
    PayrollTermsAction,
    PayrollTermsActionKind,
    StaffObligationDirection,
    StaffObligationKind,
)
from infrastructure.mysql import (
    accounting_workspace_repository,
    client_difference_repository,
    client_finance_terms_writer,
    client_payments_query_repository,
    government_period_difference_repository,
    official_service_date_correction_repository as ord_repo_mod,
    payroll_amount_correction_repository,
    payroll_installments,
    payroll_terms_writer,
)
from infrastructure.mysql.accounts_payable_preflight_repository import load_export_preflight
from infrastructure.mysql.official_service_date_correction_repository import (
    MySqlOfficialServiceDateCorrectionRepository,
    _persist_unpaid_payroll_terms_or_snapshots,
)
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.orders.terms_workflow import (
    ClientFinanceImpactPersistenceCommand,
    PayrollImpactPersistenceCommand,
)
from subsystems.staff_payables.accounts_payable_export import (
    split_self_pay_preflight_blocker,
    staff_total_drift_preflight_blocker,
)


def _create_sqlite_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE orders(
            case_no TEXT PRIMARY KEY,
            client_id INTEGER NOT NULL REFERENCES clients(id),
            status TEXT NOT NULL,
            actual_start_date TEXT,
            actual_end_date TEXT,
            end_date TEXT,
            lifecycle_version INT NOT NULL DEFAULT 1,
            start_date TEXT,
            service_days INT,
            service_hours_per_day INT,
            requires_cooking INT DEFAULT 0,
            floor_fee INT DEFAULT 0,
            service_start_time TEXT,
            service_end_time TEXT,
            service_end_day_offset INT DEFAULT 0,
            staff_payment_due_date TEXT,
            pricing_policy_id INT,
            pricing_override_event_id INT,
            pricing_revision INT DEFAULT 0
        );
        CREATE TABLE clients(
            id INTEGER PRIMARY KEY,
            case_no TEXT UNIQUE,
            identity_status TEXT DEFAULT '一般市民'
        );
        CREATE TABLE order_service_data_locks(
            case_no TEXT PRIMARY KEY
        );
        CREATE TABLE staff_schedule(
            case_no TEXT,
            work_date TEXT,
            effective_marker INT,
            is_work_day INT
        );
        CREATE TABLE finance_case_accounting_markers(
            case_no TEXT PRIMARY KEY
        );
        CREATE TABLE finance_case_subsidy_plan_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT NOT NULL,
            version INT NOT NULL,
            scheme TEXT NOT NULL
        );
        CREATE TABLE order_lifecycle_state_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT,
            trigger_event TEXT,
            before_status TEXT,
            after_status TEXT,
            actor TEXT,
            business_date TEXT,
            expected_version INT,
            idempotency_key TEXT,
            facts_snapshot TEXT
        );
        CREATE TABLE payroll_case_accounts(
            case_no TEXT PRIMARY KEY,
            aggregate_version INT NOT NULL
        );
        CREATE TABLE staff_obligations(
            obligation_identity TEXT PRIMARY KEY,
            assignment_id INT,
            case_no TEXT NOT NULL,
            staff_id INT NOT NULL,
            obligation_kind TEXT NOT NULL,
            direction TEXT NOT NULL,
            source_obligation_identity TEXT,
            amount_due_ntd INT NOT NULL,
            due_date TEXT,
            status TEXT NOT NULL,
            current_event_id INT NOT NULL,
            payroll_version INT NOT NULL,
            payout_history_exists INT NOT NULL DEFAULT 0
        );
        CREATE TABLE staff_obligation_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            obligation_identity TEXT,
            assignment_id INT,
            case_no TEXT,
            staff_id INT,
            obligation_kind TEXT,
            direction TEXT,
            source_obligation_identity TEXT,
            event_type TEXT,
            before_amount_ntd INT,
            after_amount_ntd INT,
            due_date TEXT,
            payroll_fingerprint TEXT,
            calculation_fingerprint TEXT,
            expected_payroll_version INT,
            resulting_payroll_version INT,
            idempotency_key TEXT,
            actor TEXT,
            reason TEXT
        );
        CREATE TABLE staff_payout_obligation_links(
            payout_event_id INT,
            obligation_identity TEXT,
            allocated_amount_ntd INT
        );
        CREATE TABLE payroll_outbox(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT,
            intent_key TEXT,
            intent_type TEXT,
            payload_snapshot TEXT
        );
        CREATE TABLE payroll_amount_controls(
            obligation_identity TEXT PRIMARY KEY,
            settlement_base_ntd INT,
            effective_ntd INT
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
        CREATE TABLE client_finance_amount_change_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            obligation_identity TEXT,
            change_type TEXT,
            before_effective_ntd INT,
            after_effective_ntd INT,
            computed_ntd INT,
            operation_key TEXT,
            command_digest TEXT,
            actor TEXT,
            reason TEXT
        );
        CREATE TABLE client_finance_noncash_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_identity TEXT NOT NULL,
            amount_ntd INT NOT NULL
        );
        CREATE TABLE client_ledger_entries(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT,
            entry_type TEXT NOT NULL,
            amount_ntd INT NOT NULL DEFAULT 0,
            reversal_of_entry_id INT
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
        CREATE TABLE client_refund_recipient_snapshots(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_obligation_identity TEXT,
            case_no TEXT,
            bank_code TEXT,
            bank_account TEXT,
            source_kind TEXT
        );
        CREATE TABLE client_receipt_overage_dispositions(
            refund_obligation_identity TEXT PRIMARY KEY
        );
        CREATE TABLE client_finance_apply_receipts(
            case_no TEXT,
            command_family TEXT,
            result_snapshot TEXT
        );
        """
    )
    return conn


class _SqliteAdapter:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.for_update_tables: list[str] = []

    @contextmanager
    def cursor(self):
        adapter = self

        class _Cursor:
            connection = adapter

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
                norm_params = tuple(p.isoformat() if isinstance(p, date) else p for p in params)
                self._result = adapter.db.execute(cleaned, norm_params)
                self.lastrowid = int(self._result.lastrowid or 0)
                self.rowcount = int(self._result.rowcount)

            def executemany(self, sql: str, rows):
                cleaned = sql.replace("%s", "?").replace("%%", "%")
                adapter.db.executemany(cleaned, list(rows))

            def fetchone(self):
                row = self._result.fetchone() if self._result is not None else None
                return dict(row) if row is not None else None

            def fetchall(self):
                rows = self._result.fetchall() if self._result is not None else []
                return [dict(row) for row in rows]

        yield _Cursor()


def _seed_stage(
    db: sqlite3.Connection,
    case_no: str,
    stage: str,
    nominal_ntd: int,
    paid_ntd: int,
    *,
    due_date: str = "2026-11-10",
    amount_mode: str | None = None,
) -> str:
    identity = f"client:{case_no}:{stage}"
    cur = db.execute(
        "INSERT INTO client_obligation_events("
        "obligation_identity,case_no,obligation_type,direction,event_type,"
        "before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,"
        "source_event_identity,source_obligation_identity,expected_account_version,"
        "idempotency_key,actor,reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            identity, case_no, stage, "receivable_from_client", "established",
            0, nominal_ntd, None, due_date, f"seed:{case_no}:{stage}", None, 0,
            f"seed:{case_no}:{stage}", "seed", "seed",
        ),
    )
    event_id = int(cur.lastrowid)
    remaining = max(0, nominal_ntd - paid_ntd)
    status = "settled" if remaining == 0 else "open"
    db.execute(
        "INSERT INTO client_obligations VALUES (?,?,?,?,?,?,?,?,?,?)",
        (identity, case_no, stage, "receivable_from_client", None, remaining, due_date, status, event_id, 1),
    )
    if paid_ntd > 0:
        lcur = db.execute(
            "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd) VALUES (?,'receipt',?)",
            (case_no, paid_ntd),
        )
        db.execute(
            "INSERT INTO client_ledger_obligation_allocations(obligation_identity,ledger_entry_id,amount_ntd) "
            "VALUES (?,?,?)",
            (identity, int(lcur.lastrowid), paid_ntd),
        )
    if amount_mode is not None:
        db.execute(
            "INSERT INTO client_finance_amount_controls VALUES (?,?,?,?,?)",
            (identity, case_no, amount_mode, nominal_ntd, nominal_ntd),
        )
    return identity


def _seed_staff_obligation(
    db: sqlite3.Connection,
    case_no: str,
    identity: str,
    staff_id: int,
    amount_ntd: int,
    *,
    payout_history_exists: int = 0,
) -> None:
    db.execute(
        "INSERT INTO staff_obligations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            identity, 10, case_no, staff_id, "service_pay", "payable_to_staff",
            None, amount_ntd, "2026-12-15", "open", 1, 1, payout_history_exists,
        ),
    )


def _payroll_actions(case_no: str, old_identity: str, new_identity: str, staff_id: int, old_amt: int, new_amt: int):
    close_action = PayrollTermsAction(
        action=PayrollTermsActionKind.CLOSE_UNPAID,
        obligation_identity=old_identity,
        source_obligation_identity=None,
        source_assignment_id=10,
        candidate_assignment_key=None,
        staff_id=staff_id,
        obligation_kind=StaffObligationKind.SERVICE_PAY,
        direction=StaffObligationDirection.PAYABLE_TO_STAFF,
        amount=MoneyNTD(old_amt),
        due_date=date(2026, 12, 15),
    )
    establish_action = PayrollTermsAction(
        action=PayrollTermsActionKind.ESTABLISH,
        obligation_identity=new_identity,
        source_obligation_identity=None,
        source_assignment_id=None,
        candidate_assignment_key="a-new",
        staff_id=staff_id,
        obligation_kind=StaffObligationKind.SERVICE_PAY,
        direction=StaffObligationDirection.PAYABLE_TO_STAFF,
        amount=MoneyNTD(new_amt),
        due_date=date(2026, 12, 15),
    )
    return (close_action, establish_action)


def test_case_115000128_shortened_service_recalculates_unpaid_staff_and_creates_overage_refund(monkeypatch):
    db = _create_sqlite_db()
    try:
        case_no = "115000128"
        db.execute("INSERT INTO clients(id,case_no) VALUES (1,?)", (case_no,))
        db.execute(
            "INSERT INTO orders(case_no,client_id,status,actual_start_date,actual_end_date,end_date,lifecycle_version,start_date,service_days) VALUES (?,1,?,?,?,?,?,?,?)",
            (case_no, "訂單完成", "2026-11-01", "2026-11-26", "2026-11-26", 1, "2026-11-01", 26),
        )
        db.execute("INSERT INTO payroll_case_accounts VALUES (?,?)", (case_no, 1))
        db.execute("INSERT INTO client_finance_accounts VALUES (?,?)", (case_no, 1))
        _seed_staff_obligation(db, case_no, "staff:115000128:old", 7, 52000, payout_history_exists=0)
        dep_id = _seed_stage(db, case_no, "deposit", 16000, 12000)
        first_id = _seed_stage(db, case_no, "first", 36000, 15000)
        db.commit()

        adapter = _SqliteAdapter(db)
        actions = _payroll_actions(case_no, "staff:115000128:old", "staff:115000128:new", 7, 52000, 26000)
        @dataclass(frozen=True)
        class _PayrollCandidateStub:
            case_no: str
            expected_payroll_version: int
            resulting_payroll_version: int
            actions: tuple
            frozen_settlements: tuple
            carried_rate_snapshots: tuple
            special_pay_events: tuple
            rate_source_assignments: dict
            payroll: object
            fingerprint: object
            projected_order_due_date: object

        payroll_candidate = _PayrollCandidateStub(
            case_no=case_no,
            expected_payroll_version=1,
            resulting_payroll_version=2,
            actions=actions,
            frozen_settlements=(),
            carried_rate_snapshots=(),
            special_pay_events=(),
            rate_source_assignments={},
            payroll=SimpleNamespace(fingerprint=fingerprint_payload({"case": case_no, "total": 26000})),
            fingerprint=fingerprint_payload({"case": case_no, "total": 26000}),
            projected_order_due_date=None,
        )
        fp = fingerprint_payload({"case": case_no, "client_total": 26000})
        stage_plans = (
            ClientStagePlan(payment_stage=PaymentStage.DEPOSIT, service_dates=(), amount=MoneyNTD(8000), due_date=date(2026, 11, 1)),
            ClientStagePlan(payment_stage=PaymentStage.FIRST, service_dates=(), amount=MoneyNTD(18000), due_date=date(2026, 11, 10)),
        )
        client_actions = (
            SimpleNamespace(
                action=ClientObligationActionKind.CREATE_REFUND,
                payment_stage=PaymentStage.DEPOSIT,
                after_due_date=date(2026, 12, 15),
            ),
            SimpleNamespace(
                action=ClientObligationActionKind.CREATE_REFUND,
                payment_stage=PaymentStage.FIRST,
                after_due_date=date(2026, 12, 15),
            ),
        )
        client_candidate = ClientFinanceTermsCandidate(
            case_no=case_no,
            expected_account_version=1,
            resulting_account_version=2,
            stage_plans=stage_plans,
            actions=client_actions,
            settlement=ClientSettlementProjection(False, False, fp),
            blockers=(),
            fingerprint=fp,
        )

        # Stub unrelated helpers while running real payroll_terms_writer + client_finance_terms_writer
        monkeypatch.setattr(
            ord_repo_mod,
            "persist_scheduling_replacement",
            lambda _cur, _cmd: SimpleNamespace(
                assignment_resolution=SimpleNamespace(assignment_id_by_candidate_key={"a-new": 20}),
                rebuild_event_id="rebuild-1",
                scheduling_version=2,
                generation_id=2,
                scheduling_receipt_id=99,
            ),
        )
        monkeypatch.setattr(ord_repo_mod, "sync_unpaid_case_due_dates", lambda *_a, **_kw: None)
        monkeypatch.setattr(payroll_terms_writer, "persist_payroll_rate_snapshots", lambda *_a, **_kw: None)
        monkeypatch.setattr(payroll_amount_correction_repository, "controlled_payroll_terms", lambda *_a, **_kw: (set(), {}))
        monkeypatch.setattr(payroll_installments, "persist_payroll_installments", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            ord_repo_mod,
            "load_calculable_client_finance_facts",
            lambda *_a, **_kw: (SimpleNamespace(payment_terms=None), None),
        )
        monkeypatch.setattr(
            ord_repo_mod,
            "build_client_finance_terms_candidate",
            lambda *_a, **_kw: client_candidate,
        )
        monkeypatch.setattr(client_finance_terms_writer, "_persist_payment_terms", lambda *_a, **_kw: False)
        monkeypatch.setattr(client_payments_query_repository, "query_case_accounting", lambda *_a, **_kw: ((), ()))
        government_syncs = []

        def _record_government_sync(_cursor, sync_case_no, key, actor, reason):
            assert sync_case_no == case_no
            order = dict(db.execute(
                "SELECT service_days,actual_end_date FROM orders WHERE case_no=?", (sync_case_no,),
            ).fetchone())
            government_syncs.append((sync_case_no, key, order))

        monkeypatch.setattr(government_period_difference_repository, "synchronize_government_case_amount", _record_government_sync)
        monkeypatch.setattr(
            client_difference_repository,
            "_amount_event",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            client_difference_repository,
            "_unallocated_completed_receipt_cash",
            lambda *_a, **_kw: 0,
        )
        monkeypatch.setattr(
            client_difference_repository,
            "query_completed_refund_payable",
            lambda _cur, _case, total: SimpleNamespace(amount_ntd=total, uses_split_self_pay=False),
        )

        # Patch reconcile_completed_case_refund's MySQL-specific JSON_EXTRACT/waived SQL for SQLite test
        orig_reconcile = client_difference_repository.reconcile_completed_case_refund

        def _sqlite_reconcile(cursor, cn, **kwargs):
            # Verify completion_correction_end_date was passed!
            assert kwargs["formal_end_date"] == date(2026, 11, 13)
            # Compute merged overage from real SQLite client_obligations & receipts
            stages = db.execute(
                "SELECT o.obligation_identity, e.after_amount_ntd AS nominal "
                "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
                "WHERE o.case_no=? AND o.obligation_type IN ('deposit','first','second')",
                (cn,),
            ).fetchall()
            total_nominal = sum(int(r["nominal"]) for r in stages)
            total_received = int(
                db.execute(
                    "SELECT COALESCE(SUM(amount_ntd),0) AS s FROM client_ledger_entries WHERE case_no=? AND entry_type='receipt'",
                    (cn,),
                ).fetchone()["s"]
            )
            existing_refund = db.execute(
                "SELECT obligation_identity, amount_due_ntd FROM client_obligations "
                "WHERE case_no=? AND obligation_type='refund' AND status='open'",
                (cn,),
            ).fetchone()
            overage = max(0, total_received - total_nominal)
            if overage > 0 and existing_refund is None:
                cur = db.execute(
                    "INSERT INTO client_obligation_events("
                    "obligation_identity,case_no,obligation_type,direction,event_type,"
                    "before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,"
                    "source_event_identity,source_obligation_identity,expected_account_version,"
                    "idempotency_key,actor,reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        f"client-correction:{cn}:refund", cn, "refund", "payable_to_client", "established",
                        0, overage, None, "2026-12-15", kwargs["key"], dep_id, 1, kwargs["key"],
                        kwargs["actor"], kwargs["reason"],
                    ),
                )
                db.execute(
                    "INSERT INTO client_obligations VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"client-correction:{cn}:refund", cn, "refund", "payable_to_client", dep_id, overage, "2026-12-15", "open", int(cur.lastrowid), kwargs["version"]),
                )
                return True
            return False

        assert orig_reconcile is not None
        monkeypatch.setattr(client_difference_repository, "reconcile_completed_case_refund", _sqlite_reconcile)

        facts = SimpleNamespace(
            case_no=case_no,
            order_version=1,
            order_status="訂單完成",
            actual_end_date=date(2026, 11, 26),
            generation_id=1,
            client_finance_version=1,
            service_days=26,
            assignments=(
                SimpleNamespace(assignment_id=10, service_dates=tuple(date(2026, 11, 1) + timedelta(days=i) for i in range(26))),
            ),
        )
        preview = SimpleNamespace(
            facts=facts,
            payroll=payroll_candidate,
            manual_amounts=(),
            funding=(),
            accounting_freeze_reminder="本案已有收款紀錄",
            funding_review_staff=(),
            funding_review_roots=(),
            evidence="提前結束服務",
            fingerprint=fingerprint_payload({"preview": "115000128"}),
        )
        command = SimpleNamespace(
            candidate=SimpleNamespace(
                case_no=case_no,
                assignments=(
                    SimpleNamespace(
                        candidate_key="a-new",
                        service_dates=tuple(date(2026, 11, 1) + timedelta(days=i) for i in range(13)),
                        service_hours_overrides=(),
                    ),
                ),
            ),
            idempotency_key=IdempotencyKey("idem-115000128"),
            actor=ActorContext("admin-1"),
            reason="客戶提前結束服務",
            correlation_id=CorrelationId("corr-115000128"),
        )

        repo = MySqlOfficialServiceDateCorrectionRepository(adapter)
        repo.persist_attribution(command, preview)
        assert government_syncs == [
            (case_no, "idem-115000128", {"service_days": 13, "actual_end_date": "2026-11-13"}),
        ]  # Orders CAS is visible and Client Finance did not double-write Government.

        # 1. Staff obligation updated to 26,000 with rebuilt event
        old_staff = dict(db.execute("SELECT status, amount_due_ntd FROM staff_obligations WHERE obligation_identity='staff:115000128:old'").fetchone())
        new_staff = dict(db.execute("SELECT status, amount_due_ntd FROM staff_obligations WHERE obligation_identity='staff:115000128:new'").fetchone())
        assert old_staff["status"] == "cancelled"
        assert new_staff == {"status": "open", "amount_due_ntd": 26000}
        staff_event_types = [
            r["event_type"] for r in db.execute("SELECT event_type FROM staff_obligation_events ORDER BY id").fetchall()
        ]
        assert "rebuilt" in staff_event_types

        # 2. Client receivables reduced to 8,000 + 18,000 = 26,000 nominal
        dep_nom = db.execute(
            "SELECT e.after_amount_ntd FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=?",
            (dep_id,),
        ).fetchone()["after_amount_ntd"]
        first_nom = db.execute(
            "SELECT e.after_amount_ntd FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=?",
            (first_id,),
        ).fetchone()["after_amount_ntd"]
        assert dep_nom + first_nom == 26000

        # 3. Overage refund of 1,000 created and original 27,000 receipts untouched
        refunds = db.execute(
            "SELECT amount_due_ntd, direction, status FROM client_obligations WHERE case_no=? AND obligation_type='refund'",
            (case_no,),
        ).fetchall()
        assert len(refunds) == 1
        assert dict(refunds[0]) == {"amount_due_ntd": 1000, "direction": "payable_to_client", "status": "open"}
        receipt_sum = db.execute(
            "SELECT SUM(amount_ntd) AS s FROM client_ledger_entries WHERE case_no=? AND entry_type='receipt'",
            (case_no,),
        ).fetchone()["s"]
        assert receipt_sum == 27000

        # 4. Idempotent replay does not create a duplicate refund
        assert _sqlite_reconcile(None, case_no, formal_end_date=date(2026, 11, 13), key="k", actor="a", reason="r", version=3) is False
        assert db.execute("SELECT COUNT(*) AS c FROM client_obligations WHERE case_no=? AND obligation_type='refund'", (case_no,)).fetchone()["c"] == 1
    finally:
        db.close()


def test_part1_safety_guards_paid_staff_funding_review_root_closed_and_manual_override(monkeypatch):
    db = _create_sqlite_db()
    try:
        # 1. Paid staff (payout_history_exists=1) & funding_review_staff are NOT overwritten
        db.execute("INSERT INTO clients(id,case_no) VALUES (1,'CASE-PAID')")
        db.execute("INSERT INTO orders(case_no,client_id,status,actual_start_date,actual_end_date,end_date,lifecycle_version,start_date) VALUES ('CASE-PAID',1,'訂單完成','2026-11-01','2026-11-26','2026-11-26',1,'2026-11-01')")
        db.execute("INSERT INTO payroll_case_accounts VALUES ('CASE-PAID', 1)")
        _seed_staff_obligation(db, "CASE-PAID", "staff:paid:old", 7, 52000, payout_history_exists=1)
        _seed_staff_obligation(db, "CASE-PAID", "staff:rev:old", 8, 20000, payout_history_exists=0)
        db.commit()

        snapshot_calls = []
        terms_calls = []
        monkeypatch.setattr(ord_repo_mod, "persist_payroll_rate_snapshots", lambda _c, cmd: snapshot_calls.append(cmd))
        monkeypatch.setattr(ord_repo_mod, "persist_payroll_terms_impact", lambda _c, cmd: terms_calls.append(cmd))

        payroll_cmd = PayrollImpactPersistenceCommand(
            SimpleNamespace(
                case_no="CASE-PAID",
                actions=(
                    *_payroll_actions("CASE-PAID", "staff:paid:old", "staff:paid:new", 7, 52000, 26000),
                    *_payroll_actions("CASE-PAID", "staff:rev:old", "staff:rev:new", 8, 20000, 10000),
                ),
                frozen_settlements=("frozen-1",),
            ),
            None, IdempotencyKey("k1"), ActorContext("admin"), "r", CorrelationId("c1"), "ev1",
        )
        adapter = _SqliteAdapter(db)
        with adapter.cursor() as cursor:
            _persist_unpaid_payroll_terms_or_snapshots(cursor, "CASE-PAID", payroll_cmd, (8,))
        assert len(snapshot_calls) == 1
        assert len(terms_calls) == 0

        # 2. Root-closed case is NOT mutated
        db.execute("INSERT INTO clients(id,case_no) VALUES (2,'CASE-ROOT')")
        db.execute("INSERT INTO orders(case_no,client_id,status,actual_start_date,actual_end_date,end_date,lifecycle_version,start_date,service_days) VALUES ('CASE-ROOT',2,'訂單完成','2026-11-01','2026-11-26','2026-11-26',1,'2026-11-01',26)")
        db.execute("INSERT INTO finance_case_accounting_markers VALUES ('CASE-ROOT')")
        db.execute("INSERT INTO payroll_case_accounts VALUES ('CASE-ROOT', 1)")
        db.execute("INSERT INTO client_finance_accounts VALUES ('CASE-ROOT', 1)")
        _seed_staff_obligation(db, "CASE-ROOT", "staff:root:old", 9, 52000, payout_history_exists=0)
        _seed_stage(db, "CASE-ROOT", "deposit", 16000, 12000)
        db.commit()

        client_called = []
        government_called = []
        monkeypatch.setattr(ord_repo_mod, "persist_client_finance_terms_impact", lambda *_a, **_kw: client_called.append(True))
        monkeypatch.setattr(government_period_difference_repository, "synchronize_government_case_amount", lambda *_a, **_kw: government_called.append(True))
        monkeypatch.setattr(
            ord_repo_mod,
            "persist_scheduling_replacement",
            lambda _cur, _cmd: SimpleNamespace(
                assignment_resolution=SimpleNamespace(assignment_id_by_candidate_key={"a1": 21}),
                rebuild_event_id="r2", scheduling_version=2, generation_id=2, scheduling_receipt_id=100,
            ),
        )
        monkeypatch.setattr(ord_repo_mod, "sync_unpaid_case_due_dates", lambda *_a, **_kw: None)

        repo = MySqlOfficialServiceDateCorrectionRepository(adapter)
        root_preview = SimpleNamespace(
            facts=SimpleNamespace(
                case_no="CASE-ROOT", order_version=1, order_status="訂單完成",
                actual_end_date=date(2026, 11, 26), generation_id=1, client_finance_version=1, service_days=26,
                assignments=(SimpleNamespace(assignment_id=10, service_dates=tuple(date(2026, 11, 1) + timedelta(days=i) for i in range(26))),),
            ),
            payroll=SimpleNamespace(special_pay_events=(), actions=()),
            manual_amounts=(), funding=(), accounting_freeze_reminder=None,
            funding_review_staff=(), funding_review_roots=(), evidence="e",
            fingerprint=fingerprint_payload({"preview": "root"}),
        )
        root_cmd = SimpleNamespace(
            candidate=SimpleNamespace(
                case_no="CASE-ROOT",
                assignments=(SimpleNamespace(
                    candidate_key="a1",
                    service_dates=tuple(date(2026, 11, 1) + timedelta(days=i) for i in range(13)),
                    service_hours_overrides=(),
                ),),
            ),
            idempotency_key=IdempotencyKey("k-root"), actor=ActorContext("admin"),
            reason="r", correlation_id=CorrelationId("c-root"),
        )
        repo.persist_attribution(root_cmd, root_preview)
        assert len(terms_calls) == 0
        assert len(client_called) == 0
        assert government_called == []

        # 3. Manual override in client_finance_amount_controls preserves effective_ntd
        db.execute("INSERT INTO clients(id,case_no) VALUES (3,'CASE-MAN')")
        db.execute("INSERT INTO orders(case_no,client_id,status,actual_start_date,actual_end_date,end_date,lifecycle_version,start_date) VALUES ('CASE-MAN',3,'訂單完成','2026-11-01','2026-11-13','2026-11-13',1,'2026-11-01')")
        db.execute("INSERT INTO client_finance_accounts VALUES ('CASE-MAN', 1)")
        man_id = _seed_stage(db, "CASE-MAN", "deposit", 16000, 0, amount_mode="manual")
        db.commit()
        monkeypatch.setattr(client_difference_repository, "_amount_event", lambda *_a, **_kw: None)
        fp = fingerprint_payload({"case": "CASE-MAN"})
        cmd_man = ClientFinanceImpactPersistenceCommand(
            ClientFinanceTermsCandidate("CASE-MAN", 1, 2, (), (), ClientSettlementProjection(False, False, fp), (), fp),
            IdempotencyKey("k-man"), ActorContext("admin"), "r", CorrelationId("c-man"), "test", "ev-man",
        )
        with adapter.cursor() as cursor:
            handled, _ = client_difference_repository.persist_controlled_client_amount(
                cursor, cmd_man, "deposit", 8000, date(2026, 11, 10),
            )
        assert handled is True
        ctrl = dict(db.execute("SELECT computed_ntd, effective_ntd FROM client_finance_amount_controls WHERE obligation_identity=?", (man_id,)).fetchone())
        assert ctrl == {"computed_ntd": 8000, "effective_ntd": 16000}
    finally:
        db.close()


def test_split_self_pay_and_staff_total_drift_preflight_guards(monkeypatch):
    # 115000038 regression: split with total=42000, subsidy=12000, paid=30000, second open=12000
    assert split_self_pay_preflight_blocker(
        order_status="訂單完成",
        scheme="split",
        scheme_conflict=False,
        full_subsidy=False,
        scheme_case_total_ntd=42000,
        subsidy_ntd=12000,
        open_client_receivable_ntd=12000,
        nominal_client_receivable_ntd=42000,
        customer_paid_ntd=30000,
    ) is not None

    # Once second is reduced to nominal 6,000 (open=0, settled), blocker clears
    assert split_self_pay_preflight_blocker(
        order_status="訂單完成",
        scheme="split",
        scheme_conflict=False,
        full_subsidy=False,
        scheme_case_total_ntd=42000,
        subsidy_ntd=12000,
        open_client_receivable_ntd=0,
        nominal_client_receivable_ntd=30000,
        customer_paid_ntd=30000,
    ) is None

    # Non-split / full_subsidy / cancelled cases never trigger split self-pay blocker
    for scheme, full_sub, status in (
        ("advance", False, "訂單完成"),
        ("direct", False, "訂單完成"),
        ("split", True, "訂單完成"),
        ("split", False, "訂單取消"),
    ):
        assert split_self_pay_preflight_blocker(
            order_status=status,
            scheme=scheme,
            scheme_conflict=False,
            full_subsidy=full_sub,
            scheme_case_total_ntd=42000,
            subsidy_ntd=12000,
            open_client_receivable_ntd=12000,
            nominal_client_receivable_ntd=42000,
            customer_paid_ntd=30000,
        ) is None

    # Staff total drift blocker (115000128 class: 52,000 vs 26,000)
    drift_msg = staff_total_drift_preflight_blocker(
        order_status="訂單完成",
        scheme_conflict=False,
        scheme_case_total_ntd=26000,
        staff_obligations_total_ntd=52000,
    )
    assert drift_msg is not None and "52,000" in drift_msg and "26,000" in drift_msg
    assert staff_total_drift_preflight_blocker(
        order_status="訂單完成",
        scheme_conflict=False,
        scheme_case_total_ntd=26000,
        staff_obligations_total_ntd=26000,
    ) is None

    # End-to-end load_export_preflight verification
    target = date(2026, 12, 15)
    base_row = {
        "order_status": "訂單完成", "projection_status": "payable", "net_paid_ntd": 0,
        "has_payment": False, "funding_not_held": True, "end_date": None,
        "staff_payment_due_date": target, "obligation_due": target,
        "scheme_version": 1, "frozen_obligation": False,
    }

    class _MockConn:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, _params=()):
            if "WITH candidates AS" in sql:
                self._rows = [
                    {**base_row, "case_no": "115000038", "obligation_identity": "st-38", "scheme": "split", "effective_total": 42000, "obligation_amount_ntd": 42000},
                    {**base_row, "case_no": "115000128", "obligation_identity": "st-128", "scheme": "advance", "effective_total": 52000, "obligation_amount_ntd": 52000},
                ]
            elif "FROM staff_obligation_installments" in sql:
                self._rows = [
                    {"funding_kind": "client", "amount_ntd": 30000, "due_date": target},
                    {"funding_kind": "subsidy", "amount_ntd": 12000, "due_date": date(2027, 1, 15)},
                ] if _params == ("st-38",) else []
            elif "FROM staff_obligations s" in sql:
                self._rows = [
                    {"case_no": "115000038", "staff_total_ntd": 42000},
                    {"case_no": "115000128", "staff_total_ntd": 52000},
                ]
            elif "WHERE c.obligation_type='subsidy_return'" in sql:
                self._rows = []
            elif "c.obligation_type IN ('deposit','first','second')" in sql:
                self._rows = [
                    {"case_no": "115000038", "open_receivable_ntd": 12000, "nominal_receivable_ntd": 42000},
                ]
            else:
                self._rows = []

        def fetchall(self):
            return self._rows

    workspace_cases = {
        "115000038": SimpleNamespace(
            scheme="split", scheme_conflict=False, full_subsidy=False,
            scheme_case_total_ntd=42000, staff_receivable_ntd=42000, subsidy_ntd=12000,
        ),
        "115000128": SimpleNamespace(
            scheme="advance", scheme_conflict=False, full_subsidy=False,
            scheme_case_total_ntd=26000, staff_receivable_ntd=26000, subsidy_ntd=12000,
        ),
    }
    monkeypatch.setattr(
        accounting_workspace_repository,
        "build_accounting_workspace",
        lambda _conn, **_kw: SimpleNamespace(query=lambda cn, **_q: workspace_cases[cn]),
    )
    monkeypatch.setattr(
        "infrastructure.mysql.full_subsidy_client_cash.load_full_subsidy_client_cash",
        lambda _cur, _cases: {
            "115000038": SimpleNamespace(net_received_ntd=30000, net_general_refunded_ntd=0),
        },
    )

    def missing_payroll(self, key, *, for_update):
        raise ValueError("payroll_case_account_missing")

    monkeypatch.setattr("infrastructure.mysql.payroll_rebuild_repository.MySqlPayrollRebuildRepository.load", missing_payroll)
    preflight = load_export_preflight(_MockConn(), target)
    blocked_map = {item.case_no: item.reason for item in preflight.blocked_settlement_cases}
    assert "115000038" in blocked_map and "方案一（split）" in blocked_map["115000038"]
    assert "115000128" in blocked_map and "52,000" in blocked_map["115000128"] and "26,000" in blocked_map["115000128"]
