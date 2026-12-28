"""Real SQL on an in-memory store; no workspace database or LINE provider is used."""
import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from domains.scheduling.matching_communication import CandidateMatchingError
from infrastructure.mysql.replacement_matching_query import candidate_matching_blocker
from infrastructure.mysql.service_before_replacement_repository import MySqlServiceBeforeReplacementRepository
from shared_kernel.clock import FixedBusinessClock
from subsystems.line.candidate_contact_coordination_worker import (
    CandidateContactCoordinationWorker, query_manual_followups,
)
from subsystems.scheduling import candidate_contact_pool_workflow

NOW = datetime(2026, 10, 22, 4, tzinfo=timezone.utc)
CASE = 'R04-SYNTHETIC'


class _Cursor:
    def __init__(self, store):
        self.cursor = store.db.cursor()
    def __enter__(self):
        return self
    def __exit__(self, *_):
        self.cursor.close()
    @property
    def rowcount(self):
        return self.cursor.rowcount
    @property
    def lastrowid(self):
        return self.cursor.lastrowid
    def execute(self, sql, args=()):
        sql = sql.replace(' FOR UPDATE', '').replace('%s', '?')
        sql = sql.replace('UPDATE line_delivery_tasks task SET', 'UPDATE line_delivery_tasks AS task SET')
        sql = re.sub(r'CAST\(([^)]+) AS CHAR CHARACTER SET utf8mb4\) COLLATE utf8mb4_unicode_ci', r'CAST(\1 AS TEXT)', sql)
        self.cursor.execute(sql, tuple(value.isoformat() if isinstance(value, datetime) else value for value in args))
    def _row(self, row):
        if row is None:
            return None
        result = dict(row)
        for key in ('occurred_at', 'sent_at_utc', 'created_at'):
            if result.get(key) is not None:
                result[key] = datetime.fromisoformat(result[key])
        return result
    def fetchone(self):
        return self._row(self.cursor.fetchone())
    def fetchall(self):
        return tuple(self._row(row) for row in self.cursor.fetchall())


class _Store:
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.create_function('JSON_UNQUOTE', 1, lambda value: value)
        self.db.create_function('JSON_LENGTH', 1, lambda value: len(json.loads(value)))
        self.db.executescript("""
            CREATE TABLE orders(case_no TEXT PRIMARY KEY,status TEXT,lifecycle_version INTEGER,client_id INTEGER,
              start_date TEXT,service_days INTEGER,service_hours_per_day REAL,requires_cooking INTEGER,floor_fee INTEGER,
              actual_start_date TEXT,actual_end_date TEXT);
            CREATE TABLE order_lifecycle_state_events(id INTEGER PRIMARY KEY,case_no TEXT,trigger_event TEXT,
              after_status TEXT,facts_snapshot TEXT,created_at TEXT DEFAULT '2026-10-22 04:00:00');
            CREATE TABLE scheduling_aggregates(case_no TEXT,effective_generation_id INTEGER,aggregate_version INTEGER);
            CREATE TABLE scheduling_generations(id INTEGER,case_no TEXT,generation_number INTEGER,
              resulting_aggregate_version INTEGER,status TEXT,effective_marker INTEGER);
            CREATE TABLE scheduling_service_before_replacement_events(id INTEGER,case_no TEXT,replacement_generation_id INTEGER,scenario TEXT,resulting_aggregate_version INTEGER DEFAULT 7,created_at TEXT DEFAULT '2026-10-22 04:00:00');
            CREATE TABLE scheduling_service_before_replacement_receipts(replacement_event_id INTEGER);
            CREATE TABLE case_staff_assignments(case_no TEXT,generation_id INTEGER,status TEXT,created_at TEXT DEFAULT '2026-10-22 05:00:00');
            CREATE TABLE order_lifecycle_control_state(case_no TEXT,control_type TEXT,control_key TEXT,state TEXT,current_event_id INTEGER);
            CREATE TABLE order_lifecycle_control_events(id INTEGER,case_no TEXT,control_type TEXT,control_key TEXT,action TEXT,created_at TEXT DEFAULT '2026-10-22 04:30:00');
            CREATE TABLE order_cancellation_apply_receipts(case_no TEXT,cancellation_event_id INTEGER,cancellation_control_event_id INTEGER,
              scheduling_command_receipt_id INTEGER,scheduling_version INTEGER,scheduling_generation INTEGER,official_service_day_count INTEGER);
            CREATE TABLE order_reopen_apply_receipts(case_no TEXT,cancellation_control_event_id INTEGER,cancellation_event_id INTEGER,lifecycle_status TEXT,lifecycle_event_id INTEGER DEFAULT 32);
            CREATE TABLE scheduling_command_receipts(id INTEGER,case_no TEXT,resulting_generation_id INTEGER,resulting_scheduling_version INTEGER);
            CREATE TABLE order_service_data_locks(case_no TEXT);
            CREATE TABLE caregiver_candidate_contact_pools(id INTEGER PRIMARY KEY,case_no TEXT);
            CREATE TABLE staff(id INTEGER PRIMARY KEY,name TEXT,line_user_id TEXT,status TEXT DEFAULT 'active');
            CREATE TABLE staff_lifecycle_states(staff_id INTEGER,lifecycle_state TEXT);
            CREATE TABLE line_identity_role_bindings(subject_type TEXT,subject_reference TEXT,binding_status TEXT,line_user_id TEXT);
            CREATE TABLE caregiver_candidate_contact_entries(id INTEGER PRIMARY KEY,pool_id INTEGER,staff_id INTEGER,active_marker INTEGER,
              status TEXT DEFAULT 'active',service_start_date TEXT,service_end_date TEXT,coverage_fingerprint TEXT);
            CREATE TABLE caregiver_candidate_contact_events(id INTEGER PRIMARY KEY,pool_id INTEGER,candidate_id INTEGER,event_type TEXT,event_key TEXT UNIQUE,actor TEXT,payload TEXT,occurred_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE line_delivery_tasks(id INTEGER PRIMARY KEY,source_aggregate_type TEXT,source_aggregate_identity TEXT,idempotency_key TEXT UNIQUE,processing_status TEXT,sent_at_utc TEXT,error_code TEXT,error_message TEXT,lease_owner TEXT,lease_acquired_at_utc TEXT,lease_expires_at_utc TEXT,payload_json TEXT);
        """)
        self.db.execute("INSERT INTO orders VALUES (?,'訂單成立',1,3,'2026-11-01',14,8,0,0,NULL,NULL)", (CASE,))
        self.db.execute('INSERT INTO scheduling_aggregates VALUES (?,2,7)', (CASE,))
        self.db.execute("INSERT INTO scheduling_generations VALUES (2,?,8,7,'effective',1)", (CASE,))
        self.db.execute("INSERT INTO scheduling_service_before_replacement_events(id,case_no,replacement_generation_id,scenario) VALUES (9,?,2,'R-04')", (CASE,))
        self.db.execute('INSERT INTO scheduling_service_before_replacement_receipts VALUES (9)')
        self.db.execute('INSERT INTO caregiver_candidate_contact_pools VALUES (100,?)', (CASE,))
        for staff_id in (7, 8):
            self.db.execute('INSERT INTO staff(id,name,line_user_id) VALUES (?,?,?)', (staff_id, f'Synthetic {staff_id}', f'U-{staff_id}'))
            self.db.execute("INSERT INTO line_identity_role_bindings VALUES ('staff',?,'bound',?)", (str(staff_id), f'U-{staff_id}'))
            self.db.execute("INSERT INTO caregiver_candidate_contact_entries(id,pool_id,staff_id,active_marker) VALUES (?,100,?,1)", (staff_id, staff_id))
        self.db.execute("INSERT INTO line_identity_role_bindings VALUES ('customer','3','bound','U-customer')")
        self.db.execute("INSERT INTO line_delivery_tasks(id,source_aggregate_type,source_aggregate_identity,processing_status,sent_at_utc) VALUES (70,'candidate_matching_willingness_card','initial','sent',?)", ((NOW - timedelta(hours=25)).isoformat(),))
        self.event(10, 'info_1_sent', {'line_task_id': 70}, NOW - timedelta(hours=25))
        self.db.commit()
    def event(self, event_id, kind, payload, occurred_at=NOW):
        self.db.execute('INSERT INTO caregiver_candidate_contact_events VALUES (?,100,7,?,?,?,?,?)',
                        (event_id, kind, f'synthetic:{event_id}', 'synthetic', json.dumps(payload), occurred_at.isoformat()))
    def cursor(self):
        return _Cursor(self)
    def begin(self):
        self.db.execute('BEGIN')
    def commit(self):
        self.db.commit()
    def rollback(self):
        self.db.rollback()
    def close(self):
        pass


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr("infrastructure.mysql.replacement_matching_query.SystemBusinessClock", lambda: FixedBusinessClock(NOW))
    store = _Store()
    yield store
    store.db.close()


@pytest.mark.parametrize(("actual_start", "assignment_status", "expected"), [
    ("2026-10-23", "planned", "candidate_matching_assignment_present"),
    ("2026-10-23", None, None),
    ("2026-10-22", "planned", "candidate_matching_service_started"),
    ("2026-10-21", None, "candidate_matching_service_started"),
])
def test_candidate_matching_uses_taipei_service_day(store, actual_start, assignment_status, expected):
    store.db.execute("UPDATE orders SET actual_start_date=?", (actual_start,))
    if assignment_status:
        store.db.execute("INSERT INTO case_staff_assignments(case_no,generation_id,status) VALUES (?,2,?)", (CASE, assignment_status))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE, as_of_date=date(2026, 10, 22)) == expected
    assert query_manual_followups(lambda: store, NOW).total == (1 if expected is None else 0)


def test_candidate_followup_uses_taipei_day_across_utc_midnight(store):
    store.db.execute("UPDATE orders SET actual_start_date='2026-10-23'")
    assert query_manual_followups(lambda: store, datetime(2026, 10, 22, 15, 59, tzinfo=timezone.utc)).total == 1
    assert query_manual_followups(lambda: store, datetime(2026, 10, 22, 16, 0, tzinfo=timezone.utc)).total == 0


@pytest.mark.parametrize("change", [
    "UPDATE orders SET actual_end_date='2026-11-05'",
    "UPDATE orders SET status='服務中'",
    "UPDATE orders SET status='訂單完成'",
    "INSERT INTO order_service_data_locks SELECT case_no FROM orders",
])
def test_other_service_facts_keep_matching_closed_with_future_start(store, change):
    store.db.execute("UPDATE orders SET actual_start_date='2026-10-23'")
    store.db.execute(change)
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE, as_of_date=date(2026, 10, 22)) == "candidate_matching_service_started"
    assert query_manual_followups(lambda: store, NOW).total == 0


@pytest.mark.parametrize(("locked", "status", "cleared"), [
    (False, "訂單成立", True),
    (True, "訂單成立", False),
    (False, "服務中", False),
    (False, "訂單完成", False),
])
def test_r04_date_cleanup_persists_only_unlocked_pre_service_dates(store, locked, status, cleared):
    # The fixture represents the empty effective generation and R-04 receipt
    # after the old generation has been withdrawn.
    store.db.execute("UPDATE orders SET status=?,actual_start_date='2026-10-23',actual_end_date='2026-11-05'", (status,))
    if locked:
        store.db.execute("INSERT INTO order_service_data_locks VALUES (?)", (CASE,))
    store.db.commit()
    MySqlServiceBeforeReplacementRepository(store)._clear_r04_unstarted_service_dates(CASE)
    before = tuple(store.db.execute("SELECT lifecycle_version,actual_start_date,actual_end_date FROM orders").fetchone())
    assert before == ((2, None, None) if cleared else (1, "2026-10-23", "2026-11-05"))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE, as_of_date=date(2026, 10, 22)) == (None if cleared else "candidate_matching_service_started")
    # No hidden commit; outer Unit of Work still owns transaction outcome.
    store.db.rollback()
    assert tuple(store.db.execute("SELECT lifecycle_version,actual_start_date,actual_end_date FROM orders").fetchone()) == (1, "2026-10-23", "2026-11-05")


def test_r04_date_cleanup_without_dates_is_noop(store):
    MySqlServiceBeforeReplacementRepository(store)._clear_r04_unstarted_service_dates(CASE)
    assert tuple(store.db.execute("SELECT lifecycle_version,actual_start_date,actual_end_date FROM orders").fetchone()) == (1, None, None)


def test_reminder_pagination_exposes_every_pool_and_keeps_full_total(store):
    for index in range(100):
        case = f'PUBLIC-REMINDER-{index:03d}'
        pool, candidate, task = 1000 + index, 2000 + index, 3000 + index
        store.db.execute("INSERT INTO orders(case_no,status) VALUES (?,'洽談中')", (case,))
        store.db.execute('INSERT INTO caregiver_candidate_contact_pools VALUES (?,?)', (pool, case))
        store.db.execute("INSERT INTO caregiver_candidate_contact_entries(id,pool_id,staff_id,active_marker) VALUES (?,?,7,1)", (candidate, pool))
        store.db.execute("INSERT INTO line_delivery_tasks(id,processing_status,sent_at_utc) VALUES (?,'sent',?)", (task, (NOW - timedelta(hours=25)).isoformat()))
        store.db.execute("INSERT INTO caregiver_candidate_contact_events VALUES (?, ?, ?, 'info_1_sent', ?, 'synthetic', ?, ?)",
                         (4000 + index, pool, candidate, f'public-reminder-{index}', json.dumps({'line_task_id': task}), NOW.isoformat()))
    seen = []
    for page in range(1, 6):
        result = query_manual_followups(lambda: store, NOW, limit=25, page=page)
        assert result.total == 101
        seen.extend(item.pool_id for item in result.items)
    assert len(seen) == len(set(seen)) == 101


def test_24_hour_reminder_is_read_only_and_disappears_after_either_intent(store):
    reminders = query_manual_followups(lambda: store, NOW)
    assert reminders.total == 1 and reminders.items[0].reminder_count == 1
    assert store.db.execute("SELECT COUNT(*) FROM caregiver_candidate_contact_events").fetchone()[0] == 1
    store.event(11, "willingness_changed", {"willingness": "unwilling"})
    assert query_manual_followups(lambda: store, NOW).total == 0
    assert store.db.execute("SELECT COUNT(*) FROM line_delivery_tasks").fetchone()[0] == 1


def test_worker_cancels_retired_coordination_and_recontact_without_touching_initial_package(store):
    requests = [
        ("candidate_contact_question", "question", "pending"),
        ("candidate_contact_answer", "answer", "retryable_failed"),
        ("candidate_contact_staff_review", "review", "pending"),
        ("candidate_matching_willingness_card", "mobile-matching-followup:100:11:7:info1", "pending"),
        ("candidate_matching_willingness_card", "candidate-information-7-original", "pending"),
        ("candidate_contact_question", "historical", "sent"),
    ]
    store.db.executemany(
        "INSERT INTO line_delivery_tasks(source_aggregate_type,source_aggregate_identity,processing_status) VALUES (?,?,?)",
        requests,
    )
    store.db.commit()
    assert CandidateContactCoordinationWorker(lambda: store, lambda: NOW).run_once() == 4
    assert [row[0] for row in store.db.execute("SELECT processing_status FROM line_delivery_tasks WHERE id > 70 ORDER BY id")] == [
        "cancelled", "cancelled", "cancelled", "cancelled", "pending", "sent",
    ]


def _seed_reopen(store, *, scheduled=True):
    store.db.execute("UPDATE scheduling_generations SET status='cancelled',effective_marker=NULL WHERE id=2")
    store.db.execute("DELETE FROM scheduling_aggregates")
    if scheduled:
        store.db.execute("INSERT INTO scheduling_generations VALUES (3,?,9,8,'effective',1)", (CASE,))
        store.db.execute("INSERT INTO scheduling_aggregates VALUES (?,3,8)", (CASE,))
        store.db.execute("INSERT INTO scheduling_command_receipts VALUES (30,?,3,8)", (CASE,))
    store.db.execute("INSERT INTO order_lifecycle_control_events(id,case_no,control_type,control_key,action) VALUES (31,?,'cancellation','order_cancelled','activate')", (CASE,))
    store.db.execute("INSERT INTO order_lifecycle_control_events(id,case_no,control_type,control_key,action) VALUES (32,?,'cancellation','order_cancelled','clear')", (CASE,))
    store.db.execute("INSERT INTO order_lifecycle_control_state VALUES (?,'cancellation','order_cancelled','cleared',32)", (CASE,))
    store.db.execute(
        "INSERT INTO order_cancellation_apply_receipts VALUES (?,40,31,?,?,?,0)",
        (CASE, *((30, 8, 9) if scheduled else (None, None, None))),
    )
    store.db.execute("INSERT INTO order_lifecycle_state_events(id,case_no,trigger_event,after_status,facts_snapshot,created_at) VALUES (32,?,'order_reopened','訂單成立','{}','2026-10-22 04:40:00')", (CASE,))
    store.db.execute("INSERT INTO order_reopen_apply_receipts(case_no,cancellation_control_event_id,cancellation_event_id,lifecycle_status) VALUES (?,32,40,'訂單成立')", (CASE,))


@pytest.mark.parametrize(("status", "generation", "version"), [
    ("訂單成立", 2, 7),
    ("訂單成立", None, 0),
    ("待補件", None, None),
])
def test_current_rematch_starts_matching_only_with_bound_scheduling_state(store, status, generation, version):
    store.db.execute("DELETE FROM scheduling_service_before_replacement_receipts")
    store.db.execute("UPDATE orders SET status=? WHERE case_no=?", (status, CASE))
    if version is None:
        store.db.execute("DELETE FROM scheduling_aggregates")
    else:
        store.db.execute("UPDATE scheduling_aggregates SET effective_generation_id=?,aggregate_version=?", (generation, version))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"

    snapshot = {"scheduling_generation_id": generation, "scheduling_version": version}
    store.db.execute(
        "INSERT INTO order_lifecycle_state_events(id,case_no,trigger_event,after_status,facts_snapshot) VALUES (1,?,'service_before_rematch_started',?,?)",
        (CASE, status, json.dumps(snapshot)),
    )
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) is None
    store.db.execute(
        "INSERT INTO order_lifecycle_state_events(id,case_no,trigger_event,after_status,facts_snapshot) VALUES (2,?,'service_before_rematch_started',?,?)",
        (CASE, status, json.dumps({**snapshot, "scheduling_version": 99})),
    )
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"
    store.db.execute("UPDATE orders SET status='服務中' WHERE case_no=?", (CASE,))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_matching_service_started"


@pytest.mark.parametrize(("change", "blocker"), [
    (None, None),
    ("DELETE FROM order_reopen_apply_receipts", "candidate_contact_order_not_negotiating"),
    ("UPDATE order_lifecycle_control_state SET state='active',current_event_id=31", "candidate_contact_order_not_negotiating"),
    ("UPDATE order_lifecycle_control_state SET current_event_id=33", "candidate_contact_order_not_negotiating"),
    ("UPDATE scheduling_aggregates SET aggregate_version=9", "candidate_contact_order_not_negotiating"),
    ("UPDATE scheduling_aggregates SET effective_generation_id=4", "candidate_matching_data_needs_review"),
    ("INSERT INTO case_staff_assignments(case_no,generation_id,status) SELECT case_no,3,'planned' FROM orders", "candidate_matching_assignment_present"),
    ("INSERT INTO case_staff_assignments(case_no,generation_id,status) SELECT case_no,3,'cancelled' FROM orders", "candidate_matching_data_needs_review"),
    ("INSERT INTO case_staff_assignments(case_no,generation_id,status) SELECT case_no,3,'replaced' FROM orders", "candidate_matching_data_needs_review"),
    ("INSERT INTO case_staff_assignments(case_no,generation_id,status) SELECT case_no,3,'unknown' FROM orders", "candidate_matching_data_needs_review"),
    ("INSERT INTO case_staff_assignments(case_no,generation_id,status) SELECT case_no,2,'planned' FROM orders", None),
    ("UPDATE orders SET actual_start_date='2026-10-22'", "candidate_matching_service_started"),
    ("INSERT INTO order_service_data_locks SELECT case_no FROM orders", "candidate_matching_service_started"),
])
def test_current_reopen_receipt_controls_query_and_apply(store, monkeypatch, change, blocker):
    _seed_reopen(store)
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) is None
    if change:
        store.db.execute(change)
    store.db.commit()

    assert query_manual_followups(lambda: store, NOW).total == (1 if blocker is None else 0)
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == blocker
    if blocker is not None:
        before = tuple(store.db.iterdump())
        monkeypatch.setattr(candidate_contact_pool_workflow, "get_connection", lambda: store)
        with pytest.raises(CandidateMatchingError, match=blocker):
            candidate_contact_pool_workflow.add_candidates(
                CASE, [{"staff_id": 7, "start_date": "2026-11-01", "end_date": "2026-11-14"}],
                "operator", "candidate:blocked",
            )
        assert tuple(store.db.iterdump()) == before


def test_reopen_without_scheduling_and_duplicate_add_keep_history(store, monkeypatch):
    _seed_reopen(store, scheduled=False)
    store.db.execute("INSERT INTO staff(id,name) VALUES (9,'new candidate'),(10,'inactive candidate')")
    store.db.execute("INSERT INTO staff_lifecycle_states VALUES (10,'retired')")
    store.db.commit()
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) is None
    monkeypatch.setattr(candidate_contact_pool_workflow, "get_connection", lambda: store)
    start, end = "2026-11-01", "2026-11-14"
    monkeypatch.setattr(candidate_contact_pool_workflow, "_require_current_candidate",
                        lambda case, staff_id, start, end: {
                            "staff_id": staff_id, "case_period_start": start, "case_period_end": end,
                            "required_service_dates": [start], "supported_service_dates": [start],
                            "source_scheduling_version": 0,
                        })
    data = [{"staff_id": 9, "start_date": start, "end_date": end}]
    first = candidate_contact_pool_workflow.add_candidates(CASE, data, "operator", "candidate:add")
    before = tuple(store.db.iterdump())
    assert candidate_contact_pool_workflow.add_candidates(CASE, data, "operator", "candidate:add") == first
    with pytest.raises(CandidateMatchingError, match="candidate_staff_not_active"):
        candidate_contact_pool_workflow.add_candidates(
            CASE, [{**data[0], "staff_id": 10}], "operator", "candidate:inactive",
        )
    assert tuple(store.db.iterdump()) == before
    assert store.db.execute("SELECT staff_id FROM caregiver_candidate_contact_entries ORDER BY id").fetchall()[-1][0] == 9


def _advance_empty_generation(store, generation_id, generation_number, version):
    store.db.execute("UPDATE scheduling_generations SET status='cancelled',effective_marker=NULL WHERE case_no=? AND status='effective'", (CASE,))
    store.db.execute("INSERT INTO scheduling_generations VALUES (?,?,?,?,'effective',1)", (generation_id, CASE, generation_number, version))
    store.db.execute("INSERT INTO scheduling_aggregates SELECT ?,?,? WHERE NOT EXISTS (SELECT 1 FROM scheduling_aggregates WHERE case_no=?)", (CASE, generation_id, version, CASE))
    store.db.execute("UPDATE scheduling_aggregates SET effective_generation_id=?,aggregate_version=? WHERE case_no=?", (generation_id, version, CASE))


def _seed_advanced_matching_anchor(store, lane):
    if lane == "rematch":
        store.db.execute("DELETE FROM scheduling_service_before_replacement_receipts")
        _advance_empty_generation(store, 241, 3, 3)
        store.db.execute("INSERT INTO order_lifecycle_state_events(id,case_no,trigger_event,after_status,facts_snapshot) VALUES (1,?,'service_before_rematch_started','訂單成立',?)", (CASE, json.dumps({"scheduling_generation_id": 241, "scheduling_version": 3})))
        _advance_empty_generation(store, 245, 7, 7)
    elif lane == "r04":
        _advance_empty_generation(store, 245, 9, 8)
    elif lane == "reopen":
        _seed_reopen(store)
        _advance_empty_generation(store, 245, 10, 9)
    elif lane == "reopen_empty":
        _seed_reopen(store, scheduled=False)
        _advance_empty_generation(store, 245, 9, 8)
    else:
        store.db.execute("DELETE FROM scheduling_service_before_replacement_receipts")
        store.db.execute("DELETE FROM scheduling_aggregates")
        store.db.execute("INSERT INTO order_lifecycle_state_events(id,case_no,trigger_event,after_status,facts_snapshot) VALUES (1,?,'service_before_rematch_started','訂單成立',?)", (CASE, json.dumps({"scheduling_generation_id": None, "scheduling_version": None})))
        _advance_empty_generation(store, 245, 9, 8)


@pytest.mark.parametrize("lane", ["rematch", "r04", "reopen", "reopen_empty", "rematch_empty"])
def test_empty_generation_advancement_keeps_candidate_matching_open(store, lane):
    _seed_advanced_matching_anchor(store, lane)
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) is None
    assert query_manual_followups(lambda: store, NOW).total == 1
    store.db.execute("INSERT INTO case_staff_assignments(case_no,generation_id,status) VALUES (?,245,'planned')", (CASE,))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_matching_assignment_present"
    _advance_empty_generation(store, 246, 11, 10)
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"


@pytest.mark.parametrize("lane", ["rematch", "r04", "reopen", "reopen_empty", "rematch_empty"])
def test_later_service_transition_invalidates_matching_anchor(store, lane):
    _seed_advanced_matching_anchor(store, lane)
    store.db.execute("INSERT INTO order_lifecycle_state_events(id,case_no,trigger_event,after_status,facts_snapshot,created_at) VALUES (99,?,'entered_service','服務中','{}','2026-10-22 06:00:00')", (CASE,))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"


@pytest.mark.parametrize("lane", ["rematch_empty", "reopen_empty"])
def test_empty_anchor_allows_earlier_historical_assignment(store, lane):
    _seed_advanced_matching_anchor(store, lane)
    store.db.execute("INSERT INTO case_staff_assignments(case_no,generation_id,status,created_at) VALUES (?,2,'completed','2026-10-21 12:00:00')", (CASE,))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) is None


@pytest.mark.parametrize("lane", ["rematch", "r04", "reopen"])
def test_matching_anchor_cannot_reference_another_case(store, lane):
    _seed_advanced_matching_anchor(store, lane)
    anchor = {"rematch": 241, "r04": 2, "reopen": 3}[lane]
    store.db.execute("UPDATE scheduling_generations SET case_no='another-case' WHERE id=?", (anchor,))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"


@pytest.mark.parametrize("snapshot", [
    {"scheduling_generation_id": "241x", "scheduling_version": 3},
    {"scheduling_generation_id": 241, "scheduling_version": "3x"},
    {"scheduling_generation_id": None, "scheduling_version": "junk"},
    {"scheduling_generation_id": None, "scheduling_version": -1},
])
def test_malformed_rematch_anchor_is_not_matching_authorization(store, snapshot):
    _seed_advanced_matching_anchor(store, "rematch")
    store.db.execute("UPDATE order_lifecycle_state_events SET facts_snapshot=?", (json.dumps(snapshot),))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"


def test_rematch_no_generation_can_retain_positive_aggregate_version(store):
    _seed_advanced_matching_anchor(store, "rematch_empty")
    store.db.execute("UPDATE order_lifecycle_state_events SET facts_snapshot=?", (json.dumps({"scheduling_generation_id": None, "scheduling_version": 7}),))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) is None
    store.db.execute("UPDATE order_lifecycle_state_events SET facts_snapshot=?", (json.dumps({"scheduling_generation_id": None, "scheduling_version": 9}),))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"


@pytest.mark.parametrize("lane", ["r04", "reopen"])
@pytest.mark.parametrize("status", ["planned", "active", "completed"])
def test_positive_anchor_blocks_new_legacy_assignments_but_preserves_old_ones(store, lane, status):
    _seed_advanced_matching_anchor(store, lane)
    store.db.execute("INSERT INTO case_staff_assignments(case_no,generation_id,status,created_at) VALUES (?,NULL,?,'2026-10-21 12:00:00')", (CASE, status))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) is None
    store.db.execute("INSERT INTO case_staff_assignments(case_no,generation_id,status,created_at) VALUES (?,NULL,?,'2026-10-22 05:00:00')", (CASE, status))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"


def test_r04_older_receipt_cannot_reopen_matching_after_a_newer_replacement(store):
    _seed_advanced_matching_anchor(store, "r04")
    store.db.execute("INSERT INTO scheduling_service_before_replacement_events(id,case_no,replacement_generation_id,scenario,resulting_aggregate_version) VALUES (10,?,245,'R-07',8)", (CASE,))
    with store.cursor() as cursor:
        assert candidate_matching_blocker(cursor, CASE) == "candidate_contact_order_not_negotiating"
