"""
File: test_local_database_additive_runner.py
Description: 驗證本機 ordered additive runner 的逐版資格、SQL allowlist、journal、續跑與安全邊界。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import local_database_additive_update as additive
from scripts import migrate_preserved_database_additive_schema as migration
from scripts import update_local_database as update


def _historical_option_b_receipt() -> Path:
    return (
        migration.ROOT
        / "validation"
        / "receipts"
        / "phase4"
        / "PROV-20260821-local-additive-qualification-rich-menu-option-b.json"
    )


def test_altered_table_checksum_drift_requires_identical_full_rows(monkeypatch) -> None:
    original = "a" * 64
    changed = "b" * 64
    baseline = {
        "data_row_counts": {"terms": 2},
        "data_fingerprints": {"terms": original},
        "data_fingerprint_sha256": migration._local_data_fingerprint({"terms": original}),
        "data_row_projections": {"terms": {"columns": ["id", "note"], "row_count": 2, "rows_sha256": "c" * 64}},
    }
    monkeypatch.setattr(migration, "_local_capture_backup_rows", lambda *_args: {
        "data_row_counts": {"terms": 2},
        "data_fingerprints": {"terms": changed},
        "data_fingerprint_sha256": migration._local_data_fingerprint({"terms": changed}),
    })
    def row_projection(_config, _source, _table, columns=None):
        if columns == ["id", "note"]:
            return baseline["data_row_projections"]["terms"]
        return {"columns": ["id", "note", "added_nullable"], "row_count": 2, "rows_sha256": "e" * 64}

    monkeypatch.setattr(migration, "_local_row_projection", row_projection)
    migration._local_verify_backup_rows(None, "source", baseline, altered_tables={"terms"})
    with pytest.raises(migration.LocalAdditiveBlocked, match="fingerprint changed"):
        migration._local_verify_backup_rows(None, "source", baseline)
    monkeypatch.setattr(migration, "_local_row_projection", lambda *_args: {"columns": ["id", "note"], "row_count": 2, "rows_sha256": "d" * 64})
    with pytest.raises(migration.LocalAdditiveBlocked, match="fingerprint changed"):
        migration._local_verify_backup_rows(None, "source", baseline, altered_tables={"terms"})


def _option_b_receipt(tmp_path: Path) -> Path:
    """Synthetic parser fixture only; never publish it as execution evidence."""
    receipt = json.loads(_historical_option_b_receipt().read_text(encoding="utf-8"))
    for item in receipt["local_prerequisites"]:
        item["projection"] = migration._local_prerequisite_descriptor(item["name"])
        item["projection_sha256"] = migration._local_prerequisite_projection_sha256(item["projection"])
    receipt["payload_digest"] = additive._payload_digest(receipt)
    path = tmp_path / "synthetic-qualification.json"
    path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    return path


def test_historical_receipt_with_stale_prerequisite_projection_is_rejected():
    with pytest.raises(migration.LocalAdditiveBlocked, match="prerequisite projection differs"):
        migration._local_validate_qualification(_historical_option_b_receipt())


def test_qualification_is_canonical_and_option_b_counts() -> None:
    qualification = migration.local_additive_release_qualification(
        "labor-union-line-rich-menu-publication-step-saga-2026-08-20-v1"
    )
    assert qualification["release_id"].endswith("2026-08-20-v1")
    option_b = next(item for item in qualification["schema_artifacts"] if item["name"].startswith("1001_"))
    assert option_b["data_effect"] == "schema_only"
    assert all(key in option_b["descriptor"] for key in ("indexes", "foreign_keys", "checks", "triggers"))


def test_statement_classifier_rejects_data_and_destructive_sql() -> None:
    assert additive._classify_statement("CREATE TABLE t (id int)") == "create_table"
    assert additive._classify_statement("ALTER TABLE t ADD COLUMN x int") == "alter_add_only"
    for sql in ("INSERT INTO t VALUES (1)", "UPDATE t SET x=1", "DELETE FROM t", "DROP TABLE t", "TRUNCATE t"):
        with pytest.raises(additive.LocalAdditiveBlocked, match="allowlist"):
            additive._classify_statement(sql)
    with pytest.raises(additive.LocalAdditiveBlocked, match="CTAS"):
        additive._classify_statement("CREATE TABLE copied AS SELECT * FROM source")
    for sql in (
        "ALTER TABLE t ADD COLUMN x int, DROP COLUMN y",
        "CREATE TRIGGER trg AFTER INSERT ON t FOR EACH ROW BEGIN INSERT INTO log VALUES (1); END",
    ):
        with pytest.raises(additive.LocalAdditiveBlocked):
            additive._classify_statement(sql)


def test_statement_classifier_allows_only_canonical_1008_atomic_check_replacement() -> None:
    sql = (
        migration.ROOT / "db" / "schema_parts" /
        "1008_historical_order_adoption_noop_constraint.sql"
    ).read_text(encoding="utf-8")
    statements = migration.split_sql(sql)

    assert len(statements) == 1
    assert migration._local_classify_statement(statements[0]) == (
        "controlled_check_replacement"
    )
    with pytest.raises(migration.LocalAdditiveBlocked):
        migration._local_classify_statement(
            statements[0].replace(
                "ADD CONSTRAINT chk_historical_order_adoption_shape",
                "ADD CONSTRAINT chk_historical_order_adoption_shape_tampered",
            )
        )


def test_statement_classifier_allows_only_canonical_1028_lifecycle_widens() -> None:
    sql = (
        migration.ROOT / "db" / "schema_parts" /
        "1028_historical_service_accounting.sql"
    ).read_text(encoding="utf-8")
    statements = migration.split_sql(sql)

    assert [migration._local_classify_statement(item) for item in statements[:2]] == [
        "historical_lifecycle_shape_widen",
        "historical_lifecycle_shape_widen",
    ]
    with pytest.raises(migration.LocalAdditiveBlocked):
        migration._local_classify_statement(
            statements[0].replace("'歷史訂單－帳務完成'", "'未授權狀態'")
        )


def test_statement_classifier_allows_only_canonical_1044_nullability_widen() -> None:
    sql = (
        migration.ROOT / "db" / "schema_parts" /
        "1044_order_terms_optional_downstream_versions.sql"
    ).read_text(encoding="utf-8")
    statements = migration.split_sql(sql)

    assert len(statements) == 1
    assert migration._local_classify_statement(statements[0]) == (
        "order_terms_downstream_version_nullability_widen"
    )
    with pytest.raises(migration.LocalAdditiveBlocked):
        migration._local_classify_statement(
            statements[0].replace("BIGINT UNSIGNED NULL", "BIGINT UNSIGNED NOT NULL")
        )


def test_statement_classifier_allows_only_canonical_1045_nullability_widen() -> None:
    sql = (
        migration.ROOT / "db" / "schema_parts" /
        "1045_order_terms_optional_scheduling_receipt.sql"
    ).read_text(encoding="utf-8")
    statements = migration.split_sql(sql)

    assert len(statements) == 1
    assert migration._local_classify_statement(statements[0]) == (
        "order_terms_scheduling_receipt_nullability_widen"
    )
    with pytest.raises(migration.LocalAdditiveBlocked):
        migration._local_classify_statement(
            statements[0].replace("BIGINT NULL", "BIGINT NOT NULL")
        )


def test_column_contract_detects_stored_generated_column() -> None:
    name, contract = migration._parse_column_definition(
        "active_hold_scope_key VARCHAR(191)\n"
        "GENERATED ALWAYS AS (CASE WHEN automation_hold_state = 'active'\n"
        "THEN hold_scope_ref ELSE NULL END) STORED"
    )

    assert name == "active_hold_scope_key"
    assert contract["extra"] == "stored generated"


def test_column_contract_detects_virtual_and_ignores_ordinary_text() -> None:
    _, virtual = migration._parse_column_definition(
        "virtual_key VARCHAR(191) GENERATED ALWAYS AS (LOWER(source_key)) VIRTUAL"
    )
    _, ordinary = migration._parse_column_definition(
        "description VARCHAR(191) DEFAULT 'GENERATED ALWAYS AS (x) STORED'"
    )

    assert virtual["extra"] == "virtual generated"
    assert ordinary["extra"] == ""


def test_qualification_receipt_is_portable_and_digest_verified(tmp_path: Path) -> None:
    receipt = migration._local_validate_qualification(_option_b_receipt(tmp_path))
    assert receipt["metadata_backup"]["status"] == "verified"
    assert receipt["artifact"]["dependency_contracts"] == {}
    assert receipt["artifact"]["dependencies"] == []
    prerequisites = {
        item["name"]: item for item in receipt["local_prerequisites"]
    }
    assert set(prerequisites) == {
        "156_line_publication_media_order_group.sql",
        "159_line_messaging_publication_runtime.sql",
    }
    for item in prerequisites.values():
        path = Path(migration.ROOT) / item["relative_path"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == item["sha256"]
        assert item["required_state"] == "exact"
    assert receipt["payload_digest"] == additive._payload_digest(receipt)


def test_declared_rich_menu_prerequisites_still_validate(tmp_path: Path) -> None:
    receipt = migration._local_validate_qualification(_option_b_receipt(tmp_path))

    prerequisites = migration._local_validate_prerequisite_policy(receipt)

    assert {item["name"] for item in prerequisites} == {
        "156_line_publication_media_order_group.sql",
        "159_line_messaging_publication_runtime.sql",
    }


def test_generic_receipt_without_prerequisites_skips_optional_policy() -> None:
    assert migration._local_validate_prerequisite_policy({}) == []


def test_target_projection_allows_unrelated_full_schema_drift_when_exact() -> None:
    fingerprint = "c" * 64
    payload = {
        "fresh_bootstrap": {"schema_fingerprint": "a" * 64},
        "preserve_data_candidate": {"candidate_schema_fingerprint": "b" * 64},
        "target_projection": {
            "contract": "local-additive-target-projection/v1",
            "artifact_name": "1002_customer_service_human_escalation.sql",
            "descriptor_sha256": "d" * 64,
            "fresh_state": "exact",
            "preserve_candidate_state": "exact",
            "fresh_fingerprint": fingerprint,
            "preserve_candidate_fingerprint": fingerprint,
        },
        "policy_evidence": {
            "fresh_target_projection_fingerprint": fingerprint,
            "preserve_candidate_target_projection_fingerprint": fingerprint,
        },
    }

    migration._local_validate_target_projection(
        payload,
        {"name": "1002_customer_service_human_escalation.sql"},
        "d" * 64,
    )


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("fresh_state", "partial"),
        ("preserve_candidate_state", "drift"),
        ("descriptor_sha256", "e" * 64),
        ("preserve_candidate_fingerprint", "f" * 64),
    ),
)
def test_target_projection_fails_closed_on_non_exact_or_mismatched_evidence(
    field, value
) -> None:
    fingerprint = "d" * 64
    projection = {
        "contract": "local-additive-target-projection/v1",
        "artifact_name": "1002_customer_service_human_escalation.sql",
        "descriptor_sha256": "d" * 64,
        "fresh_state": "exact",
        "preserve_candidate_state": "exact",
        "fresh_fingerprint": fingerprint,
        "preserve_candidate_fingerprint": fingerprint,
    }
    projection[field] = value
    payload = {
        "fresh_bootstrap": {"schema_fingerprint": "a" * 64},
        "preserve_data_candidate": {"candidate_schema_fingerprint": "b" * 64},
        "target_projection": projection,
        "policy_evidence": {
            "fresh_target_projection_fingerprint": fingerprint,
            "preserve_candidate_target_projection_fingerprint": projection[
                "preserve_candidate_fingerprint"
            ],
        },
    }

    with pytest.raises(migration.LocalAdditiveBlocked):
        migration._local_validate_target_projection(
            payload,
            {"name": "1002_customer_service_human_escalation.sql"},
            "d" * 64,
        )


def test_declared_prerequisite_with_missing_fields_fails_closed() -> None:
    with pytest.raises(
        migration.LocalAdditiveBlocked,
        match="local additive schema prerequisite contract is invalid",
    ):
        migration._local_validate_prerequisite_policy(
            {"local_prerequisites": [{"name": "missing-fields.sql"}]}
        )


def test_hash_verification_uses_real_release_selection_descriptor_shape(tmp_path: Path) -> None:
    qualification = migration._local_validate_qualification(_option_b_receipt(tmp_path))
    assert isinstance(migration.RELEASE_MANIFEST, migration.ReleaseSelection)
    assert not hasattr(migration.RELEASE_MANIFEST, "descriptor_artifact")
    migration._local_verify_hashes(qualification)


def test_local_manifest_selector_ignores_same_release_descriptor(monkeypatch, tmp_path) -> None:
    release_dir = tmp_path / "db" / "migration_releases"
    release_dir.mkdir(parents=True)
    release_id = "test-release-v1"
    manifest = release_dir / "manifest.json"
    manifest.write_text(
        '{"contract":"migration-release-manifest/v1","release_id":"test-release-v1"}',
        encoding="utf-8",
    )
    (release_dir / "manifest.descriptors.json").write_text(
        '{"contract":"preserve-data/database-descriptor/v1","release_id":"test-release-v1"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(migration, "ROOT", tmp_path)

    assert migration._local_manifest_path(release_id) == manifest.resolve()


def test_local_manifest_selector_blocks_duplicate_formal_manifests(monkeypatch, tmp_path) -> None:
    release_dir = tmp_path / "db" / "migration_releases"
    release_dir.mkdir(parents=True)
    payload = '{"contract":"migration-release-manifest/v1","release_id":"test-release-v1"}'
    (release_dir / "manifest-a.json").write_text(payload, encoding="utf-8")
    (release_dir / "manifest-b.json").write_text(payload, encoding="utf-8")
    monkeypatch.setattr(migration, "ROOT", tmp_path)

    with pytest.raises(migration.LocalAdditiveBlocked, match="missing or ambiguous"):
        migration._local_manifest_path("test-release-v1")


def test_explicit_qualification_selects_only_a_published_receipt(
    monkeypatch, tmp_path
) -> None:
    receipt_root = tmp_path / "validation" / "receipts"
    receipt_root.mkdir(parents=True)
    selected = receipt_root / "PROV-selected.json"
    selected.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(migration, "ROOT", tmp_path)
    monkeypatch.setattr(
        migration,
        "RELEASE_MANIFEST",
        SimpleNamespace(release_id="selected", fingerprint="bundle-fingerprint"),
    )
    monkeypatch.setattr(
        migration,
        "local_additive_release_qualification",
        lambda release_id: {"release_fingerprint": "selected-fingerprint"},
    )
    monkeypatch.setattr(
        migration,
        "_local_validate_qualification",
        lambda path: {
            "selected": path.name,
            "release_id": "selected",
            "release_fingerprint": "selected-fingerprint",
        },
    )

    assert migration._local_discover_qualification(selected)["selected"] == (
        "PROV-selected.json"
    )
    nested = receipt_root / "phase4" / "PROV-nested.json"
    nested.parent.mkdir()
    nested.write_text("{}", encoding="utf-8")
    assert migration._local_discover_qualification(nested)["selected"] == (
        "PROV-nested.json"
    )
    with pytest.raises(migration.LocalAdditiveBlocked):
        migration._local_discover_qualification(tmp_path / "scratch.json")
    monkeypatch.setattr(
        migration,
        "_local_validate_qualification",
        lambda path: {
            "selected": path.name,
            "release_id": "old",
            "release_fingerprint": "old-fingerprint",
        },
    )
    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._local_discover_qualification(selected)
    assert error.value.code == "qualification_stale"


def test_automatic_qualification_selects_only_the_current_release(
    monkeypatch, tmp_path
) -> None:
    receipt_root = tmp_path / "validation" / "receipts"
    receipt_root.mkdir(parents=True)
    old = receipt_root / "PROV-old-local-additive-qualification-v1.json"
    current = receipt_root / "PROV-current-local-additive-qualification-v1.json"
    old.write_text("{}", encoding="utf-8")
    current.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(migration, "ROOT", tmp_path)
    monkeypatch.setattr(
        migration,
        "RELEASE_MANIFEST",
        SimpleNamespace(release_id="current", fingerprint="bundle-fingerprint"),
    )
    monkeypatch.setattr(
        migration,
        "local_additive_release_qualification",
        lambda release_id: {"release_fingerprint": "current-fingerprint"},
    )
    monkeypatch.setattr(
        migration,
        "_local_validate_qualification",
        lambda path: {
            "release_id": "current" if path == current else "old",
            "release_fingerprint": (
                "current-fingerprint" if path == current else "old-fingerprint"
            ),
            "_path": path,
        },
    )

    assert migration._local_discover_qualification()["_path"] == current


def test_release_specific_qualification_discovery_is_not_latest_only(
    monkeypatch, tmp_path
) -> None:
    receipt_root = tmp_path / "validation" / "receipts"
    receipt_root.mkdir(parents=True)
    older = receipt_root / "PROV-older-local-additive-qualification-v1.json"
    latest = receipt_root / "PROV-latest-local-additive-qualification-v1.json"
    older.write_text("{}", encoding="utf-8")
    latest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(migration, "ROOT", tmp_path)
    monkeypatch.setattr(
        migration,
        "local_additive_release_qualification",
        lambda release_id: {"release_fingerprint": f"fingerprint-{release_id}"},
    )
    monkeypatch.setattr(
        migration,
        "_local_validate_qualification",
        lambda path: {
            "release_id": "older" if path == older else "latest",
            "release_fingerprint": (
                "fingerprint-older" if path == older else "fingerprint-latest"
            ),
            "_path": path,
        },
    )

    selected = migration._local_discover_qualification(release_id="older")

    assert selected["_path"] == older


def test_ordered_chain_rejects_hole_even_when_terminal_is_exact(monkeypatch) -> None:
    entries = (
        {"release_id": "baseline", "release_fingerprint": "f0", "artifact": {"name": "1003_base.sql"}, "descriptor": {}},
        {"release_id": "middle", "release_fingerprint": "f1", "artifact": {"name": "1004_middle.sql"}, "descriptor": {}},
        {"release_id": "latest", "release_fingerprint": "f2", "artifact": {"name": "1005_latest.sql"}, "descriptor": {}},
    )
    states = iter(("exact", "absent", "exact"))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )

    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._local_ordered_chain_plan(
            SimpleNamespace(), "lu_test_dataset", {"sha256": "a" * 64}
        )

    assert error.value.code == "schema_chain_hole"
    assert error.value.details["artifact"] == "1005_latest.sql"


def test_ordered_chain_accepts_exact_prefix_and_lists_missing_qualifications(
    monkeypatch, tmp_path
) -> None:
    entries = (
        {"release_id": "baseline", "release_fingerprint": "f0", "artifact": {"name": "1003_base.sql"}, "descriptor": {}},
        {"release_id": "next", "release_fingerprint": "f1", "artifact": {"name": "1004_next.sql"}, "descriptor": {}},
        {"release_id": "latest", "release_fingerprint": "f2", "artifact": {"name": "1005_latest.sql"}, "descriptor": {}},
    )
    states = iter(("exact", "absent", "absent"))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )
    monkeypatch.setattr(
        migration,
        "_local_discover_qualification",
        lambda _path=None, *, release_id=None, **_kwargs: {
            "release_id": release_id,
            "release_fingerprint": {"next": "f1", "latest": "f2"}[release_id],
            "_path": tmp_path / f"{release_id}.json",
        },
    )
    monkeypatch.setattr(migration, "_local_verify_hashes", lambda _value: None)

    result = migration._local_ordered_chain_plan(
        SimpleNamespace(), "lu_test_dataset", {"sha256": "a" * 64}
    )

    assert [item["state"] for item in result["artifacts"]] == [
        "exact", "absent", "absent"
    ]
    assert [item["release_id"] for item in result["pending_releases"]] == [
        "next", "latest"
    ]
    assert result["baseline_release_id"] == "baseline"
    assert result["latest_release_id"] == "latest"


def test_ordered_chain_defers_future_drift_when_parent_tables_are_dependency_pending(
    monkeypatch, tmp_path
) -> None:
    entries = (
        {"release_id": "baseline", "release_fingerprint": "f0", "artifact": {"name": "1003_base.sql"}, "descriptor": {}},
        {"release_id": "parent", "release_fingerprint": "f1", "artifact": {"name": "1004_parent.sql"}, "descriptor": {}},
        {
            "release_id": "successor",
            "release_fingerprint": "f2",
            "artifact": {"name": "1005_successor.sql"},
            "descriptor": {"parent_columns": {"parent_table": {"kind": {}}}},
        },
    )
    states = iter(("exact", "absent", "drift"))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )
    monkeypatch.setattr(
        migration,
        "_local_discover_qualification",
        lambda _path=None, *, release_id=None, **_kwargs: {
            "release_id": release_id,
            "release_fingerprint": {"parent": "f1", "successor": "f2"}[release_id],
            "_path": tmp_path / f"{release_id}.json",
        },
    )
    monkeypatch.setattr(migration, "_local_verify_hashes", lambda _value: None)

    result = migration._local_ordered_chain_plan(
        SimpleNamespace(),
        "lu_test_dataset",
        {"sha256": "a" * 64, "columns": [{"table_name": "baseline_table"}]},
    )

    assert [item["state"] for item in result["artifacts"]] == [
        "exact", "absent", "dependency_pending"
    ]
    assert [item["release_id"] for item in result["pending_releases"]] == [
        "parent", "successor"
    ]


def test_ordered_chain_does_not_hide_future_drift_when_parent_table_exists(
    monkeypatch
) -> None:
    entries = (
        {"release_id": "baseline", "release_fingerprint": "f0", "artifact": {"name": "1003_base.sql"}, "descriptor": {}},
        {"release_id": "parent", "release_fingerprint": "f1", "artifact": {"name": "1004_parent.sql"}, "descriptor": {}},
        {
            "release_id": "successor",
            "release_fingerprint": "f2",
            "artifact": {"name": "1005_successor.sql"},
            "descriptor": {"parent_columns": {"parent_table": {"kind": {}}}},
        },
    )
    states = iter(("exact", "absent", "drift"))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )

    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._local_ordered_chain_plan(
            SimpleNamespace(),
            "lu_test_dataset",
            {"sha256": "a" * 64, "columns": [{"table_name": "parent_table"}]},
        )

    assert error.value.code == "schema_state_blocked"
    assert error.value.details["artifact"] == "1005_successor.sql"


@pytest.mark.parametrize("state", ("partial", "drift", "unknown"))
def test_ordered_chain_reports_precise_non_exact_artifact(
    monkeypatch, state
) -> None:
    entries = (
        {"release_id": "baseline", "release_fingerprint": "f0", "artifact": {"name": "1003_base.sql"}, "descriptor": {}},
        {"release_id": "blocked", "release_fingerprint": "f1", "artifact": {"name": "1004_blocked.sql"}, "descriptor": {}},
    )
    states = iter(("exact", state))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )

    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._local_ordered_chain_plan(
            SimpleNamespace(), "lu_test_dataset", {"sha256": "a" * 64}
        )

    assert error.value.code == "schema_state_blocked"
    assert {
        key: error.value.details[key]
        for key in ("release_id", "artifact", "state")
    } == {"release_id": "blocked", "artifact": "1004_blocked.sql", "state": state}
    assert error.value.details["baseline_release_id"] == "baseline"
    assert error.value.details["latest_release_id"] == "blocked"


def test_ordered_chain_names_release_with_missing_qualification(monkeypatch) -> None:
    entries = (
        {"release_id": "baseline", "release_fingerprint": "f0", "artifact": {"name": "1003_base.sql"}, "descriptor": {}},
        {"release_id": "missing", "release_fingerprint": "f1", "artifact": {"name": "1004_missing.sql"}, "descriptor": {}},
    )
    states = iter(("exact", "absent"))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )
    monkeypatch.setattr(
        migration,
        "_local_discover_qualification",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            migration.LocalAdditiveBlocked(
                "missing", code="qualification_missing", details={"release_id": "missing"}
            )
        ),
    )

    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._local_ordered_chain_plan(
            SimpleNamespace(), "lu_test_dataset", {"sha256": "a" * 64}
        )

    assert error.value.code == "qualification_missing"
    assert error.value.details["artifact"] == "1004_missing.sql"


def test_ordered_chain_resumes_from_first_absent_after_exact_prefix(
    monkeypatch, tmp_path
) -> None:
    entries = tuple(
        {
            "release_id": f"release-{number}",
            "release_fingerprint": f"f{number}",
            "artifact": {"name": f"{number}_part.sql"},
            "descriptor": {},
        }
        for number in range(1003, 1008)
    )
    states = iter(("exact", "exact", "exact", "exact", "absent"))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )
    monkeypatch.setattr(
        migration,
        "_local_discover_qualification",
        lambda _path=None, *, release_id=None, **_kwargs: {
            "release_id": release_id,
            "release_fingerprint": "f1007",
            "_path": tmp_path / "q1007.json",
        },
    )
    monkeypatch.setattr(migration, "_local_verify_hashes", lambda _value: None)

    result = migration._local_ordered_chain_plan(
        SimpleNamespace(), "lu_test_dataset", {"sha256": "a" * 64}
    )

    assert [item["release_id"] for item in result["pending_releases"]] == [
        "release-1007"
    ]


def test_ordered_chain_keeps_exact_backfill_release_in_current_projection(
    monkeypatch, tmp_path
) -> None:
    entries = (
        {
            "release_id": "baseline",
            "release_fingerprint": "f0",
            "data_effect": "schema_only",
            "artifact": {"name": "1003_base.sql"},
            "descriptor": {},
        },
        {
            "release_id": "role-scope",
            "release_fingerprint": "f1",
            "data_effect": "schema_and_deterministic_backfill",
            "artifact": {"name": "1019_role_scope.sql"},
            "descriptor": {},
        },
        {
            "release_id": "latest",
            "release_fingerprint": "f2",
            "data_effect": "schema_only",
            "artifact": {"name": "1020_latest.sql"},
            "descriptor": {},
        },
    )
    states = iter(("exact", "exact", "absent"))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )
    monkeypatch.setattr(
        migration,
        "_local_discover_qualification",
        lambda _path=None, *, release_id=None, **_kwargs: {
            "release_id": release_id,
            "release_fingerprint": "f2",
            "_path": tmp_path / "q1020.json",
        },
    )
    monkeypatch.setattr(migration, "_local_verify_hashes", lambda _value: None)

    result = migration._local_ordered_chain_plan(
        SimpleNamespace(), "lu_test_dataset", {"sha256": "a" * 64}
    )

    assert result["artifacts"][1]["data_effect"] == "schema_and_deterministic_backfill"
    assert result["artifacts"][1]["state"] == "exact"
    assert [item["release_id"] for item in result["pending_releases"]] == ["latest"]


def test_ordered_chain_routes_missing_backfill_release_to_replacement(monkeypatch) -> None:
    entries = (
        {
            "release_id": "baseline",
            "release_fingerprint": "f0",
            "data_effect": "schema_only",
            "artifact": {"name": "1003_base.sql"},
            "descriptor": {},
        },
        {
            "release_id": "role-scope",
            "release_fingerprint": "f1",
            "data_effect": "schema_and_deterministic_backfill",
            "artifact": {"name": "1019_role_scope.sql"},
            "descriptor": {},
        },
    )
    states = iter(("exact", "absent"))
    monkeypatch.setattr(migration, "_local_ordered_upgrade_entries", lambda: entries)
    monkeypatch.setattr(
        migration, "local_additive_target_state", lambda *_args, **_kwargs: {"state": next(states)}
    )

    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._local_ordered_chain_plan(
            SimpleNamespace(), "lu_test_dataset", {"sha256": "a" * 64}
        )

    assert error.value.code == "replacement_required"
    assert error.value.details["artifact"] == "1019_role_scope.sql"
    assert error.value.details["data_effect"] == "schema_and_deterministic_backfill"


def test_target_profile_blocks_mysql_system_schema_without_connecting() -> None:
    with pytest.raises(additive.LocalAdditiveBlocked) as error:
        additive.plan(SimpleNamespace(), "mysql", receipt_root=Path("scratch"))
    assert error.value.code == "target_profile_blocked"


def test_local_source_accepts_local_development_database_names() -> None:
    for source in ("lu_test_labor_union_local", "labor_union_local", "union_db"):
        update.validate_local_source(
            SimpleNamespace(host="127.0.0.1"),
            source,
            {"APP_ENV": "development"},
        )


def test_local_source_rejects_remote_staging_and_mysql_system_schema() -> None:
    with pytest.raises(update.LocalDatabaseUpdateError, match="local MySQL"):
        update.validate_local_source(
            SimpleNamespace(host="db.example.internal"),
            "union_db",
            {"APP_ENV": "development"},
        )
    with pytest.raises(update.LocalDatabaseUpdateError, match="profile"):
        update.validate_local_source(
            SimpleNamespace(host="127.0.0.1"),
            "lu_test_dataset",
            {"APP_ENV": "staging"},
        )
    with pytest.raises(update.LocalDatabaseUpdateError, match="system"):
        update.validate_local_source(
            SimpleNamespace(host="127.0.0.1"),
            "mysql",
            {"APP_ENV": "development"},
        )


def test_local_source_rejects_database_name_over_64_characters() -> None:
    with pytest.raises(update.LocalDatabaseUpdateError, match="64"):
        update.validate_local_source(
            SimpleNamespace(host="127.0.0.1"),
            "a" * 65,
            {"APP_ENV": "development"},
        )


def test_preview_reuses_one_schema_snapshot_for_target_state(monkeypatch, tmp_path) -> None:
    source = "labor_union_local"
    snapshot = {
        "sha256": "a" * 64,
        "columns": [],
        "indexes": [],
        "foreign_keys": [],
        "constraints": [],
        "triggers": [],
    }
    artifact = {
        "name": "1001_line_rich_menu_publication_step_saga.sql",
        "relative_path": "db/schema_parts/1001_line_rich_menu_publication_step_saga.sql",
        "data_effect": "schema_only",
    }
    qualification = {
        "release_id": "release",
        "release_fingerprint": "fingerprint",
        "metadata_backup": {
            "database": "qualification_reference",
            "schema_sha256": "c" * 64,
            "data_fingerprint_sha256": "b" * 64,
            "host": "qualification-host",
            "port": 4406,
        },
        "_canonical_artifact": artifact,
        "_path": migration.ROOT / "validation" / "receipts" / "qualification.json",
    }
    descriptor = {"tables": {}, "parent_columns": {}}
    calls = {"schema_snapshot": 0}

    def snapshot_once(*_args):
        calls["schema_snapshot"] += 1
        return snapshot

    monkeypatch.setattr(
        migration,
        "_local_discover_qualification",
        lambda *_args, **_kwargs: qualification,
    )
    monkeypatch.setattr(migration, "_local_verify_hashes", lambda _qualification: None)
    monkeypatch.setattr(migration, "database_exists", lambda *_args: True)
    monkeypatch.setattr(
        migration,
        "_local_verify_backup_rows",
        lambda *_args: pytest.fail("reference rows must not bind local preview"),
    )
    monkeypatch.setattr(migration, "split_sql", lambda _sql: ["CREATE TABLE t (id int)"])
    monkeypatch.setattr(migration, "_schema_snapshot", snapshot_once)
    # This query-count oracle uses synthetic SQL; full-catalog descriptor
    # validation is covered separately with the real SQL parser.
    monkeypatch.setattr(migration, "_owned_classification", lambda *_a, **_k: {})
    monkeypatch.setattr(migration, "_local_verify_prerequisite_metadata", lambda *_args: None)
    monkeypatch.setattr(migration, "_local_read_events", lambda *_args: [])
    monkeypatch.setattr(
        migration,
        "_local_resume_context",
        lambda *_args: (snapshot["sha256"], {}),
    )
    monkeypatch.setattr(
        migration,
        "local_additive_release_qualification",
        lambda *_args: {"schema_artifacts": [{"descriptor": descriptor}]},
    )
    monkeypatch.setattr(
        migration,
        "_local_ordered_upgrade_entries",
        lambda: (
            {"release_id": "baseline", "release_fingerprint": "base", "artifact": {"name": "1003_base.sql"}, "descriptor": {}},
            {"release_id": "release", "release_fingerprint": "fingerprint", "artifact": artifact, "descriptor": descriptor},
        ),
    )
    states = iter(("exact", "absent"))
    monkeypatch.setattr(
        migration,
        "local_additive_target_state",
        lambda *_args, **_kwargs: {"state": next(states)},
    )
    monkeypatch.setattr(
        migration,
        "server_identity",
        lambda *_args: {
            "database": source,
            "server": "server",
            "host": "127.0.0.1",
            "port": 3306,
        },
    )

    result = migration.local_additive_plan(
        SimpleNamespace(), source, receipt_root=tmp_path
    )

    assert result["status"] == "ready"
    assert calls["schema_snapshot"] == 1


def test_apply_keeps_fresh_snapshot_after_maintenance_lock(monkeypatch, tmp_path) -> None:
    source = "lu_test_dataset"
    baseline = "a" * 64
    after_digest = "c" * 64
    snapshots = [
        {"sha256": baseline, "columns": [], "indexes": [], "foreign_keys": [], "constraints": [], "triggers": []},
        {"sha256": after_digest, "columns": [], "indexes": [], "foreign_keys": [], "constraints": [], "triggers": []},
    ]
    calls = {"schema_snapshot": 0}
    artifact = {
        "name": "1001_line_rich_menu_publication_step_saga.sql",
        "relative_path": "db/schema_parts/1001_line_rich_menu_publication_step_saga.sql",
    }
    qualification = {
        "release_id": "release",
        "_canonical_artifact": artifact,
        "metadata_backup": {"data_fingerprint_sha256": "b" * 64},
    }
    local_backup = {
        "data_fingerprint_sha256": "d" * 64,
        "receipt_path": str(tmp_path / "backup.receipt.json"),
        "sha256": "e" * 64,
    }

    def schema_snapshot(*_args):
        calls["schema_snapshot"] += 1
        return snapshots.pop(0)

    class Connection:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args):
            return None

        def close(self):
            return None

    class Lock:
        def __enter__(self):
            return None

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(
        migration,
        "local_additive_plan",
        lambda *_args, **_kwargs: {
            "status": "ready",
            "source_database": source,
            "source_schema_sha256": baseline,
            "release_id": "release",
            "artifact": artifact,
        },
    )
    monkeypatch.setattr(
        migration,
        "_local_discover_qualification",
        lambda *_args, **_kwargs: qualification,
    )
    monkeypatch.setattr(migration, "split_sql", lambda _sql: [])
    monkeypatch.setattr(migration, "_local_read_events", lambda *_args: [])
    monkeypatch.setattr(migration, "_local_resume_context", lambda *_args: (baseline, {}))
    monkeypatch.setattr(
        migration, "_local_validate_backup", lambda *_args, **_kwargs: local_backup
    )
    monkeypatch.setattr(migration, "_local_verify_backup_rows", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(migration, "_local_append_event", lambda *_args, **_kwargs: {"sequence": 1})
    monkeypatch.setattr(migration, "_local_maintenance_lock", lambda *_args: Lock())
    monkeypatch.setattr(migration, "_schema_snapshot", schema_snapshot)
    monkeypatch.setattr(
        migration, "_owned_classification",
        lambda *_args, **_kwargs: pytest.fail(
            "Apply must use fresh metadata without repeating the plan's full catalog classification"
        ),
    )
    monkeypatch.setattr(migration, "_local_connect", lambda *_args: Connection())
    monkeypatch.setattr(migration, "server_identity", lambda *_args: {"database": source})
    monkeypatch.setattr(
        migration,
        "local_additive_release_qualification",
        lambda *_args: {"schema_artifacts": [{"descriptor": {"tables": {}}}]},
    )
    monkeypatch.setattr(migration, "local_additive_descriptor_state", lambda *_args: "exact")

    result = migration.local_additive_apply(
        SimpleNamespace(),
        source,
        receipt_root=tmp_path,
        backup_dump_path=tmp_path / "backup.sql",
        backup_receipt_path=tmp_path / "backup.receipt.json",
    )

    assert result["status"] == "completed"
    assert calls["schema_snapshot"] == 2
    assert not snapshots


def test_apply_additive_update_prepares_release_scoped_backup_first(
    monkeypatch, tmp_path,
) -> None:
    calls: list[tuple[str, Path, Path]] = []
    entries = update.migration._local_ordered_upgrade_entries()
    monkeypatch.setattr(
        update,
        "build_additive_preview",
        lambda *_args, **_kwargs: previews.pop(0),
    )
    previews = [
        {
            "status": "ready",
            "release_id": "release-v2",
            "artifact": {"name": "1004_next.sql"},
            "pending_releases": [{
                "release_id": "release-v2",
                "qualification_receipt": str(tmp_path / "qualification.json"),
            }],
        },
        {
            "status": "current",
            "release_id": entries[-1]["release_id"],
            "release_fingerprint": entries[-1]["release_fingerprint"],
            "baseline_release_id": entries[0]["release_id"],
            "latest_release_id": entries[-1]["release_id"],
            "artifacts": [
                {
                    "name": entry["artifact"]["name"],
                    "release_id": entry["release_id"],
                    "release_fingerprint": entry["release_fingerprint"],
                    "state": "exact",
                }
                for entry in entries
            ],
            "pending_releases": [],
        },
    ]

    def prepare(*_args, **kwargs):
        calls.append((
            "prepare",
            kwargs["backup_dump_path"],
            kwargs["backup_receipt_path"],
        ))

    def apply(*_args, **kwargs):
        calls.append((
            "apply",
            kwargs["backup_dump_path"],
            kwargs["backup_receipt_path"],
        ))
        return {"status": "completed"}

    monkeypatch.setattr(update.additive, "prepare_backup", prepare)
    monkeypatch.setattr(update.additive, "apply", apply)

    result = update.apply_additive_update(
        SimpleNamespace(), "labor_union_local", tmp_path
    )

    assert result["status"] == "current"
    assert [item[0] for item in calls] == ["prepare", "apply"]
    assert calls[0][1] == tmp_path / "fast_additive" / (
        "labor_union_local.release-v2.backup.receipt.sql"
    )
    assert calls[0][2] == tmp_path / "fast_additive" / (
        "labor_union_local.release-v2.backup.receipt.json"
    )
    assert calls[1][1:] == calls[0][1:]


def test_prepare_backup_refuses_resume_without_original_artifacts(
    monkeypatch, tmp_path,
) -> None:
    qualification = {
        "release_id": "release-v2",
        "metadata_backup": {"data_row_counts": {"orders": 1}},
    }
    monkeypatch.setattr(
        migration,
        "local_additive_plan",
        lambda *_args, **_kwargs: {
            "status": "ready",
            "release_id": "release-v2",
            "artifact": {"name": "1004_next.sql"},
            "source_schema_sha256": "a" * 64,
            "resume_baseline_schema_sha256": "b" * 64,
        },
    )
    monkeypatch.setattr(
        migration, "_local_discover_qualification", lambda *_args, **_kwargs: qualification
    )
    monkeypatch.setattr(
        migration, "_local_read_events", lambda *_args: [{"state": "planned"}]
    )
    monkeypatch.setattr(
        migration,
        "create_source_dump",
        lambda *_args, **_kwargs: pytest.fail("resume must not create a new backup"),
    )

    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration.local_additive_prepare_backup(
            SimpleNamespace(),
            "labor_union_local",
            receipt_root=tmp_path,
            backup_dump_path=tmp_path / "backup.sql",
            backup_receipt_path=tmp_path / "backup.json",
        )

    assert error.value.code == "backup_required"
    assert "original" in str(error.value)


def test_prepare_backup_persists_machine_local_identity_and_rows(
    monkeypatch, tmp_path,
) -> None:
    source = "labor_union_local"
    baseline = "a" * 64
    dump_digest = "b" * 64
    evidence = {
        "data_row_counts": {"orders": 3},
        "data_fingerprints": {"orders": "c" * 64},
        "data_fingerprint_sha256": "d" * 64,
    }
    qualification = {
        "release_id": "release-v2",
        "metadata_backup": {"data_row_counts": {"orders": 99}},
    }
    monkeypatch.setattr(
        migration,
        "local_additive_plan",
        lambda *_args, **_kwargs: {
            "status": "ready",
            "release_id": "release-v2",
            "artifact": {"name": "1004_next.sql"},
            "source_schema_sha256": baseline,
            "resume_baseline_schema_sha256": baseline,
        },
    )
    monkeypatch.setattr(
        migration, "_local_discover_qualification", lambda *_args, **_kwargs: qualification
    )
    monkeypatch.setattr(migration, "_local_read_events", lambda *_args: [])
    monkeypatch.setattr(
        migration,
        "local_additive_source_snapshot",
        lambda *_args: {"snapshot": {"sha256": baseline}},
    )
    monkeypatch.setattr(
        migration, "_local_capture_backup_rows", lambda *_args: evidence
    )
    monkeypatch.setattr(
        migration,
        "server_identity",
        lambda *_args: {
            "database": source,
            "server": "mysql-local",
            "host": "127.0.0.1",
            "port": 3306,
        },
    )

    def create_dump(_config, database, dump_path, receipt_path, **_kwargs):
        Path(dump_path).parent.mkdir(parents=True, exist_ok=True)
        Path(dump_path).write_bytes(b"local dump")
        migration.write_receipt(
            receipt_path,
            {
                "kind": "source_backup",
                "database": database,
                "server": "mysql-local",
                "sha256": dump_digest,
                "size": 10,
            },
        )

    monkeypatch.setattr(migration, "create_source_dump", create_dump)
    monkeypatch.setattr(
        migration,
        "validate_dump",
        lambda dump_path, *_args: {
            "path": str(Path(dump_path).resolve()),
            "sha256": dump_digest,
        },
    )
    dump_path = tmp_path / "backup.sql"
    receipt_path = tmp_path / "backup.receipt.json"

    result = migration.local_additive_prepare_backup(
        SimpleNamespace(),
        source,
        receipt_root=tmp_path,
        backup_dump_path=dump_path,
        backup_receipt_path=receipt_path,
        mysql_container="mysql_db",
    )

    assert dump_path.is_file()
    assert receipt_path.is_file()
    assert result["kind"] == "local_additive_source_backup"
    assert result["release_id"] == "release-v2"
    assert result["database"] == source
    assert result["schema_sha256"] == baseline
    assert result["data_row_counts"] == {"orders": 3}
    assert result["sha256"] == dump_digest


def test_local_backup_validation_rejects_another_database(
    monkeypatch, tmp_path,
) -> None:
    receipt = {
        "kind": "local_additive_source_backup",
        "release_id": "release-v2",
        "database": "another_database",
        "server": "mysql-local",
        "host": "127.0.0.1",
        "port": 3306,
        "schema_sha256": "a" * 64,
    }
    monkeypatch.setattr(migration, "read_receipt", lambda _path: receipt)
    monkeypatch.setattr(
        migration,
        "server_identity",
        lambda *_args: {
            "database": "labor_union_local",
            "server": "mysql-local",
            "host": "127.0.0.1",
            "port": 3306,
        },
    )
    monkeypatch.setattr(
        migration,
        "validate_dump",
        lambda *_args: {"path": str(tmp_path / "backup.sql")},
    )

    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._local_validate_backup(
            SimpleNamespace(),
            "labor_union_local",
            {
                "release_id": "release-v2",
                "metadata_backup": {"data_row_counts": {"orders": 1}},
            },
            "a" * 64,
            backup_dump_path=tmp_path / "backup.sql",
            backup_receipt_path=tmp_path / "backup.json",
        )

    assert error.value.code == "backup_required"
    assert "identity differs" in str(error.value)


def test_duration_guard_is_bounded(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(additive, "plan", lambda *_args, **_kwargs: {"status": "current"})
    with pytest.raises(additive.LocalAdditiveBlocked) as error:
        additive.apply(SimpleNamespace(), "lu_test_dataset", receipt_root=tmp_path, duration_guard_ms=30_001)
    assert error.value.code == "duration_invalid"


@pytest.fixture
def phased_additive_apply(monkeypatch, tmp_path):
    """Fake only DB facts/effects; exercise the real journal and phase clocks."""
    state = SimpleNamespace(now=100.0, preparation_seconds=90, verification_seconds=90,
                            ddl_seconds=0.05, fail_ddl=False, drift=False, ddl=[])
    monkeypatch.setattr(migration.time_module, "monotonic", lambda: state.now)
    source, baseline = "lu_test_phase_budget", "a" * 64
    artifact = {"name": "1001_line_rich_menu_publication_step_saga.sql",
                "relative_path": "db/schema_parts/1001_line_rich_menu_publication_step_saga.sql"}
    qualification = {"release_id": "phase-budget-fixture", "_canonical_artifact": artifact}
    state.artifact = artifact
    state.lock_held = False
    monkeypatch.setattr(migration, "local_additive_plan", lambda *_a, **_k: {
        "status": "ready", "source_schema_sha256": baseline,
        "release_id": qualification["release_id"], "artifact": artifact})
    monkeypatch.setattr(migration, "_local_discover_qualification", lambda *_a, **_k: qualification)
    monkeypatch.setattr(migration, "split_sql", lambda _s: ["CREATE TABLE a (id INT)", "CREATE TABLE b (id INT)"])
    def backup(*_a, **_k):
        state.now += state.preparation_seconds
        return {"data_fingerprint_sha256": "b" * 64, "receipt_path": str(tmp_path / "backup.json"), "sha256": "c" * 64}
    monkeypatch.setattr(migration, "_local_validate_backup", backup)
    def verify_rows(*_a, **kwargs):
        if "altered_tables" in kwargs: state.now += state.verification_seconds
    monkeypatch.setattr(migration, "_local_verify_backup_rows", verify_rows)
    monkeypatch.setattr(migration, "_schema_snapshot", lambda *_a: {"sha256": "drift" if state.drift else baseline})
    monkeypatch.setattr(migration, "server_identity", lambda *_a: {"database": source})
    monkeypatch.setattr(migration, "local_additive_release_qualification", lambda *_a: {"schema_artifacts": [{"descriptor": {}}]})
    monkeypatch.setattr(migration, "local_additive_descriptor_state", lambda *_a: "exact")
    class Connection:
        def cursor(self): return self
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def close(self): pass
        def execute(self, sql, *_a):
            if sql.startswith("CREATE TABLE"):
                state.ddl.append(sql)
                if state.fail_ddl: raise OSError("synthetic unknown DDL outcome")
                state.now += state.ddl_seconds
    class Lock:
        def __enter__(self):
            state.lock_held = True
        def __exit__(self, *_a):
            state.lock_held = False
            return False
    monkeypatch.setattr(migration, "_local_connect", lambda *_a: Connection())
    monkeypatch.setattr(migration, "_local_maintenance_lock", lambda *_a: Lock())
    def run():
        return migration.local_additive_apply(SimpleNamespace(), source, receipt_root=tmp_path,
            backup_dump_path=tmp_path / "backup.sql", backup_receipt_path=tmp_path / "backup.json")
    state.run = run
    state.events = lambda: migration._local_read_events(tmp_path, source, qualification["release_id"])
    state.receipt = migration._local_receipt_path(tmp_path, source)
    return state


def test_slow_readonly_phases_do_not_consume_ddl_budget(phased_additive_apply):
    h = phased_additive_apply
    result = h.run()
    assert len(h.ddl) == 2 and result["status"] == "completed"
    timing = result["phase_timings"]
    assert timing["preparation"]["elapsed_ms"] >= 90_000
    assert timing["verification"]["elapsed_ms"] >= 90_000
    assert timing["ddl"]["elapsed_ms"] < 30_000
    assert h.events()[-1]["phase_timings"] == timing
    assert json.loads(h.receipt.read_text())["phase_timings"] == timing


@pytest.mark.parametrize("phase", ["preparation", "verification"])
def test_validation_deadline_stops_without_success_receipt(phased_additive_apply, phase):
    h = phased_additive_apply
    setattr(h, phase + "_seconds", 301)
    with pytest.raises(migration.LocalAdditiveBlocked) as error: h.run()
    assert error.value.code == phase + "_duration_exceeded"
    assert error.value.details["phase"] == phase
    assert len(h.ddl) == (0 if phase == "preparation" else 2)
    assert not h.receipt.exists()
    assert all(e["state"] != "completed" for e in h.events())


def test_exact_schema_after_verification_timeout_is_not_a_successful_replay(phased_additive_apply, monkeypatch, tmp_path):
    h = phased_additive_apply
    h.verification_seconds = 301
    with pytest.raises(migration.LocalAdditiveBlocked): h.run()
    current = {"status": "current", "release_id": "phase-budget-fixture"}
    monkeypatch.setattr(migration, "local_additive_plan", lambda *_a, **_k: current)
    with pytest.raises(migration.LocalAdditiveBlocked) as direct: h.run()
    assert direct.value.code == "verification_incomplete"
    monkeypatch.setattr(update, "build_additive_preview", lambda *_a, **_k: current)
    monkeypatch.setattr(update, "require_current_database", lambda p: p)
    with pytest.raises(update.LocalDatabaseUpdateError) as transport:
        update.apply_additive_update(SimpleNamespace(), "lu_test_phase_budget", tmp_path)
    assert transport.value.code == "verification_incomplete"
    assert len(h.ddl) == 2 and not h.receipt.exists()


def test_ddl_deadline_keeps_verified_progress_without_blind_replay(phased_additive_apply):
    h = phased_additive_apply
    h.ddl_seconds = 31
    with pytest.raises(migration.LocalAdditiveBlocked) as error: h.run()
    assert error.value.code == "blocked_duration_exceeded"
    assert error.value.details["phase"] == "ddl"
    assert error.value.details["verified_ordinals"] == [1]
    assert len(h.ddl) == 1 and not h.receipt.exists()
    events = h.events()
    _, verified = migration._local_resume_context(events, "phase-budget-fixture", "lu_test_phase_budget",
        events[0]["statement_hashes"], "changed-schema")
    assert set(verified) == {1}


def test_unknown_ddl_outcome_still_refuses_resume(phased_additive_apply):
    h = phased_additive_apply
    h.fail_ddl = True
    with pytest.raises(migration.LocalAdditiveBlocked) as failed: h.run()
    assert failed.value.details["outcome"] == "requires_reconciliation"
    events = h.events()
    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._local_resume_context(events, "phase-budget-fixture", "lu_test_phase_budget",
            events[0]["statement_hashes"], "unknown-schema")
    assert error.value.code == "resume_uncertain" and not h.receipt.exists()


def test_locked_source_drift_still_prevents_ddl(phased_additive_apply):
    h = phased_additive_apply
    h.drift = True
    with pytest.raises(migration.LocalAdditiveBlocked) as error: h.run()
    assert error.value.code == "source_changed" and not h.ddl


def test_validation_cursor_bounds_driver_and_stops_after_expiry(monkeypatch):
    clock = [100.0]
    calls = []
    monkeypatch.setattr(migration.time_module, "monotonic", lambda: clock[0])
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def execute(self, _sql):
            calls.append("query")
            clock[0] += 301
    class Connection:
        def cursor(self): return Cursor()
    def connect(_database, *, timeout_seconds):
        calls.append(timeout_seconds)
        return Connection()
    phase = migration._LocalAdditivePhase(SimpleNamespace(connect=connect), "preparation")
    with phase.connect("lu_test_phase").cursor() as cursor:
        with pytest.raises(migration.LocalAdditiveBlocked) as error: cursor.execute("SELECT 1")
        assert error.value.code == "preparation_duration_exceeded"
        with pytest.raises(migration.LocalAdditiveBlocked): cursor.execute("SELECT 2")
    assert calls == [30.0, "query"]


def test_updater_preserves_phase_failure_code_and_redacted_progress(monkeypatch, tmp_path):
    monkeypatch.setattr(update, "build_additive_preview", lambda *_a, **_k: {
        "status": "ready", "pending_releases": [{"release_id": "phase-fixture",
        "qualification_receipt": str(tmp_path / "qualification.json")}],
    })
    monkeypatch.setattr(update.additive, "prepare_backup", lambda *_a, **_k: None)
    def fail(*_a, **_k):
        raise migration.LocalAdditiveBlocked("preparation deadline", code="preparation_duration_exceeded",
            details={"phase": "preparation", "elapsed_ms": 300_001, "limit_ms": 300_000})
    monkeypatch.setattr(update.additive, "apply", fail)
    with pytest.raises(update.LocalDatabaseUpdateError) as error:
        update.apply_additive_update(SimpleNamespace(), "lu_test_phase", tmp_path)
    assert error.value.code == "preparation_duration_exceeded"
    assert error.value.details == {"phase": "preparation", "elapsed_ms": 300_001, "limit_ms": 300_000}


def test_journal_chain_detects_ordinal_or_digest_tampering(tmp_path) -> None:
    release_id = "test-release-v1"
    event = additive._append_event(
        tmp_path, "lu_test_dataset", release_id, "planned"
    )
    assert event["sequence"] == 1
    assert additive._read_events(
        tmp_path, "lu_test_dataset", release_id
    )[0]["state"] == "planned"
    path = migration._local_journal_path(
        tmp_path, "lu_test_dataset", release_id
    )
    assert path != migration._local_journal_path(
        tmp_path, "lu_test_dataset", "test-release-v2"
    )
    path.write_text(path.read_text(encoding="utf-8").replace("planned", "tampered"), encoding="utf-8")
    with pytest.raises(additive.LocalAdditiveBlocked, match="integrity"):
        additive._read_events(tmp_path, "lu_test_dataset", release_id)


def test_descriptor_state_rejects_owned_extra_indexes() -> None:
    qualification = migration.local_additive_release_qualification(
        "labor-union-line-rich-menu-publication-step-saga-2026-08-20-v1",
        "1001_line_rich_menu_publication_step_saga.sql",
    )
    descriptor = qualification["schema_artifacts"][0]["descriptor"]
    snapshot = {"columns": [], "indexes": [], "constraints": [], "key_columns": [], "foreign_keys": [], "triggers": [], "show_create_tables": {}, "views": []}
    table = next(iter(descriptor["tables"]))
    snapshot["indexes"].append({"table_name": table, "index_name": "PRIMARY", "non_unique": 0, "columns": "id"})
    snapshot["indexes"].append({"table_name": table, "index_name": "unexpected_owned_index", "non_unique": 1, "columns": "id"})
    assert migration.local_additive_descriptor_state(snapshot, descriptor, "1001_line_rich_menu_publication_step_saga.sql") == "drift"


@pytest.mark.parametrize(
    ("artifact", "table", "column"),
    (
        (
            "1015_controlled_file_reference_finalize_leases.sql",
            "scheduling_service_day_log_attachments",
            "provider_media_id",
        ),
        (
            "1018_hcm_resubmission_canonical_review_version.sql",
            "case_import_hcm_correction_events",
            "prior_occurrence_id",
        ),
    ),
)
def test_modified_parent_release_recognizes_exact_predecessor_as_absent(
    artifact, table, column,
) -> None:
    descriptor = migration._canonical_artifact_descriptor(artifact)
    predecessor = {
        "provider_media_id": {
            "column_type": "varchar(191)", "is_nullable": "NO",
            "column_default": None, "extra": "",
        },
        "prior_occurrence_id": {
            "column_type": "bigint", "is_nullable": "NO",
            "column_default": None, "extra": "",
        },
    }[column]
    snapshot = {
        "columns": [{"table_name": table, "column_name": column, **predecessor}],
        "indexes": [], "constraints": [], "key_columns": [],
        "foreign_keys": [], "triggers": [], "show_create_tables": {}, "views": [],
    }

    assert migration.local_additive_descriptor_state(
        snapshot, descriptor, artifact
    ) == "absent"

    assert migration._release_descriptor_metadata_state(
        snapshot,
        artifact,
        migration.OWNED_OBJECTS[artifact],
    ) == "absent"


@pytest.mark.parametrize(
    ("artifact", "table", "column", "column_type"),
    (
        (
            "1015_controlled_file_reference_finalize_leases.sql",
            "scheduling_service_day_log_attachments",
            "provider_media_id",
            "varchar(190)",
        ),
        (
            "1018_hcm_resubmission_canonical_review_version.sql",
            "case_import_hcm_correction_events",
            "prior_occurrence_id",
            "bigint unsigned",
        ),
    ),
)
def test_modified_parent_release_rejects_noncanonical_predecessor(
    artifact, table, column, column_type,
) -> None:
    descriptor = migration._canonical_artifact_descriptor(artifact)
    snapshot = {
        "columns": [{
            "table_name": table, "column_name": column,
            "column_type": column_type, "is_nullable": "NO",
            "column_default": None, "extra": "",
        }],
        "indexes": [], "constraints": [], "key_columns": [],
        "foreign_keys": [], "triggers": [], "show_create_tables": {}, "views": [],
    }

    assert migration.local_additive_descriptor_state(
        snapshot, descriptor, artifact
    ) == "drift"


def _twins_payroll_policy_predecessor_snapshot(descriptor):
    predecessor_policy_kind = {
        "column_type": "enum('citizen','subsidized_citizen','non_citizen')",
        "is_nullable": "NO",
        "column_default": None,
        "extra": "",
    }
    columns = [
        {
            "table_name": table,
            "column_name": column,
            **predecessor_policy_kind,
        }
        for table, column in (
            ("payroll_rate_policies", "policy_kind"),
            ("assignment_payroll_rate_snapshots", "policy_kind"),
            ("case_architecture_bootstrap_events", "payroll_policy_kind"),
            ("case_payroll_rate_policy_snapshots", "policy_kind"),
        )
    ]
    constraints = []
    key_columns = []
    foreign_keys = []
    for (table, name), contract in descriptor["foreign_keys"].items():
        constraints.append({
            "table_name": table,
            "constraint_name": name,
            "constraint_type": "FOREIGN KEY",
        })
        for column, referenced_column in zip(
            contract["columns"], contract["referenced_columns"], strict=True,
        ):
            key_columns.append({
                "table_name": table,
                "constraint_name": name,
                "column_name": column,
                "referenced_table_name": contract["referenced_table"],
                "referenced_column_name": referenced_column,
            })
        foreign_keys.append({
            "table_name": table,
            "constraint_name": name,
            "update_rule": contract["update_rule"],
            "delete_rule": contract["delete_rule"],
        })
    return {
        "columns": columns,
        "indexes": [],
        "constraints": constraints,
        "key_columns": key_columns,
        "foreign_keys": foreign_keys,
        "triggers": [],
        "show_create_tables": {},
        "views": [],
    }


def test_twins_payroll_release_recognizes_exact_predecessor_as_absent() -> None:
    artifact = "1037_twins_payroll_policy.sql"
    descriptor = migration._canonical_artifact_descriptor(artifact)
    snapshot = _twins_payroll_policy_predecessor_snapshot(descriptor)

    assert migration.local_additive_descriptor_state(
        snapshot, descriptor, artifact
    ) == "absent"
    assert migration._release_descriptor_metadata_state(
        snapshot, artifact, migration.OWNED_OBJECTS[artifact]
    ) == "absent"


def test_twins_payroll_release_rejects_noncanonical_predecessor() -> None:
    artifact = "1037_twins_payroll_policy.sql"
    descriptor = migration._canonical_artifact_descriptor(artifact)
    snapshot = _twins_payroll_policy_predecessor_snapshot(descriptor)
    snapshot["columns"][0]["column_type"] = "enum('citizen','non_citizen')"

    assert migration.local_additive_descriptor_state(
        snapshot, descriptor, artifact
    ) == "drift"


def test_local_descriptor_state_does_not_defer_missing_owned_trigger() -> None:
    artifact = "1001_line_rich_menu_publication_step_saga.sql"
    descriptor = migration._canonical_artifact_descriptor(artifact)
    columns = [
        {
            "table_name": table,
            "column_name": name,
            **spec,
            "generation_expression": "",
        }
        for table, specs in {
            **descriptor["tables"],
            **descriptor["parent_columns"],
        }.items()
        for name, spec in specs.items()
    ]
    indexes = [
        {
            "table_name": table,
            "index_name": name,
            "non_unique": spec["non_unique"],
            "columns": ",".join(spec["columns"]),
        }
        for (table, name), spec in descriptor["indexes"].items()
    ]
    constraints = []
    key_columns = []
    foreign_keys = []
    for (table, name), spec in descriptor["foreign_keys"].items():
        constraints.append({
            "table_name": table,
            "constraint_name": name,
            "constraint_type": "FOREIGN KEY",
            "enforced": "YES",
            "check_clause": None,
        })
        foreign_keys.append({
            "table_name": table,
            "constraint_name": name,
            "update_rule": spec["update_rule"],
            "delete_rule": spec["delete_rule"],
        })
        for position, (column, referenced) in enumerate(
            zip(spec["columns"], spec["referenced_columns"], strict=True), 1
        ):
            key_columns.append({
                "table_name": table,
                "constraint_name": name,
                "column_name": column,
                "ordinal_position": position,
                "referenced_table_name": spec["referenced_table"],
                "referenced_column_name": referenced,
            })
    for (table, name), clause in descriptor["checks"].items():
        constraints.append({
            "table_name": table,
            "constraint_name": name,
            "constraint_type": "CHECK",
            "enforced": "YES",
            "check_clause": clause,
        })
    snapshot = {
        "columns": columns,
        "indexes": indexes,
        "constraints": constraints,
        "key_columns": key_columns,
        "foreign_keys": foreign_keys,
        "triggers": [
            {"trigger_name": name, **spec}
            for name, spec in descriptor["triggers"].items()
        ],
        "show_create_tables": {},
        "views": [],
    }
    missing_trigger = next(iter(descriptor["triggers"]))
    snapshot["triggers"] = [
        row for row in snapshot["triggers"]
        if row["trigger_name"] != missing_trigger
    ]
    assert migration.local_additive_descriptor_state(snapshot, descriptor, artifact) == "partial"


def test_local_prerequisite_projection_is_narrow_and_preserves_parent_contract() -> None:
    media = migration._local_prerequisite_descriptor(
        "156_line_publication_media_order_group.sql"
    )
    assert set(media["tables"]) == {"line_rich_menu_publication_tasks"}
    assert not media["parent_columns"]
    assert not media["triggers"]
    runtime = migration._local_prerequisite_descriptor(
        "159_line_messaging_publication_runtime.sql"
    )
    assert set(runtime["tables"]) == {"line_rich_menu_publication_step_receipts"}
    assert set(runtime["parent_columns"]["line_domain_outbox"]) == {
        "max_attempts", "error_message"
    }
    assert runtime["parent_columns"]["line_domain_outbox"]["max_attempts"] == {
        "column_type": "int unsigned", "is_nullable": "NO",
        "column_default": "3", "extra": "",
    }


def test_only_fk_named_nonunique_support_index_is_accepted() -> None:
    descriptor = {
        "foreign_keys": {
            ("child", "fk_child_parent"): {"columns": ("parent_id",)}
        }
    }
    indexes = {
        ("child", "fk_child_parent"): {
            "non_unique": 1, "columns": ("parent_id",)
        },
        ("child", "unrelated"): {
            "non_unique": 1, "columns": ("parent_id",)
        },
        ("child", "unique_parent"): {
            "non_unique": 0, "columns": ("parent_id",)
        },
    }
    assert migration._auto_fk_supporting_index_keys(
        indexes, descriptor, set(indexes)
    ) == {("child", "fk_child_parent")}


def test_narrow_prerequisite_ignores_unrelated_media_and_order_objects() -> None:
    descriptor = migration._local_prerequisite_descriptor(
        "156_line_publication_media_order_group.sql"
    )
    normalized = migration._normalize_local_descriptor(descriptor)
    columns = [
        {
            "table_name": table,
            "column_name": name,
            **spec,
        }
        for table, specs in normalized["tables"].items()
        for name, spec in specs.items()
    ]
    columns.append({
        "table_name": "line_media_records", "column_name": "id",
        "column_type": "bigint unsigned", "is_nullable": "NO",
        "column_default": None, "extra": "auto_increment",
    })
    indexes = [
        {
            "table_name": table,
            "index_name": name,
            "non_unique": contract["non_unique"],
            "columns": ",".join(contract["columns"]),
        }
        for (table, name), contract in normalized["indexes"].items()
    ]
    indexes.append({
        "table_name": "line_media_records", "index_name": "PRIMARY",
        "non_unique": 0, "columns": "id",
    })
    snapshot = {
        "columns": columns,
        "indexes": indexes,
        "constraints": [{
            "table_name": "line_rich_menu_publication_tasks",
            "constraint_name": "chk_line_rich_menu_definition",
            "constraint_type": "CHECK", "enforced": "YES",
            "check_clause": "JSON_TYPE(definition_snapshot) = 'OBJECT'",
        }],
        "key_columns": [], "foreign_keys": [], "triggers": [],
        "show_create_tables": {}, "views": [],
    }
    assert migration.local_additive_descriptor_state(
        snapshot, descriptor, "156_line_publication_media_order_group.sql"
    ) == "exact"


def test_resume_context_requires_immutable_baseline_and_rejects_unknown_started_statement() -> None:
    hashes = ["a" * 64, "b" * 64]
    with pytest.raises(additive.LocalAdditiveBlocked, match="immutable pre-apply baseline"):
        migration._local_resume_context(
            [{"state": "planned"}], "release", "source", hashes, "baseline"
        )
    events = [
        {"state": "baseline_captured", "release_id": "release", "source_database": "source", "source_schema_sha256": "baseline", "statement_hashes": hashes},
        {"state": "statement_started", "release_id": "release", "source_database": "source", "ordinal": 1, "statement_sha256": hashes[0]},
    ]
    with pytest.raises(additive.LocalAdditiveBlocked, match="unverified DDL outcome"):
        migration._local_resume_context(events, "release", "source", hashes, "after-partial")


def test_default_auto_route_never_calls_legacy_replacement(tmp_path, monkeypatch) -> None:
    config = SimpleNamespace(host="127.0.0.1")
    monkeypatch.setattr(update.migration, "config_from_env", lambda _path: (config, "lu_test_dataset"))
    monkeypatch.setattr(update, "resolve_mysql_container", lambda _value: "mysql_db")
    monkeypatch.setattr(update, "build_additive_preview", lambda *_args, **_kwargs: {"status": "current"})
    monkeypatch.setattr(update, "apply_additive_update", lambda *_args, **_kwargs: {"status": "completed"})
    monkeypatch.setattr(update, "apply_update", lambda *_args, **_kwargs: pytest.fail("legacy replacement route called"))
    result = update.update_local_database(environment_file=tmp_path / ".env", apply=True, confirm_configured_database=True)
    assert result["status"] == "completed"


def test_explicit_replacement_requires_allow_long_run(tmp_path, monkeypatch) -> None:
    config = SimpleNamespace(host="127.0.0.1")
    monkeypatch.setattr(update.migration, "config_from_env", lambda _path: (config, "lu_test_dataset"))
    monkeypatch.setattr(update, "resolve_mysql_container", lambda _value: "mysql_db")
    with pytest.raises(update.LocalDatabaseUpdateError, match="allow-long-run"):
        update.update_local_database(environment_file=tmp_path / ".env", strategy="replacement", apply=True, confirm_configured_database=True)


@pytest.mark.parametrize("fail_at", [None, "before", "after"])
def test_matching_lifecycle_apply_audits_under_named_lock_before_and_after_ddl(
    phased_additive_apply, monkeypatch, fail_at,
):
    from scripts import matching_lifecycle_audit
    h = phased_additive_apply
    h.artifact["name"] = migration._MATCHING_LIFECYCLE_GUARD_ARTIFACT
    audits = []

    def audit(_config, database):
        assert h.lock_held
        assert database == "lu_test_phase_budget"
        phase = "after" if h.ddl else "before"
        audits.append(phase)
        if phase == fail_at:
            return [{"violation": "ghost_availability_lock_day", "case_no": "fixture", "lock_id": 4}]
        return []

    monkeypatch.setattr(matching_lifecycle_audit, "read_matching_lifecycle_violations", audit)
    if fail_at:
        with pytest.raises(migration.LocalAdditiveBlocked) as error:
            h.run()
        assert error.value.code == "matching_lifecycle_violations"
        assert not h.receipt.exists()
        assert all(event["state"] != "completed" for event in h.events())
        assert len(h.ddl) == (0 if fail_at == "before" else 2)
    else:
        result = h.run()
        assert result["matching_lifecycle"] == {"status": "passed", "violation_count": 0}
        assert h.events()[-1]["matching_lifecycle"] == result["matching_lifecycle"]
        assert json.loads(h.receipt.read_text())["matching_lifecycle"] == result["matching_lifecycle"]
    assert audits == (["before"] if fail_at == "before" else ["before", "after"])
