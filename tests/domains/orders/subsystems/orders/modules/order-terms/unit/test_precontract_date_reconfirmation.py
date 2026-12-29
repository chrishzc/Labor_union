"""Current confirmation / immutable rest-mode audit contract (anonymous fixture)."""
from datetime import date, datetime, timedelta
import json
import sqlite3

import pytest

from infrastructure.mysql.precontract_date_reconfirmation import (
    requires_precontract_date_reconfirmation,
)

BASE = datetime(2027, 1, 1, 12)
CONFIRMED = tuple(date(2027, 1, day) for day in (4, 5, 6, 7, 8, 11, 12))


class Cursor:
    """Execute the actual query joins and ordering against an in-memory store."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("JSON_CONTAINS_PATH", 3, lambda raw, kind, path:
                                int(path[2:] in json.loads(raw)))
        # SQLite JSON_EXTRACT already returns an unquoted SQL text value.
        self.db.create_function("JSON_UNQUOTE", 1, lambda value: value)
        self.db.executescript("""
            CREATE TABLE orders(case_no TEXT PRIMARY KEY, client_id INTEGER);
            CREATE TABLE confirmed_service_date_versions(
                id INTEGER, case_no TEXT, is_current INTEGER, confirmed_at_utc TIMESTAMP
            );
            CREATE TABLE confirmed_service_date_days(
                confirmed_version_id INTEGER, ordinal INTEGER, service_date DATE
            );
            CREATE TABLE client_profile_admin_change_events(
                client_id INTEGER, resulting_version INTEGER, created_at_utc TIMESTAMP,
                before_values_json TEXT, after_values_json TEXT
            );
            INSERT INTO orders VALUES ('SYNTHETIC', 1), ('OTHER', 2);
        """)
        self.statements = []

    def execute(self, sql, params):
        self.statements.append(sql)
        self.cursor = self.db.execute(sql.removesuffix(" FOR UPDATE").replace("%s", "?"), params)

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]

    def confirm(self, days=CONFIRMED, *, when=BASE, version=1):
        self.db.execute("UPDATE confirmed_service_date_versions SET is_current=NULL")
        self.db.execute("INSERT INTO confirmed_service_date_versions VALUES (?,?,1,?)",
                        (version, "SYNTHETIC", when))
        self.db.executemany("INSERT INTO confirmed_service_date_days VALUES (?,?,?)",
                            [(version, idx, day) for idx, day in enumerate(days, 1)])

    def event(self, before, after, *, version=2, when=BASE + timedelta(seconds=1), client_id=1):
        self.db.execute("INSERT INTO client_profile_admin_change_events VALUES (?,?,?,?,?)",
                        (client_id, version, when, json.dumps(before), json.dumps(after)))


def order(mode="連續服務", **kwargs):
    return {"case_no": "SYNTHETIC", "start_date": date(2027, 1, 4),
            "service_days": 7, "service_type": mode, "custom_rest_dates": "[]", **kwargs}


def change(cursor, before="週休2日", after="連續服務", **kwargs):
    cursor.event({"service_type": before}, {"service_type": after}, **kwargs)


def test_pending_is_durable_after_profile_change_with_locking_reads():
    cursor = Cursor()
    cursor.confirm()
    change(cursor)
    for lock in (False, True):
        assert requires_precontract_date_reconfirmation(cursor, order(), lock=lock)
    assert any(sql.endswith("FOR UPDATE") for sql in cursor.statements)
    assert cursor.db.execute("SELECT COUNT(*) FROM confirmed_service_date_versions").fetchone()[0] == 1


@pytest.mark.parametrize("old", ("週休2日", "週休二日", "周休二日"))
def test_change_back_clears_pending_even_for_irregular_saved_dates(old):
    cursor = Cursor()
    cursor.confirm()
    change(cursor, old, "連續服務")
    change(cursor, "連續服務", "週休二日", version=3, when=BASE + timedelta(seconds=2))
    assert not requires_precontract_date_reconfirmation(cursor, order("週休2日", custom_rest_dates='["2027-01-06"]'))


def test_reconfirm_clears_prior_event_even_with_manual_date_choices():
    cursor = Cursor()
    cursor.confirm()
    change(cursor)
    assert requires_precontract_date_reconfirmation(cursor, order())
    cursor.confirm(version=2, when=BASE + timedelta(seconds=2))
    assert not requires_precontract_date_reconfirmation(cursor, order())


def test_existing_manual_skip_rest_days_and_unrelated_change_are_not_new_conflict():
    cursor = Cursor()
    cursor.confirm()
    change(cursor, when=BASE - timedelta(seconds=1))
    change(cursor, "無休", "連續服務", version=3)
    cursor.event({"notes": "fake"}, {"notes": "changed"}, version=4)
    change(cursor, client_id=2, version=5)
    assert not requires_precontract_date_reconfirmation(cursor, order())


def test_no_confirmation_does_not_block_proposed_formula():
    cursor = Cursor()
    change(cursor)
    assert not requires_precontract_date_reconfirmation(cursor, order())


def test_post_confirmation_change_with_same_formula_does_not_block():
    cursor = Cursor()
    cursor.confirm(days=tuple(date(2027, 1, day) for day in (4, 5, 6)))
    change(cursor)
    assert not requires_precontract_date_reconfirmation(
        cursor, order(start_date=date(2027, 1, 4), service_days=3)
    )


def test_formula_uses_order_custom_rest_dates_and_current_service_day_count():
    cursor = Cursor()
    cursor.confirm(days=tuple(date(2027, 1, day) for day in (4, 5, 7)))
    change(cursor)
    assert not requires_precontract_date_reconfirmation(
        cursor, order(service_days=3, custom_rest_dates='["2027-01-06"]')
    )
    assert requires_precontract_date_reconfirmation(cursor, order(service_days=3))


def test_previous_null_mode_is_normalized_as_continuous():
    cursor = Cursor()
    cursor.confirm(days=tuple(date(2027, 1, day) for day in (4, 5, 6, 7, 8, 9, 10)))
    change(cursor, None, "週休2日")
    assert requires_precontract_date_reconfirmation(cursor, order("週休2日"))


def test_profile_sync_explicitly_checks_new_formula(monkeypatch):
    from contextlib import nullcontext
    from infrastructure.mysql.client_profile_repository import MySqlClientProfileRepository

    class Connection:
        def cursor(self):
            return nullcontext(self)

        def execute(self, sql, params):
            assert "WHERE client_id=%s AND status='洽談中'" in sql
            assert params == (1,)

        def fetchall(self):
            return [{"case_no": "SYNTHETIC"}]

    seen = []

    def sync(connection, case_no, **kwargs):
        seen.append((case_no, kwargs))

    monkeypatch.setattr(
        "infrastructure.mysql.precontract_matching_plan_sync.sync_precontract_matching_plan_on_order_dates_change",
        sync,
    )
    repository = MySqlClientProfileRepository(Connection())
    repository.sync_matching_plans(1, actor="fixture")
    assert seen == [
        ("SYNTHETIC", {"actor": "fixture", "prelocked_staff_ids": (),
                       "prefer_confirmed_dates": False})
    ]
