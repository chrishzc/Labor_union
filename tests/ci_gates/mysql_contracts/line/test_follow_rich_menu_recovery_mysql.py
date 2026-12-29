"""Run the actual follow handler and repositories against disposable MySQL."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import json
import runpy

import pymysql
import pytest

from domains.line.identities import LineUserId, LineWebhookEventId
from infrastructure.mysql.line_unit_of_work import LineMySqlUnitOfWork
from subsystems.line.outbox_contracts import RICH_MENU_BINDING_INTENT, RICH_MENU_BINDING_VERIFIED
from subsystems.line.webhook_identity_handlers import LineWebhookIdentityHandlers


_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]
NOW = datetime(2026, 10, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("prior,prior_intent,verified_offset,expected", [
    ("blocked", "dead", None, 1),
    ("blocked", "completed", -1, 1),
    ("blocked", "completed", 0, 0),
    ("blocked", "completed", 1, 0),
    ("active", "completed", -1, 0),
    ("unknown", "completed", -1, 0),
    ("blocked", "pending", None, 0),
])
def test_follow_menu_recovery_mysql(disposable_database, prior, prior_intent, verified_offset, expected):
    user = LineUserId(f"U-follow-{prior}-{prior_intent}-{verified_offset}")
    event_id = LineWebhookEventId(f"follow:{user.value}")
    with closing(pymysql.connect(**disposable_database)) as connection:
        uow = LineMySqlUnitOfWork(connection)
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO line_platform_users(line_user_id,friend_status,aggregate_version,last_event_at_utc) "
                "VALUES (%s,%s,3,%s)",
                (user.value, prior, (NOW-timedelta(days=1)).replace(tzinfo=None)),
            )
            cursor.execute(
                "INSERT INTO line_identity_role_bindings(line_user_id,subject_type,binding_status,subject_reference,aggregate_version) "
                "VALUES (%s,'customer','bound',%s,4)", (user.value, user.value),
            )
            completed = None if verified_offset is None else (NOW+timedelta(seconds=verified_offset)).replace(tzinfo=None)
            cursor.execute(
                "INSERT INTO line_domain_outbox(aggregate_type,aggregate_identity,intent_type,payload_snapshot,"
                "idempotency_identity,processing_status,completed_at_utc) VALUES ('line_identity',%s,%s,%s,%s,%s,%s)",
                (user.value, RICH_MENU_BINDING_INTENT,
                 json.dumps({"line_user_id": user.value, "menu_definition_id": "customer_menu"}),
                 f"rich-menu-bind:{user.value}:4", prior_intent, completed),
            )
            if completed is not None:
                old_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO line_domain_audit_events(action,actor_id,aggregate_type,aggregate_identity,occurred_at_utc) "
                    "VALUES (%s,'synthetic-worker','line_domain_outbox',%s,%s)",
                    (RICH_MENU_BINDING_VERIFIED, str(old_id), completed),
                )
        connection.commit()
        inbox = SimpleNamespace(event=SimpleNamespace(
            event_id=event_id, event_type="follow", occurred_at=NOW,
            source=SimpleNamespace(user_id=user),
        ))
        handler = LineWebhookIdentityHandlers(lambda: NOW, lambda *_: "https://example.test/identity")
        # Separate transactions model the replay boundary, no provider I/O.
        for _ in range(2):
            handler.handle_follow(inbox, uow)
            connection.commit()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT processing_status,payload_snapshot,idempotency_identity FROM line_domain_outbox "
                "WHERE aggregate_identity=%s AND idempotency_identity LIKE 'follow-resync:%%'",
                (user.value,),
            )
            rows = cursor.fetchall()
            assert len(rows) == expected
            if rows:
                assert rows[0]["processing_status"] == "pending"
                assert json.loads(rows[0]["payload_snapshot"])["binding_version"] == 4
            cursor.execute("SELECT friend_status FROM line_platform_users WHERE line_user_id=%s", (user.value,))
            assert cursor.fetchone()["friend_status"] == "active"


def test_follow_current_publication_ignores_old_mysql_read_snapshot(disposable_database):
    from infrastructure.mysql.line_configuration_publication_repository import MySqlLineRichMenuPublicationRepository

    menu = "synthetic-current-read-menu"
    def insert_publication(connection, revision, provider):
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO line_rich_menu_publication_tasks(menu_definition_id,configuration_revision,"
                "publication_status,definition_snapshot,provider_menu_id,idempotency_key,correlation_id,requested_by_actor_id) "
                "VALUES (%s,%s,'published','{}',%s,%s,%s,'synthetic-actor')",
                (menu, revision, provider, f"synthetic-{revision}", f"synthetic-{revision}"),
            )

    with closing(pymysql.connect(**disposable_database)) as publisher, closing(pymysql.connect(**disposable_database)) as follower:
        insert_publication(publisher, 1, "old-menu")
        publisher.commit()
        with follower.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        follower.begin()
        repo = MySqlLineRichMenuPublicationRepository(follower)
        assert repo.published_provider_menu_id(menu) == "old-menu"
        insert_publication(publisher, 2, "new-menu")
        publisher.commit()
        assert repo.published_provider_menu_id(menu) == "old-menu"
        assert repo.current_provider_menu_id_for_follow(menu) == "new-menu"
        follower.rollback()

        # Publisher holds uncommitted menu change and may be waiting for a user
        # lock. Follow must not wait in the reverse direction.
        with publisher.cursor() as cursor:
            cursor.execute(
                "UPDATE line_rich_menu_publication_tasks SET provider_menu_id='uncommitted' "
                "WHERE menu_definition_id=%s AND configuration_revision=2", (menu,),
            )
        follower.begin()
        assert repo.current_provider_menu_id_for_follow(menu) is None
        follower.rollback()
        publisher.rollback()
        assert repo.current_provider_menu_id_for_follow(menu) == "new-menu"
