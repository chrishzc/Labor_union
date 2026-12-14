"""Fresh bootstrap and preserved-data upgrade must verify the same MySQL metadata."""

from __future__ import annotations

import os
from uuid import uuid4

from scripts.migrate_preserved_database_additive_schema import (
    DatabaseConfig,
    _schema_snapshot,
)


def test_schema_snapshot_keeps_constraint_evidence() -> None:
    """Spec 10 §4.2: retain all structural evidence used by the schema state gate."""
    assert os.environ.get("APP_ENV") == "test"
    assert os.environ.get("DB_DATABASE", "").startswith("lu_test_")
    host = os.environ["DB_HOST"]
    assert host == "127.0.0.1"
    config = DatabaseConfig(
        host, int(os.environ["DB_PORT"]), os.environ["DB_USER"], os.environ["DB_PASSWORD"]
    )
    schema, sibling = (f"lu_test_constraints_{uuid4().hex}" for _ in range(2))
    connection = config.connect()
    created: list[str] = []
    try:
        with connection.cursor() as cursor:
            for name, cutoff in ((schema, 10), (sibling, 20)):
                cursor.execute(f"CREATE DATABASE `{name}`")
                created.append(name)
                cursor.execute(
                    f"CREATE TABLE `{name}`.parent ("
                    "id int PRIMARY KEY, value int, "
                    f"CONSTRAINT price_check CHECK (value < {cutoff}), "
                    "CONSTRAINT explicit_not_enforced CHECK (value >= 0) NOT ENFORCED)"
                )
            cursor.execute(
                f"CREATE TABLE `{schema}`.child ("
                "id int PRIMARY KEY, parent_id int, label int, "
                "CONSTRAINT id_unique UNIQUE (label), "
                f"CONSTRAINT parent_fk FOREIGN KEY (parent_id) REFERENCES `{schema}`.parent (id))"
            )
            cursor.execute(
                "SELECT tc.table_name, tc.constraint_name, tc.constraint_type, "
                "tc.enforced, cc.check_clause "
                "FROM information_schema.table_constraints tc "
                "LEFT JOIN information_schema.check_constraints cc "
                "ON cc.constraint_schema=tc.constraint_schema AND cc.constraint_name=tc.constraint_name "
                "WHERE tc.constraint_schema=%s ORDER BY tc.table_name, tc.constraint_name",
                (schema,),
            )
            original = [{key.lower(): value for key, value in row.items()} for row in cursor.fetchall()]
        snapshot = _schema_snapshot(config, schema)
        assert snapshot["constraints"] == original
        by_name = {row["constraint_name"]: row for row in snapshot["constraints"]}
        assert by_name["PRIMARY"]["check_clause"] is None
        assert by_name["id_unique"]["constraint_type"] == "UNIQUE"
        assert by_name["parent_fk"]["constraint_type"] == "FOREIGN KEY"
        assert by_name["explicit_not_enforced"]["enforced"] == "NO"
        assert by_name["price_check"]["enforced"] == "YES"
        assert "10" in by_name["price_check"]["check_clause"]

        before = snapshot["sha256"]
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER TABLE `{schema}`.parent ALTER CHECK explicit_not_enforced ENFORCED")
        assert _schema_snapshot(config, schema)["sha256"] != before
    finally:
        try:
            with connection.cursor() as cursor:
                for name in reversed(created):
                    cursor.execute(f"DROP DATABASE `{name}`")
        finally:
            connection.close()
