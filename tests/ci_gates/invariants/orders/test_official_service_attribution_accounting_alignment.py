"""Orders §3.2 / Scheduling §3.4: attribution writes one consistent date/volume projection."""

from datetime import date
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
import json
import sqlite3

import pytest

from infrastructure.mysql import official_service_date_correction_repository as repo
from infrastructure.mysql import government_period_difference_repository as government
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.government_subsidy.reconciliation_register_query import project_receivable_estimate


_CASE = "synthetic-attribution"


class _Connection:
    """Execute the actual Orders CAS and lifecycle event on disposable SQLite."""

    def __init__(self, before_dates, contract_days, *, root_closed, version=4):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE orders (
                case_no TEXT PRIMARY KEY, status TEXT, lifecycle_version INTEGER,
                actual_start_date TEXT, actual_end_date TEXT, service_days INTEGER
            );
            CREATE TABLE finance_case_accounting_markers(case_no TEXT PRIMARY KEY);
            CREATE TABLE order_lifecycle_state_events (
                case_no TEXT, trigger_event TEXT, before_status TEXT, after_status TEXT,
                actor TEXT, business_date TEXT, expected_version INTEGER,
                idempotency_key TEXT, facts_snapshot TEXT
            );
        """)
        self.db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?)", (
            _CASE, "訂單完成", version, before_dates[0].isoformat(),
            before_dates[-1].isoformat(), contract_days,
        ))
        if root_closed:
            self.db.execute("INSERT INTO finance_case_accounting_markers VALUES(?)", (_CASE,))
        self.db.commit()

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, parameters):
        self._cursor = self.db.execute(
            sql.replace(" FOR UPDATE", "").replace("%s", "?"),
            tuple(value.isoformat() if isinstance(value, date) else value for value in parameters),
        )

    def fetchone(self):
        result = self._cursor.fetchone()
        return dict(result) if result is not None else None

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def order(self):
        return dict(self.db.execute("SELECT * FROM orders").fetchone())


def _date(day):
    return date(2026, 10, day)


def _scenario(monkeypatch, *, before_dates, after_dates, contract_days,
              overrides=(), root_closed=False, client_version=1, stale=False):
    connection = _Connection(before_dates, contract_days, root_closed=root_closed, version=5 if stale else 4)
    assignment = SimpleNamespace(candidate_key="new", assignment_id=1, service_dates=after_dates,
                                 service_hours_overrides=overrides)
    command = SimpleNamespace(
        candidate=SimpleNamespace(case_no=_CASE, assignments=(assignment,)),
        idempotency_key=IdempotencyKey("synthetic-attribution"),
        actor=ActorContext("synthetic"), reason="synthetic correction",
        correlation_id=CorrelationId("synthetic-attribution"),
    )
    facts = SimpleNamespace(
        case_no=_CASE, order_version=4, order_status="訂單完成",
        service_days=contract_days, actual_end_date=before_dates[-1],
        generation_id=1, client_finance_version=client_version,
        assignments=(SimpleNamespace(assignment_id=1, service_dates=before_dates),),
    )
    preview = SimpleNamespace(facts=facts, payroll=SimpleNamespace(special_pay_events=()),
                              manual_amounts=(), funding=(), accounting_freeze_reminder=None,
                              funding_review_staff=(), funding_review_roots=(), evidence="synthetic",
                              fingerprint=SimpleNamespace(value="a" * 64))
    monkeypatch.setattr(repo, "persist_scheduling_replacement", lambda *_: SimpleNamespace(
        assignment_resolution=SimpleNamespace(assignment_id_by_candidate_key={"new": 2}),
        rebuild_event_id=3, scheduling_receipt_id=4, generation_id=2, scheduling_version=2,
    ))
    monkeypatch.setattr(repo, "select_order", lambda *_args, **_kwargs: connection.order())
    payroll = Mock()
    snapshots = Mock()
    monkeypatch.setattr(repo, "persist_payroll_terms_impact", payroll)
    monkeypatch.setattr(repo, "persist_payroll_rate_snapshots", snapshots)
    monkeypatch.setattr(repo, "sync_unpaid_case_due_dates", Mock())
    client_reads = []

    def client_facts(_cursor, order, **kwargs):
        assert kwargs == {"lock": True, "allow_planned": False, "preserve_payment_due_dates": True}
        client_reads.append(order)
        return SimpleNamespace(payment_terms="original"), None

    monkeypatch.setattr(repo, "load_calculable_client_finance_facts", client_facts)
    # A date correction may change the Government source even if no client
    # principal or payment terms change. No finance mutation is requested here.
    monkeypatch.setattr(repo, "build_client_finance_terms_candidate", lambda *_: SimpleNamespace(
        blockers=(), actions=(), payment_terms="original", subsidy_return_plan=None,
    ))
    client_writer = Mock()
    monkeypatch.setattr(repo, "persist_client_finance_terms_impact", client_writer)
    sync_reads = []

    def sync(_cursor, case_no, key, actor, reason):
        assert (case_no, key, actor, reason) == (_CASE, "synthetic-attribution", "synthetic", "synthetic correction")
        order = connection.order()
        hours_by_day = dict(overrides)
        # Government uses effective formal dates and daily hours, not the
        # contracted number of 8h days for split/merge schedules.
        estimate = project_receivable_estimate({
            "order_status": order["status"], "identity_status": "一般市民",
            "service_days": order["service_days"], "service_hours_per_day": 8,
            "payroll_hourly_rate_ntd": 300,
            "official_daily_service_hours": json.dumps([
                (day.isoformat(), hours_by_day.get(day, 8)) for day in after_dates
            ]),
        })
        sync_reads.append((order, estimate.amount_ntd))

    monkeypatch.setattr(government, "synchronize_government_case_amount", sync)
    return connection, command, preview, client_reads, sync_reads, payroll, snapshots, client_writer


@pytest.mark.parametrize("client_version", [1, None])
def test_date_change_updates_source_before_government_even_when_client_amount_unchanged(monkeypatch, client_version):
    # Direct persistence boundary: when the effective day count actually changes,
    # Orders and Government must publish the same new formal volume.
    conn, command, preview, client, sync, payroll, _, writer = _scenario(
        monkeypatch, before_dates=(_date(1), _date(2), _date(3)),
        after_dates=(_date(1), _date(2)), contract_days=3, client_version=client_version,
    )
    receipt = repo.MySqlOfficialServiceDateCorrectionRepository(conn).persist_attribution(command, preview)
    conn.db.commit()
    order = conn.order()
    assert order["service_days"] == 2
    assert order["actual_end_date"] == _date(2).isoformat()
    assert order["lifecycle_version"] == receipt.order_version == 5
    assert client == ([order] if client_version else [])
    assert sync == [(order, 2400)]
    payroll.assert_called_once()
    writer.assert_not_called()
    conn.db.close()


def test_split_half_days_keep_agreed_volume_but_government_reads_formal_daily_hours(monkeypatch):
    conn, command, preview, client, sync, _, _, writer = _scenario(
        monkeypatch, before_dates=(_date(1), _date(2)), after_dates=(_date(1), _date(3)),
        contract_days=1, overrides=((_date(1), 4), (_date(3), 4)),
    )
    repo.MySqlOfficialServiceDateCorrectionRepository(conn).persist_attribution(command, preview)
    conn.db.commit()
    order = conn.order()
    assert order["service_days"] == 1  # one contracted 8h day, two official 4h days.
    assert order["actual_end_date"] == _date(3).isoformat()
    assert client == [order]
    assert sync == [(order, 2400)]  # general citizen 4h subsidy per actual day.
    writer.assert_not_called()
    conn.db.close()


def test_root_closed_skips_government_client_and_payroll_amount_writers(monkeypatch):
    conn, command, preview, client, sync, payroll, snapshots, writer = _scenario(
        monkeypatch, before_dates=(_date(1), _date(2)), after_dates=(_date(1), _date(3)),
        contract_days=2, root_closed=True,
    )
    repo.MySqlOfficialServiceDateCorrectionRepository(conn).persist_attribution(command, preview)
    conn.db.commit()
    assert conn.order()["actual_end_date"] == _date(3).isoformat()
    assert client == sync == []
    payroll.assert_not_called()
    writer.assert_not_called()
    snapshots.assert_called_once()
    assert conn.db.execute("SELECT case_no FROM finance_case_accounting_markers").fetchone()[0] == _CASE
    conn.db.close()


def test_order_version_conflict_does_not_trigger_government_synchronization(monkeypatch):
    conn, command, preview, client, sync, _, _, _ = _scenario(
        monkeypatch, before_dates=(_date(1), _date(2)), after_dates=(_date(1), _date(3)),
        contract_days=2, stale=True,
    )
    before = conn.order()
    with pytest.raises(ValueError, match="official_date_version_conflict"):
        repo.MySqlOfficialServiceDateCorrectionRepository(conn).persist_attribution(command, preview)
    conn.db.rollback()
    assert conn.order() == before
    assert client == sync == []
    assert conn.db.execute("SELECT COUNT(*) FROM order_lifecycle_state_events").fetchone()[0] == 0
    conn.db.close()


def test_government_failure_rolls_back_same_uow_date_projection_and_event(monkeypatch):
    conn, command, preview, _, _, _, _, _ = _scenario(
        monkeypatch, before_dates=(_date(1), _date(2)), after_dates=(_date(1), _date(3)),
        contract_days=2,
    )
    before = conn.order()

    def fail_sync(*_args):
        assert conn.order()["actual_end_date"] == _date(3).isoformat()
        assert conn.db.in_transaction
        raise ValueError("synthetic government synchronization failure")

    monkeypatch.setattr(government, "synchronize_government_case_amount", fail_sync)
    # Outer transaction owns rollback; repository never commits the new date.
    with pytest.raises(ValueError, match="synthetic government synchronization failure"):
        with conn.db:
            repo.MySqlOfficialServiceDateCorrectionRepository(conn).persist_attribution(command, preview)
    assert conn.order() == before
    assert conn.db.execute("SELECT COUNT(*) FROM order_lifecycle_state_events").fetchone()[0] == 0
    conn.db.close()
