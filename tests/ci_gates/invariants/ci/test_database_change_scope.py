import subprocess

import pytest

from scripts.ci_database_changes import changed_paths, database_paths


def test_line_routing_and_frontend_only_changes_do_not_enable_database_ci():
    assert database_paths([
        "line/static/identity.html",
        "api/routes/line_identity.py",
        "domains/line/rich_menu_draft.py",
        "ui_react/src/pages/LineManagementPage.tsx",
        "tests/domains/external-integration/subsystems/line/infrastructure/test_line_liff_entrypoint.py",
        ".arch-map/requirements/29_LINE.md",
    ]) == []


def test_persistence_adapters_schema_and_database_fixtures_enable_database_ci():
    paths = [
        "db/schema_parts/109_orders.sql",
        "infrastructure/db/connection.py",
        "infrastructure/mysql/order_information_repository.py",
        "subsystems/scheduling/candidate_contact_pool_workflow.py",
        "subsystems/scheduling/matching_plan_protection.py",
        "subsystems/scheduling/matching_communication_workflow.py",
        "subsystems/scheduling/availability_lock_release_workflow.py",
        "tests/ci_gates/mysql_contracts/orders/test_transactions.py",
        "tests/domains/finance-import/test_refund_mysql.py",
    ]
    assert database_paths(paths) == sorted(paths)


@pytest.mark.parametrize(
    "path",
    [
        "subsystems/client_finance/virtual_account_resolution.py",
        "subsystems/finance_import/query.py",
        "subsystems/finance_import/staging.py",
        "subsystems/finance_import/ingestion.py",
        "subsystems/finance_import/identity_maps.py",
        "subsystems/finance_import/reprocessing.py",
        "subsystems/finance_import/finance_import_anomaly_consumer.py",
        "subsystems/government_subsidy/reconciliation_register_query.py",
        "subsystems/government_subsidy/subsidy_advance_outbox_consumer.py",
        "subsystems/orders/client_finance_outbox_consumer.py",
        "subsystems/orders/historical_order_adoption_outbox_consumer.py",
        "subsystems/orders/historical_order_review_remediation_outbox_consumer.py",
        "subsystems/orders/lifecycle_authoritative_facts_loader.py",
        "subsystems/orders/lifecycle_control_read_facts.py",
        "subsystems/orders/order_lifecycle_command_envelope.py",
        "subsystems/orders/order_lifecycle_control_commands.py",
        "subsystems/payroll/historical_baseline_obligation_sync.py",
    ],
)
def test_raw_sql_in_accounting_subsystems_enables_database_ci(path: str):
    assert database_paths([path]) == [path]


@pytest.mark.parametrize(
    "path",
    [
        "tests/domains/payroll/subsystems/payroll/integration/test_projected_payroll_terms_due_dates.py",
        "tests/domains/staff-payables/subsystems/staff-payables/integration/test_accounts_payable_export_sources.py",
        "tests/domains/staff-payables/subsystems/staff-payables/integration/test_accounts_payable_export_workflow.py",
        "tests/domains/staff-payables/subsystems/staff-payables/integration/test_case_staff_payable_audit_route.py",
        "tests/domains/staff-payables/subsystems/staff-payables/integration/test_accounting_due_date_sql.py",
        "tests/domains/global/subsystems/migration/modules/preserved-database-upgrade/contract/test_subsidy_period_schema.py",
    ],
)
def test_historical_backend_contracts_without_mysql_in_filename_enable_database_ci(path: str):
    assert database_paths([path]) == [path]


def test_renaming_sql_outside_data_paths_does_not_hide_its_removal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "db").mkdir()
    schema = tmp_path / "db/schema.sql"
    schema.write_text("SELECT 1;", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "old schema")
    base = git("rev-parse", "HEAD")

    git("mv", "db/schema.sql", "moved.txt")
    git("commit", "-qm", "rename schema")
    head = git("rev-parse", "HEAD")

    assert database_paths(changed_paths(base, head, merge_base=True)) == ["db/schema.sql"]
