"""Both finance case ledgers use the same immutable schema contract."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts import migrate_preserved_database_additive_schema as migration
from scripts.build_validation_schema_release import verify_release, write_release
from scripts.schema_assembly import load_schema_assembly
from scripts.verify_validation_schema_manifest import load_manifest

ROOT = Path(__file__).resolve().parents[8]


@pytest.mark.parametrize(
    ("release_name", "fresh_name", "operation_key"),
    (
        ("labor_union_2026_11_04_finance_case_arrangements_v1.json", "244_finance_case_arrangements.sql",
         "uk_finance_arrangement_operation"),
        ("labor_union_2026_11_05_finance_case_subsidy_plans_v1.json", "245_finance_case_subsidy_plans.sql",
         "uk_finance_subsidy_plan_operation"),
    ),
)
def test_finance_case_ledger_is_additive_and_immutable(release_name: str, fresh_name: str, operation_key: str) -> None:
    data = json.loads((ROOT / "db/migration_releases" / release_name).read_text(encoding="utf-8"))
    assert data["backfills"] == []
    artifact = data["artifacts"][0]
    assert artifact["data_effect"] == "schema_only"
    for item in (artifact, data["descriptor_artifact"]):
        assert hashlib.sha256((ROOT / item["relative_path"]).read_bytes()).hexdigest() == item["sha256"]
    assert release_name in migration.DEFAULT_RELEASE_MANIFESTS
    assert fresh_name in {path.name for path in load_schema_assembly().active_artifact_paths}

    fresh = (ROOT / "db/schema_parts" / fresh_name).read_bytes()
    assert fresh == (ROOT / artifact["relative_path"]).read_bytes()
    sql = fresh.decode("utf-8")
    assert "PRIMARY KEY (case_no,version)" in sql
    assert f"UNIQUE KEY {operation_key}" in sql
    assert "BEFORE UPDATE" in sql and "BEFORE DELETE" in sql
    assert not any(command in sql.upper() for command in ("UPDATE ORDERS", "DELETE FROM", "INSERT INTO", "ALTER TABLE"))


def test_fresh_validation_schema_includes_finance_ledgers(tmp_path: Path) -> None:
    manifest = load_manifest()
    release = write_release(manifest, tmp_path / "validation_schema.sql")
    assert verify_release(manifest, release) == []
