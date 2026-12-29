"""Opt-in runtime DDL admits a fully classified and rollback-compatible chain."""
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from scripts import apply_runtime_additive_schema as runtime
from scripts import migrate_preserved_database_additive_schema as canonical

ROOT = Path(__file__).resolve().parents[4]
SNAPSHOT = {"columns": [{"table_name": "clients", "column_name": "id"}]}


def _entry(tmp_path, name, sql):
    file = tmp_path / name
    file.write_text(sql, encoding="utf-8")
    return {
        "release_id": name,
        "release_fingerprint": hashlib.sha256(name.encode()).hexdigest(),
        "artifact": {"name": name, "relative_path": str(file), "sha256": hashlib.sha256(file.read_bytes()).hexdigest()},
        "data_effect": "schema_only",
        "descriptor": {},
        "backfill_ids": (),
    }


@pytest.mark.parametrize("sql", [
    "ALTER TABLE clients ADD COLUMN district VARCHAR(20) NULL COMMENT 'area'",
    "ALTER TABLE clients ADD COLUMN flags INT NOT NULL DEFAULT 0, ADD INDEX idx_flags (flags)",
    "CREATE INDEX idx_clients_id ON clients (id)",
    "CREATE TABLE new_case_notes (id BIGINT PRIMARY KEY, note TEXT) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
])
def test_safe_runtime_policy_accepts_bounded_additions(tmp_path, sql):
    assert runtime._safe_runtime_statements((_entry(tmp_path, "new.sql", sql),), SNAPSHOT, None) == (sql,)


@pytest.mark.parametrize("sql", [
    "DROP TABLE clients",
    "ALTER TABLE clients DROP COLUMN id, ADD COLUMN test INT NULL",
    "ALTER TABLE clients MODIFY COLUMN id INT NOT NULL",
    "ALTER TABLE clients ADD COLUMN new_test INT NOT NULL",
    "ALTER TABLE clients ADD COLUMN new_test INT NOT\tNULL",
    "ALTER TABLE clients ADD COLUMN new_test INT NULL FIRST",
    "ALTER TABLE clients ADD UNIQUE INDEX idx (id)",
    "ALTER TABLE clients ADD COLUMN new_test INT NULL, DROP INDEX old_index",
    "ALTER TABLE clients ADD CHECK (id > 0)",
    "CREATE UNIQUE INDEX idx ON clients (id)",
    "CREATE TABLE new_case_notes (id BIGINT PRIMARY KEY, FOREIGN KEY (id) REFERENCES clients(id)) ENGINE=InnoDB",
    "CREATE TABLE new_case_notes (id INT) ENGINE=FEDERATED",
    "CREATE TABLE new_case_notes SELECT * FROM clients",
    "UPDATE clients SET id=1",
    "DROP TRIGGER IF EXISTS before_update",
    "CREATE TRIGGER new_guard BEFORE UPDATE ON clients FOR EACH ROW SET NEW.id=OLD.id",
    "CREATE TRIGGER mutate BEFORE UPDATE ON clients FOR EACH ROW CALL side_effect()",
])
def test_runtime_policy_rejects_unsafe_or_unknown_changes(tmp_path, sql):
    with pytest.raises(runtime.RuntimeMigrationBlocked) as raised:
        runtime._safe_runtime_statements((_entry(tmp_path, "bad.sql", sql),), SNAPSHOT, None)
    assert raised.value.reason == runtime.NON_ADDITIVE


def test_real_1091_nullable_field_is_runtime_additive():
    entry = next(e for e in canonical._local_ordered_upgrade_entries() if e["artifact"]["name"] == "1091_client_district.sql")
    statements = runtime._safe_runtime_statements((entry,), SNAPSHOT, None)
    assert len(statements) == 1 and "ADD COLUMN district" in statements[0]


def test_actual_1096_requires_rollback_contract_not_trigger_verb(tmp_path):
    entry = next(e for e in canonical._local_ordered_upgrade_entries() if e["artifact"]["name"] == "1096_matching_lifecycle_guards.sql")
    snapshot = {"columns": [{"table_name": table, "column_name": "id"} for table in (
        "caregiver_matching_plans", "caregiver_availability_locks", "caregiver_availability_lock_days",
    )]}
    assert len(runtime._safe_runtime_statements((entry,), snapshot, ROOT)) == 10
    with pytest.raises(runtime.RuntimeMigrationBlocked, match=runtime.NON_ADDITIVE):
        runtime._safe_runtime_statements((entry,), snapshot, None)
    # A copied historical SQL artifact is not the installed rollback contract.
    with pytest.raises(runtime.RuntimeMigrationBlocked, match=runtime.NON_ADDITIVE):
        runtime._safe_runtime_statements((entry,), snapshot, tmp_path)


def test_whole_chain_is_classified_before_any_write(tmp_path, monkeypatch):
    baseline = _entry(tmp_path, "baseline.sql", "CREATE TABLE baseline (id INT) ENGINE=InnoDB")
    good = _entry(tmp_path, "good.sql", "ALTER TABLE clients ADD COLUMN ok INT NULL")
    bad = _entry(tmp_path, "bad.sql", "ALTER TABLE clients DROP COLUMN id")
    monkeypatch.setattr(canonical, "_local_ordered_upgrade_entries", lambda: (baseline, good, bad))
    monkeypatch.setattr(canonical, "_schema_snapshot", lambda *_: SNAPSHOT)
    monkeypatch.setattr(canonical, "local_additive_target_state",
        lambda _config, _source, name, *_args, **_kwargs:
        {"state": "exact" if name == "baseline.sql" else "absent"})
    monkeypatch.setattr(canonical, "database_exists", lambda *_: True)
    monkeypatch.setattr(canonical, "server_identity", lambda *_: {"server": "fixture"})

    @contextmanager
    def fake_lock(*_):
        yield None
    monkeypatch.setattr(canonical, "_local_maintenance_lock", fake_lock)

    config = Mock()
    config.connect.side_effect = AssertionError("must not attempt write connection")
    with pytest.raises(runtime.RuntimeMigrationBlocked, match=runtime.NON_ADDITIVE):
        runtime.apply_runtime_migration(config, "lu_test_never_write", old_release=None, state_directory=tmp_path)
    config.connect.assert_not_called()
    assert not (tmp_path / "fast_additive").exists()


def test_replacement_backfill_rejected_before_safe_earlier_statement(tmp_path, monkeypatch):
    baseline = _entry(tmp_path, "baseline.sql", "CREATE TABLE baseline (id INT) ENGINE=InnoDB")
    good = _entry(tmp_path, "good.sql", "ALTER TABLE clients ADD COLUMN ok INT NULL")
    bad = _entry(tmp_path, "bad.sql", "ALTER TABLE clients ADD COLUMN bad INT NULL")
    bad["backfill_ids"] = ("business_backfill",)
    monkeypatch.setattr(canonical, "_local_ordered_upgrade_entries", lambda: (baseline, good, bad))
    monkeypatch.setattr(canonical, "_schema_snapshot", lambda *_: SNAPSHOT)
    monkeypatch.setattr(canonical, "local_additive_target_state",
        lambda _config, _source, name, *_args, **_kwargs:
        {"state": "exact" if name == "baseline.sql" else "absent"})
    monkeypatch.setattr(canonical, "database_exists", lambda *_: True)
    with pytest.raises(runtime.RuntimeMigrationBlocked, match=runtime.NON_ADDITIVE):
        runtime._runtime_preview(Mock(), "lu_test_never_write", None)


def _backup(directory):
    directory.mkdir(mode=0o700)
    path = directory / "pre-update-fixture.sql.gz"
    path.write_bytes(gzip.compress(b"synthetic-only"))
    path.chmod(0o600)
    return path


def test_snapshot_evidence_rejects_untrusted_or_stale_path(tmp_path):
    directory = tmp_path / "backups"
    backup = _backup(directory)
    result = runtime._snapshot_evidence(backup, directory)
    assert result["snapshot_sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()
    symlink = directory / "pre-update-other.sql.gz"
    symlink.symlink_to(backup)
    for path in (None, symlink, tmp_path / backup.name):
        with pytest.raises(runtime.RuntimeMigrationBlocked, match="migration_snapshot_invalid"):
            runtime._snapshot_evidence(path, directory)
    backup.chmod(0o644)
    with pytest.raises(runtime.RuntimeMigrationBlocked, match="migration_snapshot_invalid"):
        runtime._snapshot_evidence(backup, directory)
    backup.chmod(0o600)
    os.utime(backup, (1, 1))
    with pytest.raises(runtime.RuntimeMigrationBlocked, match="migration_snapshot_invalid"):
        runtime._snapshot_evidence(backup, directory)


def test_main_never_prints_provider_error_or_credentials(monkeypatch, capsys):
    def failed():
        print("DB_PASSWORD=must-not-appear")
        print("credential string 12345", file=sys.stderr)
        raise ValueError("database user and secret")
    monkeypatch.setattr(runtime, "_production_config", failed)
    monkeypatch.setattr(sys, "argv", ["runtime", "--windows-production"])
    monkeypatch.setattr(runtime.os, "umask", lambda _: None)
    assert runtime.main() == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {
        "status": "blocked", "reason": "migration_failed_check_manual_reconciliation",
    }
    assert out.err == ""


def test_cli_explicit_paths_precede_environment_file_values(monkeypatch, capsys):
    fake = Mock(return_value={"status": "noop", "schema": "current"})
    monkeypatch.setattr(runtime, "_production_config", lambda: ("config", "union_db"))
    monkeypatch.setattr(runtime, "apply_runtime_migration", fake)
    monkeypatch.setenv("UNION_OLD_RELEASE", "/untrusted/old")
    monkeypatch.setenv("UNION_SCHEMA_SNAPSHOT", "/untrusted/snapshot")
    monkeypatch.setattr(sys, "argv", ["runtime", "--windows-production", "--old-release", "/trusted/old",
                                     "--snapshot", "/trusted/snapshot"])
    monkeypatch.setattr(runtime.os, "umask", lambda _: None)
    assert runtime.main() == 0
    assert fake.call_args.kwargs["old_release"] == Path("/trusted/old")
    assert fake.call_args.kwargs["snapshot_path"] == Path("/trusted/snapshot")
    assert json.loads(capsys.readouterr().out) == {"status": "noop", "schema": "current"}


def test_interrupted_journal_prevents_new_automatic_ddl(tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    journal = canonical._local_journal_path(root, "lu_test_runtime", "runtime-prior")
    journal.parent.mkdir(mode=0o700)
    canonical._local_append_event(root, "lu_test_runtime", "runtime-prior", "statement_started")
    journal.chmod(0o600)
    with pytest.raises(runtime.RuntimeMigrationBlocked, match="migration_incomplete_requires_manual_reconciliation"):
        runtime._require_no_incomplete_journal(root, "lu_test_runtime", required=True)


def test_explicit_empty_snapshot_cannot_pick_up_stale_env(monkeypatch, capsys):
    fake = Mock(return_value={"status": "noop", "schema": "current"})
    monkeypatch.setattr(runtime, "_production_config", lambda: ("config", "union_db"))
    monkeypatch.setattr(runtime, "apply_runtime_migration", fake)
    monkeypatch.setenv("UNION_SCHEMA_SNAPSHOT", "/untrusted/stale")
    monkeypatch.setattr(sys, "argv", ["runtime", "--windows-production", "--snapshot", ""])
    monkeypatch.setattr(runtime.os, "umask", lambda _: None)
    assert runtime.main() == 0
    assert fake.call_args.kwargs["snapshot_path"] is None


def test_cli_clean_noop_is_exact_json(monkeypatch, capsys):
    monkeypatch.setattr(runtime, "_production_config", lambda: ("config", "union_db"))
    monkeypatch.setattr(runtime, "apply_runtime_migration", lambda *_a, **_k: {"status": "noop", "schema": "current"})
    monkeypatch.setattr(sys, "argv", ["runtime", "--windows-production"])
    monkeypatch.setattr(runtime.os, "umask", lambda _: None)
    assert runtime.main() == 0
    assert json.loads(capsys.readouterr().out) == {"status": "noop", "schema": "current"}


def test_rollback_manifest_exact_owner_rejects_additions_to_owned_table():
    owned = runtime._rollback_owned_tables(ROOT)
    assert "clients" not in owned
    assert "non_citizen_case_sequences" in owned
    for statement in (
        "ALTER TABLE clients ADD COLUMN safe_test INT NULL",
        "CREATE INDEX idx_safe_test ON clients (id)",
        "CREATE TABLE future_safe_table (id INT) ENGINE=InnoDB",
    ):
        runtime._require_rollback_schema_compatibility((statement,), ROOT)
    for statement in (
        "ALTER TABLE non_citizen_case_sequences ADD COLUMN safe_test INT NULL",
        "CREATE INDEX idx_safe_test ON non_citizen_case_sequences (roc_year)",
    ):
        with pytest.raises(runtime.RuntimeMigrationBlocked, match=runtime.NON_ADDITIVE):
            runtime._require_rollback_schema_compatibility((statement,), ROOT)
    with pytest.raises(runtime.RuntimeMigrationBlocked, match=runtime.NON_ADDITIVE):
        runtime._require_rollback_schema_compatibility(("CREATE TABLE future_safe_table (id INT) ENGINE=InnoDB",), None)


def test_truncated_snapshot_is_rejected(tmp_path):
    directory = tmp_path / "backups"
    backup = _backup(directory)
    backup.write_bytes(backup.read_bytes()[:-4])
    with pytest.raises(runtime.RuntimeMigrationBlocked, match="migration_snapshot_invalid"):
        runtime._snapshot_evidence(backup, directory)
