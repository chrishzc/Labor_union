"""Both production consume adapters share the borrowed Orders correction writer."""
from contextlib import contextmanager
import json
import sqlite3
from types import SimpleNamespace

import pytest

from infrastructure.mysql.case_import_repository import MySqlCaseImportRepository
from infrastructure.mysql.line_identity_management_repository import (
    MySqlLineIdentityManagementRepository,
)


class _SqlCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, statement, parameters=()):
        # Exercise the actual adapter SQL in the deterministic CI gate; only
        # MySQL parameter spelling and row lock syntax differ in this fixture.
        return self._cursor.execute(statement.replace("%s", "?").removesuffix(" FOR UPDATE"), parameters)

    def fetchone(self):
        return self._cursor.fetchone()

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def lastrowid(self):
        return self._cursor.lastrowid


class _Connection:
    def __init__(self, initial, survey):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE orders (case_no TEXT PRIMARY KEY, lifecycle_version INT,
                requires_cooking INT, service_days INT);
            CREATE TABLE order_service_data_locks (case_no TEXT);
            CREATE TABLE beclass_records (id INT PRIMARY KEY, query_no TEXT,
                bound_case_no TEXT, client_id INT, survey_details TEXT);
            CREATE TABLE provisional_client_registrations (id INT PRIMARY KEY,
                status TEXT, active_line_user_id TEXT, client_id INT);
            CREATE TABLE provisional_registration_case_issue_events (
                id INTEGER PRIMARY KEY, registration_id INT, case_no TEXT,
                client_id INT, beclass_record_id INT, case_import_event_id INT,
                idempotency_key TEXT, actor TEXT, correlation_id TEXT);
        """)
        self.db.execute("INSERT INTO orders VALUES ('case-1', 0, ?, 20)", (initial,))
        self.db.execute("INSERT INTO order_service_data_locks VALUES ('case-1')")
        self.db.execute("INSERT INTO beclass_records VALUES (5, NULL, NULL, NULL, ?)", (json.dumps(survey, ensure_ascii=False),))
        self.db.execute("INSERT INTO beclass_records VALUES (6, 'case-1', 'case-1', 2, ?)", (json.dumps({'是否需要下廚：': '需要下廚'}, ensure_ascii=False),))
        self.db.execute("INSERT INTO provisional_client_registrations VALUES (8, 'submitted', 'uid-8', NULL)")
        self.db.commit()

    @contextmanager
    def cursor(self):
        cursor = self.db.cursor()
        try:
            yield _SqlCursor(cursor)
        finally:
            cursor.close()

    def state(self):
        return tuple(self.db.execute("SELECT requires_cooking,lifecycle_version,service_days FROM orders WHERE case_no='case-1'").fetchone())


@pytest.mark.parametrize("path", ["manual_pairing", "case_import"])
@pytest.mark.parametrize("initial,survey,expected,version", [
    (None, {"是否需要下廚：": "需要下廚"}, 1, 1),
    (None, {"是否需要下廚：": "不需要下廚"}, 0, 1),
    (0, {"是否需要下廚：": "需要下廚"}, 0, 0),
    (1, {"是否需要下廚：": "不需要下廚"}, 1, 0),
    (None, {}, None, 0),
    (None, {"是否需要下廚：": "需要下廚", "是否需要下廚": "不需要下廚"}, None, 0),
    (None, None, None, 0),
])
def test_consume_provisional_fills_only_unknown_cooking_fact(path, initial, survey, expected, version):
    connection = _Connection(initial, survey)
    try:
        if path == "manual_pairing":
            MySqlLineIdentityManagementRepository(connection).consume_provisional_registration(8, "case-1", 2, 5)
        else:
            command = SimpleNamespace(idempotency_key=SimpleNamespace(value="issue-8"), actor=SimpleNamespace(actor_id="admin"), correlation_id=SimpleNamespace(value="test-8"))
            candidate = SimpleNamespace(case_no="case-1", provisional_registration=SimpleNamespace(registration_id=8, line_user_id="uid-8", beclass_record_id=5))
            result = MySqlCaseImportRepository(connection).consume_provisional_registration(command, candidate, 2, 12)
        assert connection.state() == (expected, version, 20)
        assert tuple(connection.db.execute("SELECT query_no,bound_case_no,client_id FROM beclass_records WHERE id=5").fetchone()) == ("case-1", "case-1", 2)
        assert tuple(connection.db.execute("SELECT status,active_line_user_id FROM provisional_client_registrations WHERE id=8").fetchone()) == ("case_issued", None)
        if path == "case_import":
            assert result.order_version == version
            assert result.event_id == connection.db.execute("SELECT id FROM provisional_registration_case_issue_events WHERE registration_id=8").fetchone()[0]
        # Borrowed correction must stay in the caller-owned transaction.
        connection.db.rollback()
        assert connection.state() == (initial, 0, 20)
        assert connection.db.execute("SELECT status FROM provisional_client_registrations WHERE id=8").fetchone()[0] == "submitted"
    finally:
        connection.db.close()
