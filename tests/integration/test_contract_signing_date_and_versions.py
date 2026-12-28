"""Integration and API contract tests for optional contract signing date, deposit sync, LINE anti-resend, and append-only signed archive versions."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api.dependencies.admin_auth import require_persisted_admin
from api.exception_handlers.typed_errors import CorrelationBoundaryMiddleware, install_typed_error_handlers
from api.routes import contract_external_signing as route
from domains.orders.contract_signing_date import (
    compute_deposit_due_date,
    evaluate_deposit_due_date_freeze,
)
from infrastructure.db.contract_external_signing_repository import MySqlContractExternalSigningRepository
from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
from infrastructure.mysql.contract_signing_date_repository import MySqlContractSigningDateRepository
from infrastructure.mysql.deposit_notification_repository import MySqlDepositNotificationRepository
from infrastructure.mysql.deposit_payment_query_repository import MySqlDepositPaymentQueryRepository
from infrastructure.mysql.line_delivery_task_repository import MySqlLineDeliveryTaskRepository
from infrastructure.mysql.line_receipt_outbox_audit import MySqlLineAuditRepository
from infrastructure.mysql.payment_reminder_notification_repository import MySqlPaymentReminderNotificationRepository
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from shared_kernel.clock import FixedBusinessClock
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.contract_signing.final_document_workflow import (
    FinalSignedContractWorkflow,
    SIGNED_ARCHIVE_SUPERSEDED,
)
from subsystems.contract_signing.full_contract_preview import (
    ContractPreviewScope,
    FullContractOwnerProjection,
    FullContractPreviewApplication,
)
from subsystems.contract_signing.signing_date_workflow import ContractSigningDateWorkflow
from subsystems.controlled_files.workflow import (
    ControlledFileApplyOutcome,
    ControlledFileApplyReceipt,
    ControlledFileCandidate,
    ControlledFileOwner,
    ControlledFilePreview,
    ControlledFilePurpose,
    ControlledFileReadback,
)
from subsystems.line.capabilities import LineCapability
from subsystems.line.delivery_worker import LineDeliveryWorker
from subsystems.line.deposit_notifications import DepositNotificationApplication, REMINDER
from subsystems.line.payment_reminder_notifications import INITIAL, PaymentReminderNotificationWorker


ACTOR = ActorContext("admin:1")
CORR = CorrelationId("corr-signing-date-1")
NOW = datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc)


class _Cursor:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._cursor = conn.cursor()
        self.rowcount = 0
        self.lastrowid = 0

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *_args) -> None:
        self._cursor.close()

    def execute(self, sql: str, params=()) -> None:
        # JSON_TABLE is MySQL-specific. The exact predicate over the same
        # marker snapshot is translated to SQLite's JSON row iterator.
        for alias in ("o", "d"):
            sql = sql.replace(
                root_obligation_is_open_sql(f"{alias}.case_no", f"{alias}.obligation_identity", include_legacy=True),
                f"""NOT EXISTS (SELECT 1 FROM finance_case_accounting_markers m
                WHERE m.case_no={alias}.case_no AND
                (JSON_EXTRACT(m.accounting_snapshot,'$.line_settlement_recorded') IS NULL OR EXISTS
                (SELECT 1 FROM json_each(m.accounting_snapshot,'$.amounts') j
                WHERE CAST(JSON_EXTRACT(j.value,'$.identity') AS TEXT) COLLATE BINARY =
                    CAST({alias}.obligation_identity AS TEXT) COLLATE BINARY
                AND COALESCE(CAST(JSON_EXTRACT(j.value,'$.root_settled_ntd') AS INTEGER),0)>0)))""",
            )
        sql = (
            sql.replace(" FOR UPDATE SKIP LOCKED", "")
            .replace(" FOR UPDATE", "")
            .replace("CAST(c.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci", "CAST(c.id AS TEXT)")
            .replace("%s", "?")
            .replace("%%", "%")
        )
        converted = tuple(
            v.isoformat(" ") if isinstance(v, datetime) else v.isoformat() if isinstance(v, date) else v
            for v in params
        )
        self._cursor.execute(sql, converted)
        self.rowcount = self._cursor.rowcount
        self.lastrowid = self._cursor.lastrowid

    def fetchone(self):
        row = self._cursor.fetchone()
        return None if row is None else self._convert(row)

    def fetchall(self):
        return [self._convert(row) for row in self._cursor.fetchall()]

    @staticmethod
    def _convert(row: sqlite3.Row) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in dict(row).items():
            if value is not None and isinstance(value, str):
                if key.endswith("_at_utc") or key == "created_at":
                    try:
                        result[key] = datetime.fromisoformat(value)
                        continue
                    except ValueError:
                        pass
                elif key in {"start_date", "end_date", "contract_signing_date", "deposit_due_date", "first_payment_due_date", "second_payment_due_date", "due_date", "before_due_date", "after_due_date", "return_date", "signing_date_snapshot", "assigned_start_date", "assigned_end_date", "service_date", "lock_date"}:
                    try:
                        result[key] = date.fromisoformat(value[:10])
                        continue
                    except ValueError:
                        pass
            result[key] = value
        return result


class _Connection:
    def __init__(self, raw: sqlite3.Connection) -> None:
        self.raw = raw

    def cursor(self) -> _Cursor:
        return _Cursor(self.raw)


class _Uow:
    def __init__(self, raw: sqlite3.Connection) -> None:
        self.raw = raw
        conn = _Connection(raw)
        self.deposit_payments = MySqlDepositPaymentQueryRepository(conn)
        self.deposit_notifications = MySqlDepositNotificationRepository(conn)
        self.payment_reminder_notifications = MySqlPaymentReminderNotificationRepository(conn)
        self.delivery_tasks = MySqlLineDeliveryTaskRepository(conn)
        self.audit = MySqlLineAuditRepository(conn)
        self.receipts = SimpleNamespace(get=lambda *_a, **_k: None, append=lambda *_a, **_k: None)
        self.committed = False

    def __enter__(self) -> "_Uow":
        self.committed = False
        return self

    def __exit__(self, *_args) -> None:
        if not self.committed:
            self.raw.rollback()

    def commit(self) -> None:
        self.raw.commit()
        self.committed = True


@pytest.fixture()
def sqlite_db() -> sqlite3.Connection:
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    raw.row_factory = sqlite3.Row
    raw.create_function("JSON_UNQUOTE", 1, lambda v: v)
    raw.create_function("JSON_EXTRACT", 2, lambda v, p: None if v is None else json.loads(v).get(p.replace("$.", "")))
    raw.create_function("JSON_CONTAINS_PATH", 3, lambda v, mode, p: (
        None if v is None else int(p.removeprefix("$.") in json.loads(v))
    ))
    raw.create_function("CONCAT", -1, lambda *vals: "".join(str(v) for v in vals))
    raw.create_function("SUBSTRING_INDEX", 3, lambda val, delim, count: delim.join(str(val).split(delim)[:count]))
    raw.executescript(
        """
        CREATE TABLE orders (
            case_no TEXT PRIMARY KEY,
            client_id INTEGER,
            status TEXT,
            start_date TEXT,
            end_date TEXT,
            actual_start_date TEXT,
            service_days INTEGER,
            contract_identity TEXT,
            contract_signing_date TEXT
        );
        CREATE TABLE clients (
            id INTEGER PRIMARY KEY,
            case_no TEXT,
            name TEXT,
            line_user_id TEXT,
            identity_status TEXT DEFAULT '一般市民'
        );
        CREATE TABLE client_finance_accounts (
            case_no TEXT PRIMARY KEY,
            aggregate_version INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE client_payment_terms_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT NOT NULL,
            policy_version TEXT NOT NULL,
            client_hourly_rate_ntd INTEGER NOT NULL,
            deposit_service_days INTEGER NOT NULL,
            deposit_due_date TEXT NOT NULL,
            first_payment_due_date TEXT NOT NULL,
            second_payment_due_date TEXT,
            expected_account_version INTEGER NOT NULL,
            source_event_identity TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE client_payment_terms (
            case_no TEXT PRIMARY KEY,
            policy_version TEXT NOT NULL,
            client_hourly_rate_ntd INTEGER NOT NULL,
            deposit_service_days INTEGER NOT NULL,
            deposit_due_date TEXT NOT NULL,
            first_payment_due_date TEXT NOT NULL,
            second_payment_due_date TEXT,
            current_event_id INTEGER NOT NULL
        );
        CREATE TABLE client_obligation_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            obligation_identity TEXT NOT NULL,
            case_no TEXT NOT NULL,
            obligation_type TEXT NOT NULL,
            direction TEXT NOT NULL,
            event_type TEXT NOT NULL,
            before_amount_ntd INTEGER NOT NULL,
            after_amount_ntd INTEGER NOT NULL,
            before_due_date TEXT,
            after_due_date TEXT,
            source_event_identity TEXT NOT NULL,
            source_obligation_identity TEXT,
            expected_account_version INTEGER NOT NULL,
            idempotency_key TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT NOT NULL
        );
        CREATE TABLE client_obligations (
            obligation_identity TEXT PRIMARY KEY,
            case_no TEXT NOT NULL,
            obligation_type TEXT NOT NULL,
            direction TEXT NOT NULL,
            amount_due_ntd INTEGER NOT NULL,
            due_date TEXT,
            status TEXT NOT NULL,
            current_event_id INTEGER NOT NULL,
            projection_version INTEGER NOT NULL,
            source_obligation_identity TEXT
        );
        CREATE TABLE client_finance_amount_controls (
            obligation_identity TEXT PRIMARY KEY, case_no TEXT, amount_mode TEXT,
            computed_ntd INTEGER, effective_ntd INTEGER
        );
        CREATE TABLE client_finance_noncash_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, case_no TEXT, target_identity TEXT,
            target_kind TEXT, action TEXT, amount_ntd INTEGER
        );
        CREATE TABLE client_deposit_settlement_projection (
            case_no TEXT PRIMARY KEY,
            deposit_obligation_identity TEXT,
            settlement_state TEXT,
            settlement_identity TEXT,
            contracted_amount_ntd INTEGER,
            allocated_net_amount_ntd INTEGER,
            latest_ledger_entry_id INTEGER
        );
        CREATE TABLE client_ledger_entries (
            id INTEGER PRIMARY KEY,
            case_no TEXT,
            entry_type TEXT,
            occurred_on TEXT
        );
        CREATE TABLE client_ledger_obligation_allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ledger_entry_id INTEGER,
            obligation_identity TEXT,
            amount_ntd INTEGER
        );
        CREATE TABLE caregiver_matching_plans (
            id INTEGER PRIMARY KEY,
            case_no TEXT,
            is_active INTEGER,
            status TEXT
        );
        CREATE TABLE caregiver_matching_plan_segments (
            id INTEGER PRIMARY KEY,
            plan_id INTEGER,
            staff_id INTEGER,
            segment_order INTEGER
        );
        CREATE TABLE order_lifecycle_state_events (
            id INTEGER PRIMARY KEY,
            case_no TEXT,
            trigger_event TEXT,
            before_status TEXT,
            after_status TEXT,
            business_date TEXT,
            facts_snapshot TEXT
        );
        CREATE TABLE order_contract_flow_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT,
            event_type TEXT,
            contract_identity TEXT
        );
        CREATE TABLE historical_order_adoption_receipts (
            case_no TEXT,
            outcome TEXT
        );
        CREATE TABLE scheduling_aggregates (
            case_no TEXT,
            effective_generation_id INTEGER
        );
        CREATE TABLE scheduling_generations (
            id INTEGER PRIMARY KEY,
            case_no TEXT,
            status TEXT,
            effective_marker INTEGER
        );
        CREATE TABLE case_staff_assignments (
            id INTEGER PRIMARY KEY,
            case_no TEXT,
            generation_id INTEGER,
            status TEXT
        );
        CREATE TABLE staff_schedule (
            case_no TEXT,
            assignment_id INTEGER,
            generation_id INTEGER,
            effective_marker INTEGER,
            is_work_day INTEGER
        );
        CREATE TABLE order_actual_start_apply_receipts (
            case_no TEXT,
            lifecycle_event_id INTEGER,
            scheduling_command_receipt_id INTEGER,
            actual_start_date TEXT
        );
        CREATE TABLE client_legacy_virtual_accounts (
            case_no TEXT,
            virtual_account TEXT
        );
        CREATE TABLE finance_case_accounting_markers(case_no TEXT,accounting_snapshot TEXT);
        CREATE TABLE client_finance_outbox (
            id INTEGER PRIMARY KEY,
            case_no TEXT,
            intent_type TEXT,
            intent_key TEXT,
            payload_snapshot TEXT
        );
        CREATE TABLE contract_signback_purge_operations (
            rematch_event_id INTEGER,
            case_no TEXT,
            archive_receipt_key TEXT,
            sealed_at_utc TEXT
        );
        CREATE TABLE contract_external_signing_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            external_signing_session_id TEXT,
            case_no TEXT,
            session_state TEXT
        );
        CREATE TABLE contract_signing_command_receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            command_kind TEXT NOT NULL,
            command_fingerprint TEXT NOT NULL,
            result_snapshot TEXT NOT NULL,
            correlation_id TEXT NOT NULL,
            created_at TEXT DEFAULT '2026-12-08 10:00:00'
        );
        CREATE TABLE contract_signed_archive_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_no TEXT NOT NULL,
            target_key TEXT NOT NULL,
            version_number INTEGER NOT NULL,
            file_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            return_date TEXT NOT NULL,
            signing_date_snapshot TEXT,
            note TEXT,
            uploaded_by TEXT NOT NULL,
            uploaded_at_utc TEXT NOT NULL,
            idempotency_key TEXT NOT NULL
        );
        CREATE TABLE line_identity_role_bindings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_type TEXT,
            subject_reference TEXT,
            line_user_id TEXT,
            binding_status TEXT
        );
        CREATE TABLE line_delivery_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipient_type TEXT,
            recipient_identity TEXT,
            message_kind TEXT,
            payload_snapshot TEXT,
            payload_fingerprint TEXT,
            scheduled_at_utc TEXT,
            source_aggregate_type TEXT,
            source_aggregate_identity TEXT,
            idempotency_key TEXT UNIQUE,
            correlation_id TEXT,
            processing_status TEXT NOT NULL DEFAULT 'pending',
            completed_attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            next_attempt_at_utc TEXT,
            lease_owner TEXT,
            lease_acquired_at_utc TEXT,
            lease_expires_at_utc TEXT,
            provider_message_id TEXT,
            error_code TEXT,
            error_message TEXT,
            sent_at_utc TEXT,
            failed_at_utc TEXT,
            created_at_utc TEXT,
            updated_at_utc TEXT
        );
        CREATE TABLE line_domain_audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT,
            actor_id TEXT,
            aggregate_type TEXT,
            aggregate_identity TEXT,
            recorded_at_utc TEXT
        );
        CREATE TABLE line_command_receipts (
            idempotency_key TEXT,
            command_family TEXT,
            payload_fingerprint TEXT,
            result_reference TEXT
        );
        """
    )
    return raw


def _seed_case(
    db: sqlite3.Connection,
    case_no: str,
    *,
    status: str = "訂單成立",
    planned_start: str = "2027-01-18",
    planned_end: str = "2027-02-05",
    signing_date: str | None = None,
    deposit_due_date: str = "2026-12-20",
    deposit_status: str = "open",
    deposit_amount: int = 12000,
    settled: bool = False,
) -> None:
    cur = db.execute(
        "INSERT INTO clients(case_no, name, line_user_id) VALUES (?, ?, ?)",
        (case_no, "陳音如", f"U-{case_no}"),
    )
    client_id = cur.lastrowid
    db.execute(
        "INSERT INTO orders(case_no, client_id, status, start_date, end_date, service_days, contract_identity, contract_signing_date) "
        "VALUES (?, ?, ?, ?, ?, 15, ?, ?)",
        (case_no, client_id, status, planned_start, planned_end, f"contract:{case_no}", signing_date),
    )
    db.execute(
        "INSERT INTO client_finance_accounts(case_no, aggregate_version) VALUES (?, 1)",
        (case_no,),
    )
    terms_event_id = db.execute(
        "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
        "deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,"
        "expected_account_version,source_event_identity,idempotency_key,actor,reason) "
        "VALUES (?,'v1',300,3,?,'2027-01-18','2027-02-05',0,'init',?,'system','init')",
        (case_no, deposit_due_date, f"terms:{case_no}"),
    ).lastrowid
    db.execute(
        "INSERT INTO client_payment_terms(case_no, policy_version, client_hourly_rate_ntd, deposit_service_days, "
        "deposit_due_date, first_payment_due_date, second_payment_due_date, current_event_id) "
        "VALUES (?, 'v1', 300, 3, ?, '2027-01-18', '2027-02-05', ?)",
        (case_no, deposit_due_date, terms_event_id),
    )
    ob_ev_cur = db.execute(
        "INSERT INTO client_obligation_events(obligation_identity, case_no, obligation_type, direction, "
        "event_type, before_amount_ntd, after_amount_ntd, before_due_date, after_due_date, source_event_identity, "
        "source_obligation_identity, expected_account_version, idempotency_key, actor, reason) "
        "VALUES (?, ?, 'deposit', 'receivable_from_client', 'established', 0, ?, NULL, ?, 'init', NULL, 0, ?, 'system', 'init')",
        (f"deposit:{case_no}", case_no, deposit_amount, deposit_due_date, f"init:{case_no}"),
    )
    ob_ev_id = ob_ev_cur.lastrowid
    db.execute(
        "INSERT INTO client_obligations(obligation_identity, case_no, obligation_type, direction, amount_due_ntd, due_date, status, current_event_id, projection_version) "
        "VALUES (?, ?, 'deposit', 'receivable_from_client', ?, ?, ?, ?, 1)",
        (f"deposit:{case_no}", case_no, 0 if settled else deposit_amount, deposit_due_date, deposit_status, ob_ev_id),
    )
    if settled:
        db.execute(
            "INSERT INTO client_deposit_settlement_projection VALUES (?, ?, 'settled', ?, ?, ?, 1)",
            (case_no, f"deposit:{case_no}", "f" * 64, deposit_amount, deposit_amount),
        )
    plan_cur = db.execute("INSERT INTO caregiver_matching_plans(case_no, is_active, status) VALUES (?, 1, 'accepted')", (case_no,))
    plan_id = plan_cur.lastrowid
    db.execute("INSERT INTO caregiver_matching_plan_segments(id, plan_id, staff_id, segment_order) VALUES (?, ?, 9, 1)", (40 + client_id, plan_id))
    db.execute(
        "INSERT INTO line_identity_role_bindings(subject_type, subject_reference, line_user_id, binding_status) "
        "VALUES ('customer', ?, ?, 'bound')",
        (str(client_id), f"U-{case_no}"),
    )
    db.execute(
        "INSERT INTO order_contract_flow_events(case_no, event_type, contract_identity) "
        "VALUES (?, 'contract_completed', ?)",
        (case_no, f"contract:{case_no}"),
    )
    db.commit()


# ---------------------------------------------------------------------------
# 1. Acceptance Criterion #1: Unset signing date never blocks & renders blank
# ---------------------------------------------------------------------------

def test_preview_never_autofills_today_when_contract_signing_date_unset() -> None:
    projection = FullContractOwnerProjection(
        case_no="A115-0328",
        scope=ContractPreviewScope.CLIENT,
        assignment_id=None,
        facts={
            "case_no": "A115-0328",
            "client_name": "陳音如",
            "contract_signed_date": None,
        },
        owner_fingerprints={"orders": "a" * 64},
    )
    app = FullContractPreviewApplication(
        SimpleNamespace(
            load_client_projection=lambda _case_no: projection,
            load_staff_projection=lambda _case_no, _aid: None,
            load_staff_projection_for_segment=lambda _case_no, _sid: None,
        ),
        clock=FixedBusinessClock(NOW),
    )

    result = app.preview_client("A115-0328")

    assert result.ready_to_print is True
    assert result.blockers == ()
    assert result.field_values["B7"] is None
    assert result.field_values["B185"] is None
    assert result.field_states["B7"] == "missing"
    assert result.field_states["B185"] == "missing"
    assert "contract_pdf_field_missing:B7" in result.warnings
    assert "contract_pdf_field_missing:B185" in result.warnings


def test_preview_uses_persisted_contract_signing_date_over_today() -> None:
    saved_date = date(2026, 11, 20)
    projection = FullContractOwnerProjection(
        case_no="A115-0329",
        scope=ContractPreviewScope.CLIENT,
        assignment_id=None,
        facts={
            "case_no": "A115-0329",
            "client_name": "陳音如",
            "contract_signed_date": saved_date,
        },
        owner_fingerprints={"orders": "a" * 64},
    )
    app = FullContractPreviewApplication(
        SimpleNamespace(
            load_client_projection=lambda _case_no: projection,
            load_staff_projection=lambda _case_no, _aid: None,
            load_staff_projection_for_segment=lambda _case_no, _sid: None,
        ),
        clock=FixedBusinessClock(NOW),
    )

    result = app.preview_client("A115-0329")

    assert result.ready_to_print is True
    assert result.field_values["B7"] == saved_date
    assert result.field_values["B185"] == saved_date
    assert result.field_states["B7"] == "present"
    assert result.field_states["B185"] == "present"


def test_contract_context_loads_contract_signing_date_column() -> None:
    row = {"case_no": "CASE-1", "contract_signing_date": date(2026, 12, 1)}

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, sql, params):
            assert params == ("CASE-1",)
            assert "o.contract_signing_date" in sql
        def fetchone(self): return dict(row)

    case = MySqlContractContextRepository(SimpleNamespace(cursor=Cursor)).load_case_facts("CASE-1")
    assert case["contract_signing_date"] == date(2026, 12, 1)


# ---------------------------------------------------------------------------
# 2. Acceptance Criterion #2 & #3: Deposit due date sync & freeze protection
# ---------------------------------------------------------------------------

def test_deposit_due_date_formula_and_cap_by_planned_start_date() -> None:
    assert compute_deposit_due_date(date(2026, 12, 15), date(2027, 1, 18)) == date(2026, 12, 17)
    assert compute_deposit_due_date(date(2026, 12, 17), date(2026, 12, 18)) == date(2026, 12, 18)


def test_saving_signing_date_syncs_deposit_due_date_and_caps_at_planned_start(sqlite_db: sqlite3.Connection) -> None:
    _seed_case(sqlite_db, "CASE-SYNC", planned_start="2026-12-18", deposit_due_date="2026-12-20")
    conn = _Connection(sqlite_db)
    wf = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(conn), lambda: _Uow(sqlite_db))

    # Case 1: signing_date + 2 (12/19) > planned_start (12/18) -> capped to 2026-12-18
    updated = wf.update(
        "CASE-SYNC",
        contract_signing_date=date(2026, 12, 17),
        sync_deposit_due_date=True,
        actor=ACTOR,
        correlation_id=CORR,
    )
    assert updated.deposit_due_date_updated is True
    assert updated.state.contract_signing_date == date(2026, 12, 17)
    assert updated.state.deposit_due_date == date(2026, 12, 18)
    terms_due = sqlite_db.execute("SELECT deposit_due_date FROM client_payment_terms WHERE case_no='CASE-SYNC'").fetchone()[0]
    ob_row = sqlite_db.execute("SELECT due_date, projection_version FROM client_obligations WHERE case_no='CASE-SYNC'").fetchone()
    assert terms_due == "2026-12-18"
    assert ob_row["due_date"] == "2026-12-18"
    assert ob_row["projection_version"] == 2


@pytest.mark.parametrize(
    ("case_no", "status", "settled", "alloc_amount", "expected_reason"),
    [
        ("CASE-FROZEN-SETTLED", "訂單成立", True, 0, "deposit_already_settled_or_allocated"),
        ("CASE-FROZEN-ALLOC", "訂單成立", False, 5000, "deposit_already_settled_or_allocated"),
        ("CASE-FROZEN-IN-SERVICE", "服務中", False, 0, "order_in_service_or_completed"),
        ("CASE-FROZEN-DONE", "訂單完成", False, 0, "order_in_service_or_completed"),
    ],
)
def test_deposit_due_date_stays_frozen_when_settled_allocated_or_started(
    sqlite_db: sqlite3.Connection,
    case_no: str,
    status: str,
    settled: bool,
    alloc_amount: int,
    expected_reason: str,
) -> None:
    _seed_case(
        sqlite_db,
        case_no,
        status=status,
        planned_start="2027-01-18",
        deposit_due_date="2026-12-10",
        deposit_status="settled" if settled else "open",
        settled=settled,
    )
    if alloc_amount > 0:
        sqlite_db.execute("INSERT INTO client_ledger_entries(id, case_no, entry_type, occurred_on) VALUES (?, ?, 'receipt', '2026-12-09')", (200 + len(case_no), case_no))
        sqlite_db.execute(
            "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id, obligation_identity, amount_ntd) VALUES (?, ?, ?)",
            (200 + len(case_no), f"deposit:{case_no}", alloc_amount),
        )
        sqlite_db.commit()

    wf = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(_Connection(sqlite_db)), lambda: _Uow(sqlite_db))
    result = wf.update(
        case_no,
        contract_signing_date=date(2026, 12, 16),
        sync_deposit_due_date=True,
        actor=ACTOR,
        correlation_id=CORR,
    )
    assert result.state.contract_signing_date == date(2026, 12, 16)
    assert result.state.deposit_due_date == date(2026, 12, 10)
    assert result.state.deposit_due_date_frozen is True
    assert result.state.deposit_freeze_reason == expected_reason
    assert result.deposit_due_date_updated is False
    terms_due = sqlite_db.execute("SELECT deposit_due_date FROM client_payment_terms WHERE case_no=?", (case_no,)).fetchone()[0]
    assert terms_due == "2026-12-10"


def _seed_precontract_signing_guard(db, *, signing_date=None, plan_kind="stale"):
    """The signing gate queries actual synthetic plan rows, not a mocked status."""
    db.executescript("""
        ALTER TABLE orders ADD COLUMN lifecycle_version INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE orders ADD COLUMN custom_rest_dates TEXT;
        ALTER TABLE clients ADD COLUMN service_type TEXT;
        ALTER TABLE caregiver_matching_plans ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE caregiver_matching_plans ADD COLUMN communication_version INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE caregiver_matching_plans ADD COLUMN start_date TEXT;
        ALTER TABLE caregiver_matching_plans ADD COLUMN end_date TEXT;
        ALTER TABLE caregiver_matching_plan_segments ADD COLUMN assigned_start_date TEXT;
        ALTER TABLE caregiver_matching_plan_segments ADD COLUMN assigned_end_date TEXT;
        CREATE TABLE staff (id INTEGER PRIMARY KEY);
        CREATE TABLE confirmed_service_date_versions (
            id INTEGER PRIMARY KEY, case_no TEXT NOT NULL, version INTEGER NOT NULL,
            is_current INTEGER, confirmed_at_utc TEXT NOT NULL
        );
        CREATE TABLE client_profile_admin_change_events (
            id INTEGER PRIMARY KEY, client_id INTEGER NOT NULL,
            expected_version INTEGER NOT NULL, resulting_version INTEGER NOT NULL,
            actor_id TEXT NOT NULL, reason TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE, correlation_id TEXT NOT NULL,
            before_values_json TEXT NOT NULL CHECK (json_valid(before_values_json)),
            after_values_json TEXT NOT NULL CHECK (json_valid(after_values_json)),
            created_at_utc TEXT NOT NULL, UNIQUE(client_id, resulting_version)
        );
        CREATE TABLE confirmed_service_date_days (
            confirmed_version_id INTEGER, ordinal INTEGER, service_date TEXT
        );
        CREATE TABLE precontract_service_commitments (id INTEGER PRIMARY KEY, case_no TEXT);
        CREATE TABLE contract_signing_events (id INTEGER PRIMARY KEY, case_no TEXT, event_type TEXT);
        CREATE TABLE caregiver_availability_locks (id INTEGER PRIMARY KEY, plan_id INTEGER, status TEXT, is_active INTEGER);
        CREATE TABLE caregiver_availability_lock_days (
            lock_id INTEGER, lock_date TEXT, active_marker INTEGER
        );
    """)
    case_no = "CASE-MATCH-GUARD"
    _seed_case(db, case_no, status="洽談中", planned_start="2027-01-18",
               planned_end="2027-02-01", signing_date=signing_date)
    db.execute("UPDATE clients SET name='Synthetic signing guard', service_type='連續服務'")
    db.execute("DELETE FROM order_contract_flow_events WHERE case_no=?", (case_no,))
    db.execute("INSERT INTO staff(id) VALUES (9)")
    end = "2027-02-01" if plan_kind == "aligned" else "2027-01-24"
    db.execute("UPDATE caregiver_matching_plans SET status='proposed',start_date='2027-01-18',end_date=?", (end,))
    db.execute("UPDATE caregiver_matching_plan_segments SET assigned_start_date='2027-01-18',assigned_end_date=?", (end,))
    if plan_kind == "no_plan":
        db.execute("DELETE FROM caregiver_matching_plan_segments")
        db.execute("DELETE FROM caregiver_matching_plans")
    elif plan_kind == "assigned":
        db.execute("INSERT INTO case_staff_assignments(id,case_no,status) VALUES(99,?,'active')", (case_no,))
    elif plan_kind == "started":
        db.execute("UPDATE orders SET status='服務中',actual_start_date='2027-01-18' WHERE case_no=?", (case_no,))
    db.execute(
        "INSERT INTO line_delivery_tasks(source_aggregate_type,source_aggregate_identity,idempotency_key,"
        "processing_status,completed_attempts) VALUES('client_deposit_reminder',?,"
        "'synthetic-guard-reminder','pending',0)", (case_no + ":old",),
    )
    db.commit()
    return case_no


def _build_signing_date_api(db):
    workflow = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(_Connection(db)), lambda: _Uow(db))
    app = FastAPI()
    install_typed_error_handlers(app)
    app.add_middleware(CorrelationBoundaryMiddleware)
    app.include_router(route.router)
    app.dependency_overrides[require_persisted_admin] = lambda: AdminPrincipal(
        id=1, username="synthetic", display_name="Synthetic", role="admin", is_root=True,
    )
    app.dependency_overrides[route._application] = lambda: SimpleNamespace(signing_dates=workflow)
    return TestClient(app)


def _signing_effects(db):
    return tuple(tuple(map(tuple, db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()))
                 for table in ("orders", "client_finance_accounts", "client_payment_terms",
                               "client_payment_terms_events", "client_obligations",
                               "client_obligation_events", "client_finance_outbox", "line_delivery_tasks"))


@pytest.mark.parametrize(
    "history,expected_reason",
    [
        ("reversed_to_zero", "deposit_payment_history_exists"),
        ("direct_projection_history", "deposit_payment_history_exists"),
        ("manual", "deposit_manual_override"),
        ("noncash", "deposit_noncash_disposition"),
    ],
)
def test_signing_api_preserves_frozen_deposit_history_and_versions(sqlite_db, history, expected_reason):
    case_no = "A114-0601"
    _seed_case(sqlite_db, case_no, deposit_due_date="2026-12-20")
    obligation_identity = f"deposit:{case_no}"
    if history == "reversed_to_zero":
        for ledger_id, kind in ((11, "receipt"), (12, "reversal")):
            sqlite_db.execute(
                "INSERT INTO client_ledger_entries(id,case_no,entry_type,occurred_on) VALUES(?,?,?,'2026-12-01')",
                (ledger_id, case_no, kind),
            )
            sqlite_db.execute(
                "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd) "
                "VALUES(?,?,12000)", (ledger_id, obligation_identity),
            )
    elif history == "direct_projection_history":
        sqlite_db.execute("INSERT INTO client_ledger_entries(id,case_no,entry_type,occurred_on) "
                          "VALUES(13,?,'reversal','2026-12-01')", (case_no,))
        sqlite_db.execute(
            "INSERT INTO client_deposit_settlement_projection VALUES (?,?,'unsettled',?,12000,0,13)",
            (case_no, obligation_identity, "f" * 64),
        )
    elif history == "manual":
        sqlite_db.execute(
            "INSERT INTO client_finance_amount_controls VALUES (?,?,'manual',12000,12000)",
            (obligation_identity, case_no),
        )
    else:
        sqlite_db.execute(
            "INSERT INTO client_finance_noncash_events(case_no,target_identity,target_kind,action,amount_ntd) "
            "VALUES(?,?,'obligation','loss',100)", (case_no, obligation_identity),
        )
    sqlite_db.commit()
    before = _signing_effects(sqlite_db)
    url = f"/api/v1/orders/{case_no}/contract-external-signing/signing-date"
    with _build_signing_date_api(sqlite_db) as api:
        state = api.get(url).json()["data"]
        assert state["deposit_due_date_frozen"] and state["deposit_freeze_reason"] == expected_reason
        assert not state["default_sync_deposit_due_date"]
        updated = api.put(url, json={
            "contract_signing_date": "2026-12-15", "sync_deposit_due_date": True,
        })
        assert updated.status_code == 200, updated.text
        result = updated.json()["data"]
        assert result["contract_signing_date"] == "2026-12-15"
        assert result["deposit_due_date"] == "2026-12-20"
        assert result["deposit_freeze_reason"] == expected_reason
        assert not result["deposit_due_date_updated"] and not result["cancelled_line_reminder_count"]
    assert _signing_effects(sqlite_db)[1:] == before[1:]


@pytest.mark.parametrize("deposit_exists", [True, False])
def test_signing_api_caps_to_first_payment_and_advances_root_once(sqlite_db, deposit_exists):
    case_no = "A114-0602"
    _seed_case(sqlite_db, case_no, planned_start="2027-01-18", deposit_due_date="2026-12-20")
    sqlite_db.execute("UPDATE client_payment_terms SET first_payment_due_date='2026-12-17'")
    sqlite_db.execute("UPDATE client_payment_terms_events SET first_payment_due_date='2026-12-17'")
    if not deposit_exists:
        sqlite_db.execute("DELETE FROM client_obligations")
        sqlite_db.execute("DELETE FROM client_obligation_events")
    sqlite_db.commit()
    url = f"/api/v1/orders/{case_no}/contract-external-signing/signing-date"
    with _build_signing_date_api(sqlite_db) as api:
        updated = api.put(url, json={"contract_signing_date": "2026-12-18", "sync_deposit_due_date": True})
        assert updated.status_code == 200, updated.text
        result = updated.json()["data"]
        assert result["first_payment_due_date"] == result["deposit_due_date"] == "2026-12-17"
        assert result["deposit_due_date_updated"]
        assert sqlite_db.execute("SELECT aggregate_version FROM client_finance_accounts").fetchone()[0] == 2
        assert tuple(sqlite_db.execute(
            "SELECT expected_account_version,deposit_due_date FROM client_payment_terms_events ORDER BY id DESC"
        ).fetchone()) == (1, "2026-12-17")
        if deposit_exists:
            assert tuple(sqlite_db.execute(
                "SELECT expected_account_version,before_amount_ntd,after_amount_ntd,after_due_date "
                "FROM client_obligation_events ORDER BY id DESC"
            ).fetchone()) == (1, 12000, 12000, "2026-12-17")
        outbox = tuple(sqlite_db.execute("SELECT intent_type,payload_snapshot FROM client_finance_outbox").fetchone())
        assert outbox[0] == "projection_refresh" and json.loads(outbox[1])["account_version"] == 2
        before = _signing_effects(sqlite_db)
        replay = api.put(url, json={"contract_signing_date": "2026-12-18", "sync_deposit_due_date": True})
        assert replay.status_code == 200 and not replay.json()["data"]["deposit_due_date_updated"]
        assert _signing_effects(sqlite_db) == before


def test_signing_api_terms_only_changes_version_even_without_obligation(sqlite_db):
    case_no = "A114-0604"
    _seed_case(sqlite_db, case_no, deposit_due_date="2026-12-20")
    sqlite_db.execute("DELETE FROM client_obligations")
    sqlite_db.execute("DELETE FROM client_obligation_events")
    sqlite_db.commit()
    url = f"/api/v1/orders/{case_no}/contract-external-signing/signing-date"
    with _build_signing_date_api(sqlite_db) as api:
        updated = api.put(url, json={"contract_signing_date": "2026-12-15", "sync_deposit_due_date": True})
        assert updated.status_code == 200, updated.text
        assert updated.json()["data"]["deposit_due_date"] == "2026-12-17"
        assert sqlite_db.execute("SELECT aggregate_version FROM client_finance_accounts").fetchone()[0] == 2
        assert sqlite_db.execute("SELECT COUNT(*) FROM client_finance_outbox").fetchone()[0] == 1


def test_signing_api_cas_conflict_rolls_back_order_terms_and_events(sqlite_db):
    case_no = "A114-0605"
    _seed_case(sqlite_db, case_no, deposit_due_date="2026-12-20")
    # Simulate SQL rejecting the CAS at the actual version update. A trigger
    # producing rowcount=0 tests the real UOW rollback, not a mocked repo.
    sqlite_db.execute("""CREATE TRIGGER deny_root_version BEFORE UPDATE ON client_finance_accounts
                       BEGIN SELECT RAISE(IGNORE); END""")
    sqlite_db.commit()
    before = _signing_effects(sqlite_db)
    with _build_signing_date_api(sqlite_db) as api:
        updated = api.put(f"/api/v1/orders/{case_no}/contract-external-signing/signing-date", json={
            "contract_signing_date": "2026-12-15", "sync_deposit_due_date": True,
        })
        assert updated.status_code == 409, updated.text
        assert updated.json()["detail"]["error"]["code"] == "client_due_date_version_conflict"
    assert _signing_effects(sqlite_db) == before


def test_signing_api_preserves_override_lineage_and_other_terms_event_expires_it(sqlite_db):
    case_no = "A114-0603"
    _seed_case(sqlite_db, case_no)
    sqlite_db.execute("UPDATE client_payment_terms_events SET source_event_identity='deposit-gate-override:fixture'")
    sqlite_db.commit()
    url = f"/api/v1/orders/{case_no}/contract-external-signing/signing-date"
    with _build_signing_date_api(sqlite_db) as api:
        result = api.put(url, json={"contract_signing_date": "2026-12-15", "sync_deposit_due_date": True})
        assert result.status_code == 200, result.text
    from infrastructure.mysql.client_deposit_skip_repository import MySqlClientDepositSkipRepository
    from subsystems.client_finance.deposit_skip_workflow import DepositSkipSelection
    skip_reader = MySqlClientDepositSkipRepository(_Connection(sqlite_db))
    assert skip_reader.load(DepositSkipSelection(case_no), for_update=False).override_active
    from infrastructure.mysql.deposit_gate_override_sql import deposit_gate_override_active_sql, deposit_gate_override_at_sql
    statement = ("SELECT " + deposit_gate_override_active_sql("e") + ","
                 + deposit_gate_override_at_sql("e")
                 + " FROM client_payment_terms t JOIN client_payment_terms_events e ON e.id=t.current_event_id")
    first = sqlite_db.execute("SELECT created_at FROM client_payment_terms_events ORDER BY id LIMIT 1").fetchone()[0]
    assert tuple(sqlite_db.execute(statement).fetchone()) == (1, first)
    new_id = sqlite_db.execute(
        "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
        "deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,"
        "expected_account_version,source_event_identity,idempotency_key,actor,reason) "
        "SELECT case_no,policy_version,client_hourly_rate_ntd+10,deposit_service_days,deposit_due_date,"
        "first_payment_due_date,second_payment_due_date,2,'substantive-terms:revision','revision','fixture','repricing' "
        "FROM client_payment_terms"
    ).lastrowid
    sqlite_db.execute("UPDATE client_payment_terms SET current_event_id=?,client_hourly_rate_ntd=310", (new_id,))
    assert tuple(sqlite_db.execute(statement).fetchone()) == (0, None)
    assert not skip_reader.load(DepositSkipSelection(case_no), for_update=False).override_active


@pytest.mark.parametrize("existing_signing_date", [None, "2026-12-12"])
def test_signing_date_api_blocks_stale_or_manual_matching_plan_without_any_writes(
    sqlite_db, existing_signing_date,
):
    case_no = _seed_precontract_signing_guard(sqlite_db, signing_date=existing_signing_date)
    before = _signing_effects(sqlite_db)
    with _build_signing_date_api(sqlite_db) as api:
        result = api.put(f"/api/v1/orders/{case_no}/contract-external-signing/signing-date", json={
            "contract_signing_date": "2026-12-25", "sync_deposit_due_date": True,
        })
        assert result.status_code == 409, result.text
        error = result.json()["detail"]["error"]
        assert error["code"] == "contract_signing_matching_plan_stale"
        assert "請先對齊媒合方案" in error["message"]
    assert _signing_effects(sqlite_db) == before


def test_signing_date_api_rejects_audited_rest_mode_change_after_date_confirmation(sqlite_db):
    case_no = _seed_precontract_signing_guard(sqlite_db, plan_kind="aligned")
    # Original daily confirmation aligns with the plan. The profile change
    # is newer, so the retained dates must not silently permit signing.
    sqlite_db.execute(
        "INSERT INTO confirmed_service_date_versions(case_no,version,is_current,confirmed_at_utc) "
        "VALUES(?,1,1,'2026-12-20 01:00:00.000000')", (case_no,),
    )
    sqlite_db.executemany(
        "INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) VALUES(1,?,?)",
        [(i + 1, (date(2027, 1, 18) + timedelta(days=i)).isoformat()) for i in range(15)],
    )
    sqlite_db.execute("UPDATE clients SET service_type='週休2日' WHERE case_no=?", (case_no,))
    sqlite_db.execute(
        "INSERT INTO client_profile_admin_change_events(client_id,expected_version,resulting_version,"
        "actor_id,reason,idempotency_key,correlation_id,before_values_json,after_values_json,created_at_utc) "
        "SELECT id,0,1,'synthetic','rest mode edit','synthetic-profile-change','synthetic-correlation',"
        "?,?,'2026-12-20 02:00:00.000000' FROM clients WHERE case_no=?",
        (json.dumps({"service_type": "連續服務"}), json.dumps({"service_type": "週休2日"}), case_no),
    )
    sqlite_db.commit()
    before = _signing_effects(sqlite_db)
    with _build_signing_date_api(sqlite_db) as api:
        result = api.put(f"/api/v1/orders/{case_no}/contract-external-signing/signing-date", json={
            "contract_signing_date": "2026-12-25", "sync_deposit_due_date": True,
        })
        assert result.status_code == 409, result.text
        assert result.json()["detail"]["error"]["code"] == "contract_signing_matching_plan_stale"
    assert _signing_effects(sqlite_db) == before


def test_signing_date_api_can_clear_recorded_date_to_recover_stale_plan_without_deposit_sync(sqlite_db):
    case_no = _seed_precontract_signing_guard(sqlite_db, signing_date="2026-12-12")
    before = _signing_effects(sqlite_db)
    url = f"/api/v1/orders/{case_no}/contract-external-signing/signing-date"
    with _build_signing_date_api(sqlite_db) as api:
        result = api.put(url, json={"contract_signing_date": None, "sync_deposit_due_date": True})
        assert result.status_code == 200, result.text
        assert result.json()["data"]["contract_signing_date"] is None
        assert result.json()["data"]["deposit_due_date"] == "2026-12-20"
        assert result.json()["data"]["cancelled_line_reminder_count"] == 0
        assert api.get(url).json()["data"]["contract_signing_date"] is None
    after = _signing_effects(sqlite_db)
    assert after[1:] == before[1:]


@pytest.mark.parametrize("plan_kind", ["aligned", "no_plan", "assigned", "started"])
def test_signing_date_api_keeps_existing_success_paths_when_matching_guard_is_not_blocked(sqlite_db, plan_kind):
    case_no = _seed_precontract_signing_guard(sqlite_db, plan_kind=plan_kind)
    with _build_signing_date_api(sqlite_db) as api:
        result = api.put(f"/api/v1/orders/{case_no}/contract-external-signing/signing-date", json={
            "contract_signing_date": "2026-12-25", "sync_deposit_due_date": False,
        })
        assert result.status_code == 200, result.text
        assert result.json()["data"]["contract_signing_date"] == "2026-12-25"
        assert result.json()["data"]["deposit_due_date"] == "2026-12-20"


# ---------------------------------------------------------------------------
# 3. Acceptance Criterion #4: Cancel unsent LINE reminder & never auto-resend
# ---------------------------------------------------------------------------

def test_updating_signing_date_cancels_unsent_line_reminders_and_blocks_auto_resend_if_already_sent(
    sqlite_db: sqlite3.Connection,
) -> None:
    # Unsent task case
    _seed_case(sqlite_db, "CASE-LINE-UNSENT", deposit_due_date="2026-12-20")
    sqlite_db.execute(
        "INSERT INTO line_delivery_tasks(recipient_type, recipient_identity, message_kind, payload_snapshot, payload_fingerprint, "
        "scheduled_at_utc, source_aggregate_type, source_aggregate_identity, idempotency_key, correlation_id, processing_status, completed_attempts) "
        "VALUES ('user', 'U-customer-1', 'flex', '{\"type\":\"text\"}', ?, '2026-12-17 01:00:00', "
        "'client_deposit_reminder', 'CASE-LINE-UNSENT:oldhash', 'unsent-deposit-1', 'corr-1', 'pending', 0)",
        ("a" * 64,),
    )
    sqlite_db.commit()

    wf = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(_Connection(sqlite_db)), lambda: _Uow(sqlite_db))
    result = wf.update(
        "CASE-LINE-UNSENT",
        contract_signing_date=date(2026, 12, 15),
        sync_deposit_due_date=True,
        actor=ACTOR,
        correlation_id=CORR,
    )
    assert result.cancelled_line_reminder_count == 1
    tasks = sqlite_db.execute("SELECT processing_status, error_code FROM line_delivery_tasks").fetchall()
    assert len(tasks) == 1
    assert tasks[0]["processing_status"] == "cancelled"
    assert tasks[0]["error_code"] == "superseded_by_signing_date"

    # Already-sent task case: updating signing date must NOT cancel sent row and must NOT trigger auto resend
    _seed_case(sqlite_db, "CASE-LINE-SENT", deposit_due_date="2026-12-20")
    sqlite_db.execute(
        "INSERT INTO line_delivery_tasks(recipient_type, recipient_identity, message_kind, payload_snapshot, payload_fingerprint, "
        "scheduled_at_utc, source_aggregate_type, source_aggregate_identity, idempotency_key, correlation_id, processing_status, completed_attempts, sent_at_utc) "
        "VALUES ('user', 'U-customer-1', 'flex', '{\"type\":\"text\"}', ?, '2026-12-16 01:00:00', "
        "'client_deposit_reminder', 'CASE-LINE-SENT:oldhash', 'sent-deposit-1', 'corr-2', 'sent', 1, '2026-12-16 01:05:00')",
        ("b" * 64,),
    )
    sqlite_db.commit()

    sent_result = wf.update(
        "CASE-LINE-SENT",
        contract_signing_date=date(2026, 12, 16),
        sync_deposit_due_date=True,
        actor=ACTOR,
        correlation_id=CorrelationId("corr-signing-date-2"),
    )
    assert sent_result.state.deposit_line_reminder_sent is True
    assert sent_result.cancelled_line_reminder_count == 0
    sent_rows = sqlite_db.execute(
        "SELECT id, processing_status FROM line_delivery_tasks WHERE source_aggregate_identity LIKE 'CASE-LINE-SENT:%'"
    ).fetchall()
    assert len(sent_rows) == 1
    assert sent_rows[0]["processing_status"] == "sent"

    # Verify PaymentReminderNotificationRepository.original() detects the previously sent deposit reminder
    reminder_repo = MySqlPaymentReminderNotificationRepository(_Connection(sqlite_db))
    original = reminder_repo.original(
        SimpleNamespace(
            obligation_identity="deposit:CASE-LINE-SENT",
            payment_stage="deposit",
            case_no="CASE-LINE-SENT",
        )
    )
    assert original is not None
    assert original.status == "sent"

    # Also verify DepositNotificationRepository.followups preserves 'sent' delivery_status
    followups = MySqlDepositNotificationRepository(_Connection(sqlite_db)).followups(case_no="CASE-LINE-SENT")
    assert len(followups.items) == 1
    assert followups.items[0].delivery_status == "sent"


# ---------------------------------------------------------------------------
# 4. Acceptance Criterion #5, #6, #7: Historical non-backfill + append-only versions & downloads
# ---------------------------------------------------------------------------

def test_legacy_unbackfilled_and_append_only_multi_version_upload_and_download(sqlite_db: sqlite3.Connection) -> None:
    _seed_case(sqlite_db, "A114-0981", signing_date=None, deposit_due_date="2026-12-10")
    legacy_file_id = "cf_" + "1" * 32
    legacy_staff_file_id = "cf_" + "2" * 32
    sqlite_db.execute(
        "INSERT INTO contract_signing_command_receipts(case_no, idempotency_key, command_kind, command_fingerprint, result_snapshot, correlation_id) "
        "VALUES ('A114-0981', 'legacy-arc-key', 'archive_signed_contract', ?, ?, 'legacy-corr')",
        (
            "c" * 64,
            json.dumps({
                "files": [
                    {"target": "client", "filename": "legacy-client-v1.pdf", "file_id": legacy_file_id},
                    {"target": "staff:41", "filename": "legacy-staff-v1.pdf", "file_id": legacy_staff_file_id},
                ]
            }),
        ),
    )
    sqlite_db.commit()

    stored_blobs: dict[str, tuple[str, bytes]] = {
        legacy_file_id: ("legacy-client-v1.pdf", b"%PDF-1.4\nv1\n%%EOF"),
        legacy_staff_file_id: ("legacy-staff-v1.pdf", b"%PDF-1.4\nstaff-v1\n%%EOF"),
    }
    staged_blobs: dict[str, tuple[str, bytes]] = {}
    seq = [2]

    class _Controlled:
        def stage(self, cmd):
            sid = "cfs_" + str(seq[0]).zfill(32)
            seq[0] += 1
            staged_blobs[sid] = (cmd.filename, cmd.content)
            return SimpleNamespace(staging_id=sid, filename=cmd.filename, mime_type=cmd.mime_type, size_bytes=len(cmd.content), expires_at=NOW)

        def preview(self, intent):
            fname, content = staged_blobs[intent.staging_id]
            return ControlledFilePreview(
                candidate=ControlledFileCandidate(
                    intent.staging_id, 1, intent.owner, intent.purpose, intent.subject_reference,
                    intent.object_key, intent.logical_folder, fname, "application/pdf",
                    len(content), hashlib.sha256(content).hexdigest(), NOW + timedelta(days=1),
                ),
                preview_fingerprint=SimpleNamespace(value="d" * 64),
                expected_staging_version=SimpleNamespace(value=1),
                blockers=(),
            )

        def apply_borrowed(self, cmd):
            fname, content = staged_blobs[cmd.intent.staging_id]
            fid = "cf_" + hashlib.sha256(cmd.intent.object_key.encode()).hexdigest()[:32]
            stored_blobs[fid] = (fname, content)
            return SimpleNamespace(
                readback=ControlledFileReadback(
                    fid, ControlledFileOwner.CONTRACT_SIGNING, ControlledFilePurpose.FINAL_SIGNED_CONTRACT,
                    cmd.intent.subject_reference, fname, cmd.intent.logical_folder, 1,
                    hashlib.sha256(content).hexdigest(), "application/pdf", len(content), "applied", NOW,
                ),
                replayed=False,
            )

        def download(self, fid: str):
            fname, content = stored_blobs[fid]
            return SimpleNamespace(filename=fname, content=content)

    repo = MySqlContractExternalSigningRepository(_Connection(sqlite_db))
    wf = FinalSignedContractWorkflow(
        repo, _Controlled(), None, None, lambda: _Uow(sqlite_db), FixedBusinessClock(NOW), None,
        archive_orders=SimpleNamespace(record_archived_completion=lambda *_a, **_k: None),
    )
    signing_wf = ContractSigningDateWorkflow(MySqlContractSigningDateRepository(_Connection(sqlite_db)), lambda: _Uow(sqlite_db))

    # Historical case remains NULL (no backfill) and still works in status query
    state = signing_wf.query("A114-0981")
    assert state.contract_signing_date is None
    assert state.is_archived is True

    status0 = wf.signed_archive_status("A114-0981")
    assert len(status0["versions_by_target"]["client"]) == 1
    assert status0["versions_by_target"]["client"][0]["file_id"] == legacy_file_id
    assert len(status0["versions_by_target"]["staff:41"]) == 1

    # Archived case can still save signing date later without locking
    signing_wf.update(
        "A114-0981",
        contract_signing_date=date(2026, 12, 17),
        sync_deposit_due_date=False,
        actor=ACTOR,
        correlation_id=CORR,
    )

    # Append v2 for staff:41 and then v3
    v2_res = wf.append_signed_archive_version(
        "A114-0981",
        "staff:41",
        "staff-re-signed-v2.pdf",
        b"%PDF-1.4\nstaff-v2\n%%EOF",
        return_date=date(2026, 12, 17),
        note="服務前換人重簽",
        actor=ACTOR,
        idempotency_key=IdempotencyKey("append-v2"),
        correlation_id=CORR,
    )
    assert v2_res["version"]["version_number"] == 2
    assert v2_res["version"]["signing_date_snapshot"] == "2026-12-17"
    assert len(v2_res["versions"]) == 2
    v2_file_id = v2_res["version"]["file_id"]

    # Replay with same idempotency_key returns replayed=True without creating v3
    replay_res = wf.append_signed_archive_version(
        "A114-0981",
        "staff:41",
        "staff-re-signed-v2.pdf",
        b"%PDF-1.4\nstaff-v2\n%%EOF",
        return_date=date(2026, 12, 17),
        note="服務前換人重簽",
        actor=ACTOR,
        idempotency_key=IdempotencyKey("append-v2"),
        correlation_id=CORR,
    )
    assert replay_res["replayed"] is True
    assert len(replay_res["versions"]) == 2

    v3_res = wf.append_signed_archive_version(
        "A114-0981",
        "staff:41",
        "staff-corrected-v3.pdf",
        b"%PDF-1.4\nstaff-v3\n%%EOF",
        return_date=date(2026, 12, 18),
        note="補簽校正版",
        actor=ACTOR,
        idempotency_key=IdempotencyKey("append-v3"),
        correlation_id=CORR,
    )
    assert v3_res["version"]["version_number"] == 3
    assert [v["version_number"] for v in v3_res["versions"]] == [3, 2, 1]

    # Both v1 (legacy), v2, v3 are authorized and downloadable with distinct contents
    wf.require_signed_archive_download_authorized("A114-0981", legacy_staff_file_id)
    wf.require_signed_archive_download_authorized("A114-0981", v2_file_id)
    wf.require_signed_archive_download_authorized("A114-0981", v3_res["version"]["file_id"])
    assert stored_blobs[legacy_staff_file_id][1] != stored_blobs[v2_file_id][1]

    # Test API HTTP routes via TestClient
    app = FastAPI()
    install_typed_error_handlers(app)
    app.add_middleware(CorrelationBoundaryMiddleware)
    app.include_router(route.router)
    app.dependency_overrides[require_persisted_admin] = lambda: AdminPrincipal(
        id=1,
        username="admin1",
        display_name="Admin 1",
        role="admin",
        is_root=True,
    )
    fake_app = SimpleNamespace(final_documents=wf, signing_dates=signing_wf, controlled_files=_Controlled())
    app.dependency_overrides[route._application] = lambda: fake_app

    client = TestClient(app)
    get_res = client.get("/api/v1/orders/A114-0981/contract-external-signing/signing-date")
    assert get_res.status_code == 200
    assert get_res.json()["data"]["contract_signing_date"] == "2026-12-17"

    dl_v1 = client.get(f"/api/v1/orders/A114-0981/contract-external-signing/signed-archive/download/{legacy_staff_file_id}")
    dl_v2 = client.get(f"/api/v1/orders/A114-0981/contract-external-signing/signed-archive/download/{v2_file_id}")
    assert dl_v1.status_code == 200 and dl_v1.content == b"%PDF-1.4\nstaff-v1\n%%EOF"
    assert dl_v2.status_code == 200 and dl_v2.content == b"%PDF-1.4\nstaff-v2\n%%EOF"
