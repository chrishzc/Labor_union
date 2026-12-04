import hashlib
import json
from pathlib import Path

import pytest

from scripts import migrate_preserved_database_additive_schema as migration
from shared_kernel.migration_release import load_migration_release_manifest


ROOT = Path(__file__).resolve().parents[8]
RECEIPT_RELEASES = (
    pytest.param("downstream_versions", 227, 1044,
        "labor-union-order-details-owner-dates-2026-09-15-v1",
        ("client_finance_version", "payroll_version"), "bigint unsigned", "bigint",
        id="finance-and-payroll-versions"),
    pytest.param("scheduling_receipt", 228, 1045,
        "labor-union-order-terms-optional-downstream-versions-2026-09-22-v1",
        ("scheduling_command_receipt_id",), "bigint", "bigint unsigned",
        id="scheduling-receipt"),
)


def _snapshot(columns, column_type, *, nullable):
    return {
        "columns": [
            {
                "table_name": "order_terms_apply_receipts",
                "column_name": column,
                "column_type": column_type,
                "is_nullable": nullable,
                "column_default": None,
                "extra": "",
            }
            for column in columns
        ],
        "indexes": [],
        "constraints": [],
        "key_columns": [],
        "foreign_keys": [],
        "triggers": [],
        "show_create_tables": {},
        "views": [],
    }


@pytest.mark.parametrize(
    ("release", "fresh_number", "bridge_number", "baseline", "columns", "column_type", "wrong_type"),
    RECEIPT_RELEASES,
)
def test_order_terms_receipt_upgrade_preserves_nullable_contract(
    release, fresh_number, bridge_number, baseline, columns, column_type, wrong_type,
):
    suffix = f"order_terms_optional_{release}"
    manifest_path = ROOT / "db/migration_releases" / f"labor_union_2026_09_22_{suffix}_v1.json"
    artifact_name = f"{bridge_number}_{suffix}.sql"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifact = manifest_data["artifacts"][0]

    assert manifest_data["source_baseline"]["baseline_id"] == baseline
    assert artifact["data_effect"] == "schema_only"
    assert manifest_data["backfills"] == []
    for entry in (artifact, manifest_data["descriptor_artifact"]):
        assert hashlib.sha256((ROOT / entry["relative_path"]).read_bytes()).hexdigest() == entry["sha256"]

    for file_name in (f"{fresh_number}_{suffix}.sql", artifact_name):
        sql = (ROOT / "db/schema_parts" / file_name).read_text(encoding="utf-8")
        assert all(f"{column} {column_type.upper()} NULL" in sql for column in columns)

    manifest = load_migration_release_manifest(manifest_path, ROOT)
    released = manifest.owned_object_descriptors(ROOT)[artifact_name]
    canonical = migration._canonical_artifact_descriptor(artifact_name)
    for kind in ("tables", "parent_columns", "indexes", "foreign_keys", "checks"):
        assert released[kind] == canonical[kind]
    assert released["triggers"] == set(canonical["triggers"])

    predecessor = _snapshot(columns, column_type, nullable="NO")
    current = _snapshot(columns, column_type, nullable="YES")
    drift = _snapshot(columns, column_type, nullable="YES")
    drift["columns"][0]["column_type"] = wrong_type
    assert migration.local_additive_descriptor_state(predecessor, canonical, artifact_name) == "absent"
    assert migration._release_descriptor_metadata_state(predecessor, artifact_name, released) == "absent"
    assert migration.local_additive_descriptor_state(current, canonical, artifact_name) == "exact"
    assert migration.local_additive_descriptor_state(drift, canonical, artifact_name) == "drift"
