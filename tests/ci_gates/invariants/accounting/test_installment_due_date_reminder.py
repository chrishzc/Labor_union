"""Due-date correction permits replacing only explicitly superseded, never-attempted reminders."""
from datetime import date
from pathlib import Path
import runpy

import pytest

from infrastructure.mysql.client_finance_due_date_writer import persist_client_due_date_changes
from subsystems.line.payment_reminder_notifications import INITIAL, FOLLOWUP

_support = runpy.run_path(str(Path(__file__).parents[1] / "orders/test_signing_date_reminder_baseline.py"))
runtime = _support["runtime"]
_CASE = _support["_CASE"]
_IDENTITY = _support["_IDENTITY"]
_tasks = _support["_tasks"]
_at = _support["_at"]
_private_card_text = _support["_private_card_text"]


def _seed_installment(rt, stage, *, original_sent=True):
    # Same real repository adapter and reminder worker as signing-baseline.
    # The historical synthetic original-send fact stands in for a provider
    # success (never calls LINE); first-stage opening ownership is unchanged.
    columns = {row[1] for row in rt.db.execute("PRAGMA table_info(client_obligations)")}
    if "source_obligation_identity" not in columns:
        rt.db.execute("ALTER TABLE client_obligations ADD COLUMN source_obligation_identity TEXT")
    rt.db.execute("UPDATE client_obligations SET obligation_type=? WHERE obligation_identity=?", (stage, _IDENTITY))
    rt.db.execute("UPDATE client_obligation_events SET obligation_type=? WHERE obligation_identity=?", (stage, _IDENTITY))
    column = "first_payment_due_date" if stage == "first" else "second_payment_due_date"
    rt.db.execute(f"UPDATE client_payment_terms SET {column}='2026-12-17'")
    if original_sent:
        rt.db.execute(
            "INSERT INTO line_delivery_tasks(source_aggregate_type,source_aggregate_identity,idempotency_key,"
            "recipient_type,recipient_identity,processing_status,completed_attempts,sent_at_utc)"
            "VALUES(?,?,?,'user',?,'sent',1,'2026-12-17 01:00:00')",
            (INITIAL, _IDENTITY, "synthetic-original:" + stage, f"U-{_CASE}"),
        )
    rt.db.commit()


def _change(rt, stage, day, key):
    with rt.conn.cursor() as cursor:
        result = persist_client_due_date_changes(
            cursor, _CASE, due_dates={stage: date(2026, 12, day)}, actor="synthetic", reason="日期調整",
            mutation_identity="manual-installment-due-date:" + key, target_obligation_identity=_IDENTITY,
        )
    rt.db.commit()
    return result


@pytest.mark.parametrize("stage", ["first", "second"])
def test_due_date_supersession_once_per_new_reference_and_no_unrelated_requeue(runtime, stage):
    rt = runtime
    _seed_installment(rt, stage)
    _at(rt, 18)
    assert rt.worker._queue(_IDENTITY) == 1
    old, = _tasks(rt, FOLLOWUP)
    _private_card_text(old, "2026-12-17")
    assert _change(rt, stage, 20, "change-1").cancelled_reminders == 1
    cancelled, = _tasks(rt, FOLLOWUP)
    assert cancelled["processing_status"] == "cancelled" and cancelled["error_code"] == "superseded_by_payment_due_date"
    _at(rt, 20)
    assert rt.worker._queue(_IDENTITY) == 0
    _at(rt, 21)
    assert rt.worker._queue(_IDENTITY) == 1 and rt.worker._queue(_IDENTITY) == 0
    stale, replacement = _tasks(rt, FOLLOWUP)
    assert stale["idempotency_key"] != replacement["idempotency_key"]
    _private_card_text(replacement, "2026-12-20")
    assert _change(rt, stage, 23, "change-2").cancelled_reminders == 1
    _at(rt, 24)
    assert rt.worker._queue(_IDENTITY) == 1 and rt.worker._queue(_IDENTITY) == 0
    first, second, third = _tasks(rt, FOLLOWUP)
    assert len({row["idempotency_key"] for row in (first, second, third)}) == 3
    _private_card_text(third, "2026-12-23")
    # An unrelated cancellation does not grant permission to requeue.
    rt.db.execute("UPDATE line_delivery_tasks SET processing_status='cancelled',error_code='other_cancellation' WHERE id=?", (third["id"],))
    rt.db.commit()
    assert _change(rt, stage, 25, "change-3").cancelled_reminders == 0
    _at(rt, 26)
    assert rt.worker._queue(_IDENTITY) == 0 and len(_tasks(rt, FOLLOWUP)) == 3
    assert _tasks(rt, INITIAL)[0]["processing_status"] == "sent"


@pytest.mark.parametrize("state,attempts,error", [
    ("sent", 1, None), ("retryable_failed", 1, None), ("processing", 0, None),
    ("cancelled", 1, "superseded_by_payment_due_date"), ("cancelled", 0, "other_cancellation"),
])
def test_unsafe_prior_followup_state_is_never_replaced(runtime, state, attempts, error):
    rt = runtime
    _seed_installment(rt, "first")
    _at(rt, 18)
    assert rt.worker._queue(_IDENTITY) == 1
    old, = _tasks(rt, FOLLOWUP)
    rt.db.execute("UPDATE line_delivery_tasks SET processing_status=?,completed_attempts=?,error_code=? WHERE id=?",
                  (state, attempts, error, old["id"]))
    rt.db.commit()
    assert _change(rt, "first", 20, "protected").cancelled_reminders == 0
    _at(rt, 21)
    assert rt.worker._queue(_IDENTITY) == 0
    assert len(_tasks(rt, FOLLOWUP)) == 1



def test_terms_only_drift_fix_does_not_cancel_current_followup(runtime):
    rt = runtime
    _seed_installment(rt, "first")
    _at(rt, 18)
    assert rt.worker._queue(_IDENTITY) == 1
    before = _tasks(rt, FOLLOWUP)
    prior_events = {table: rt.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ('client_obligation_events', 'client_payment_terms_events', 'client_finance_outbox')}
    rt.db.execute("UPDATE client_payment_terms SET first_payment_due_date='2026-12-16'")
    rt.db.commit()
    result = _change(rt, "first", 17, "terms-only")
    assert result.changed and result.resulting_account_version == 2 and result.cancelled_reminders == 0
    assert _tasks(rt, FOLLOWUP) == before
    assert rt.db.execute("SELECT COUNT(*) FROM client_obligation_events").fetchone()[0] == prior_events["client_obligation_events"]
    assert rt.db.execute("SELECT COUNT(*) FROM client_payment_terms_events").fetchone()[0] == prior_events["client_payment_terms_events"] + 1
    assert rt.db.execute("SELECT COUNT(*) FROM client_finance_outbox").fetchone()[0] == prior_events["client_finance_outbox"] + 1


def test_unattempted_second_initial_is_requeued_on_new_due_day(runtime):
    rt = runtime
    _seed_installment(rt, "second", original_sent=False)
    _at(rt, 17)
    assert rt.worker._queue(_IDENTITY) == 1
    old, = _tasks(rt, INITIAL)
    _private_card_text(old, "2026-12-17")
    assert _change(rt, "second", 20, "initial-replacement").cancelled_reminders == 1
    _at(rt, 19)
    assert rt.worker._queue(_IDENTITY) == 0
    _at(rt, 20)
    assert rt.worker._queue(_IDENTITY) == 1 and rt.worker._queue(_IDENTITY) == 0
    cancelled, replacement = _tasks(rt, INITIAL)
    assert cancelled["error_code"] == "superseded_by_payment_due_date"
    _private_card_text(replacement, "2026-12-20")
