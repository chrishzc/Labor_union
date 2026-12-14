import subprocess

from scripts.ci_database_changes import changed_paths, database_paths


def test_line_routing_and_frontend_only_changes_do_not_enable_database_ci():
    assert database_paths([
        "line/static/identity.html",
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
        "tests/ci_gates/mysql_contracts/orders/test_transactions.py",
        "tests/domains/finance-import/test_refund_mysql.py",
    ]
    assert database_paths(paths) == sorted(paths)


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
