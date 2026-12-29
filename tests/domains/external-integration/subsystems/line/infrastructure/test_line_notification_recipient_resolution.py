"""
File: test_line_notification_recipient_resolution.py
Description: 驗證 line_notification_repository 對 client.bound_case 與自訂範本變數的解析邏輯。
"""

import sqlite3
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from domains.line.delivery import LineRecipientType
from infrastructure.mysql.line_notification_repository import (
    MySqlLineNotificationRepository,
    _template_variables,
)


class MockCursor:
    def __init__(self, fetchone_result=None):
        self._fetchone_result = fetchone_result
        self.last_query = None
        self.last_params = None

    def execute(self, query, params=None):
        self.last_query = query
        self.last_params = params

    def fetchone(self):
        return self._fetchone_result

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


class MockConnection:
    def __init__(self, cursor_result=None):
        self._cursor = MockCursor(cursor_result)

    def cursor(self):
        return self._cursor


def test_resolve_recipient_direct_line_user_id() -> None:
    repo = MySqlLineNotificationRepository(MockConnection())
    facts = {
        "case_no": "CASE-1",
        "line_user_id": "U_DIRECT_12345",
    }
    recipient = repo._resolve_recipient("client.bound_case", facts)
    assert recipient is not None
    assert recipient.recipient_type == LineRecipientType.USER
    assert recipient.identity.value == "U_DIRECT_12345"


def test_resolve_recipient_from_db_lookup() -> None:
    conn = MockConnection({"line_user_id": "U_DB_99999"})
    repo = MySqlLineNotificationRepository(conn)
    facts = {"case_no": "CASE-1"}
    recipient = repo._resolve_recipient("client.bound_case", facts)
    assert recipient is not None
    assert recipient.recipient_type == LineRecipientType.USER
    assert recipient.identity.value == "U_DB_99999"


def test_resolve_recipient_returns_none_when_no_user_found() -> None:
    conn = MockConnection(None)
    repo = MySqlLineNotificationRepository(conn)
    facts = {"case_no": "CASE-UNKNOWN"}
    recipient = repo._resolve_recipient("client.bound_case", facts)
    assert recipient is None


def test_template_variables_extracts_declared_variables() -> None:
    templates = {
        "templates": [
            {
                "id": "TPL-CUSTOM-1",
                "variables": [
                    {"name": "case_no"},
                    {"name": "first_payment_amount"},
                ],
            }
        ]
    }
    facts = {
        "case_no": "CASE-888",
        "first_payment_amount": "NT$ 20,000",
        "unrelated_fact": "should_be_ignored",
    }
    vars_dict = _template_variables(facts, "TPL-CUSTOM-1", templates)
    assert vars_dict == {
        "case_no": "CASE-888",
        "first_payment_amount": "NT$ 20,000",
    }

@pytest.fixture
def recipient_database():
    with closing(sqlite3.connect(":memory:")) as connection:
        def dict_row(cursor, row):
            return dict(zip((column[0] for column in cursor.description), row, strict=True))
        connection.row_factory = dict_row
        connection.executescript("""
            CREATE TABLE clients(id INTEGER PRIMARY KEY, case_no TEXT, line_user_id TEXT COLLATE NOCASE);
            CREATE TABLE orders(case_no TEXT PRIMARY KEY, client_id INTEGER NOT NULL);
            CREATE TABLE line_order_group_participants(
                id INTEGER PRIMARY KEY, case_no TEXT, participant_type TEXT,
                invitation_status TEXT, line_user_id TEXT
            );
            CREATE TABLE line_identity_role_bindings(
                subject_type TEXT, subject_reference TEXT, binding_status TEXT, line_user_id TEXT COLLATE NOCASE
            );
            INSERT INTO clients VALUES
                (1,'OLD-CASE','U-fixture-bound'),
                (2,'REVOKED-CASE','U-fixture-revoked'),
                (3,NULL,'U-fixture-null-case'),
                (4,'NEW-CASE','U-fixture-wrong-client'),
                (5,'WRONG-ROLE','U-fixture-wrong-role'),
                (6,'WRONG-ID','U-fixture-wrong-id'),
                (8,'MALFORMED','U-fixture-malformed'),
                (9,'PADDED','U-fixture-padded'),
                (10,'CASE-ID','U-fixture-CASE-ID'),
                (11,'REVOCATION-PENDING','U-fixture-revocation-pending');
            INSERT INTO orders VALUES
                ('NEW-CASE',1),('REVOKED-CASE',2),('NULL-CASE',3),
                ('WRONG-ROLE',5),('WRONG-ID',6),('OLD-CASE',1),
                ('MALFORMED',8),('PADDED',9),('CASE-ID',10),('REVOCATION-PENDING',11);
            INSERT INTO line_identity_role_bindings VALUES
                ('customer','1','bound','U-fixture-bound'),
                ('customer','2','revoked','U-fixture-revoked'),
                ('customer','3','bound','U-fixture-null-case'),
                ('customer','4','bound','U-fixture-wrong-client'),
                ('staff','5','bound','U-fixture-wrong-role'),
                ('customer','6','bound','U-other-projection'),
                ('customer','7','bound','U-fixture-wrong-id'),
                ('customer','8x','bound','U-fixture-malformed'),
                ('customer','9 ','bound','U-fixture-padded'),
                ('customer','10','bound','U-fixture-case-id'),
                ('customer','11','revocation_pending','U-fixture-revocation-pending');
        """)
        class Cursor(sqlite3.Cursor):
            def execute(self, sql, params=()):
                return super().execute(sql.replace("%s", "?").replace("AS BINARY", "AS BLOB"), params)

        @contextmanager
        def cursor():
            with closing(connection.cursor(factory=Cursor)) as query:
                yield query

        yield connection, MySqlLineNotificationRepository(SimpleNamespace(cursor=cursor))


@pytest.mark.parametrize(("case_no", "expected"), [
    ("NEW-CASE", "U-fixture-bound"),
    ("OLD-CASE", "U-fixture-bound"),
    ("NULL-CASE", "U-fixture-null-case"),
    ("REVOKED-CASE", None),
    ("WRONG-ROLE", None),
    ("WRONG-ID", None),
    ("MALFORMED", None),
    ("PADDED", None),
    ("CASE-ID", None),
    ("REVOCATION-PENDING", None),
    ("UNKNOWN-CASE", None),
])
def test_customer_fallback_uses_order_client_and_current_bound_role(recipient_database, case_no, expected):
    connection, repo = recipient_database
    before = connection.total_changes
    recipient = repo._resolve_recipient("client.bound_case", {"case_no": case_no})
    assert (recipient.identity.value if recipient else None) == expected
    assert connection.total_changes == before


def test_customer_fallback_preserves_joined_group_precedence(recipient_database):
    connection, repo = recipient_database
    connection.execute("INSERT INTO line_order_group_participants VALUES (1, 'NEW-CASE', 'customer', 'joined', 'U-fixture-bound')")
    executed = []
    connection.set_trace_callback(executed.append)
    recipient = repo._resolve_recipient("client.bound_case", {"case_no": "NEW-CASE"})
    assert recipient is not None
    assert recipient.identity.value == "U-fixture-bound"
    # Current canonical joined person remains first: no fallback query needed.
    assert len(executed) == 1
    assert "line_order_group_participants" in executed[0]


@pytest.mark.parametrize(("case_no", "historical_joined_user", "expected"), [
    ("NEW-CASE", "U-fixture-wrong-client", "U-fixture-bound"),
    ("REVOKED-CASE", "U-fixture-revoked", None),
    ("WRONG-ID", "U-fixture-wrong-id", None),
    ("NEW-CASE", "U-old-customer-role", "U-fixture-bound"),
])
def test_joined_historical_group_member_cannot_override_current_customer_binding(
    recipient_database, case_no, historical_joined_user, expected,
):
    connection, repo = recipient_database
    # Group history may remain after a binding replacement/revocation. It
    # cannot authorize a direct delivery to the former customer.
    connection.execute(
        "INSERT INTO line_order_group_participants VALUES (1, ?, 'customer', 'joined', ?)",
        (case_no, historical_joined_user),
    )
    before = connection.total_changes
    recipient = repo._resolve_recipient("client.bound_case", {"case_no": case_no})
    assert (recipient.identity.value if recipient else None) == expected
    assert connection.total_changes == before
