"""Guard migrated accounting read owners, without conflating flags and evidence."""
import ast
import re
import sqlite3
from pathlib import Path

from infrastructure.mysql.accounting_read_predicates import (
    latest_subsidy_plan_field_sql,
    root_accounting_marker_exists_sql,
)

ROOT = Path(__file__).resolve().parents[4] / "infrastructure/mysql"
RULES = {
    "plan": r"select\s+\w+\.(scheme|version)\s+from\s+finance_case_subsidy_plan_events",
    "root": r"exists\s*\(\s*select\s+1\s+from\s+finance_case_accounting_markers",
    "lifecycle": r"(?:order_status|o\.status)\s+in\s*\(\s*'待補件'",
    "schedule": r"exists\s*\(\s*select\s+1\s+from\s+scheduling_command_receipts",
    "allocation": r"entry_type\s+in\s*\(\s*'receipt'\s*,\s*'refund'\s*,\s*'subsidy_return'",
    "payout": r"payout_history_exists\s*=\s*1",
}
OWNERS = {
    "accounts_payable_preflight_repository.py": ("plan", "root", "lifecycle", "schedule", "payout"),
    "cash_requirements_repository.py": ("root", "schedule"),
    "open_accounting_refresh_repository.py": ("plan", "root", "payout"),
    "case_list_accounting_repository.py": ("allocation",),
    "staff_case_settlement_repository.py": ("schedule", "payout"),
}


def _bypasses(source, rules):
    return {(node.lineno, rule) for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            for rule in rules if re.search(RULES[rule], node.value, re.I)}


def test_migrated_accounting_reads_reuse_shared_conditions():
    violations = {filename: found for filename, rules in OWNERS.items()
                  if (found := _bypasses((ROOT / filename).read_text(encoding="utf8"), rules))}
    assert not violations, f"Reuse the named accounting read predicate instead of hand-writing SQL: {violations}"


def test_guard_rejects_bypasses_but_allows_distinct_accounting_queries():
    source = """
root = "WHERE EXISTS (SELECT 1 FROM finance_case_accounting_markers m WHERE m.case_no=o.case_no)"
plan = "SELECT pl.scheme FROM finance_case_subsidy_plan_events pl"
marker_metadata = "SELECT actor FROM finance_case_accounting_markers"
plan_history = "SELECT version,scheme FROM finance_case_subsidy_plan_events"
lock_current_row = "SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s FOR UPDATE"
"""
    assert _bypasses(source, ("plan", "root")) == {(2, "root"), (3, "plan")}


def test_root_marker_does_not_prove_settlement_and_plan_is_scoped_to_case():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
        CREATE TABLE cases(case_no TEXT, remaining INT);
        INSERT INTO cases VALUES ('a',200),('b',0),('c',0);
        CREATE TABLE finance_case_accounting_markers(case_no TEXT);
        INSERT INTO finance_case_accounting_markers VALUES ('a');
        CREATE TABLE finance_case_subsidy_plan_events(case_no TEXT,scheme TEXT,version INT);
        INSERT INTO finance_case_subsidy_plan_events VALUES
           ('a','split',1),('a','advance',2),('b','direct',9);
        """)
        actual = db.execute(
            f"SELECT {root_accounting_marker_exists_sql('c')}, c.remaining, "
            f"{latest_subsidy_plan_field_sql('c', 'scheme')}, "
            f"{latest_subsidy_plan_field_sql('c', 'version')} FROM cases c ORDER BY c.case_no"
        ).fetchall()
    assert actual == [(1, 200, "advance", 2), (0, 0, "direct", 9), (0, 0, None, None)]
