"""LINE migration release-chain and preserved source data contracts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import migrate_preserved_database_additive_schema as runner


ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())
MANIFESTS = tuple(
    ROOT / "db" / "migration_releases" / f"labor_union_2026_08_{day:02}_line_stage{stage}_v1.json"
    for stage, day in enumerate((8, 8, 8, 8, 8, 9, 9), start=2)
)
EXPECTED_ARTIFACTS = (
    "154_line_integration_inbox_delivery.sql",
    "155_line_identity_review_configuration.sql",
    "156_line_publication_media_order_group.sql",
    "157_line_runtime_control.sql",
    "158_line_identity_runtime.sql",
    "159_line_messaging_publication_runtime.sql",
    "160_line_order_group_runtime.sql",
    "161_runtime_monitoring_line_alerts.sql",
    "162_matching_line_communication.sql",
    "163_knowledge_runtime.sql",
    "164_line_rich_menu_preview_bridge.sql",
)


@pytest.fixture
def restore_runner_release(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("RELEASE_MANIFEST", "SCHEMA_PARTS", "OWNED_OBJECTS", "MANIFEST_DRIVEN_RELEASE"):
        monkeypatch.setattr(runner, name, getattr(runner, name))


@pytest.mark.parametrize(("manifest_count", "artifact_count"), ((3, 5), (4, 6), (5, 8), (6, 9), (7, 11)))
def test_line_release_chain_selects_ordered_prefix(
    manifest_count: int, artifact_count: int, restore_runner_release: None,
) -> None:
    runner.configure_release_manifests(MANIFESTS[:manifest_count])

    assert tuple(path.name for path in runner.SCHEMA_PARTS) == EXPECTED_ARTIFACTS[:artifact_count]
    assert runner.MANIFEST_DRIVEN_RELEASE is True
    assert len(runner.RELEASE_MANIFEST.manifests) == manifest_count
    assert set(runner.OWNED_OBJECTS) == set(EXPECTED_ARTIFACTS[:artifact_count])


def test_line_release_chain_rejects_reverse_order(restore_runner_release: None) -> None:
    with pytest.raises(runner.UpgradeBlocked, match="unique and ordered"):
        runner.configure_release_manifests(reversed(MANIFESTS[:3]))


@pytest.mark.parametrize(
    ("source", "candidate"),
    (
        ("labor_union", "lu_test_candidate"),
        ("lu_test_source", "labor_union_candidate"),
    ),
)
def test_rehearsal_rejects_non_test_database_names(
    source: str,
    candidate: str,
) -> None:
    with pytest.raises(runner.UpgradeBlocked, match=r"lu_test_\*"):
        runner.validate_rehearsal_database_names(source, candidate)


def test_candidate_can_add_tables_while_preserving_source_data() -> None:
    source = {"line_users": {"count": 2, "checksum": 10}}
    candidate = {
        **source,
        "line_platform_users": {"count": 2, "checksum": 20},
    }

    assert runner._candidate_preserves_source_data(source, candidate) is True


def test_additive_columns_compare_only_the_source_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = {
        "columns": [
            {"table_name": "line_domain_outbox", "column_name": "id"},
            {"table_name": "line_domain_outbox", "column_name": "status"},
        ]
    }
    calls: list[tuple[str, tuple[str, ...]]] = []

    def evidence(_config, database, _table, columns):
        calls.append((database, tuple(columns)))
        return {
            "columns": columns,
            "row_count": 1,
            "rows_sha256": "same-legacy-values",
        }

    monkeypatch.setattr(runner, "_table_projection_evidence", evidence)

    result = runner._verify_source_column_projection_preserved(
        None,
        "lu_test_source",
        "lu_test_candidate",
        "line_domain_outbox",
        snapshot,
    )

    assert result["rows_sha256"] == "same-legacy-values"
    assert calls == [
        ("lu_test_source", ("id", "status")),
        ("lu_test_candidate", ("id", "status")),
    ]


def test_additive_projection_rejects_changed_legacy_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = {
        "columns": [
            {"table_name": "line_domain_outbox", "column_name": "id"},
        ]
    }

    def evidence(_config, database, _table, columns):
        return {
            "columns": columns,
            "row_count": 1,
            "rows_sha256": database,
        }

    monkeypatch.setattr(runner, "_table_projection_evidence", evidence)

    with pytest.raises(
        runner.UpgradeBlocked,
        match="preserved table projection changed",
    ):
        runner._verify_source_column_projection_preserved(
            None,
            "lu_test_source",
            "lu_test_candidate",
            "line_domain_outbox",
            snapshot,
        )


def test_stage6_descriptor_claims_only_columns_added_by_stage6() -> None:
    descriptor_path = (
        ROOT
        / "db"
        / "migration_releases"
        / "labor_union_2026_08_08_line_stage6_v1.descriptors.json"
    )
    descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
    columns = descriptor["descriptors"][
        "160_line_order_group_runtime.sql"
    ]["tables"]["line_order_group_bindings"]

    assert columns == ["last_invitation_at_utc", "activated_at_utc"]
    assert "binding_status" not in columns


def test_stage7_descriptor_owns_only_stage7_matching_objects() -> None:
    descriptor = _load_stage7_descriptor()
    tables = descriptor["descriptors"]["162_matching_line_communication.sql"]["tables"]

    assert tables["caregiver_matching_plans"] == ["communication_version"]
    assert set(tables) == {
        "caregiver_matching_plans",
        "matching_notification_intents",
        "matching_line_interactions",
        "matching_response_events",
    }


def test_stage7_descriptor_never_persists_raw_interaction_tokens() -> None:
    descriptor = _load_stage7_descriptor()
    interaction_columns = descriptor["descriptors"][
        "162_matching_line_communication.sql"
    ]["tables"]["matching_line_interactions"]

    assert "token_hash" in interaction_columns
    assert "token" not in interaction_columns


def _load_stage7_descriptor() -> dict[str, object]:
    path = ROOT / "db" / "migration_releases" / (
        "labor_union_2026_08_09_line_stage7_v1.descriptors.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def test_stage8_descriptor_extends_governed_knowledge_and_preview_roots() -> None:
    descriptors = _stage8_descriptors()
    knowledge_tables = set(descriptors["163_knowledge_runtime.sql"]["tables"])
    preview_tables = set(
        descriptors["164_line_rich_menu_preview_bridge.sql"]["tables"]
    )

    assert "knowledge_items" in knowledge_tables
    assert "knowledge_answer_receipts" in knowledge_tables
    assert preview_tables == {"line_rich_menu_publish_previews"}


def test_stage8_manifest_requires_all_independent_runtime_restarts() -> None:
    manifest = json.loads(MANIFESTS[-1].read_text(encoding="utf-8"))
    restart_targets = set(
        manifest["application_compatibility"]["required_restart_targets"]
    )

    assert restart_targets == {
        "api",
        "line-worker",
        "knowledge-retrieval-worker",
        "runtime-monitor",
    }


def _stage8_descriptors() -> dict[str, object]:
    path = ROOT / "db" / "migration_releases" / (
        "labor_union_2026_08_09_line_stage8_v1.descriptors.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))["descriptors"]
