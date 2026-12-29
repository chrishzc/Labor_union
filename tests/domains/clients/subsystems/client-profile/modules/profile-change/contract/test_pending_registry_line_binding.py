"""Pending client registry shows the same effective LINE identity as other views."""

import sqlite3

import pytest

from infrastructure.mysql.client_registry_query_repository import MySqlClientRegistryQueryRepository


class _Cursor:
    def __init__(self, connection):
        self.cursor = connection.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.cursor.close()

    def execute(self, sql, parameters):
        self.cursor.execute(sql.replace(
            "CAST(c.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci",
            "CAST(c.id AS TEXT)",
        ).replace("%s", "?"), parameters)

    def fetchone(self):
        return dict(self.cursor.fetchone())

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]


class _Connection:
    def __init__(self, connection):
        self.connection = connection

    def cursor(self):
        return _Cursor(self.connection)


@pytest.mark.parametrize("owner_user,role,binding_status,reference,binding_user,expected", [
    ("U-synthetic-owner", "customer", "bound", "1", "U-synthetic-owner", True),
    ("U-synthetic-owner", None, None, None, None, False),
    (None, "customer", "bound", "1", "U-synthetic-owner", False),
    ("U-synthetic-owner", "customer", "bound", "1", "U-other", False),
    ("U-synthetic-owner", "staff", "bound", "1", "U-synthetic-owner", False),
    ("U-synthetic-owner", "customer", "bound", "2", "U-synthetic-owner", False),
    ("U-synthetic-owner", "customer", "revoked", "1", "U-synthetic-owner", False),
    ("U-synthetic-owner", "customer", "revocation_pending", "1", "U-synthetic-owner", False),
    ("U-synthetic-owner", "customer", "pending_review", "1", "U-synthetic-owner", False),
])
def test_pending_registry_requires_bound_customer_identity_matching_owner(
    owner_user, role, binding_status, reference, binding_user, expected,
):
    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            CREATE TABLE clients(id INTEGER, name TEXT, phone TEXT, identity_status TEXT,
                created_at TEXT, case_no TEXT, line_user_id TEXT);
            CREATE TABLE orders(client_id INTEGER, case_no TEXT);
            CREATE TABLE provisional_client_registrations(id INTEGER, client_id INTEGER, approved_at_utc TEXT);
            CREATE TABLE beclass_records(client_id INTEGER);
            CREATE TABLE line_identity_role_bindings(
                subject_type TEXT, binding_status TEXT, subject_reference TEXT, line_user_id TEXT);
        """)
        connection.execute(
            "INSERT INTO clients VALUES (1, '測試客戶', NULL, '一般市民', '2026-12-29', NULL, ?)",
            (owner_user,),
        )
        if role:
            connection.execute("INSERT INTO line_identity_role_bindings VALUES (?, ?, ?, ?)",
                               (role, binding_status, reference, binding_user))
        result = MySqlClientRegistryQueryRepository(
            _Connection(connection)
        ).list_approved_pending_case_citizens(query="測試客戶")
        assert result["total"] == 1
        assert len(result["items"]) == 1
        assert result["items"][0]["line_bound"] is expected
        assert "line_user_id" not in result["items"][0]
