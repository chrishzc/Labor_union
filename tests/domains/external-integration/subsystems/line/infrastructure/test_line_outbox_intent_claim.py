"""Infrastructure coverage for intent-scoped LINE outbox leases."""

from datetime import datetime, timedelta, timezone

import pytest

from infrastructure.mysql.line_receipt_outbox_audit import MySqlLineOutboxWriter
from domains.line.identities import LineUserId
from subsystems.line.outbox_contracts import (
    ClaimLineOutboxQuery,
    CompleteLineOutboxCommand,
    LineOutboxWorkItem,
)

NOW = datetime(2026, 8, 11, 4, tzinfo=timezone.utc)


class RecordingCursor:
    def __init__(self) -> None:
        self.calls = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement, parameters=None):
        self.calls.append((statement, parameters))

    def fetchall(self):
        return ()

    def fetchone(self):
        return {"next_due_at_utc": None}


class RecordingConnection:
    def __init__(self) -> None:
        self.cursor_instance = RecordingCursor()

    def cursor(self):
        return self.cursor_instance


def test_menu_provider_lock_releases_on_error(monkeypatch):
    connection = RecordingConnection()
    cursor = connection.cursor_instance
    monkeypatch.setattr(cursor, "fetchone", lambda: {"acquired": 1})
    monkeypatch.setattr(connection, "rollback", lambda: None, raising=False)
    repository = MySqlLineOutboxWriter(connection)
    with pytest.raises(ValueError, match="fixture failure"):
        with repository.menu_provider_lock(LineUserId("U-fixture")) as acquired:
            assert acquired
            raise ValueError("fixture failure")
    acquire, release = cursor.calls
    assert "GET_LOCK" in acquire[0] and "RELEASE_LOCK" in release[0]
    assert acquire[1] == release[1]
    assert len(acquire[1][0]) == 64


def test_latest_menu_intent_compares_request_id_with_outbox_column_collation(monkeypatch):
    connection = RecordingConnection()
    cursor = connection.cursor_instance
    monkeypatch.setattr(cursor, "fetchone", lambda: {"id": 9})
    assert MySqlLineOutboxWriter(connection).latest_menu_intent_id(LineUserId("U-fixture")) == 9
    sql, _ = cursor.calls[-1]
    assert "CAST(request.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci" in sql


def test_claim_and_due_query_are_scoped_to_requested_intent() -> None:
    connection = RecordingConnection()
    repository = MySqlLineOutboxWriter(connection)
    query = ClaimLineOutboxQuery(
        "worker-1", NOW, intent_type="line.rich_menu.bind"
    )

    assert repository.claim(query) == ()
    assert repository.next_due_at("line.rich_menu.bind") is None

    claim_parameters = connection.cursor_instance.calls[0][1]
    due_parameters = connection.cursor_instance.calls[-1][1]
    assert claim_parameters[0] == "line.rich_menu.bind"
    assert due_parameters == ("line.rich_menu.bind",)


def test_non_retryable_failure_moves_outbox_item_to_dead() -> None:
    connection = RecordingConnection()
    repository = MySqlLineOutboxWriter(connection)
    item = LineOutboxWorkItem(
        7, "line_identity", "U-1", "line.rich_menu.bind", "{}",
        0, 3, "worker-1", NOW,
    )

    repository.complete(
        CompleteLineOutboxCommand(
            item,
            NOW,
            "line_rich_menu_rejected",
            "rejected",
            retryable=False,
        )
    )

    completion_parameters = connection.cursor_instance.calls[0][1]
    assert completion_parameters[0] == "dead"
    assert completion_parameters[1] == 1


class MenuLeaseCursor(RecordingCursor):
    def __init__(self, attempts, created_at):
        super().__init__()
        self.row = {
            "id": 7, "aggregate_type": "line_identity", "aggregate_identity": "U-1",
            "intent_type": "line.rich_menu.bind", "payload_snapshot": "{}",
            "idempotency_identity": "test-menu-work", "attempt_count": attempts,
            "max_attempts": 5, "created_at_utc": created_at, "processing_status": "pending",
        }

    def execute(self, statement, parameters=None):
        super().execute(statement, parameters)
        self.statement = statement
        self.parameters = parameters
        if "attempt_count=attempt_count+1" in statement:
            self.row["attempt_count"] += 1
            self.row["processing_status"] = "processing"
        if "processing_status='dead'" in statement:
            self.row = None

    def fetchall(self):
        if "max_attempts=3" in self.statement:
            return ()
        if "SELECT id,created_at_utc" in self.statement:
            exhausted = self.row and (
                self.row["attempt_count"] >= self.row["max_attempts"]
                or self.row["created_at_utc"] <= self.parameters[-1]
            )
            return (self.row,) if exhausted else ()
        return (dict(self.row),) if self.row else ()


def test_expired_leases_consume_the_same_persisted_attempt_budget():
    connection = RecordingConnection()
    cursor = connection.cursor_instance = MenuLeaseCursor(0, NOW.replace(tzinfo=None))
    for index in range(5):
        # Each cycle constructs a new repository, with no completion from the previous process.
        repository = MySqlLineOutboxWriter(connection)
        now = NOW + timedelta(seconds=90 * index)
        item, = repository.claim(ClaimLineOutboxQuery("worker", now, 1, "line.rich_menu.bind"))
        assert item.attempt_count == index + 1
        assert item.deadline == NOW + timedelta(minutes=10)
        assert item.lease_expires_at == now + timedelta(seconds=90)
    repository = MySqlLineOutboxWriter(connection)
    query = ClaimLineOutboxQuery("worker", NOW + timedelta(seconds=450), 1, "line.rich_menu.bind")
    assert repository.claim(query) == ()
    assert cursor.calls[-2][1][0] == "rich_menu_binding_attempts_exhausted"
    assert repository.claim(query) == ()


def test_deadline_applies_before_reserving_an_attempt():
    connection = RecordingConnection()
    cursor = connection.cursor_instance = MenuLeaseCursor(0, NOW.replace(tzinfo=None) - timedelta(minutes=10))
    repository = MySqlLineOutboxWriter(connection)
    assert repository.claim(ClaimLineOutboxQuery("worker", NOW, 1, "line.rich_menu.bind")) == ()
    assert cursor.calls[-2][1][0] == "rich_menu_binding_deadline_exhausted"


def test_reserved_attempt_completion_uses_exact_lease_and_does_not_count_twice():
    connection = RecordingConnection()
    cursor = connection.cursor_instance
    item = LineOutboxWorkItem(
        7, "line_identity", "U-1", "line.rich_menu.bind", "{}",
        2, 5, "worker", NOW + timedelta(seconds=90), NOW + timedelta(minutes=10), True,
    )
    repository = MySqlLineOutboxWriter(connection)
    repository.complete(CompleteLineOutboxCommand(item, NOW, "line_http_429", "rate limited", 35))
    sql, params = cursor.calls[-1]
    assert params[:3] == ("pending", 2, NOW.replace(tzinfo=None) + timedelta(seconds=35))
    assert "lease_expires_at_utc=%s" in sql
    assert params[-1] == item.lease_expires_at.replace(tzinfo=None)
    cursor.rowcount = 0
    with pytest.raises(RuntimeError, match="line_outbox_lease_lost"):
        repository.complete(CompleteLineOutboxCommand(item, NOW))


def test_menu_append_supersedes_older_pending_intents_for_same_user() -> None:
    from shared_kernel.ports import OutboxIntent
    from subsystems.line.rich_menu_binding import LineRichMenuBindingWorker

    class AppendCursor(RecordingCursor):
        def __init__(self):
            super().__init__()
            self.lastrowid = 0

        def execute(self, statement, parameters=None):
            super().execute(statement, parameters)
            if statement.startswith("INSERT INTO line_domain_outbox"):
                self.lastrowid = 46

        def fetchone(self):
            return {"line_user_id": "U-216"}

    connection = RecordingConnection()
    cursor = connection.cursor_instance = AppendCursor()
    repository = MySqlLineOutboxWriter(connection)
    inserted_id = repository.append(
        OutboxIntent(
            "line_identity",
            "U-216",
            "line.rich_menu.bind",
            "{}",
            "rich-menu-bind:U-216:customer:2",
        )
    )
    assert inserted_id == 46
    supersede_sql, supersede_params = cursor.calls[-1]
    assert "rich_menu_binding_superseded" in supersede_sql
    assert supersede_params == ("U-216", "line.rich_menu.bind", 46)
    worker = LineRichMenuBindingWorker(lambda: None, None, "w1", lambda: NOW)
    assert worker._batch_size == 10


def test_stale_pending_menu_sync_is_flagged_and_resync_menu_unlocks_retry() -> None:
    from types import SimpleNamespace
    from domains.line.identity_binding import LineBindingSubjectType, LineIdentityBindingSnapshot, LineIdentityBindingStatus
    from infrastructure.mysql.line_identity_management_repository import _binding_view
    from shared_kernel.identities import ActorContext, ExpectedVersion, IdempotencyKey
    from subsystems.line.identity_management_application import LineIdentityManagementApplication
    from subsystems.line.identity_management_contracts import LineIdentityBindingActionCommand
    from subsystems.line.outbox_contracts import LineRichMenuSyncStatus

    fresh_row = {
        "line_user_id": "U-216",
        "binding_status": "bound",
        "aggregate_version": 2,
        "subject_type": "customer",
        "subject_reference": "289",
        "subject_name": "王小美",
        "updated_at_utc": NOW,
        "menu_status": "pending",
        "menu_error_code": None,
        "menu_created_at_utc": NOW - timedelta(minutes=2),
        "menu_verified": 0,
    }
    stale_row = {**fresh_row, "menu_created_at_utc": NOW - timedelta(minutes=3, seconds=1)}
    assert _binding_view(fresh_row, now_utc=NOW).rich_menu_sync_stale is False
    stale_view = _binding_view(stale_row, now_utc=NOW)
    assert stale_view.rich_menu_sync_status is LineRichMenuSyncStatus.PENDING
    assert stale_view.rich_menu_sync_stale is True

    appended_outbox = []
    appended_audit = []
    bound_snapshot = LineIdentityBindingSnapshot(
        LineUserId("U-216"),
        LineIdentityBindingStatus.BOUND,
        ExpectedVersion(2),
        LineBindingSubjectType.CUSTOMER,
        "289",
    )
    current_view = stale_view

    class _Uow:
        def __init__(self):
            self.outbox = SimpleNamespace(
                lock_menu_user=lambda _uid: None,
                menu_reset_pending=lambda _uid: False,
                append=lambda intent: appended_outbox.append(intent),
            )
            self.identity_management = SimpleNamespace(detail=lambda _uid, _st=None: current_view)
            self.receipts = SimpleNamespace(get=lambda _key: None, append=lambda *_a: None)
            self.identities = SimpleNamespace(list_by_user=lambda _uid: (bound_snapshot,))
            self.audit = SimpleNamespace(append=lambda event: appended_audit.append(event))

        def commit(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    app = LineIdentityManagementApplication(lambda: _Uow(), lambda: NOW)
    app.resync_menu(
        LineIdentityBindingActionCommand(
            LineUserId("U-216"),
            LineBindingSubjectType.CUSTOMER,
            ExpectedVersion(2),
            ActorContext("admin:1", ("line.identity.binding.manage",)),
            IdempotencyKey("retry-stale-46"),
        )
    )
    assert len(appended_outbox) == 1
    assert appended_outbox[0].intent_type == "line.rich_menu.bind"
    assert any(a.action == "line.identity.menu.resync_requested" for a in appended_audit)


def test_apply_replacement_manual_complete_retirement_and_sweep_trigger_wakeup(monkeypatch) -> None:
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.dependencies.admin_auth import (
        require_admin,
        require_line_identity_binding_manager,
        require_line_identity_binding_override,
    )
    from api.dependencies import registration_runtime
    from api.routes import line_identity_management, staff_retirement
    from subsystems.access.authentication_session import AdminPrincipal

    wakes: list[str] = []
    monkeypatch.setattr(line_identity_management, "publish_line_wakeup_best_effort", lambda: wakes.append("mgmt"))

    replacement_view = {
        "line_user_id": "U-216",
        "status": "bound",
        "version": 3,
        "subject_type": "customer",
        "subject_reference": "289",
        "subject_name": "王小美",
        "rich_menu_sync_status": "pending",
        "rich_menu_sync_stale": False,
    }
    revocation_view = {
        "request_id": 11,
        "line_user_id": "U-216",
        "subject_type": "customer",
        "subject_reference": "289",
        "status": "manual_completed",
        "pending_binding_version": 4,
        "publication_id": 1,
        "provider_menu_id": "richmenu-default",
        "requested_by_actor_id": "admin:1",
        "reason": "manual",
        "attempt_count": 1,
    }
    fake_mgmt = SimpleNamespace(
        replace_subject=lambda _cmd: SimpleNamespace(**replacement_view, questionnaire_backfill_warning=None),
        finalize=lambda *_a, **_k: revocation_view,
    )
    monkeypatch.setattr(line_identity_management, "_application", lambda: fake_mgmt)

    app = FastAPI()
    app.include_router(line_identity_management.router)
    app.include_router(staff_retirement.router)
    admin = AdminPrincipal(1, "admin", "Admin", "system_admin")
    app.dependency_overrides[require_admin] = lambda: admin
    app.dependency_overrides[require_line_identity_binding_manager] = lambda: admin
    app.dependency_overrides[require_line_identity_binding_override] = lambda: admin
    fake_retirement_app = SimpleNamespace(
        workflow=SimpleNamespace(
            apply=lambda _req: SimpleNamespace(
                staff_id=8,
                state=SimpleNamespace(value="retired"),
                version=2,
                preview_fingerprint=SimpleNamespace(value="f" * 64),
                idempotency_key=SimpleNamespace(value="idem-retire"),
            )
        )
    )
    from api.dependencies.staff_retirement import get_staff_retirement_application
    app.dependency_overrides[get_staff_retirement_application] = lambda: fake_retirement_app
    monkeypatch.setattr("api.dependencies.line_runtime.publish_line_wakeup_best_effort", lambda: wakes.append("retire"))

    with TestClient(app) as client:
        res_replace = client.post(
            "/api/v1/line/identity-bindings/U-216/replacement/apply",
            json={
                "expected_version": 2,
                "target_subject_reference": "289",
                "reason": "rebind to formal citizen",
                "idempotency_key": "idem-replace-46",
                "correlation_id": "corr-replace-46",
            },
        )
        assert res_replace.status_code == 200

        res_manual = client.post(
            "/api/v1/line/identity-bindings/revocations/11/manual-complete",
            json={"reason": "manual complete"},
        )
        assert res_manual.status_code == 200

        res_retire = client.post(
            "/api/v1/staff/8/retirement/apply",
            headers={"Idempotency-Key": "idem-retire", "X-Correlation-ID": "corr-retire"},
            json={
                "effective_at": "2026-12-16T08:00:00Z",
                "reason_code": "retired",
                "expected_version": 1,
                "preview_fingerprint": "f" * 64,
            },
        )
        assert res_retire.status_code == 200

    assert wakes == ["mgmt", "mgmt", "retire"]

    # Startup/periodic maintenance helper sees due pending row (like outbox id=46).
    monkeypatch.setattr(
        "infrastructure.mysql.mysql_adapter.get_connection",
        lambda: RecordingConnection(),
    )
    conn_cursor = RecordingCursor()
    monkeypatch.setattr(conn_cursor, "fetchone", lambda: {"1": 1})
    conn = RecordingConnection()
    conn.cursor_instance = conn_cursor
    conn.close = lambda: None
    monkeypatch.setattr("infrastructure.mysql.mysql_adapter.get_connection", lambda: conn)
    assert registration_runtime.has_due_menu_outbox_work() is True

@pytest.mark.parametrize("prior_status,expected", [
    ("pending", "rich_menu_binding_no_personal_menu_readback"),
    ("processing", None),
])
def test_claim_only_carries_completed_pending_retry_evidence(prior_status, expected):
    connection = RecordingConnection()
    cursor = connection.cursor_instance = MenuLeaseCursor(2, NOW.replace(tzinfo=None))
    cursor.row.update(processing_status=prior_status,
                      error_code="rich_menu_binding_no_personal_menu_readback")
    item, = MySqlLineOutboxWriter(connection).claim(
        ClaimLineOutboxQuery("worker", NOW, 1, "line.rich_menu.bind")
    )
    assert item.previous_error_code == expected
    assert item.attempt_count == 3
    # Claim metadata changes, but never erase the persisted previous error.
    assert cursor.row["error_code"] == "rich_menu_binding_no_personal_menu_readback"
    assert "processing_status" in next(sql for sql, _ in cursor.calls if "SKIP LOCKED" in sql and "payload_snapshot" in sql)
