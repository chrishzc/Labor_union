"""
File: test_line_mysql_repositories.py
Description: 驗證 LINE MySQL adapters 的交易、cleanup claim、owner 邊界與資料形狀契約。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import sqlite3

import pytest
from pymysql.err import IntegrityError

from domains.line.identities import (
    LineDeliveryTaskId,
    LineGroupId,
    LineConfigurationRevision,
    LineRichMenuPublicationId,
    LineUserId,
    LineWebhookEventId,
)
from domains.line.identity_binding import LineBindingSubjectType, LineIdentityClaim
from domains.line.canonical_payload import canonical_line_payload_json
from domains.line.delivery import LineRecipient, LineRecipientType
from domains.line.webhook import LineWebhookInboxSnapshot, LineWebhookProcessingStatus, build_line_webhook_event
from domains.line.identities import LineDestinationId, LineSourceIdentity, LineSourceType
from domains.line.rich_menu import LineRichMenuPublicationStatus
from infrastructure.mysql.line_delivery_task_repository import (
    MySqlLineDeliveryTaskRepository,
)
from infrastructure.mysql.line_identity_review_repository import (
    MySqlLineIdentityRepository,
)
from infrastructure.mysql.line_notification_repository import (
    MySqlLineNotificationRepository,
)
from infrastructure.mysql.line_configuration_publication_repository import (
    MySqlLineRichMenuPublicationRepository,
)
from infrastructure.mysql.line_media_order_group_repository import (
    MySqlLineOrderGroupBindingRepository,
)
from infrastructure.mysql.line_unit_of_work import LineMySqlUnitOfWork
from infrastructure.mysql.line_webhook_inbox_repository import (
    MySqlLineWebhookInboxRepository,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
)
from subsystems.line.delivery_contracts import ClaimLineDeliveryTasksQuery
from subsystems.line.delivery_admin_contracts import LineDeliveryAdminQuery
from subsystems.line.webhook_contracts import ClaimLineWebhookEventsQuery, CompleteLineWebhookEventCommand
from subsystems.line.order_group_contracts import (
    BindLineOrderGroupCommand,
    GroupBindingReplyStage,
    LineOrderGroupCommandOutcome,
    group_binding_reply_key,
)
from subsystems.line.rich_menu_contracts import (
    ClaimLineRichMenuPublicationsQuery,
    LineRichMenuPublicationQuery,
    QueueLineRichMenuPublicationCommand,
)
from subsystems.line.ports import (
    LineRichMenuCleanupWorkItem,
    LineRichMenuPublicationStep,
    LineRichMenuStepAttemptEvent,
    LineRichMenuStepAttemptOutcome,
)

NOW = datetime(2026, 8, 8, tzinfo=timezone.utc)


class ScriptedCursor:
    def __init__(self, *, one_rows=(), all_rows=()) -> None:
        self.one_rows = list(one_rows)
        self.all_rows = list(all_rows)
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.rowcount = 1
        self.lastrowid = 1

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql, parameters=()):
        normalized = tuple(parameters)
        assert sql.count("%s") == len(normalized)
        self.executed.append((sql, normalized))

    def fetchone(self):
        return self.one_rows.pop(0) if self.one_rows else None

    def fetchall(self):
        return self.all_rows.pop(0) if self.all_rows else ()


class FakeConnection:
    def __init__(self, cursor: ScriptedCursor) -> None:
        self.cursor_instance = cursor

    def cursor(self):
        return self.cursor_instance


class TransactionConnection(FakeConnection):
    def __init__(self) -> None:
        super().__init__(ScriptedCursor())
        self.actions: list[str] = []

    def begin(self):
        self.actions.append("begin")

    def commit(self):
        self.actions.append("commit")

    def rollback(self):
        self.actions.append("rollback")


def test_order_group_numbered_queries_use_count_limit_and_offset() -> None:
    cursor = ScriptedCursor(
        one_rows=({"total": 26}, {"total": 11}),
        all_rows=(
            ({
                "case_no": "CASE-26",
                "group_id": None,
                "binding_status": "active",
                "aggregate_version": 3,
            },),
            ({
                "event_id": 11,
                "case_no": "CASE-26",
                "event_type": "group_activated",
                "actor_id": "admin:7",
                "occurred_at_utc": NOW,
                "invitation_fingerprint": None,
            },),
        ),
    )
    repository = MySqlLineOrderGroupBindingRepository(FakeConnection(cursor))

    groups = repository.list_numbered(status="active", page=2, page_size=25)
    events = repository.events_numbered("CASE-26", page=2, page_size=10)

    assert (groups.page, groups.page_size, groups.total, groups.total_pages) == (2, 25, 26, 2)
    assert groups.items[0].case_no == "CASE-26"
    assert (events.page, events.page_size, events.total, events.total_pages) == (2, 10, 11, 2)
    assert events.items[0].event_id == 11
    assert "LIMIT %s OFFSET %s" in cursor.executed[1][0]
    assert cursor.executed[1][1] == ("active", 25, 25)
    assert cursor.executed[3][1] == ("CASE-26", "CASE-26", 10, 10)


class DuplicateAttemptCursor(ScriptedCursor):
    def execute(self, sql, parameters=()):
        if sql.startswith("INSERT INTO line_rich_menu_publication_step_attempt_events"):
            raise IntegrityError(1062, "duplicate attempt event")
        return super().execute(sql, parameters)


class LostClaimCursor(ScriptedCursor):
    def execute(self, sql, parameters=()):
        super().execute(sql, parameters)
        if sql.startswith("UPDATE line_rich_menu_publication_tasks"):
            self.rowcount = 0


def _webhook_row(status: str, version: int) -> dict[str, object]:
    return {
        "event_identity": "event-1",
        "destination_id": "destination-1",
        "event_type": "message",
        "source_type": "user",
        "source_identity": "U-user",
        "source_user_id": "U-user",
        "occurred_at_utc": NOW.replace(tzinfo=None),
        "payload_fingerprint": "a" * 64,
        "payload_snapshot": {"type": "message"},
        "identity_source": "provider",
        "is_redelivery": 0,
        "processing_status": status,
        "aggregate_version": version,
    }


def test_webhook_transition_binds_every_sql_parameter() -> None:
    cursor = ScriptedCursor(
        one_rows=(
            _webhook_row("pending", 0),
            _webhook_row("processing", 1),
        )
    )
    repository = MySqlLineWebhookInboxRepository(FakeConnection(cursor))

    snapshot = repository.transition(
        LineWebhookEventId("event-1"),
        ExpectedVersion(0),
        LineWebhookProcessingStatus.PROCESSING,
    )

    assert snapshot.status is LineWebhookProcessingStatus.PROCESSING
    update_parameters = cursor.executed[1][1]
    assert update_parameters[:2] == ("processing", "processing")


def test_delivery_claim_cancels_retired_follow_schedule_before_claiming() -> None:
    cursor = ScriptedCursor(all_rows=((),))
    repository = MySqlLineDeliveryTaskRepository(FakeConnection(cursor))

    claimed = repository.claim(ClaimLineDeliveryTasksQuery("worker-1", NOW, 10))

    assert claimed == ()
    retirement_sql, retirement_parameters = cursor.executed[0]
    assert "source_aggregate_type='line_follow_schedule'" in retirement_sql
    assert "processing_status='cancelled'" in retirement_sql
    assert retirement_parameters == ()
    claim_sql, parameters = cursor.executed[1]
    assert "payload_snapshot" not in claim_sql
    assert claim_sql.endswith("FOR UPDATE SKIP LOCKED")
    assert parameters[0] == parameters[1] == parameters[2]
    assert parameters[3] == 10


def test_delivery_reply_opportunity_reads_one_time_token_from_source_webhook() -> None:
    cursor = ScriptedCursor(
        one_rows=(
            {
                "payload_snapshot": (
                    '{"mode":"active","replyToken":"reply-token-1",'
                    '"type":"message","source":{"type":"user","userId":"U-user"}}'
                ),
                "received_at_utc": NOW.replace(tzinfo=None),
            },
        )
    )
    repository = MySqlLineDeliveryTaskRepository(FakeConnection(cursor))

    opportunity = repository.reply_opportunity(
        CorrelationId("line-event:event-knowledge-1"), recipient=LineRecipient(LineRecipientType.USER, LineUserId("U-user")),
    )

    assert opportunity is not None
    assert opportunity.reply_token == "reply-token-1"
    assert opportunity.expires_at == NOW + timedelta(seconds=45)
    assert cursor.executed[0][1] == ("event-knowledge-1",)


def _delivery_admin_row(*, missing: str | None = None, extra: bool = False) -> dict[str, object]:
    row: dict[str, object] = {
        "id": 7,
        "recipient_type": "user",
        "recipient_identity": "U-secret",
        "message_kind": "text",
        "payload_snapshot": '{"text":"secret"}',
        "processing_status": "sent",
        "scheduled_at_utc": NOW.replace(tzinfo=None),
        "source_aggregate_type": "customer_service_ticket",
        "source_aggregate_identity": "CASE-secret",
        "completed_attempts": 1,
        "max_attempts": 3,
        "next_attempt_at_utc": None,
        "provider_message_id": "provider-secret",
        "error_code": None,
        "error_message": None,
        "sent_at_utc": NOW.replace(tzinfo=None),
        "failed_at_utc": None,
        "created_at_utc": NOW.replace(tzinfo=None),
        "updated_at_utc": NOW.replace(tzinfo=None),
    }
    if missing is not None:
        row.pop(missing)
    if extra:
        row["payload_fingerprint"] = "a" * 64
    return row


def test_delivery_admin_projection_selects_only_contract_columns() -> None:
    row = _delivery_admin_row()
    later_row = {**row, "id": 8}
    cursor = ScriptedCursor(one_rows=({"total": 2},), all_rows=((row, later_row),))
    page = MySqlLineDeliveryTaskRepository(FakeConnection(cursor)).list_admin(
        LineDeliveryAdminQuery(page=1, page_size=25)
    )

    assert [item.task_id.value for item in page.items] == [8, 7]
    admin_sql = cursor.executed[1][0]
    assert "JOIN (SELECT /*+ NO_MERGE(filtered_tasks) */ filtered_tasks.id FROM (SELECT id, scheduled_at_utc FROM line_delivery_tasks" in admin_sql
    for internal_column in (
        "payload_fingerprint",
        "idempotency_key",
        "correlation_id",
        "lease_owner",
        "lease_acquired_at_utc",
        "lease_expires_at_utc",
    ):
        assert internal_column not in admin_sql


@pytest.mark.parametrize(
    ("missing", "extra"),
    (("updated_at_utc", False), (None, True)),
)
def test_delivery_admin_projection_rejects_missing_or_extra_columns(
    missing: str | None,
    extra: bool,
) -> None:
    cursor = ScriptedCursor(
        one_rows=({"total": 1},),
        all_rows=((_delivery_admin_row(missing=missing, extra=extra),),),
    )

    with pytest.raises(ValueError, match="shape"):
        MySqlLineDeliveryTaskRepository(FakeConnection(cursor)).list_admin(
            LineDeliveryAdminQuery(page=1, page_size=25)
        )


def test_notification_and_delivery_repositories_cancel_only_their_owned_rows() -> None:
    notification_cursor = ScriptedCursor(all_rows=(({
        "intent_id": 9,
        "delivery_task_id": 19,
    },),))
    lineage = MySqlLineNotificationRepository(
        FakeConnection(notification_cursor)
    ).lock_and_cancel_rule_intents("rule-a", reason="notification_rule_delete")

    assert lineage.intent_ids == (9,)
    assert lineage.task_ids == (LineDeliveryTaskId(19),)
    assert all("line_delivery_tasks" not in sql for sql, _ in notification_cursor.executed)
    assert "FOR UPDATE" in notification_cursor.executed[0][0]

    delivery_cursor = ScriptedCursor(all_rows=(({
        "id": 19,
        "processing_status": "pending",
    },),))
    cancelled = MySqlLineDeliveryTaskRepository(
        FakeConnection(delivery_cursor)
    ).cancel_pending_for_notification_rule(
        lineage.task_ids,
        reason="notification_rule_delete",
    )

    assert cancelled == lineage.task_ids
    assert all("line_notification_intents" not in sql for sql, _ in delivery_cursor.executed)
    assert "FOR UPDATE" in delivery_cursor.executed[0][0]


def test_notification_cancellation_rejects_malformed_or_duplicate_lineage() -> None:
    malformed = ScriptedCursor(all_rows=(({
        "intent_id": 9,
        "delivery_task_id": 19,
        "unexpected": "drift",
    },),))
    with pytest.raises(RuntimeError, match="cancellation_lineage_invalid"):
        MySqlLineNotificationRepository(
            FakeConnection(malformed)
        ).lock_and_cancel_rule_intents("rule-a", reason="notification_rule_delete")

    duplicate_tasks = ScriptedCursor(all_rows=((
        {"intent_id": 9, "delivery_task_id": 19},
        {"intent_id": 10, "delivery_task_id": 19},
    ),))
    with pytest.raises(RuntimeError, match="cancellation_lineage_invalid"):
        MySqlLineNotificationRepository(
            FakeConnection(duplicate_tasks)
        ).lock_and_cancel_rule_intents("rule-a", reason="notification_rule_delete")

    delivery_drift = ScriptedCursor(all_rows=(({
        "id": "19",
        "processing_status": "pending",
        "unexpected": "drift",
    },),))
    with pytest.raises(RuntimeError, match="delivery_task_cancellation_conflict"):
        MySqlLineDeliveryTaskRepository(
            FakeConnection(delivery_drift)
        ).cancel_pending_for_notification_rule(
            (LineDeliveryTaskId(19),),
            reason="notification_rule_delete",
        )


def _rich_menu_attempt_row(
    *,
    correlation_id: str = "line-rich-menu:7",
    outcome: str = "success",
    provider_menu_id: str | None = "richmenu-7",
    error_code: str | None = None,
) -> dict[str, object]:
    return {
        "publication_id": 7,
        "step_name": "create",
        "attempt_number": 1,
        "request_fingerprint": "a" * 64,
        "idempotency_key": "line-rich-menu:7:create:attempt:1",
        "outcome": outcome,
        "provider_menu_id": provider_menu_id,
        "error_code": error_code,
        "attempted_at_utc": NOW.replace(tzinfo=None),
        "correlation_id": correlation_id,
    }


def _rich_menu_attempt_event() -> LineRichMenuStepAttemptEvent:
    return LineRichMenuStepAttemptEvent(
        LineRichMenuPublicationId(7),
        LineRichMenuPublicationStep.CREATE,
        1,
        PreviewFingerprint("a" * 64),
        IdempotencyKey("line-rich-menu:7:create:attempt:1"),
        LineRichMenuStepAttemptOutcome.SUCCESS,
        NOW,
        CorrelationId("line-rich-menu:7"),
        "richmenu-7",
        None,
    )


def test_rich_menu_attempt_events_round_trip_with_typed_shape_and_no_commit() -> None:
    event = _rich_menu_attempt_event()
    append_cursor = ScriptedCursor(one_rows=(_rich_menu_attempt_row(),))
    result = MySqlLineRichMenuPublicationRepository(
        FakeConnection(append_cursor)
    ).append_step_attempt_event(event)

    assert result == event
    assert append_cursor.executed[0][1] == (
        7,
        "create",
        1,
        "a" * 64,
        "line-rich-menu:7:create:attempt:1",
        "success",
        "richmenu-7",
        None,
        NOW.replace(tzinfo=None),
        "line-rich-menu:7",
    )
    assert all("commit" not in sql.lower() for sql, _ in append_cursor.executed)

    list_cursor = ScriptedCursor(all_rows=((_rich_menu_attempt_row(),),))
    events = MySqlLineRichMenuPublicationRepository(
        FakeConnection(list_cursor)
    ).list_step_attempt_events(LineRichMenuPublicationId(7))

    assert events == (event,)
    assert list_cursor.executed[0][1] == (7,)


def test_rich_menu_attempt_event_idempotent_replay_and_collision_fail_closed() -> None:
    event = _rich_menu_attempt_event()
    duplicate_cursor = DuplicateAttemptCursor(
        one_rows=(_rich_menu_attempt_row(), _rich_menu_attempt_row())
    )
    duplicate_result = MySqlLineRichMenuPublicationRepository(
        FakeConnection(duplicate_cursor)
    ).append_step_attempt_event(event)
    assert duplicate_result == event

    collision_rows = _rich_menu_attempt_row(correlation_id="line-rich-menu:other")
    collision_cursor = DuplicateAttemptCursor(
        one_rows=(_rich_menu_attempt_row(), collision_rows)
    )
    with pytest.raises(RuntimeError, match="line_rich_menu_step_attempt_collision"):
        MySqlLineRichMenuPublicationRepository(
            FakeConnection(collision_cursor)
        ).append_step_attempt_event(event)


def test_rich_menu_attempt_event_rejects_row_shape_drift_and_failed_payload_mismatch() -> None:
    malformed = _rich_menu_attempt_row()
    malformed["unexpected"] = "drift"
    with pytest.raises(ValueError, match="line_rich_menu_step_attempt_row_shape_invalid"):
        MySqlLineRichMenuPublicationRepository(
            FakeConnection(ScriptedCursor(all_rows=((malformed,),)))
        ).list_step_attempt_events(LineRichMenuPublicationId(7))

    with pytest.raises(ValueError, match="failed Rich Menu attempt"):
        LineRichMenuStepAttemptEvent(
            LineRichMenuPublicationId(7),
            LineRichMenuPublicationStep.CREATE,
            1,
            PreviewFingerprint("a" * 64),
            IdempotencyKey("line-rich-menu:7:create:attempt:2"),
            LineRichMenuStepAttemptOutcome.TIMEOUT,
            NOW,
            CorrelationId("line-rich-menu:7"),
            "richmenu-7",
            "timeout",
        )


def test_rich_menu_apply_locks_configuration_root_and_never_uses_legacy_preview_table() -> None:
    cursor = ScriptedCursor(
        one_rows=(
            {
                "definition_snapshot": (
                    '{"menus":[{"enabled":true,"id":"default_menu"}]}'
                )
            },
        )
    )
    command = QueueLineRichMenuPublicationCommand(
        menu_definition_id="default_menu",
        configuration_revision=LineConfigurationRevision(7),
        actor=ActorContext("17"),
        idempotency_key=IdempotencyKey("rich-menu-apply:stateless"),
        correlation_id=CorrelationId("rich-menu-apply:stateless-correlation"),
        preview_id=999,
        preview_config_revision="not-used-by-repository",
        preview_config_fingerprint="not-used-by-repository",
        previewed_by_admin_user_id=17,
    )

    result = MySqlLineRichMenuPublicationRepository(
        FakeConnection(cursor)
    ).queue(command)

    assert result.publication.configuration_revision == LineConfigurationRevision(7)
    statements = [sql for sql, _ in cursor.executed]
    assert "FOR UPDATE" in statements[0]
    assert all("line_rich_menu_publish_previews" not in sql for sql in statements)
    assert not any(sql.startswith("UPDATE line_rich_menu_publish_previews") for sql in statements)


def test_rich_menu_publication_list_page_uses_db_limit_offset_and_total_over_100_rows() -> None:
    rows = (
        {
            "id": 101,
            "menu_definition_id": "default_menu",
            "configuration_revision": 7,
            "publication_status": LineRichMenuPublicationStatus.QUEUED.value,
        },
        {
            "id": 100,
            "menu_definition_id": "default_menu",
            "configuration_revision": 7,
            "publication_status": LineRichMenuPublicationStatus.PUBLISHED.value,
        },
    )
    cursor = ScriptedCursor(one_rows=({"total": 101},), all_rows=(rows,))
    page = MySqlLineRichMenuPublicationRepository(
        FakeConnection(cursor)
    ).list_page(
        LineRichMenuPublicationQuery(
            menu_definition_id="default_menu",
            page_size=2,
        ),
        offset=100,
    )

    assert page.total == 101
    assert page.offset == 100
    assert page.page_size == 2
    assert tuple(item.publication_id.value for item in page.items) == (101, 100)
    assert cursor.executed[0][1] == ("default_menu",)
    assert cursor.executed[1][1] == ("default_menu", 2, 100)
    assert "menu_definition_id=%s" in cursor.executed[0][0]
    assert "menu_definition_id=%s" in cursor.executed[1][0]
    assert "LIMIT %s OFFSET %s" in cursor.executed[1][0]


def test_rich_menu_publication_exact_revision_query_has_no_history_limit() -> None:
    rows = (
        {
            "id": 12,
            "menu_definition_id": "customer_menu",
            "configuration_revision": 8,
            "publication_status": LineRichMenuPublicationStatus.PUBLISHED.value,
        },
        {
            "id": 11,
            "menu_definition_id": "staff_menu",
            "configuration_revision": 8,
            "publication_status": LineRichMenuPublicationStatus.PUBLISHING.value,
        },
    )
    cursor = ScriptedCursor(all_rows=(rows,))

    result = MySqlLineRichMenuPublicationRepository(
        FakeConnection(cursor)
    ).list_for_configuration_revision(LineConfigurationRevision(8))

    assert tuple(item.menu_definition_id for item in result) == (
        "customer_menu",
        "staff_menu",
    )
    sql, parameters = cursor.executed[0]
    assert parameters == (8,)
    assert "configuration_revision=%s" in sql
    assert "LIMIT" not in sql


def _rich_menu_cleanup_work_row() -> dict[str, object]:
    return {
        "id": 7,
        "menu_definition_id": "default_menu",
        "configuration_revision": 3,
        "publication_status": LineRichMenuPublicationStatus.PUBLISHED.value,
        "definition_snapshot": '{"id":"default_menu"}',
        "image_object_reference": "rich-menu/default.png",
        "provider_menu_id": "new-menu",
        "previous_provider_menu_id": "old-menu",
        "attempt_count": 1,
        "max_attempts": 3,
        "lease_owner": "worker-1",
        "lease_expires_at_utc": NOW.replace(tzinfo=None),
        "correlation_id": "line-rich-menu:7",
    }


def test_rich_menu_claim_returns_typed_cleanup_only_work_without_downgrading_published() -> None:
    row = _rich_menu_cleanup_work_row()
    cursor = ScriptedCursor(one_rows=(row,), all_rows=((row,),))
    repository = MySqlLineRichMenuPublicationRepository(FakeConnection(cursor))

    claimed = repository.claim(
        ClaimLineRichMenuPublicationsQuery("worker-1", NOW, 5)
    )

    assert len(claimed) == 1
    assert isinstance(claimed[0], LineRichMenuCleanupWorkItem)
    assert claimed[0].publication.status is LineRichMenuPublicationStatus.PUBLISHED
    assert claimed[0].published_provider_menu_id == "new-menu"
    assert claimed[0].previous_provider_menu_id == "old-menu"
    update_sql, update_parameters = cursor.executed[1]
    assert "publication_status='publishing'" not in update_sql
    assert update_parameters[-1] == 7
    claim_sql = cursor.executed[0][0]
    assert "publication_status='published'" in claim_sql
    assert "step_name='cleanup'" in claim_sql
    assert "NOT EXISTS" in claim_sql


def test_newest_canonical_publication_wins_over_imported_and_late_older_publications():
    from infrastructure.mysql.line_configuration_publication_repository import (
        CURRENT_CANONICAL_MENU_PUBLICATION_SQL,
        _MENU_PREVIOUS_PROVIDER_ID_SQL,
        _MENU_PUBLISHED_PROVIDER_ID_SQL,
    )

    with sqlite3.connect(":memory:") as connection:
        connection.executescript("""
            CREATE TABLE line_rich_menu_publications
                (id INTEGER, menu_config_id TEXT, status TEXT, is_current INTEGER, line_rich_menu_id TEXT);
            CREATE TABLE line_rich_menu_publication_tasks
                (id INTEGER, menu_definition_id TEXT, publication_status TEXT,
                operation TEXT, configuration_revision INTEGER, provider_menu_id TEXT);
            INSERT INTO line_rich_menu_publications VALUES (9, 'staff_menu', 'published', 1, 'legacy-current');
            INSERT INTO line_rich_menu_publication_tasks VALUES
                (20, 'staff_menu', 'published', 'publish', 0, 'legacy-import'),
                (24, 'staff_menu', 'published', 'publish', 5, 'canonical-current'),
                (25, 'staff_menu', 'published', 'publish', 4, 'late-older'),
                (26, 'staff_menu', 'published', 'delete', 6, 'deleted-menu');
        """)
        sql = _MENU_PUBLISHED_PROVIDER_ID_SQL.replace("%s", "?")
        params = ("staff_menu", "staff_menu")
        assert connection.execute(sql, params).fetchone() == ("canonical-current",)
        canonical_sql = CURRENT_CANONICAL_MENU_PUBLICATION_SQL.replace("%s", "?")
        assert connection.execute(canonical_sql, ("staff_menu",)).fetchone() == (24, "canonical-current")
        previous_sql = _MENU_PREVIOUS_PROVIDER_ID_SQL.replace("%s", "?")
        assert connection.execute(previous_sql, (*params, 25)).fetchone() == ("legacy-import",)
        connection.execute("DELETE FROM line_rich_menu_publication_tasks WHERE configuration_revision > 0")
        assert connection.execute(sql, params).fetchone() == ("legacy-import",)
        assert connection.execute(canonical_sql, ("staff_menu",)).fetchone() == (20, "legacy-import")
        connection.execute("DELETE FROM line_rich_menu_publication_tasks")
        assert connection.execute(sql, params).fetchone() == ("legacy-current",)


def test_rich_menu_cleanup_claim_fails_closed_when_lease_update_is_lost() -> None:
    row = _rich_menu_cleanup_work_row()
    cursor = LostClaimCursor(all_rows=((row,),))
    repository = MySqlLineRichMenuPublicationRepository(FakeConnection(cursor))

    with pytest.raises(RuntimeError, match="line_rich_menu_publication_claim_lost"):
        repository.claim(ClaimLineRichMenuPublicationsQuery("worker-1", NOW, 5))


def test_rich_menu_cleanup_claim_query_excludes_acknowledged_or_live_leased_rows() -> None:
    cursor = ScriptedCursor(all_rows=((),))
    repository = MySqlLineRichMenuPublicationRepository(FakeConnection(cursor))

    assert repository.claim(
        ClaimLineRichMenuPublicationsQuery("worker-1", NOW, 5)
    ) == ()

    claim_sql, parameters = cursor.executed[0]
    assert "lease_owner IS NULL" in claim_sql
    assert "lease_expires_at_utc<=%s" in claim_sql
    assert "NOT EXISTS" in claim_sql
    assert parameters.count(NOW.replace(tzinfo=None)) >= 4


def test_webhook_claim_recovers_exhausted_leases_and_binds_due_clocks() -> None:
    cursor = ScriptedCursor(all_rows=((),))
    repository = MySqlLineWebhookInboxRepository(FakeConnection(cursor))

    claimed = repository.claim(ClaimLineWebhookEventsQuery("worker-1", NOW, 10))

    assert claimed == ()
    exhausted_parameters = cursor.executed[0][1]
    due_parameters = cursor.executed[1][1]
    assert exhausted_parameters[0] == exhausted_parameters[1]
    assert due_parameters[0] == due_parameters[1] == due_parameters[2]
    assert due_parameters[3] == 10


def test_webhook_redelivery_ignores_new_token_but_rejects_changed_action(monkeypatch):
    source = LineSourceIdentity(LineSourceType.USER, "U-user", LineUserId("U-user"))
    payload = {"postback": {"data": "original-action"}, "replyToken": "synthetic-1"}

    def event(body):
        return build_line_webhook_event(
            provider_event_id="postback-1", destination_id=LineDestinationId("test-bot"), event_type="postback",
            source=source, occurred_at=NOW, canonical_payload=body,
        )

    original = event(payload)
    repository = MySqlLineWebhookInboxRepository(FakeConnection(ScriptedCursor()))
    stored = replace(original, payload_json=canonical_line_payload_json({**payload, "immediate_reply_sent": True}))
    monkeypatch.setattr(repository, "get", lambda event_id: LineWebhookInboxSnapshot(
        stored, LineWebhookProcessingStatus.PROCESSED, ExpectedVersion(2),
    ))
    redelivered = event({**payload, "replyToken": "synthetic-2", "deliveryContext": {"isRedelivery": True}})
    assert repository._existing_registration(redelivered).outcome.value == "existing"
    with pytest.raises(RuntimeError, match="line_webhook_idempotency_conflict"):
        repository._existing_registration(event({**payload, "postback": {"data": "changed-action"}}))


def test_webhook_payload_survives_expired_lease_and_retry_then_compacts_on_success(tmp_path):
    class InboxConnection:
        def __init__(self, path):
            self.database = sqlite3.connect(path, detect_types=sqlite3.PARSE_DECLTYPES)
            self.database.row_factory = sqlite3.Row

        def cursor(self):
            return self

        def __enter__(self):
            self.statement = self.database.cursor()
            return self

        def __exit__(self, *_args):
            self.statement.close()

        def execute(self, sql, params=()):
            sql = sql.replace(" FOR UPDATE SKIP LOCKED", "").replace(" FOR UPDATE", "")
            try:
                self.statement.execute(sql.replace("%s", "?"), params)
            except sqlite3.IntegrityError as error:
                raise IntegrityError(1062, "duplicate test event") from error

        def fetchone(self):
            row = self.statement.fetchone()
            return None if row is None else dict(row)

        def fetchall(self):
            return [dict(row) for row in self.statement.fetchall()]

        @property
        def rowcount(self):
            return self.statement.rowcount

        @property
        def lastrowid(self):
            return self.statement.lastrowid

    state_path = tmp_path / "line-inbox.sqlite3"
    first = InboxConnection(state_path)
    first.database.executescript("""
        CREATE TABLE line_inbox_events (
            id INTEGER PRIMARY KEY, event_identity TEXT UNIQUE, provider_event_id TEXT,
            destination_id TEXT, event_type TEXT, source_type TEXT, source_identity TEXT,
            source_user_id TEXT, occurred_at_utc TIMESTAMP, payload_fingerprint TEXT,
            payload_snapshot TEXT, identity_source TEXT, is_redelivery INTEGER,
            processing_status TEXT DEFAULT 'pending', aggregate_version INTEGER DEFAULT 0,
            attempt_count INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 5,
            lease_owner TEXT, lease_acquired_at_utc TIMESTAMP, lease_expires_at_utc TIMESTAMP,
            received_at_utc TIMESTAMP DEFAULT CURRENT_TIMESTAMP, next_attempt_at_utc TIMESTAMP,
            processed_at_utc TIMESTAMP, error_code TEXT, error_message TEXT
        );
    """)
    token = "synthetic-matching-reference"
    payload = {"replyToken": "synthetic-reply", "postback": {"data": f"matching:{token}:accepted"},
               "attachment": {"url": "https://example.test/private"}}

    def event(body):
        return build_line_webhook_event(
            provider_event_id="webhook-restart", destination_id=LineDestinationId("test-bot"), event_type="postback",
            source=LineSourceIdentity(LineSourceType.USER, "U-user", LineUserId("U-user")),
            occurred_at=NOW, canonical_payload=body,
        )

    raw = event(payload)
    repository = MySqlLineWebhookInboxRepository(first)
    assert repository.register(raw).outcome.value == "created"
    assert repository.claim(ClaimLineWebhookEventsQuery("stopped-worker", NOW, 1))
    first.database.commit()
    first.database.close()

    reopened = InboxConnection(state_path)
    try:
        repository = MySqlLineWebhookInboxRepository(reopened)
        resumed_at = NOW + timedelta(seconds=61)
        resumed, = repository.claim(ClaimLineWebhookEventsQuery("replacement-worker", resumed_at, 1))
        assert resumed.event.payload_json == raw.payload_json
        assert resumed.lease is not None and resumed.lease.owner == "replacement-worker"
        retry = repository.complete(CompleteLineWebhookEventCommand(
            resumed, resumed.lease, LineWebhookProcessingStatus.RETRYABLE_FAILED, resumed_at, retry_after_seconds=15,
        ))
        assert retry.event.payload_json == raw.payload_json
        assert repository.claim(ClaimLineWebhookEventsQuery("replacement-worker", resumed_at, 1)) == ()
        retry_at = resumed_at + timedelta(seconds=15)
        claimed, = repository.claim(ClaimLineWebhookEventsQuery("replacement-worker", retry_at, 1))
        assert claimed.lease is not None
        completed = repository.complete(CompleteLineWebhookEventCommand(
            claimed, claimed.lease, LineWebhookProcessingStatus.PROCESSED, retry_at,
        ))
        reopened.database.commit()
        assert completed.event.payload_fingerprint == raw.payload_fingerprint
        retained = json.loads(completed.event.payload_json)["_webhook_receipt"]
        assert set(retained) == {"redelivery_fingerprint", "matching_accepted_token_sha256"}
        assert retained["matching_accepted_token_sha256"] == sha256(token.encode()).hexdigest()
        assert repository.register(event({**payload, "replyToken": "new-reply"})).outcome.value == "existing"
        with pytest.raises(RuntimeError, match="line_webhook_idempotency_conflict"):
            repository.register(event({**payload, "attachment": {"url": "https://example.test/changed"}}))
        assert repository.claim(ClaimLineWebhookEventsQuery("replacement-worker", retry_at, 1)) == ()
    finally:
        reopened.database.close()


def test_webhook_group_binding_keeps_only_validated_next_step_input():
    row = {
        **_webhook_row("processing", 1),
        "source_type": "group", "source_identity": "C-group",
        "lease_owner": "webhook", "lease_acquired_at_utc": NOW,
        "lease_expires_at_utc": NOW + timedelta(seconds=60),
        "payload_snapshot": {"message": {"type": "text", "text": " CASE-1 "}, "replyToken": "synthetic"},
    }
    compact = {**row, "processing_status": "processed", "aggregate_version": 2,
               "payload_snapshot": {"_webhook_receipt": {"binding_case_no": "CASE-1"}},
               "binding_reply_stage": "url", "lease_owner": None}
    cursor = ScriptedCursor(one_rows=(row, row, {"1": 1}, compact, compact, compact))
    repository = MySqlLineWebhookInboxRepository(FakeConnection(cursor))
    snapshot = repository.get(LineWebhookEventId("event-1"))
    assert snapshot is not None and snapshot.lease is not None

    repository.complete(CompleteLineWebhookEventCommand(
        snapshot, snapshot.lease, LineWebhookProcessingStatus.PROCESSED, NOW,
    ))

    assert cursor.executed[2][1][0] == group_binding_reply_key(snapshot.event, GroupBindingReplyStage.URL)
    receipt = json.loads(cursor.executed[3][1][5])["_webhook_receipt"]
    assert set(receipt) == {"binding_case_no", "redelivery_fingerprint"}
    assert receipt["binding_case_no"] == "CASE-1"
    previous = repository.latest_group_binding_reply(snapshot.event)
    assert previous is not None and previous.case_no == "CASE-1"


def test_role_claim_inserts_when_successor_role_is_absent() -> None:
    cursor = ScriptedCursor(
        one_rows=(
            {"line_user_id": "U-staff"},
            {"admin_count": 0, "nonadmin_count": 0},
            None,
        )
    )
    repository = MySqlLineIdentityRepository(FakeConnection(cursor))

    result = repository.save_claim(
        LineIdentityClaim(
            LineUserId("U-staff"),
            LineBindingSubjectType.STAFF,
            "staff:8",
        ),
        ExpectedVersion(0),
    )

    statements = [sql for sql, _parameters in cursor.executed]
    assert result.version == ExpectedVersion(1)
    assert any(sql.startswith("INSERT INTO line_identity_role_bindings ") for sql in statements)
    assert not any(sql.startswith("UPDATE line_identity_role_bindings") for sql in statements)


def test_identity_repository_lists_only_bound_subject_audience() -> None:
    cursor = ScriptedCursor(
        all_rows=(
            (
                {
                    "line_user_id": "U-union",
                    "binding_status": "bound",
                    "subject_type": "admin",
                    "subject_reference": "7",
                    "aggregate_version": 1,
                },
            ),
        )
    )
    repository = MySqlLineIdentityRepository(FakeConnection(cursor))

    result = repository.list_bound_by_subject_type(LineBindingSubjectType.ADMIN)

    assert result[0].line_user_id == LineUserId("U-union")
    assert cursor.executed[0][1] == ("admin",)
    assert "binding_status='bound'" in cursor.executed[0][0]


def test_group_binding_idempotency_returns_before_current_state_validation() -> None:
    cursor = ScriptedCursor(
        one_rows=(
            {
                "case_no": "CASE-1",
                "before_group_id": None,
                "resulting_group_id": "C-group-1",
                "expected_version": 0,
                "binding_fingerprint": "placeholder",
            },
        )
    )
    command = BindLineOrderGroupCommand(
        "CASE-1",
        LineGroupId("C-group-1"),
        ExpectedVersion(0),
        ActorContext("admin:1"),
        IdempotencyKey("bind:CASE-1:C-group-1"),
        CorrelationId("correlation:CASE-1"),
    )
    from domains.line.order_group import (
        LineOrderGroupBindingSnapshot,
        LineOrderGroupBindingStatus,
        build_order_group_binding_candidate,
    )

    candidate = build_order_group_binding_candidate(
        LineOrderGroupBindingSnapshot(
            "CASE-1", None, LineOrderGroupBindingStatus.UNBOUND, ExpectedVersion(0)
        ),
        group_id=command.group_id,
        expected_version=command.expected_version,
        actor=command.actor,
    )
    cursor.one_rows[0]["binding_fingerprint"] = candidate.fingerprint.value

    result = MySqlLineOrderGroupBindingRepository(FakeConnection(cursor)).bind(command)

    assert result.outcome is LineOrderGroupCommandOutcome.EXISTING
    assert len(cursor.executed) == 1


def test_line_unit_of_work_owns_one_transaction_and_all_repositories() -> None:
    connection = TransactionConnection()

    with LineMySqlUnitOfWork(connection) as unit_of_work:
        assert unit_of_work.webhook_inbox is not None
        assert unit_of_work.delivery_tasks is not None
        assert unit_of_work.configurations is not None
        assert unit_of_work.rich_menu_publications is not None
        assert unit_of_work.media_metadata is not None
        assert unit_of_work.order_groups is not None
        unit_of_work.commit()

    assert connection.actions == ["begin", "commit"]
