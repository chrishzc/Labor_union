"""Real claim/lease/worker interleaving with a synthetic LINE provider."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import runpy

import pymysql
import pytest

from infrastructure.mysql.line_unit_of_work import LineMySqlUnitOfWork
from subsystems.line.outbox_contracts import ClaimLineOutboxQuery, RICH_MENU_BINDING_INTENT
from subsystems.line.rich_menu_binding import LineRichMenuBindingWorker
from subsystems.line.rich_menu_contracts import LineRichMenuProviderOutcome, LineRichMenuProviderOutcomeType


_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]
NO_PERSONAL_MENU = "rich_menu_binding_no_personal_menu_readback"


class SyntheticProvider:
    def __init__(self):
        self.posts = 0

    def link_to_user(self, provider_menu_id, line_user_id):
        self.posts += 1
        return LineRichMenuProviderOutcome(LineRichMenuProviderOutcomeType.SUCCESS, provider_menu_id)

    def get_user_rich_menu(self, line_user_id):
        return LineRichMenuProviderOutcome(
            LineRichMenuProviderOutcomeType.REJECTED, error_code="line_http_404", error_message="fixture",
        )


@pytest.mark.parametrize("crashed", [False, True])
def test_claim_reclaim_does_not_inherit_interrupted_404_streak(disposable_database, crashed):
    now = [datetime.now(timezone.utc)]
    user = f"U-streak-{crashed}"
    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO line_platform_users(line_user_id,friend_status,aggregate_version) VALUES (%s,'active',1)",
            (user,),
        )
        cursor.execute(
            "INSERT INTO line_identity_role_bindings(line_user_id,subject_type,binding_status,subject_reference,aggregate_version) "
            "VALUES (%s,'customer','bound',%s,4)", (user, user),
        )
        cursor.execute(
            "INSERT INTO line_domain_outbox(aggregate_type,aggregate_identity,intent_type,payload_snapshot,"
            "idempotency_identity,max_attempts,created_at_utc) VALUES ('line_identity',%s,%s,%s,%s,5,%s)",
            (user, RICH_MENU_BINDING_INTENT,
             json.dumps({"line_user_id": user, "menu_definition_id": "customer_menu", "provider_menu_id": "synthetic-menu"}),
             f"rich-menu-bind:{user}:4", now[0].replace(tzinfo=None)),
        )
        outbox_id = cursor.lastrowid
        connection.commit()

    @contextmanager
    def factory():
        with closing(pymysql.connect(**disposable_database)) as connection, LineMySqlUnitOfWork(connection) as uow:
            yield uow

    def read_row():
        with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT processing_status,error_code,attempt_count FROM line_domain_outbox WHERE id=%s", (outbox_id,))
            return cursor.fetchone()

    provider = SyntheticProvider()
    worker = LineRichMenuBindingWorker(factory, provider, "worker-streak", lambda: now[0], batch_size=1, readback_pause=lambda _: None)
    assert worker.run_once() == 1
    assert read_row() == {"processing_status": "pending", "error_code": NO_PERSONAL_MENU, "attempt_count": 1}
    now[0] += timedelta(seconds=30)
    if crashed:
        # Reservation commits but the worker dies before any provider call.
        with factory() as uow:
            item, = uow.outbox.claim(ClaimLineOutboxQuery("crash-worker", now[0], 1, RICH_MENU_BINDING_INTENT))
            assert item.previous_error_code == NO_PERSONAL_MENU
            uow.commit()
        assert read_row() == {"processing_status": "processing", "error_code": NO_PERSONAL_MENU, "attempt_count": 2}
        now[0] += timedelta(seconds=91)
        assert worker.run_once() == 1
        assert read_row() == {"processing_status": "pending", "error_code": NO_PERSONAL_MENU, "attempt_count": 3}
        now[0] += timedelta(seconds=100)

    assert worker.run_once() == 1
    assert read_row() == {
        "processing_status": "dead", "error_code": "rich_menu_binding_user_not_reachable",
        "attempt_count": 4 if crashed else 2,
    }
    assert provider.posts == (3 if crashed else 2)
