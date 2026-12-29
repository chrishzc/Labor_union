"""Matching lifecycle DB changes have an exact, shared migration and fresh contract."""
from pathlib import Path
import re

from scripts import migrate_preserved_database_additive_schema as migration
from scripts.compact_fresh_schema import load_compact_plan
from scripts.sql_statements import split_sql
from scripts.verify_validation_schema_manifest import load_manifest, verify_manifest

ROOT = Path(__file__).resolve().parents[4]
ARTIFACT = "1096_matching_lifecycle_guards.sql"
NAMES = {
    "trg_caregiver_matching_plans_before_update",
    "trg_caregiver_availability_locks_before_update",
    "trg_caregiver_availability_locks_before_insert",
    "trg_caregiver_availability_lock_days_before_update",
    "trg_caregiver_availability_lock_days_before_insert",
}


def test_guard_contracts_are_identical_in_preserved_and_fresh_schema():
    def triggers(statements):
        result = {}
        for statement in statements:
            if match := re.fullmatch(
                r"CREATE TRIGGER `?(\w+)`?\s+(BEFORE|AFTER)\s+(INSERT|UPDATE|DELETE)\s+ON\s+"
                r"`?(\w+)`?\s+FOR EACH ROW\s+(.+)", statement, re.S | re.I,
            ):
                name, timing, event, table, action = match.groups()
                if name in NAMES:
                    result[name] = (timing, event, table, migration._normalize_sql_contract(action))
        return result
    new = triggers(split_sql((ROOT / "db/schema_parts" / ARTIFACT).read_text()))
    fresh = triggers(split_sql((ROOT / "db/fresh_schema/labor_union_fresh_current.sql").read_text()))
    assert set(new) == NAMES
    assert fresh == new
    assert not verify_manifest(load_manifest())
    load_compact_plan()


def test_predecessor_successor_and_drift_are_distinct():
    part = migration._canonical_artifact_descriptor(ARTIFACT)
    before, after = migration._contract_signback_trigger_contracts(ARTIFACT)
    def snap(contracts):
        return {
            "columns": [{"table_name": table, "column_name": "id"} for table in (
                "caregiver_matching_plans", "caregiver_availability_locks",
                "caregiver_availability_lock_days", "matching_line_interactions",
            )],
            "triggers": [{"trigger_name": name, **contract} for name, contract in contracts.items()],
            "indexes": [], "constraints": [], "foreign_keys": [], "key_columns": [],
            "show_create_tables": {}, "views": [],
        }
    state = lambda contracts: migration.local_additive_descriptor_state(snap(contracts), part, ARTIFACT)
    assert state(before) == "absent"
    assert state(after) == "exact"
    missing = dict(after)
    missing.pop("trg_caregiver_availability_lock_days_before_insert")
    assert state(missing) == "partial"
    altered = {**after, "trg_caregiver_availability_lock_days_before_insert": {
        **after["trg_caregiver_availability_lock_days_before_insert"], "action_statement": "SET NEW.active_marker=1",
    }}
    assert state(altered) == "drift"
    projected = migration._project_contract_signback_guard_predecessor(snap(after), ARTIFACT)
    assert {row["trigger_name"]: row for row in projected["triggers"]} == {row["trigger_name"]: row for row in snap(before)["triggers"]}


def test_manifest_post_schema_verification_requires_actual_zero_violation_audit(monkeypatch):
    import pytest
    from scripts import matching_lifecycle_audit
    from unittest.mock import Mock

    fake = Mock(return_value=[])
    monkeypatch.setattr(matching_lifecycle_audit, "read_matching_lifecycle_violations", fake)
    contract_id = "matching-lifecycle-guards-exact"
    states = {ARTIFACT: "exact"}
    config = object()
    validator = migration._post_schema_verification_validators(
        states, config=config, candidate="lu_test_candidate",
    )[contract_id]
    evidence = validator()
    assert evidence["matching_lifecycle"] == {"status": "passed", "violation_count": 0}
    fake.assert_called_once_with(config, "lu_test_candidate")
    fake.return_value = [{"violation": "orphan_availability_lock", "case_no": "synthetic", "lock_id": 4}]
    with pytest.raises(migration.UpgradeBlocked, match="matching lifecycle violations"):
        validator()
    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration._verify_matching_lifecycle(config, "lu_test_candidate", local=True)
    assert error.value.code == "matching_lifecycle_violations"
    assert error.value.details["violations"] == fake.return_value
    with pytest.raises(migration.UpgradeBlocked, match="requires candidate access"):
        migration._post_schema_verification_validators(states)[contract_id]()


def test_local_plan_reuses_snapshot_classification_and_preflights_before_qualification(monkeypatch, tmp_path):
    import pytest
    from scripts import matching_lifecycle_audit
    from unittest.mock import Mock

    snapshot = {"columns": [{"table_name": name} for name in matching_lifecycle_audit.MATCHING_LIFECYCLE_TABLES]}
    preflight = Mock(return_value=[{"violation": "ghost_availability_lock_day", "case_no": "fixture"}])
    monkeypatch.setattr(matching_lifecycle_audit, "read_matching_lifecycle_violations", preflight)
    monkeypatch.setattr(migration, "database_exists", lambda *_: True)
    source = "lu_test_matching_preflight"
    readback = {"snapshot": snapshot, "owned_states": {ARTIFACT: "absent"}}
    monkeypatch.setattr(migration, "local_additive_source_snapshot", lambda *_: readback)
    chain = Mock(side_effect=RuntimeError("next qualification step"))
    monkeypatch.setattr(migration, "_local_ordered_chain_plan", chain)

    with pytest.raises(migration.LocalAdditiveBlocked) as error:
        migration.local_additive_plan(object(), source, receipt_root=tmp_path)
    assert error.value.code == "matching_lifecycle_violations"
    chain.assert_not_called()
    preflight.assert_called_once()

    # If an older schema does not yet have the matching tables, return to the
    # real ordered chain. Do not call an audit against nonexistent tables.
    snapshot["columns"] = []
    preflight.reset_mock()
    with pytest.raises(RuntimeError, match="next qualification step"):
        migration.local_additive_plan(object(), source, receipt_root=tmp_path)
    preflight.assert_not_called()
    assert chain.call_args.args[2] is snapshot

    # An unrelated release must not reclassify or audit an exact 1096 again.
    snapshot["columns"] = [{"table_name": name} for name in matching_lifecycle_audit.MATCHING_LIFECYCLE_TABLES]
    readback["owned_states"][ARTIFACT] = "exact"
    preflight.reset_mock()
    with pytest.raises(RuntimeError, match="next qualification step"):
        migration.local_additive_plan(object(), source, receipt_root=tmp_path)
    preflight.assert_not_called()
