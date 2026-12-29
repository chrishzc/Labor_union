"""Opt-in, backward-compatible schema migration for the Ubuntu updater.

This is not the replacement runner or the development fast path.  The
administrator's updater takes its database snapshot before invoking this hook.
The canonical read-only schema gate still runs after it.
"""

from __future__ import annotations

import argparse
import ast
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Mapping

STATE_DIRECTORY = Path("/var/lib/union-schema-migrate")
BACKUP_DIRECTORY = Path("/var/lib/union/backups")
SNAPSHOT_DATABASE = "union_db"
SNAPSHOT_SOCKET = Path("/run/mysqld/mysqld.sock")
LOCK_TIMEOUT_SECONDS = 5
DURATION_GUARD_MS = 30_000
NON_ADDITIVE = "non_additive_schema_change_requires_manual_migration"

_IDENT = r"`?[A-Za-z0-9_]+`?"
_TRIGGER = re.compile(
    rf"CREATE\s+TRIGGER\s+({_IDENT})\s+(BEFORE|AFTER)\s+"
    rf"(INSERT|UPDATE|DELETE)\s+ON\s+({_IDENT})\s+FOR\s+EACH\s+ROW\s+(.+)",
    re.I | re.S,
)
_DROP_TRIGGER = re.compile(rf"DROP\s+TRIGGER\s+IF\s+EXISTS\s+({_IDENT})", re.I)
_CREATE_TABLE = re.compile(
    rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({_IDENT})\s*\(", re.I
)
_ALTER = re.compile(rf"ALTER\s+TABLE\s+({_IDENT})\s+(.+)", re.I | re.S)
_INDEX_COLUMNS = rf"\(\s*{_IDENT}(?:\s*,\s*{_IDENT})*\s*\)"
_CREATE_INDEX = re.compile(
    rf"CREATE\s+INDEX\s+{_IDENT}\s+ON\s+({_IDENT})\s*{_INDEX_COLUMNS}", re.I,
)
_ADD_INDEX = re.compile(rf"ADD\s+(?:INDEX|KEY)\s+{_IDENT}\s*{_INDEX_COLUMNS}", re.I)
_LITERAL_STRING = r"'(?:''|[^'\\])*'"
_LITERAL = rf"(?:{_LITERAL_STRING}|[-+]?\d+(?:\.\d+)?|TRUE|FALSE)"
# A new column must be append-only and safe for older INSERTs that omit it.
# Expressions, constraints, generated columns and positional changes are not
# admitted solely on the strength of the development runner's broad classifier.
_ADD_COLUMN = re.compile(
    rf"ADD\s+COLUMN\s+({_IDENT})\s+"
    r"(?:TINYINT|SMALLINT|MEDIUMINT|INT|BIGINT|DECIMAL|CHAR|VARCHAR|TEXT|"
    r"TINYTEXT|MEDIUMTEXT|LONGTEXT|BINARY|VARBINARY|BLOB|TINYBLOB|"
    r"MEDIUMBLOB|LONGBLOB|DATE|DATETIME|TIME|TIMESTAMP|JSON|FLOAT|DOUBLE|BOOL|BOOLEAN)"
    r"(?:\s*\(\d+(?:\s*,\s*\d+)?\))?(?:\s+UNSIGNED)?"
    r"(?:\s+(NULL|NOT\s+NULL))?"
    rf"(?:\s+DEFAULT\s+(NULL|{_LITERAL}))?(?:\s+COMMENT\s+{_LITERAL_STRING})?",
    re.I,
)


class RuntimeMigrationBlocked(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RuntimePlan:
    journal_id: str
    fingerprint: str
    statements: tuple[str, ...]
    target_release_id: str


def _name(value: str) -> str:
    return value.strip("`").casefold()


def _trigger_contract(statement: str) -> tuple[str, str, str, str, str] | None:
    from scripts import migrate_preserved_database_additive_schema as canonical
    match = _TRIGGER.fullmatch(statement.strip())
    if match is None:
        return None
    name, timing, event, table, body = match.groups()
    return (_name(name), timing.upper(), event.upper(), _name(table),
            canonical._normalize_sql_contract(body))


def _old_runtime_trigger_contracts(old_release: Path) -> dict[str, tuple[str, ...]]:
    """Read only the rollback release's hashed fresh schema, not its executable code.

    The updater supplies its already installed, signature-verified release
    directory. A changed trigger must already be required by that release's
    own schema contract. Mere schema-only classification is not proof of
    rollback compatibility.
    """
    from scripts.sql_statements import split_sql

    if not old_release.is_absolute() or not old_release.is_dir():
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    root = old_release.resolve(strict=True)
    schema = Path("db/fresh_schema/labor_union_fresh_current.sql")
    manifest = schema.with_suffix(".json")
    for relative in (schema, manifest):
        if not (root / relative).resolve(strict=True).is_relative_to(root):
            raise RuntimeMigrationBlocked(NON_ADDITIVE)
    payload = json.loads((root / manifest).read_text(encoding="utf-8"))
    data = (root / schema).read_bytes()
    if (
        payload.get("contract") != "labor-union-compact-fresh-schema/v1"
        or hashlib.sha256(data).hexdigest() != payload.get("sql_sha256")
    ):
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    # The compact schema's canonical bindings distinguish a real release's
    # expected guards from a loose copy of a historical SQL artifact.
    from scripts.compact_fresh_schema import DEFAULT_ASSEMBLY_PATH
    from scripts.fresh_schema_policy import POLICY_PATH
    from scripts.verify_validation_schema_manifest import DEFAULT_MANIFEST_PATH
    bindings = {
        "assembly_sha256": DEFAULT_ASSEMBLY_PATH,
        "validation_manifest_sha256": DEFAULT_MANIFEST_PATH,
        "retirement_policy_sha256": POLICY_PATH,
    }
    from scripts.compact_fresh_schema import ROOT
    expected = payload.get("source_bindings")
    if not isinstance(expected, dict) or set(expected) != set(bindings):
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    for key, candidate_path in bindings.items():
        old_path = root / candidate_path.relative_to(ROOT)
        if not old_path.resolve(strict=True).is_relative_to(root):
            raise RuntimeMigrationBlocked(NON_ADDITIVE)
        if hashlib.sha256(old_path.read_bytes()).hexdigest() != expected[key]:
            raise RuntimeMigrationBlocked(NON_ADDITIVE)
    statements = split_sql(data.decode("utf-8"))
    if len(statements) != payload.get("statement_count"):
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    triggers = {}
    for statement in statements:
        if (contract := _trigger_contract(statement)) is not None:
            if contract[0] in triggers:
                raise RuntimeMigrationBlocked(NON_ADDITIVE)
            triggers[contract[0]] = contract
    return triggers


def _rollback_has_trigger_release(old_release: Path, entry: Mapping[str, Any]) -> bool:
    """The actual rollback release must contain the same validated release contract."""
    from scripts import migrate_preserved_database_additive_schema as canonical
    from shared_kernel.migration_release import load_migration_release_manifest

    path = canonical._local_manifest_path(entry["release_id"]).relative_to(canonical.ROOT)
    root = old_release.resolve(strict=True)
    old_manifest = (root / path).resolve(strict=True)
    if not old_manifest.is_relative_to(root):
        return False
    manifest = load_migration_release_manifest(old_manifest, root)
    return (manifest.release_id == entry["release_id"]
            and manifest.fingerprint == entry["release_fingerprint"])


def _rollback_owned_tables(old_release: Path) -> set[str]:
    """Read the signed rollback release's exact-gate table ownership contract.

    Parent-table ALTER artifacts own only their declared additions, whereas
    an old artifact owning a whole table rejects unknown extra columns/indexes.
    Without the old manifest selection, no production DDL is admitted.
    """
    from shared_kernel.migration_release import load_migration_release_manifest
    from scripts import migrate_preserved_database_additive_schema as canonical

    if not old_release.is_absolute() or not old_release.is_dir():
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    root = old_release.resolve(strict=True)
    script = root / "scripts/migrate_preserved_database_additive_schema.py"
    if not script.resolve(strict=True).is_relative_to(root):
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    tree = ast.parse(script.read_text(encoding="utf-8"))
    def literal(name):
        values = [ast.literal_eval(node.value) for node in tree.body
                  if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)]
        if len(values) != 1:
            raise RuntimeMigrationBlocked(NON_ADDITIVE)
        return values[0]
    filenames = literal("DEFAULT_RELEASE_MANIFESTS")
    baseline = literal("LOCAL_ADDITIVE_BASELINE_ARTIFACT")
    if (not isinstance(filenames, tuple) or not filenames
            or len(set(filenames)) != len(filenames)
            or baseline != canonical.LOCAL_ADDITIVE_BASELINE_ARTIFACT):
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    found = False
    owned = set()
    for filename in filenames:
        if not isinstance(filename, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.json", filename):
            raise RuntimeMigrationBlocked(NON_ADDITIVE)
        manifest_path = root / "db/migration_releases" / filename
        if not manifest_path.resolve(strict=True).is_relative_to(root):
            raise RuntimeMigrationBlocked(NON_ADDITIVE)
        manifest = load_migration_release_manifest(manifest_path, root)
        descriptors = manifest.owned_object_descriptors(root)
        for item in manifest.schema_artifacts:
            if item.artifact.name == baseline:
                found = True
            if found:
                owned.update(table.casefold() for table in descriptors[item.artifact.name]["tables"])
    if not found or not owned:
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    return owned


def _require_rollback_schema_compatibility(statements: tuple[str, ...], old_release: Path | None) -> None:
    """Reject additions that would prevent rollback from passing old schema-check."""
    if old_release is None:
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    owned = _rollback_owned_tables(old_release)
    for statement in statements:
        match = _ALTER.fullmatch(statement) or _CREATE_INDEX.fullmatch(statement) or _CREATE_TABLE.match(statement)
        if match is not None and _name(match[1]) in owned:
            # We cannot widen the predecessor's exact-table validator from the
            # candidate. Requiring manual migration is safer than discovering
            # the old process cannot start after readiness fails.
            raise RuntimeMigrationBlocked(NON_ADDITIVE)


def _safe_runtime_statements(
    pending: tuple[Mapping[str, Any], ...],
    snapshot: Mapping[str, Any],
    old_release: Path | None,
) -> tuple[str, ...]:
    """Classify the complete canonical chain before any DDL.

    Production deliberately does not inherit ALTER exceptions from the local
    runner: MODIFY/DROP CHECK/DROP INDEX/etc. are not automatically additive.
    """
    from scripts import migrate_preserved_database_additive_schema as canonical
    from scripts.sql_statements import split_sql

    known_tables = {_name(row["table_name"]) for row in snapshot["columns"]}
    added_tables: set[str] = set()
    known_columns = {(_name(row["table_name"]), _name(row["column_name"]))
                     for row in snapshot["columns"]}
    old_triggers = None
    result = []
    for entry in pending:
        artifact = entry["artifact"]
        path = canonical.ROOT / artifact["relative_path"]
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise RuntimeMigrationBlocked(NON_ADDITIVE)
        statements = split_sql(data.decode("utf-8"))
        if not statements:
            raise RuntimeMigrationBlocked(NON_ADDITIVE)

        # New table constraints may constrain old code deleting referenced
        # parent rows after restart/rollback. Allow only references internal to
        # the new schema, not newly imposed relationships to old tables.
        declared_tables = {
            _name(match[1]) for statement in statements
            if (match := _CREATE_TABLE.match(statement))
        }
        reference_tables = added_tables | declared_tables
        for index, statement in enumerate(statements):
            if "/*" in statement or "#" in statement:
                raise RuntimeMigrationBlocked(NON_ADDITIVE)
            # Reuse canonical loader's no-DML/effect gate, then narrow it.
            try:
                canonical._local_classify_statement(statement)
            except canonical.LocalAdditiveBlocked:
                raise RuntimeMigrationBlocked(NON_ADDITIVE) from None
            if match := _CREATE_TABLE.match(statement):
                table = _name(match[1])
                if table in known_tables or table in added_tables:
                    raise RuntimeMigrationBlocked(NON_ADDITIVE)
                _, closing = canonical._extract_parenthesized(statement, match.end() - 1)
                suffix = statement[closing + 1:].strip()
                if not re.fullmatch(
                    r"ENGINE\s*=\s*InnoDB(?:\s+(?:DEFAULT\s+)?CHARSET\s*=\s*utf8mb4)?"
                    r"(?:\s+COLLATE\s*=\s*utf8mb4_[A-Za-z0-9_]+)?",
                    suffix, re.I,
                ):
                    raise RuntimeMigrationBlocked(NON_ADDITIVE)
                for ref in re.finditer(rf"\bREFERENCES\s+({_IDENT})\s*\(", statement, re.I):
                    if _name(ref[1]) not in reference_tables:
                        raise RuntimeMigrationBlocked(NON_ADDITIVE)
                if len(re.findall(r"\bREFERENCES\b", statement, re.I)) != len(list(re.finditer(
                    rf"\bREFERENCES\s+({_IDENT})\s*\(", statement, re.I,
                ))):
                    raise RuntimeMigrationBlocked(NON_ADDITIVE)
                added_tables.add(table)
            elif match := _ALTER.fullmatch(statement):
                table, clauses = _name(match[1]), canonical._split_top_level(match[2])
                if table not in known_tables | added_tables or not clauses:
                    raise RuntimeMigrationBlocked(NON_ADDITIVE)
                for clause in clauses:
                    if column := _ADD_COLUMN.fullmatch(clause):
                        name, nullable, default = column.groups()
                        if (nullable and re.sub(r"\s+", "", nullable.upper()) == "NOTNULL"
                                and (default is None or default.upper() == "NULL")):
                            raise RuntimeMigrationBlocked(NON_ADDITIVE)
                        key = (table, _name(name))
                        if key in known_columns:
                            raise RuntimeMigrationBlocked(NON_ADDITIVE)
                        known_columns.add(key)
                    elif not _ADD_INDEX.fullmatch(clause):
                        raise RuntimeMigrationBlocked(NON_ADDITIVE)
            elif match := _CREATE_INDEX.fullmatch(statement):
                if _name(match[1]) not in known_tables | added_tables:
                    raise RuntimeMigrationBlocked(NON_ADDITIVE)
            else:
                drop = _DROP_TRIGGER.fullmatch(statement)
                trigger = (
                    _trigger_contract(statements[index + 1])
                    if drop is not None and index + 1 < len(statements)
                    else _trigger_contract(statement)
                )
                if (trigger is None or (drop is not None and trigger[0] != _name(drop[1]))):
                    raise RuntimeMigrationBlocked(NON_ADDITIVE)
                if trigger[3] not in known_tables | added_tables:
                    raise RuntimeMigrationBlocked(NON_ADDITIVE)
                # Canonical guard triggers can inspect data but must not invoke
                # procedures, dynamic SQL or file output.
                if re.search(
                    r"\b(?:CALL|EXECUTE|PREPARE|OUTFILE|DUMPFILE|LOAD_FILE|GET_LOCK|RELEASE_LOCK)\b"
                    r"|\bSET\s+(?:GLOBAL|SESSION|@)", trigger[4], re.I,
                ):
                    raise RuntimeMigrationBlocked(NON_ADDITIVE)
                if trigger[3] not in added_tables:
                    if old_release is None:
                        raise RuntimeMigrationBlocked(NON_ADDITIVE)
                    try:
                        if old_triggers is None:
                            old_triggers = _old_runtime_trigger_contracts(old_release)
                        compatible = (old_triggers.get(trigger[0]) == trigger
                                      and _rollback_has_trigger_release(old_release, entry))
                    except (OSError, ValueError, TypeError, canonical.UpgradeBlocked, canonical.LocalAdditiveBlocked):
                        raise RuntimeMigrationBlocked(NON_ADDITIVE) from None
                    if not compatible:
                        raise RuntimeMigrationBlocked(NON_ADDITIVE)
            result.append(statement)
    return tuple(result)


def _runtime_preview(config, source: str, old_release: Path | None) -> RuntimePlan:
    from scripts import migrate_preserved_database_additive_schema as canonical
    from scripts import update_local_database as updater

    if not canonical.database_exists(config, source):
        raise RuntimeMigrationBlocked(NON_ADDITIVE)
    entries = canonical._local_ordered_upgrade_entries()
    snapshot = canonical._schema_snapshot(config, source)
    try:
        details = canonical._ordered_schema_chain_preflight(config, source, snapshot, entries)
    except canonical.LocalAdditiveBlocked:
        raise RuntimeMigrationBlocked(NON_ADDITIVE) from None
    pending = tuple(entry for entry, item in zip(entries, details["artifacts"], strict=True)
                    if item["state"] in {"absent", "dependency_pending"})
    target_release = entries[-1]["release_id"]
    fingerprint = canonical.RELEASE_MANIFEST.fingerprint
    journal_id = "runtime-" + fingerprint
    if not pending:
        updater.require_current_database({
            **details,
            "status": "current",
            "release_id": target_release,
            "release_fingerprint": entries[-1]["release_fingerprint"],
            "pending_releases": [],
            "source_database": source,
        })
        return RuntimePlan(journal_id, fingerprint, (), target_release)
    try:
        statements = _safe_runtime_statements(pending, snapshot, old_release)
        _require_rollback_schema_compatibility(statements, old_release)
    except (OSError, ValueError, TypeError, KeyError, SyntaxError, canonical.UpgradeBlocked, canonical.LocalAdditiveBlocked):
        raise RuntimeMigrationBlocked(NON_ADDITIVE) from None
    return RuntimePlan(journal_id, fingerprint, statements, target_release)


def _require_zero_violations(config, database: str) -> None:
    from scripts.matching_lifecycle_audit import read_matching_lifecycle_violations
    try:
        rows = read_matching_lifecycle_violations(config, database)
    except Exception:
        raise RuntimeMigrationBlocked("pre_migration_audit_failed") from None
    if rows:
        raise RuntimeMigrationBlocked("pre_migration_audit_failed")


def _journal_directory(root: Path, *, required: bool) -> Path:
    """Only the root-owned systemd state directory may hold migration receipts."""
    if not root.exists() and not root.is_symlink():
        if required:
            raise RuntimeMigrationBlocked("migration_journal_untrusted")
        return root / "fast_additive"
    for directory in (root, root / "fast_additive"):
        if directory == root / "fast_additive" and not directory.exists() and not directory.is_symlink():
            continue
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise RuntimeMigrationBlocked("migration_journal_untrusted")
    return root / "fast_additive"


def _require_no_incomplete_journal(root: Path, source: str, *, required: bool) -> None:
    from scripts import migrate_preserved_database_additive_schema as canonical
    directory = _journal_directory(root, required=required)
    for path in directory.glob(f"{source}.runtime-*.journal.jsonl"):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise RuntimeMigrationBlocked("migration_journal_untrusted")
        prefix, suffix = f"{source}.", ".journal.jsonl"
        identity = path.name[len(prefix):-len(suffix)]
        events = canonical._local_read_events(root, source, identity)
        if not events or events[-1].get("state") != "completed":
            raise RuntimeMigrationBlocked("migration_incomplete_requires_manual_reconciliation")


def _snapshot_evidence(path: Path | None, directory: Path) -> dict[str, Any]:
    """Bind the updater's actual round-specific backup to the durable journal."""
    if (path is None or not path.is_absolute() or path.parent != directory
            or not re.fullmatch(r"pre-update-.*\.sql\.gz", path.name)):
        raise RuntimeMigrationBlocked("migration_snapshot_invalid")
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            info = os.fstat(fd)
            if (info.st_uid != os.geteuid() or info.st_gid != os.getegid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise RuntimeMigrationBlocked("migration_snapshot_invalid")
            backup_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            with os.fdopen(backup_fd, "rb") as handle:
                before = os.fstat(handle.fileno())
                if (not stat.S_ISREG(before.st_mode)
                        or before.st_uid != os.geteuid() or before.st_gid != os.getegid()
                        or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size <= 0
                        or not 0 <= time.time() - before.st_mtime <= 900):
                    raise RuntimeMigrationBlocked("migration_snapshot_invalid")
                # Check the full gzip trailer/CRC, without retaining or emitting
                # any decompressed SQL. The hook also has a hard runtime cap.
                with gzip.GzipFile(fileobj=handle) as compressed:
                    if not compressed.read(1024 * 1024):
                        raise RuntimeMigrationBlocked("migration_snapshot_invalid")
                    while compressed.read(1024 * 1024):
                        pass
                handle.seek(0)
                digest = hashlib.sha256()
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
                after = os.fstat(handle.fileno())
                readback = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                attrs = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
                if any(getattr(before, key) != getattr(value, key)
                       for key in attrs for value in (after, readback)):
                    raise RuntimeMigrationBlocked("migration_snapshot_invalid")
                return {"snapshot_sha256": digest.hexdigest(), "snapshot_size": before.st_size,
                        "snapshot_name": path.name, "snapshot_mtime_ns": before.st_mtime_ns}
        finally:
            os.close(fd)
    except (OSError, EOFError, ValueError):
        raise RuntimeMigrationBlocked("migration_snapshot_invalid") from None


def apply_runtime_migration(config, source: str, *, old_release: Path | None,
                            state_directory: Path, snapshot_path: Path | None = None,
                            backup_directory: Path = BACKUP_DIRECTORY,
                            lock_timeout_seconds: int = LOCK_TIMEOUT_SECONDS,
                            duration_guard_ms: int = DURATION_GUARD_MS) -> dict[str, Any]:
    """Execute only the fully admitted plan, with durable per-DDL progress.

    MySQL DDL implicitly commits. An uncertain failure is not rolled back by
    guessing or replaying DDL; the journal remains incomplete and blocks all
    subsequent automatic migrations until an administrator reconciles it.
    """
    from scripts import migrate_preserved_database_additive_schema as canonical
    from scripts.compact_fresh_schema import load_compact_plan

    if not 1 <= lock_timeout_seconds <= LOCK_TIMEOUT_SECONDS or not 1 <= duration_guard_ms <= DURATION_GUARD_MS:
        raise RuntimeMigrationBlocked("migration_bounds_invalid")
    # Bind the accepted release chain to the actual packaged compact schema.
    load_compact_plan()
    if source.casefold() in canonical.LOCAL_ADDITIVE_SYSTEM_DATABASES or not canonical.IDENTIFIER.fullmatch(source):
        raise RuntimeMigrationBlocked("migration_target_invalid")
    with canonical._local_maintenance_lock(config, source, lock_timeout_seconds):
        _require_no_incomplete_journal(state_directory, source, required=False)
        identity = canonical.server_identity(config, source)
        plan = _runtime_preview(config, source, old_release)
        _require_zero_violations(config, source)
        if not plan.statements:
            return {"status": "noop", "schema": "current"}
        _require_no_incomplete_journal(state_directory, source, required=True)
        backup = _snapshot_evidence(snapshot_path, backup_directory)
        # The preflight performed only reads. All statements and their ordering
        # have been admitted before entering the first write connection.
        journal = canonical._local_journal_path(state_directory, source, plan.journal_id)
        if journal.exists():
            # A completed exact plan may later drift; that requires manual
            # investigation, never automatic replay against a changed database.
            raise RuntimeMigrationBlocked("migration_incomplete_requires_manual_reconciliation")
        hashes = [hashlib.sha256(statement.encode("utf-8")).hexdigest() for statement in plan.statements]
        if canonical.server_identity(config, source) != identity:
            raise RuntimeMigrationBlocked("migration_target_invalid")
        # Repeat the live invariant immediately before DDL under the advisory lock.
        _require_zero_violations(config, source)
        journal_dir = _journal_directory(state_directory, required=True)
        journal_dir.mkdir(mode=0o700, exist_ok=True)
        root_fd = os.open(state_directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(root_fd)
        finally:
            os.close(root_fd)
        # Fix the mode independent of the caller's umask. A crash before the
        # first event leaves an empty but detectable incomplete file.
        fd = os.open(journal, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
        os.close(fd)
        def append(state, prior, **fields):
            event = canonical._local_append_event(
                state_directory, source, plan.journal_id, state, prior,
                plan_fingerprint=plan.fingerprint, **fields,
            )
            # Persist directory metadata as well as the journal's contents.
            fd = os.open(journal_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            return event

        event = append("baseline_captured", None, statement_hashes=hashes, **backup)
        started = time.monotonic()
        def remaining():
            value = int(duration_guard_ms - (time.monotonic() - started) * 1000)
            if value <= 0:
                raise RuntimeMigrationBlocked("migration_duration_exceeded_manual_reconciliation")
            return value

        for ordinal, statement in enumerate(plan.statements, 1):
            # Every DDL gets a client timeout bounded by the remaining total
            # budget, not a separate 30s allowance per statement.
            connection = canonical._local_connect(config, source, remaining())
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET SESSION transaction_read_only=OFF")
                    cursor.execute("SET SESSION lock_wait_timeout=%s", (lock_timeout_seconds,))
                    cursor.execute("SET SESSION innodb_lock_wait_timeout=%s", (lock_timeout_seconds,))
                    event = append("statement_started", event, ordinal=ordinal, statement_sha256=hashes[ordinal - 1])
                    remaining()
                    cursor.execute(statement)
                    event = append("statement_verified", event, ordinal=ordinal, statement_sha256=hashes[ordinal - 1])
                    remaining()
            finally:
                connection.close()
        # The same authoritative descriptor preview checks exact state after
        # applying. No local-development backup, procedure repair or data
        # backfill is invoked as a hidden side effect.
        if _runtime_preview(config, source, old_release).statements:
            raise RuntimeMigrationBlocked("migration_verification_failed_manual_reconciliation")
        _require_zero_violations(config, source)
        append("completed", event, statement_count=len(hashes))
        return {"status": "applied", "schema": "current", "statement_count": len(hashes)}


def _production_config():
    from scripts.check_runtime_database import configured_database
    from scripts.nas_database_maintenance import restore_startup_blocked

    import pymysql
    if os.geteuid() != 0 or os.getegid() != 0:
        raise RuntimeMigrationBlocked("migration_target_invalid")
    config, source = configured_database(windows_production=True)
    # The standard snapshot hook exports exactly union_db through this socket.
    # Never write a differently configured database/server that it did not back up.
    if source != SNAPSHOT_DATABASE or config.port != 3306 or restore_startup_blocked(config.host, config.port, source):
        raise RuntimeMigrationBlocked("migration_target_invalid")

    def identity(connection):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT DATABASE() AS database_name, @@server_uuid AS server_uuid")
                row = cursor.fetchone()
            if not row or row.get("database_name") != source or not row.get("server_uuid"):
                raise RuntimeMigrationBlocked("migration_target_invalid")
            return row["server_uuid"]
        finally:
            connection.close()

    # The same root socket principal as the snapshot performs only a read
    # against the standard socket. All schema writes use migration.env.
    try:
        tcp_identity = identity(config.connect(source))
        socket_identity = identity(pymysql.connect(
            unix_socket=str(SNAPSHOT_SOCKET), user="root", database=source,
            cursorclass=pymysql.cursors.DictCursor, autocommit=True,
            connect_timeout=5, read_timeout=5, write_timeout=5,
            init_command="SET SESSION transaction_read_only=ON",
        ))
    except Exception:
        raise RuntimeMigrationBlocked("migration_target_invalid") from None
    if tcp_identity != socket_identity:
        raise RuntimeMigrationBlocked("migration_target_invalid")
    return config, source


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--windows-production", action="store_true")
    parser.add_argument("--lock-timeout-seconds", type=int, default=LOCK_TIMEOUT_SECONDS)
    parser.add_argument("--duration-guard-ms", type=int, default=DURATION_GUARD_MS)
    parser.add_argument("--old-release")
    parser.add_argument("--snapshot")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if not args.windows_production:
            raise RuntimeMigrationBlocked("migration_profile_required")
        # Import-time/runtime provider errors may include credentials or SQL.
        # Only emit a fixed vocabulary JSON result, not exception text, nested
        # error details, connection names, raw environment or tracebacks.
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            config, source = _production_config()
            old = args.old_release if args.old_release is not None else os.getenv("UNION_OLD_RELEASE")
            snapshot = args.snapshot if args.snapshot is not None else os.getenv("UNION_SCHEMA_SNAPSHOT")
            result = apply_runtime_migration(
                config, source, old_release=Path(old) if old else None,
                state_directory=STATE_DIRECTORY,
                snapshot_path=Path(snapshot) if snapshot else None,
                lock_timeout_seconds=args.lock_timeout_seconds,
                duration_guard_ms=args.duration_guard_ms,
            )
    except RuntimeMigrationBlocked as exc:
        safe_reasons = {
            NON_ADDITIVE, "pre_migration_audit_failed", "migration_bounds_invalid",
            "migration_target_invalid", "migration_journal_untrusted", "migration_snapshot_invalid",
            "migration_incomplete_requires_manual_reconciliation",
            "migration_duration_exceeded_manual_reconciliation",
            "migration_verification_failed_manual_reconciliation", "migration_profile_required",
        }
        result = {"status": "blocked", "reason": (
            exc.reason if exc.reason in safe_reasons else "migration_failed_check_manual_reconciliation"
        )}
    except Exception:
        result = {"status": "blocked", "reason": "migration_failed_check_manual_reconciliation"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"noop", "applied"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
