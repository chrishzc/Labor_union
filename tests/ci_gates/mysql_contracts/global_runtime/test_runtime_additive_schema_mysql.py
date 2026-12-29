"""Exercise real predecessor/current metadata, historic-data guard and exact DDL.

The disposable fixture is the only target. The backup proof is a synthetic
private gzip fixture; the updater's native Ubuntu test owns the actual
mysqldump/installation path.
"""
from contextlib import closing
import gzip
import hashlib
from pathlib import Path
import re
import runpy

import pymysql
import pytest

from scripts import apply_runtime_additive_schema as runtime
from scripts import check_runtime_database as gate
from scripts import migrate_preserved_database_additive_schema as migration
from scripts.matching_lifecycle_audit import read_matching_lifecycle_violations
from scripts.sql_statements import split_sql

ROOT = Path(__file__).resolve().parents[4]
LIFECYCLE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scheduling/test_matching_lifecycle_guards_mysql.py"))
disposable_database = LIFECYCLE["disposable_database"]
ARTIFACT = "1096_matching_lifecycle_guards.sql"


def _restore_guard_predecessor(cursor):
    old, new = migration._contract_signback_trigger_contracts(ARTIFACT)
    for name in new:
        cursor.execute(f"DROP TRIGGER IF EXISTS `{name}`")
    for artifact in ("98_caregiver_matching_plans.sql", "99a_caregiver_availability_locks.sql"):
        for statement in split_sql((ROOT / "db/schema_parts" / artifact).read_text(encoding="utf-8")):
            if (match := re.match(r"CREATE TRIGGER (\w+)\b", statement)) and match.group(1) in old:
                cursor.execute(statement)


def test_runtime_additive_uses_real_mysql_predecessor_audit_and_post_schema_gate(disposable_database, tmp_path, monkeypatch):
    config = gate.ReadOnlyRuntimeConfig({k: v for k, v in disposable_database.items() if k != "cursorclass"})
    database = disposable_database["database"]
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    backup_root = tmp_path / "backups"
    backup_root.mkdir(mode=0o700)
    backup = backup_root / "pre-update-fixture.sql.gz"
    backup.write_bytes(gzip.compress(b"synthetic disposable backup evidence; never a production archive"))
    backup.chmod(0o600)
    descriptor = migration._canonical_artifact_descriptor(ARTIFACT)

    def apply(*, old_release=ROOT, snapshot_path=None):
        return runtime.apply_runtime_migration(
            config, database, old_release=old_release, snapshot_path=snapshot_path,
            state_directory=state_root, backup_directory=backup_root,
        )

    def snapshot():
        return migration._schema_snapshot(config, database)

    def state():
        return migration.local_additive_descriptor_state(snapshot(), descriptor, ARTIFACT)

    # Already current requires no DDL, backup or journal. The same actual
    # database gate passes with its read-only connector after this operation.
    original = snapshot()
    assert apply() == {"status": "noop", "schema": "current"}
    assert snapshot()["sha256"] == original["sha256"]
    assert not list(state_root.glob("**/*.journal.jsonl"))

    with closing(pymysql.connect(**disposable_database)) as connection, connection.cursor() as cursor:
        _restore_guard_predecessor(cursor)
        assert state() == "absent"
        baseline = snapshot()["sha256"]
        # Even true canonical pending DDL must not run if the rollback release
        # does not already require these guards or when the backup is missing.
        with pytest.raises(runtime.RuntimeMigrationBlocked, match=runtime.NON_ADDITIVE):
            apply(old_release=None, snapshot_path=backup)
        assert snapshot()["sha256"] == baseline
        with pytest.raises(runtime.RuntimeMigrationBlocked, match="migration_snapshot_invalid"):
            apply()
        assert snapshot()["sha256"] == baseline

        # A real legacy orphan is committed while the old guards are active.
        _, plan, _, _, lock = LIFECYCLE["_seed"](cursor)
        LIFECYCLE["_supersede"](cursor, plan)
        connection.commit()
        assert any(row["violation"] == "orphan_availability_lock"
                   for row in read_matching_lifecycle_violations(config, database))
        before = snapshot()["sha256"]
        with pytest.raises(runtime.RuntimeMigrationBlocked, match="pre_migration_audit_failed"):
            apply(snapshot_path=backup)
        assert snapshot()["sha256"] == before
        assert not list(state_root.glob("**/*.journal.jsonl"))

        # Repair only our disposable fixture then apply the actual 1096 chain.
        LIFECYCLE["_release_days"](cursor, lock)
        LIFECYCLE["_release_lock"](cursor, lock)
        connection.commit()
        cursor.execute("SELECT COUNT(*) AS n FROM caregiver_availability_locks")
        row_count = cursor.fetchone()["n"]
        connection.commit()  # Release read metadata lock before another session performs DDL.
        assert apply(snapshot_path=backup) == {"status": "applied", "schema": "current", "statement_count": 10}
        assert state() == "exact"
        assert read_matching_lifecycle_violations(config, database) == []
        cursor.execute("SELECT COUNT(*) AS n FROM caregiver_availability_locks")
        assert cursor.fetchone()["n"] == row_count

    journal_files = list(state_root.glob("**/*.journal.jsonl"))
    assert len(journal_files) == 1
    release_id = journal_files[0].name.removeprefix(database + ".").removesuffix(".journal.jsonl")
    events = migration._local_read_events(state_root, database, release_id)
    assert events[0]["snapshot_sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()
    assert [x["state"] for x in events].count("statement_started") == 10
    assert [x["state"] for x in events].count("statement_verified") == 10
    assert events[-1]["state"] == "completed"
    journal_before = journal_files[0].read_bytes()
    assert apply() == {"status": "noop", "schema": "current"}
    assert journal_files[0].read_bytes() == journal_before
    # Same read-only gate used by the actual updater, not a stubbed plan.
    monkeypatch.setattr(gate, "configured_database", lambda **_kwargs: (config, database))
    assert gate.check_database(windows_production=True) == {
        "status": "passed", "connection": "passed", "schema": "current", "matching_lifecycle": "passed",
    }
