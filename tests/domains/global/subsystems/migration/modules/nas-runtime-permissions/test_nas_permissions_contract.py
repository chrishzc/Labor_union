"""Offline policy oracles; real MySQL grants/rollback require engine qualification."""
import re
from pathlib import Path
import pytest

from infrastructure.mysql.nas_mutations import PROCEDURES, RELATIONS, call_mutation
from infrastructure.mysql.nas_permissions import _table_grants, account_names, procedure_sql


def test_line_has_no_delete_ddl_or_account_security_write_and_no_approval_write():
    grants = dict(_table_grants("line", ["clients", "orders", "staff", "admin_users", "admin_root_account",
        "provisional_client_registrations", "provisional_registration_conflicts", "scheduling_service_day_logs"]))
    assert "admin_root_account" not in grants
    assert not any("password_hash" in value or value == "INSERT" for value in grants["admin_users"])
    assert grants["admin_users"][-1] == "UPDATE (linked_line_user_id)"
    assert grants["orders"] == ["SELECT"]
    assert grants["clients"] == ["SELECT", "UPDATE (line_user_id)"]
    assert "provisional_client_registrations" not in grants
    assert "provisional_registration_conflicts" not in grants
    management = dict(_table_grants("management", ["provisional_client_registrations"]))
    assert "INSERT" in management["provisional_client_registrations"]
    assert grants["scheduling_service_day_logs"] == ["SELECT"]
    assert not any("line" in profiles for _, _, profiles in PROCEDURES.values())
    assert dict(_table_grants("line", ["application_command_claims"])) == {
        "application_command_claims": ["SELECT", "INSERT"]}


def test_line_cannot_bypass_private_photo_owner_with_direct_file_metadata_writes():
    from infrastructure.mysql.nas_permissions import LINE_PRIVATE_PHOTO_TABLES
    assert all(privileges == ["SELECT"] for _, privileges in
               _table_grants("line", sorted(LINE_PRIVATE_PHOTO_TABLES)))
    assert all("INSERT" in privileges for _, privileges in
               _table_grants("management", sorted(LINE_PRIVATE_PHOTO_TABLES)))


def test_order_change_request_privileges_separate_submission_from_completion():
    table = "order_change_requests"
    line = dict(_table_grants("line", [table]))[table]
    management = dict(_table_grants("management", [table]))[table]
    assert line == [
        "SELECT", "INSERT (case_no,client_id,kind,before_payload,requested_payload,"
        "idempotency_digest,command_fingerprint,submitted_at)",
    ]
    assert management == ["SELECT", "UPDATE (result,completed_by,completed_by_name,completed_at)"]
    assert dict(_table_grants("access", [table])) == {}


def test_management_retains_business_writes_but_not_direct_deletes_or_audit_edits():
    grants = dict(_table_grants("management", ["staff", "holidays", "admin_users", "admin_audit_logs",
                                               "admin_audit_log_archive", "staff_certifications"]))
    assert "INSERT" in grants["holidays"]
    assert any("UPDATE" in item for item in grants["staff"])
    assert grants["admin_audit_logs"] == ["SELECT", "INSERT"]
    assert grants["admin_audit_log_archive"] == ["SELECT"]
    assert grants["staff_certifications"] == ["SELECT", "INSERT"]
    assert not any("password_hash" in item for item in grants["admin_users"])
    assert not any("DELETE" in item for values in grants.values() for item in values)


def test_order_group_history_deletion_requires_scoped_management_procedure():
    from infrastructure.mysql.nas_permissions import DELETE_TABLES

    history_tables = {"line_order_group_binding_events", "line_order_group_runtime_events", "line_order_group_participants"}
    assert history_tables <= DELETE_TABLES
    tables = sorted(history_tables | {"line_order_group_bindings", "orders", "admin_command_receipts", "application_command_claims"})
    for profile in ("management", "line", "access", "maintenance"):
        assert all("DELETE" not in privileges for _, privileges in _table_grants(profile, tables))
    _, sql, profiles = PROCEDURES["lu_nas_delete_order_group_history_v1"]
    assert profiles == ("management",)
    assert "aggregate_version=p_version AND group_id IS NULL AND binding_status='unbound' FOR UPDATE" in sql
    assert "command_family='line_order_group_history_delete/v1'" in sql
    for table in history_tables:
        assert f"DELETE FROM {table} WHERE case_no=p_case" in sql


def test_fixed_procedures_have_no_dynamic_sql_or_transaction_commit():
    for name, (_, body, _) in PROCEDURES.items():
        sql = procedure_sql(name, account_names("lu_test_nas_permissions")["definer"])
        assert "SQL SECURITY DEFINER" in sql
        assert not re.search(r"\b(?:COMMIT|ROLLBACK|PREPARE|EXECUTE|DROP|TRUNCATE)\b", body, re.I)
    assert set(RELATIONS) == {"staff_regions", "staff_time_slots", "staff_cooking_skills", "staff_holiday_availability",
                              "staff_weekly_rest", "staff_baby_types", "staff_certifications", "staff_transportation"}


def test_unknown_procedure_never_reaches_database():
    class NoSql:
        def execute(self, *args):
            pytest.fail("unapproved operation reached DB")
    with pytest.raises(ValueError, match="unknown NAS mutation"):
        call_mutation(NoSql(), "delete_arbitrary_table", "clients")


def test_line_identity_deletes_are_management_only_and_version_guarded():
    from infrastructure.mysql.nas_permissions import DELETE_TABLES

    tables = {
        "line_review_requests", "provisional_client_registrations", "provisional_registration_conflicts",
        "line_domain_outbox", "line_identity_role_bindings", "line_identity_role_binding_events",
        "line_identity_revocation_requests",
    }
    assert tables <= DELETE_TABLES
    for profile in ("management", "line", "access", "maintenance"):
        assert all("DELETE" not in privilege for _, privileges in _table_grants(profile, sorted(tables))
                   for privilege in privileges)
    for name, status, version in (
        ("lu_nas_delete_revoked_line_binding_v1", "binding_status='revoked'", "aggregate_version=p_version"),
        ("lu_nas_delete_pending_line_review_v1", "review_status='pending'", "aggregate_version=p_version"),
        ("lu_nas_delete_pending_line_pairing_v1", "status='submitted'", "application_version=p_version"),
    ):
        _, body, profiles = PROCEDURES[name]
        assert profiles == ("management",)
        assert status in body and version in body
    assert "updated_at_utc=p_updated FOR UPDATE" in PROCEDURES["lu_nas_delete_revoked_line_binding_v1"][1]
    _, body, profiles = PROCEDURES["lu_nas_delete_revoked_line_binding_v2"]
    assert profiles == ("management",)
    assert "binding_status IN ('revoked','revocation_pending')" in body
    assert "aggregate_version=p_version AND updated_at_utc=p_updated FOR UPDATE" in body


def test_registry_delete_procedures_do_not_grant_runtime_direct_root_delete():
    from infrastructure.mysql.nas_permissions import DELETE_TABLES
    assert {"orders", "clients"} <= DELETE_TABLES
    assert "staff" not in DELETE_TABLES
    assert "lu_nas_delete_unused_staff_v1" not in PROCEDURES
    assert "lu_nas_delete_unused_case_v1" not in PROCEDURES
    for profile in ("management", "line", "access", "maintenance"):
        assert all("DELETE" not in privilege for _, privileges in _table_grants(profile, ["staff", "orders", "clients"])
                   for privilege in privileges)
    _, body, profiles = PROCEDURES["lu_nas_delete_unsigned_case_v2"]
    assert profiles == ("management",)
    assert "registry_deletion_stale_version" in body
    assert "registry_deletion_signed" not in body
    assert "FROM admin_command_receipts" in body
    assert "signed_received" not in body and "contract_completed" not in body


def test_account_namespace_is_database_specific_and_identifiers_cannot_escape():
    assert set(account_names("lu_test_a").values()).isdisjoint(account_names("lu_test_b").values())
    assert len(set(account_names("lu_test_a").values())) == 5
    with pytest.raises(ValueError, match="invalid NAS security identifier"):
        account_names("union_db`; DROP TABLE clients;--")


def _grant_connection(grants, tables):
    from unittest.mock import MagicMock
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = {"partial_revokes": 0}
    cursor.fetchall.side_effect = [[{"name": table, "kind": "BASE TABLE"} for table in tables],
                                  [{"Grants": grant} for grant in grants]]
    return connection


def test_runtime_gate_checks_column_scope_not_just_no_delete():
    from infrastructure.mysql.nas_permissions import verify_runtime_permissions
    prefix = " ON `lu_test_nas`."
    grants = ["GRANT LOCK TABLES ON `lu\\_test\\_nas`.* TO 'runtime'@'%'",
              "GRANT SELECT, UPDATE (`line_user_id`)" + prefix + "`clients` TO 'runtime'@'%'",
              "GRANT SELECT, INSERT" + prefix + "`client_profile_change_requests` TO 'runtime'@'%'"]
    expected = {"expected_tables": ["clients", "client_profile_change_requests"], "expected_views": []}
    verify_runtime_permissions(_grant_connection(grants, expected["expected_tables"]), "line", "lu_test_nas", **expected)
    for extra in ("GRANT UPDATE" + prefix + "`clients` TO 'runtime'@'%'",
                  "GRANT DELETE" + prefix + "`clients` TO 'runtime'@'%'",
                  "GRANT EXECUTE ON PROCEDURE `lu_test_nas`.`lu_nas_delete_holiday_v1` TO 'runtime'@'%'",
                  "GRANT 'administrator'@'%' TO 'runtime'@'%'",
                  "GRANT USAGE ON *.* TO 'runtime'@'%' WITH GRANT OPTION"):
        with pytest.raises(ValueError):
            verify_runtime_permissions(_grant_connection([*grants, extra], expected["expected_tables"]), "line", "lu_test_nas", **expected)
    # A removed table grant also hides its information_schema row. The gate
    # must use the canonical inventory rather than treating hidden as optional.
    with pytest.raises(ValueError, match="required table"):
        verify_runtime_permissions(_grant_connection(grants[:2], ["clients"]), "line", "lu_test_nas", **expected)


def test_pending_profile_requests_are_append_only_for_external_line():
    line = dict(_table_grants("line", ["client_profile_change_requests", "client_profile_change_apply_receipts", "clients", "orders"]))
    assert line["client_profile_change_requests"] == ["SELECT", "INSERT"]
    assert line["client_profile_change_apply_receipts"] == ["SELECT", "INSERT"]
    assert line["orders"] == ["SELECT"]


def test_future_tables_are_not_automatically_added_to_line_or_access_write_scope():
    assert dict(_table_grants("line", ["line_future_unreviewed", "scheduling_service_day_future"])) == {}
    assert dict(_table_grants("access", ["line_future_unreviewed", "scheduling_service_day_logs"])) == {}


def test_permission_plan_is_read_only_and_refuses_foreign_existing_accounts():
    from unittest.mock import MagicMock
    from infrastructure.mysql.nas_permissions import DEFINER_UPDATE_COLUMNS, DELETE_TABLES, permission_plan
    database = "lu_test_nas"
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = [{"selected_database": database}, {"partial_revokes": 0}]
    tables = DELETE_TABLES | DEFINER_UPDATE_COLUMNS.keys() | {"staff", "orders", "scheduling_generations", "staff_matching_preference_profiles",
        "staff_matching_preference_definitions", "admin_audit_log_archive", "application_command_claims", "admin_command_receipts",
        "contract_signback_purge_operations", "contract_signback_purge_files"}
    results = [[{"name": table} for table in tables],
               [{"name": name} for name in ("application_payload", "application_version", "approved_by_actor", "approved_at_utc")],
               [], [], [], [{"name": account_names(database)["management"]}],
               [{"Grants": "GRANT SELECT ON `foreign_db`.* TO 'runtime'@'%'"}]]
    cursor.fetchall.side_effect = results
    with pytest.raises(ValueError, match="foreign grants or roles"):
        permission_plan(connection, database)
    assert all(call.args[0].startswith(("SELECT ", "SHOW ")) for call in cursor.execute.call_args_list)


def test_locking_grant_escapes_database_wildcards_without_widening_business_writes():
    from infrastructure.mysql.nas_permissions import _locking_scope, _grant_targets_database
    scope = _locking_scope("lu_test_a", False)
    assert scope == "`lu\\_test\\_a`"
    assert _locking_scope("lu_test_a", True) == "`lu_test_a`"
    assert _grant_targets_database(f"GRANT LOCK TABLES ON {scope}.* TO 'runtime'@'%'", "lu_test_a", scope)
    assert _grant_targets_database("GRANT EXECUTE ON PROCEDURE `lu_test_a`.`lu_nas_delete_holiday_v1` TO 'runtime'@'%'", "lu_test_a", scope)
    assert not _grant_targets_database("GRANT EXECUTE ON PROCEDURE `other`.`lu_nas_delete_holiday_v1` TO 'runtime'@'%'", "lu_test_a", scope)
    assert not _grant_targets_database("GRANT ALL PRIVILEGES ON `lu_test_a`.* TO 'nas_app'@'%'", "lu_test_a", scope)
    assert _grant_targets_database(f"GRANT ALL PRIVILEGES ON {scope}.* TO 'nas_app'@'%'", "lu_test_a", scope)


def test_read_only_configuration_plan_does_not_read_runtime_passwords(tmp_path, monkeypatch):
    import json
    from unittest.mock import MagicMock
    from scripts import configure_nas_permissions as cli, compact_fresh_schema, verify_validation_schema_manifest
    root_password = tmp_path / "synthetic-root-password"
    root_password.write_text("synthetic fixture only", encoding="utf-8")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"format": "nas-db-security-settings/v1", "host": "db",
        "database": "lu_test_nas", "admin_user": "root", "admin_password_file": str(root_password),
        "ca_file": "synthetic-ca.pem", "password_files": {profile: str(tmp_path / f"missing-{profile}")
            for profile in ("management", "line", "maintenance", "access")}}), encoding="utf-8")
    monkeypatch.setattr(compact_fresh_schema, "load_compact_plan", lambda: {"expected": {}})
    monkeypatch.setattr(verify_validation_schema_manifest, "verify_database_objects", lambda *_: [])
    connection = MagicMock()
    monkeypatch.setattr(cli.pymysql, "connect", lambda **_: connection)
    monkeypatch.setattr(cli, "permission_plan", lambda *_: {"procedures": {}})
    monkeypatch.setattr(cli, "legacy_account_plan", lambda *_: False)
    monkeypatch.setattr(cli, "install_permissions", lambda *_: pytest.fail("plan must never install grants"))
    result = cli.configure(settings)
    assert result["status"] == "planned" and result["business_rows_changed"] is False
    connection.close.assert_called_once_with()


def test_ensure_nas_procedures_creates_missing_and_respects_existing():
    from unittest.mock import MagicMock
    from infrastructure.mysql.nas_mutations import ensure_nas_procedures, PROCEDURES

    connection = MagicMock()
    cursor = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor

    all_names = sorted(PROCEDURES.keys())
    missing_name = "lu_nas_replace_staff_banks_v1"
    existing_names = [n for n in all_names if n != missing_name]

    cursor.fetchall.side_effect = [_routine_rows(existing_names), [], _case_parameters()]
    created = ensure_nas_procedures(connection)

    assert created == [missing_name]
    assert cursor.execute.call_count == 4
    create_sql = cursor.execute.call_args_list[3][0][0]
    assert f"CREATE PROCEDURE `{missing_name}`" in create_sql
    assert "SQL SECURITY DEFINER" in create_sql
    assert "MODIFIES SQL DATA" in create_sql

    cursor.reset_mock()
    cursor.fetchall.side_effect = [_routine_rows(all_names), [], _case_parameters()]
    none_created = ensure_nas_procedures(connection)
    assert none_created == []
    assert cursor.execute.call_count == 3

def test_ensure_nas_procedures_rebuilds_procedures_with_stale_collation():
    from unittest.mock import MagicMock
    from infrastructure.mysql.nas_mutations import ensure_nas_procedures, PROCEDURES

    connection = MagicMock()
    cursor = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    stale = "lu_nas_cancel_occupancy_v1"
    cursor.fetchall.side_effect = [
        _routine_rows(PROCEDURES),
        [{"name": stale}],
        _case_parameters(),
    ]

    assert ensure_nas_procedures(connection) == [stale]
    create_sql = cursor.execute.call_args_list[-1][0][0]
    assert "p_case VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci" in create_sql


def _routine_rows(names=PROCEDURES, *, case_body=None):
    from infrastructure.mysql.nas_mutations import CASE_DELETION_PROCEDURE
    return [{"name": name, "body": case_body if name == CASE_DELETION_PROCEDURE and case_body is not None
             else "BEGIN\n" + PROCEDURES[name][1].strip() + "\nEND",
             "definer": account_names("lu_test_nas")["definer"] + "@%",
             "security_type": "DEFINER", "sql_data_access": "MODIFIES SQL DATA"} for name in names]


def _case_parameters():
    from infrastructure.mysql.nas_mutations import CASE_DELETION_PROCEDURE
    return [{"mode": part.strip().split()[0], "parameter": part.strip().split()[1],
             "type": " ".join(part.strip().split()[2:])}
            for part in PROCEDURES[CASE_DELETION_PROCEDURE][0].split(",")]


def _published_unsigned_predecessor_body():
    return (Path(__file__).parent / "fixtures" / "case_deletion_59b637779.sql").read_text(encoding="utf-8").strip()


def _deployed_predecessor_body():
    return (Path(__file__).parent / "fixtures" / "case_deletion_b0d487a.sql").read_text(encoding="utf-8").strip()


def test_deployed_predecessor_fixture_has_the_exact_historical_body():
    import hashlib
    assert hashlib.sha256(_deployed_predecessor_body().encode("utf-8")).hexdigest() == "be4df02013ccf0c1d2d81643354fa2693b3843d44aff91b46cf7ef165889026c"


def test_published_unsigned_predecessor_fixture_has_the_exact_historical_body():
    import hashlib
    from infrastructure.mysql.nas_mutations import case_deletion_body_state
    body = _published_unsigned_predecessor_body()
    assert hashlib.sha256(body.encode("utf-8")).hexdigest() == "e2c3ec258717fc4cfc3fe1fc5e43c69374a6bef4e68aed5a81db09835df3f0e5"
    assert case_deletion_body_state(body) == "replace"


def test_current_case_body_is_registered_before_the_next_schema_graph_release():
    import hashlib
    from infrastructure.mysql.nas_mutations import CASE_DELETION_PROCEDURE, _CASE_DELETION_PREDECESSOR_SHA256
    body = "BEGIN\n" + PROCEDURES[CASE_DELETION_PROCEDURE][1].strip() + "\nEND"
    assert hashlib.sha256(body.encode("utf-8")).hexdigest() in _CASE_DELETION_PREDECESSOR_SHA256
    published_hashes = {
        "53baa97fcab6e4fd24fd9aa71e301303c8ad9ad3c962ad7ea35a6b4e19b67192",
        "be4df02013ccf0c1d2d81643354fa2693b3843d44aff91b46cf7ef165889026c",
        "e2c3ec258717fc4cfc3fe1fc5e43c69374a6bef4e68aed5a81db09835df3f0e5",
        "5b12d660c2468e5341b8c8c988a65f98a0345fbddaa9e32d1636554684eb38cf",
    }
    assert published_hashes <= _CASE_DELETION_PREDECESSOR_SHA256


@pytest.mark.parametrize("predecessor", [_deployed_predecessor_body, _published_unsigned_predecessor_body])
def test_ensure_upgrades_only_known_case_predecessor_and_preserves_definer_and_execute_grants(predecessor):
    from unittest.mock import MagicMock
    from infrastructure.mysql.nas_mutations import CASE_DELETION_PROCEDURE, ensure_nas_procedures
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    definer = account_names("lu_test_nas")["definer"]
    manager = account_names("lu_test_nas")["management"]
    grants = [{"user": definer, "host": "%", "privileges": "Execute"},
              {"user": manager, "host": "%", "privileges": "Execute,Alter Routine,Grant"}]
    cursor.fetchall.side_effect = [_routine_rows(case_body=predecessor()), [], _case_parameters(), grants]
    assert ensure_nas_procedures(connection) == [CASE_DELETION_PROCEDURE]
    writes = [call for call in cursor.execute.call_args_list if not call.args[0].startswith("SELECT ")]
    assert writes[0].args == (f"DROP PROCEDURE IF EXISTS `{CASE_DELETION_PROCEDURE}`",)
    assert writes[1].args[0].startswith(f"CREATE DEFINER=%s@%s PROCEDURE `{CASE_DELETION_PROCEDURE}`")
    assert writes[1].args[1] == (definer, "%")
    assert "registry_deletion_signed" not in writes[1].args[0]
    assert "FROM admin_command_receipts" in writes[1].args[0]
    assert [call.args[1] for call in writes[2:]] == [(definer, "%"), (manager, "%"), (manager, "%")]
    assert writes[2].args[0] == f"GRANT EXECUTE ON PROCEDURE `{CASE_DELETION_PROCEDURE}` TO %s@%s"
    assert [call.args[0] for call in writes[3:]] == [
        f"GRANT {privilege} ON PROCEDURE `{CASE_DELETION_PROCEDURE}` TO %s@%s WITH GRANT OPTION"
        for privilege in ("EXECUTE", "ALTER ROUTINE")]
    grant_query = cursor.execute.call_args_list[3]
    assert "FROM mysql.procs_priv WHERE Db=DATABASE()" in grant_query.args[0]
    assert grant_query.args[1] == (CASE_DELETION_PROCEDURE,)
    connection.commit.assert_not_called()
    cursor.reset_mock()
    cursor.fetchall.side_effect = [_routine_rows(), [], _case_parameters()]
    assert ensure_nas_procedures(connection) == []
    assert all(call.args[0].startswith("SELECT ") for call in cursor.execute.call_args_list)
    connection.commit.assert_not_called()


def test_ensure_refuses_unreadable_case_grants_before_any_ddl():
    from unittest.mock import MagicMock
    import pymysql
    from infrastructure.mysql.nas_mutations import ensure_nas_procedures
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = [_routine_rows(case_body=_deployed_predecessor_body()), [], _case_parameters()]
    cursor.execute.side_effect = [None, None, None, pymysql.OperationalError(1142, "SELECT denied")]
    with pytest.raises(pymysql.OperationalError, match="SELECT denied"):
        ensure_nas_procedures(connection)
    assert all(call.args[0].startswith("SELECT ") for call in cursor.execute.call_args_list)


@pytest.mark.parametrize("privileges", ["Execute,Unknown", "Grant", ""])
def test_ensure_refuses_unknown_case_grants_before_any_ddl(privileges):
    from unittest.mock import MagicMock
    from infrastructure.mysql.nas_mutations import ensure_nas_procedures
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = [_routine_rows(case_body=_deployed_predecessor_body()), [], _case_parameters(),
                                  [{"user": "fixture", "host": "%", "privileges": privileges}]]
    with pytest.raises(ValueError, match="procedure grants drift"):
        ensure_nas_procedures(connection)
    assert all(call.args[0].startswith("SELECT ") for call in cursor.execute.call_args_list)


@pytest.mark.parametrize("force,stale", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("predecessor", [_deployed_predecessor_body, _published_unsigned_predecessor_body])
@pytest.mark.parametrize("change", ["suffix", "version_check"])
def test_ensure_refuses_unknown_case_body_before_any_ddl_even_with_force_or_stale_collation(force, stale, predecessor, change):
    from unittest.mock import MagicMock
    from infrastructure.mysql.nas_mutations import CASE_DELETION_PROCEDURE, ensure_nas_procedures
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    original = predecessor()
    body = original + "\n-- unknown change" if change == "suffix" else original.replace("lifecycle_version=p_version", "lifecycle_version>=p_version", 1)
    assert body != original
    cursor.fetchall.side_effect = [_routine_rows(case_body=body),
                                  [{"name": CASE_DELETION_PROCEDURE}] if stale else []]
    with pytest.raises(ValueError, match="procedure drift"):
        ensure_nas_procedures(connection, force=force)
    assert all(call.args[0].startswith("SELECT ") for call in cursor.execute.call_args_list)


@pytest.mark.parametrize("body_kind", ["predecessor", "deployed", "current", "unknown"])
def test_permission_plan_accepts_only_exact_case_bodies_without_writes(body_kind):
    from unittest.mock import MagicMock
    from infrastructure.mysql.nas_mutations import CASE_DELETION_PROCEDURE
    from infrastructure.mysql.nas_permissions import DEFINER_UPDATE_COLUMNS, DELETE_TABLES, permission_plan
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = [{"selected_database": "lu_test_nas"}, {"partial_revokes": 0}]
    tables = DELETE_TABLES | DEFINER_UPDATE_COLUMNS.keys() | {"staff", "orders", "order_lifecycle_control_state", "scheduling_generations",
        "staff_matching_preference_profiles", "staff_matching_preference_definitions", "admin_audit_log_archive",
        "application_command_claims", "admin_command_receipts", "contract_signback_purge_operations", "contract_signback_purge_files"}
    body = _deployed_predecessor_body() if body_kind == "predecessor" else None
    if body_kind == "deployed":
        body = _published_unsigned_predecessor_body()
    if body_kind == "unknown":
        body = _published_unsigned_predecessor_body() + "\n-- drift"
    params = [{"name": name, "mode": part.strip().split()[0], "parameter": part.strip().split()[1],
               "type": " ".join(part.strip().split()[2:])}
              for name, (signature, _, _) in PROCEDURES.items() for part in signature.split(",")]
    cursor.fetchall.side_effect = [[{"name": table} for table in tables],
        [{"name": name} for name in ("application_payload", "application_version", "approved_by_actor", "approved_at_utc")],
        _routine_rows(case_body=body), [], params, []]
    if body_kind == "unknown":
        with pytest.raises(ValueError, match="procedure drift"):
            permission_plan(connection, "lu_test_nas")
    else:
        plan = permission_plan(connection, "lu_test_nas")
        assert plan["procedures"][CASE_DELETION_PROCEDURE] == ("replace" if body_kind in {"predecessor", "deployed"} else "exact")
        assert {state for name, state in plan["procedures"].items() if name != CASE_DELETION_PROCEDURE} == {"exact"}
    assert all(call.args[0].startswith(("SELECT ", "SHOW ")) for call in cursor.execute.call_args_list)


def test_ensure_nas_procedures_cli_dry_run(capsys, monkeypatch):
    import json
    from unittest.mock import MagicMock
    from scripts import ensure_nas_procedures as cli

    connection = MagicMock()
    cursor = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchone.return_value = {"db_name": "test_union_db"}
    cursor.fetchall.return_value = [{"routine_name": "lu_nas_archive_audits_v1"}]
    monkeypatch.setattr(cli, "get_connection", lambda: connection)

    exit_code = cli.main(["--dry-run"])
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "planned"
    assert payload["database"] == "test_union_db"
    assert payload["missing_count"] == len(cli.PROCEDURES) - 1
    assert "lu_nas_replace_staff_banks_v1" in payload["missing_procedures"]
