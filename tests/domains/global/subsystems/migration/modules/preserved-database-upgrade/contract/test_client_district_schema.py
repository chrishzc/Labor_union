"""The client district release must be discoverable by preserve-data upgrades."""

from pathlib import Path

import pytest

from scripts import migrate_preserved_database_additive_schema as migration
from scripts.schema_assembly import load_schema_assembly
from shared_kernel.migration_release import load_migration_release_manifest

ROOT = Path(__file__).resolve().parents[8]
ARTIFACT = "1091_client_district.sql"
PREDECESSOR = "1090_contract_signback_existing_sources.sql"
MANIFEST = ROOT / "db/migration_releases/labor_union_2026_12_02_client_district_v1.json"


def test_client_district_is_the_additive_successor_of_existing_signback_sources() -> None:
    release = load_migration_release_manifest(MANIFEST, ROOT)
    entries = migration._local_ordered_upgrade_entries()
    artifact_names = [entry["artifact"]["name"] for entry in entries]
    index = artifact_names.index(ARTIFACT)

    assert artifact_names[index - 1] == PREDECESSOR
    assert entries[index - 1]["release_id"] == release.source_baseline_id
    assert entries[index]["release_id"] == release.release_id
    assert entries[index]["data_effect"] == "schema_only"
    assert not release.backfills

    (schema_path,) = release.schema_paths(ROOT)
    assert schema_path in load_schema_assembly().active_artifact_paths
    (statement,) = migration.split_sql(schema_path.read_text(encoding="utf-8"))
    assert migration._local_classify_statement(statement) == "alter_add_only"


@pytest.mark.parametrize(
    ("column_changes", "expected_state"),
    [
        (None, "absent"),
        ({}, "exact"),
        ({"column_type": "varchar(21)"}, "drift"),
        ({"is_nullable": "NO"}, "drift"),
        ({"column_default": "東區"}, "drift"),
        ({"collation_name": "utf8mb4_bin"}, "drift"),
    ],
)
def test_preserve_data_classifies_the_district_column_metadata(
    column_changes: dict[str, str] | None, expected_state: str,
) -> None:
    columns: list[dict[str, str | None]] = [
        {"table_name": "clients", "column_name": "id"},
    ]
    if column_changes is not None:
        columns.append({
            "table_name": "clients",
            "column_name": "district",
            "column_type": "varchar(20)",
            "is_nullable": "YES",
            "column_default": None,
            "extra": "",
            "character_set_name": "utf8mb4",
            "collation_name": "utf8mb4_unicode_ci",
            **column_changes,
        })
    snapshot = {
        "columns": columns, "indexes": [], "constraints": [],
        "key_columns": [], "foreign_keys": [], "triggers": [],
        "views": [], "show_create_tables": {},
    }
    released = migration.RELEASE_MANIFEST.descriptors[ARTIFACT]
    assert migration._release_descriptor_metadata_state(
        snapshot, ARTIFACT, released,
    ) == expected_state
