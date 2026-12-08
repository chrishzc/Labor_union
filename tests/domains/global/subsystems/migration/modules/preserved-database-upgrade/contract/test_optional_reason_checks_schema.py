"""Verify 1092 optional-reason CHECK relaxations stay bound to their predecessors."""
from copy import deepcopy
from pathlib import Path
import pytest

from scripts import migrate_preserved_database_additive_schema as migration
from scripts.schema_assembly import load_schema_assembly
from shared_kernel.migration_release import load_migration_release_manifest

ROOT = Path(__file__).resolve().parents[8]
ARTIFACT = "1092_optional_reason_checks.sql"
MANIFEST = ROOT / "db/migration_releases/labor_union_2026_12_08_optional_reason_checks_v1.json"

PREDECESSORS = {
    ("client_finance_noncash_events", "chk_client_noncash_reason"):
        migration._canonical_artifact_descriptor("1064_accounting_difference_resolution.sql")["checks"][
            ("client_finance_noncash_events", "chk_client_noncash_reason")
        ],
    ("staff_recovery_noncash_events", "chk_staff_noncash_reason"):
        migration._canonical_artifact_descriptor("1064_accounting_difference_resolution.sql")["checks"][
            ("staff_recovery_noncash_events", "chk_staff_noncash_reason")
        ],
    ("finance_case_accounting_markers", "chk_finance_case_marker_text"):
        migration._canonical_artifact_descriptor("1063_finance_case_accounting_markers.sql")["checks"][
            ("finance_case_accounting_markers", "chk_finance_case_marker_text")
        ],
    ("finance_case_arrangement_events", "chk_finance_arrangement_text"):
        migration._canonical_artifact_descriptor("1066_finance_case_arrangements.sql")["checks"][
            ("finance_case_arrangement_events", "chk_finance_arrangement_text")
        ],
    ("scheduling_leave_substitution_batches", "chk_scheduling_leave_batch_identity"):
        migration._holiday_180_batch_check_clause(),
}


def _snapshot():
    descriptor = migration._canonical_artifact_descriptor(ARTIFACT)
    columns = [
        dict(table_name=table, column_name=name, **column)
        for table, table_columns in descriptor["parent_columns"].items()
        for name, column in table_columns.items()
    ]
    constraints = [
        dict(
            table_name=key[0],
            constraint_name=key[1],
            constraint_type="CHECK",
            enforced="YES",
            check_clause=clause,
        )
        for key, clause in descriptor["checks"].items()
    ]
    return descriptor, dict(
        columns=columns,
        indexes=[],
        foreign_keys=[],
        key_columns=[],
        constraints=constraints,
        triggers=[],
        views=[],
        show_create_tables={},
    )


def test_optional_reason_checks_release_descriptor_and_sql_are_bound() -> None:
    release = load_migration_release_manifest(MANIFEST, ROOT)
    owned = release.owned_object_descriptors(ROOT)[ARTIFACT]
    canonical = migration._canonical_artifact_descriptor(ARTIFACT)
    assert owned["parent_columns"] == canonical["parent_columns"]
    assert {
        key: migration._normalize_check_contract(value)
        for key, value in owned["checks"].items()
    } == {
        key: migration._normalize_check_contract(value)
        for key, value in canonical["checks"].items()
    }
    schema_path = ROOT / "db/schema_parts" / ARTIFACT
    assert schema_path in load_schema_assembly().active_artifact_paths
    assert any(entry["artifact"]["name"] == ARTIFACT for entry in migration._local_ordered_upgrade_entries())
    statements = migration.split_sql(schema_path.read_text(encoding="utf-8"))
    assert len(statements) == 5
    assert all(migration._local_classify_statement(stmt) == "alter_add_only" for stmt in statements)
    with pytest.raises(migration.LocalAdditiveBlocked):
        migration._local_classify_statement(
            "ALTER TABLE client_finance_noncash_events DROP CHECK chk_client_noncash_amount"
        )


@pytest.mark.parametrize("preserve_data", [False, True], ids=["local", "preserve-data"])
def test_optional_reason_checks_classify_exact_predecessor_partial_and_drift(preserve_data: bool) -> None:
    descriptor, current = _snapshot()
    released = migration.RELEASE_MANIFEST.descriptors[ARTIFACT]

    def state(value):
        if preserve_data:
            return migration._release_descriptor_metadata_state(value, ARTIFACT, released)
        return migration.local_additive_descriptor_state(value, descriptor, ARTIFACT)

    assert state(current) == "exact"

    old = deepcopy(current)
    for row in old["constraints"]:
        row["check_clause"] = PREDECESSORS[(row["table_name"], row["constraint_name"])]
    assert state(old) == "absent"

    legacy_120 = deepcopy(old)
    for row in legacy_120["constraints"]:
        if row["table_name"] == "scheduling_leave_substitution_batches":
            row["check_clause"] = migration._canonical_artifact_descriptor("120_leave_substitution_workflow.sql")[
                "checks"
            ][("scheduling_leave_substitution_batches", "chk_scheduling_leave_batch_identity")]
    assert state(legacy_120) == "absent"

    partial = deepcopy(current)
    partial["constraints"][0]["check_clause"] = PREDECESSORS[("client_finance_noncash_events", "chk_client_noncash_reason")]
    assert state(partial) == "partial"

    missing_check = deepcopy(current)
    missing_check["constraints"] = missing_check["constraints"][1:]
    assert state(missing_check) == "partial"

    missing_col = deepcopy(current)
    missing_col["columns"] = missing_col["columns"][1:]
    assert state(missing_col) == "partial"

    for field, value in [("check_clause", "CHAR_LENGTH(reason) > 5"), ("enforced", "NO"), ("constraint_type", "UNIQUE")]:
        drift = deepcopy(current)
        drift["constraints"][0][field] = value
        assert state(drift) == "drift"

    col_drift = deepcopy(current)
    col_drift["columns"][0]["column_type"] = "varchar(190)"
    assert state(col_drift) == "drift"


def test_predecessor_parts_accept_relaxed_1092_check_clauses() -> None:
    canonical = migration._canonical_artifact_descriptor(ARTIFACT)
    for part, table in [
        ("1063_finance_case_accounting_markers.sql", "finance_case_accounting_markers"),
        ("1064_accounting_difference_resolution.sql", "client_finance_noncash_events"),
        ("1064_accounting_difference_resolution.sql", "staff_recovery_noncash_events"),
        ("1066_finance_case_arrangements.sql", "finance_case_arrangement_events"),
        ("120_leave_substitution_workflow.sql", "scheduling_leave_substitution_batches"),
    ]:
        allowed = migration._allowed_later_artifact_checks(part)
        matching_keys = [key for key in canonical["checks"] if key[0] == table]
        assert matching_keys
        for key in matching_keys:
            assert migration._normalize_check_contract(canonical["checks"][key]) in {
                migration._normalize_check_contract(clause) for clause in allowed[key]
            }


def test_faq_guard_reconcile_journal_allows_executed_post_1088_parts_on_schema_complete(tmp_path, monkeypatch) -> None:
    part = ROOT / "db/schema_parts" / migration._FAQ_PERMANENT_DELETE_GUARD_ARTIFACT
    drop_sql, create_sql = migration._faq_guard_statements(part)
    pred_trigger, succ_trigger = migration._faq_permanent_delete_guard_contracts()
    pred_trigger = {"trigger_name": migration._FAQ_PERMANENT_DELETE_TRIGGER, **pred_trigger}
    succ_trigger = {"trigger_name": migration._FAQ_PERMANENT_DELETE_TRIGGER, **succ_trigger}

    monkeypatch.setattr(
        migration,
        "_owned_classification",
        lambda snap, **_kw: {
            migration._FAQ_PERMANENT_DELETE_GUARD_ARTIFACT: (
                "absent"
                if any(row == pred_trigger for row in snap["triggers"])
                else "exact"
            )
        },
    )

    def snapshot(trigger_row, check_clause):
        payload = {
            "columns": [],
            "indexes": [],
            "foreign_keys": [],
            "key_columns": [],
            "constraints": [
                {
                    "table_name": "client_finance_noncash_events",
                    "constraint_name": "chk_client_noncash_reason",
                    "constraint_type": "CHECK",
                    "enforced": "YES",
                    "check_clause": check_clause,
                }
            ],
            "triggers": [trigger_row],
            "views": [],
            "show_create_tables": {},
        }
        payload["sha256"] = migration._sha256_bytes(migration._canonical_json(payload))
        return payload

    receipt_path = tmp_path / "op.json"
    candidate_identity = {"database": "lu_test_cand", "server": "srv"}
    plan = {
        "candidate_exists": False,
        "release_id": "rel-1",
        "release_fingerprint": "f" * 64,
        "plan_fingerprint": "p" * 64,
        "backfills": [{"backfill_id": "shared-line-faq-cutover-v1"}],
        "source": {"database": "lu_test_src", "server": "srv"},
        "source_data": {},
    }
    receipt = {
        "kind": "preserved_database_upgrade",
        "status": "schema_applied",
        "phase": "schema_complete",
        "restored_at": "2026-12-08T00:00:00Z",
        "release_id": "rel-1",
        "plan_release_fingerprint": "f" * 64,
        "source": plan["source"],
        "candidate": candidate_identity,
        "restored_data": {},
        "source_dump": {"database": "lu_test_src", "server": "srv", "sha256": "a" * 64},
        "schema_steps": [],
    }
    op_fp = migration._faq_guard_operation_fingerprint(plan, receipt, receipt_path, candidate_identity)
    before_1088 = snapshot(pred_trigger, "CHAR_LENGTH(TRIM(reason)) > 0")
    after_1092 = snapshot(succ_trigger, "CHAR_LENGTH(reason) <= 500")
    receipt["schema_steps"] = [
        {
            "part": part.name,
            "index": 1,
            "status": "applied",
            "before_part_state": "absent",
            "statement_sha256": migration._sha256_bytes(drop_sql.encode("utf-8")),
            "faq_guard_drop": migration._faq_guard_drop_boundary(before_1088, "d" * 64, op_fp),
        },
        {
            "part": part.name,
            "index": 2,
            "status": "exact",
            "before_part_state": "absent",
            "after_part_state": "exact",
            "after_schema_sha256": after_1092["sha256"],
            "statement_sha256": migration._sha256_bytes(create_sql.encode("utf-8")),
        },
        {
            "part": ARTIFACT,
            "index": 1,
            "status": "exact",
        },
    ]

    first, last = migration._faq_guard_reconcile_journal(
        part, after_1092, None, plan, receipt, receipt_path, candidate_identity,
        exact_part_snapshot=after_1092, schema_complete=True,
    )
    assert first["index"] == 1 and last["index"] == 2

    receipt["schema_steps"][0]["faq_guard_drop"]["operation_fingerprint"] = "0" * 64
    with pytest.raises(migration.UpgradeBlocked, match="FAQ deletion guard candidate changed after DROP"):
        migration._faq_guard_reconcile_journal(
            part, after_1092, None, plan, receipt, receipt_path, candidate_identity,
            exact_part_snapshot=after_1092, schema_complete=True,
        )

    receipt["schema_steps"][0]["faq_guard_drop"]["operation_fingerprint"] = op_fp
    receipt["status"] = "partial"
    receipt["phase"] = "schema_apply"
    receipt["schema_steps"] = receipt["schema_steps"][:1]
    dropped_later = snapshot(succ_trigger, "CHAR_LENGTH(reason) <= 500")
    dropped_later["triggers"] = []
    with pytest.raises(migration.UpgradeBlocked, match="FAQ deletion guard candidate changed after DROP"):
        migration._faq_guard_reconcile_journal(
            part, dropped_later, None, plan, receipt, receipt_path, candidate_identity,
            exact_part_snapshot=None, schema_complete=False,
        )


def test_optional_reason_checks_preserve_upgrade_mysql() -> None:
    import os
    import pymysql

    database = os.getenv("OPTIONAL_REASON_MYSQL_TEST_DB", "")
    if os.getenv("OPTIONAL_REASON_MYSQL_TEST") != "1" or not database:
        pytest.skip("requires OPTIONAL_REASON_MYSQL_TEST=1 and disposable lu_test_* DB")
    host = os.getenv("DB_HOST", "")
    assert os.getenv("APP_ENV") == "development" and host in {"127.0.0.1", "localhost"}
    assert database.startswith("lu_test_")
    port = int(os.getenv("DB_PORT", "3306"))
    user = os.getenv("DB_USER", "root")
    password = os.getenv("DB_PASSWORD", "")

    config = migration.DatabaseConfig(host=host, port=port, user=user, password=password)
    released = migration.RELEASE_MANIFEST.descriptors[ARTIFACT]
    descriptor = migration._canonical_artifact_descriptor(ARTIFACT)

    conn = pymysql.connect(
        host=host, port=port, user=user, password=password,
        database=database, charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor, autocommit=False,
    )
    predecessor_sql = {
        ("client_finance_noncash_events", "chk_client_noncash_reason"): "CHAR_LENGTH(TRIM(reason)) > 0",
        ("staff_recovery_noncash_events", "chk_staff_noncash_reason"): "CHAR_LENGTH(TRIM(reason)) > 0",
        ("finance_case_accounting_markers", "chk_finance_case_marker_text"): (
            "CHAR_LENGTH(TRIM(reason)) > 0 AND CHAR_LENGTH(TRIM(actor)) > 0 AND CHAR_LENGTH(TRIM(operation_key)) > 0"
        ),
        ("finance_case_arrangement_events", "chk_finance_arrangement_text"): (
            "CHAR_LENGTH(TRIM(reason)) > 0 AND CHAR_LENGTH(TRIM(actor)) > 0 AND CHAR_LENGTH(TRIM(operation_key)) > 0"
        ),
        ("scheduling_leave_substitution_batches", "chk_scheduling_leave_batch_identity"): (
            "item_count >= 0 AND CHAR_LENGTH(TRIM(batch_key)) > 0 AND CHAR_LENGTH(TRIM(actor)) > 0 "
            "AND CHAR_LENGTH(TRIM(reason)) > 0 AND CHAR_LENGTH(TRIM(correlation_id)) > 0"
        ),
    }
    try:
        with conn.cursor() as cur:
            for (table, name), clause in predecessor_sql.items():
                cur.execute(f"ALTER TABLE {table} DROP CHECK {name}, ADD CONSTRAINT {name} CHECK ({clause})")
        conn.commit()

        before_snapshot = migration._schema_snapshot(config, database, owned_part=ARTIFACT)
        assert migration._release_descriptor_metadata_state(before_snapshot, ARTIFACT, released) == "absent"
        assert migration.local_additive_target_state(config, database, ARTIFACT, descriptor, snapshot=before_snapshot)["state"] == "absent"

        sql_text = (ROOT / "db/schema_parts" / ARTIFACT).read_text(encoding="utf-8")
        with conn.cursor() as cur:
            for stmt in migration.split_sql(sql_text):
                cur.execute(stmt)
        conn.commit()

        after_snapshot = migration._schema_snapshot(config, database, owned_part=ARTIFACT)
        assert migration._release_descriptor_metadata_state(after_snapshot, ARTIFACT, released) == "exact"
        assert migration.local_additive_target_state(config, database, ARTIFACT, descriptor, snapshot=after_snapshot)["state"] == "exact"

        with conn.cursor() as cur:
            cur.execute("SET FOREIGN_KEY_CHECKS = 0")
            try:
                cur.execute(
                    "INSERT INTO finance_case_accounting_markers "
                    "(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    ("CASE-1092", "", "tester", "{}", "{}", "op-marker-1092"),
                )
                cur.execute("SELECT reason FROM finance_case_accounting_markers WHERE operation_key=%s", ("op-marker-1092",))
                assert cur.fetchone()["reason"] == ""

                cur.execute(
                    "INSERT INTO finance_case_arrangement_events "
                    "(case_no,version,action,reason,actor,operation_key) VALUES (%s,%s,%s,%s,%s,%s)",
                    ("CASE-1092", 1, "confirm_direct", "", "tester", "op-arr-1092"),
                )
                cur.execute("SELECT reason FROM finance_case_arrangement_events WHERE operation_key=%s", ("op-arr-1092",))
                assert cur.fetchone()["reason"] == ""

                cur.execute(
                    "INSERT INTO client_finance_noncash_events "
                    "(case_no,target_identity,target_kind,action,original_ntd,amount_ntd,"
                    "before_remaining_ntd,after_remaining_ntd,bank_fee_row_id,operation_key,"
                    "command_digest,actor,reason,confirmed_on) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    ("CASE-1092", "obl-1", "obligation", "loss", 1000, 100, 1000, 900, None, "op-cli-1092", "a" * 64, "tester", "", "2026-10-01"),
                )
                cur.execute("SELECT reason FROM client_finance_noncash_events WHERE operation_key=%s", ("op-cli-1092",))
                assert cur.fetchone()["reason"] == ""

                with pytest.raises((pymysql.err.DataError, pymysql.err.OperationalError)) as exc_info:
                    cur.execute(
                        "INSERT INTO client_finance_noncash_events "
                        "(case_no,target_identity,target_kind,action,original_ntd,amount_ntd,"
                        "before_remaining_ntd,after_remaining_ntd,bank_fee_row_id,operation_key,"
                        "command_digest,actor,reason,confirmed_on) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        ("CASE-1092", "obl-1", "obligation", "loss", 1000, 100, 1000, 900, None, "op-cli-1092-long", "a" * 64, "tester", "x" * 501, "2026-10-01"),
                    )
                assert exc_info.value.args[0] in (1406, 3819)

                cur.execute(
                    "INSERT INTO staff_recovery_noncash_events "
                    "(recovery_identity,action,amount_ntd,before_remaining_ntd,after_remaining_ntd,"
                    "operation_key,command_digest,actor,reason,confirmed_on) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    ("rec-1", "loss", 100, 1000, 900, "op-stf-1092", "b" * 64, "tester", "", "2026-10-01"),
                )
                cur.execute("SELECT reason FROM staff_recovery_noncash_events WHERE operation_key=%s", ("op-stf-1092",))
                assert cur.fetchone()["reason"] == ""

                with pytest.raises((pymysql.err.DataError, pymysql.err.OperationalError)) as exc_info:
                    cur.execute(
                        "INSERT INTO staff_recovery_noncash_events "
                        "(recovery_identity,action,amount_ntd,before_remaining_ntd,after_remaining_ntd,"
                        "operation_key,command_digest,actor,reason,confirmed_on) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        ("rec-1", "loss", 100, 1000, 900, "op-stf-1092-long", "b" * 64, "tester", "y" * 501, "2026-10-01"),
                    )
                assert exc_info.value.args[0] in (1406, 3819)

                cur.execute(
                    "INSERT INTO scheduling_leave_substitution_batches "
                    "(batch_key,case_no,original_assignment_id,command_fingerprint,preview_fingerprint,"
                    "request_fingerprint,item_count,actor,reason,request_snapshot,correlation_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    ("batch-1092", "CASE-1092", 1, "a" * 64, "b" * 64, "c" * 64, 1, "tester", "", "{}", "corr-1092"),
                )
                cur.execute("SELECT reason FROM scheduling_leave_substitution_batches WHERE batch_key=%s", ("batch-1092",))
                assert cur.fetchone()["reason"] == ""
            finally:
                conn.rollback()
                cur.execute("SET FOREIGN_KEY_CHECKS = 1")
    finally:
        conn.close()
