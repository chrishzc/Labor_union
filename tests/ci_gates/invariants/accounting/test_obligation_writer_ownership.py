"""Payroll / Client Finance writing ownership (AGENTS §2; Formal Requirements 03)."""

import ast
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
OWNERS = {
    "client_obligations": "infrastructure/mysql/client_obligation_writer.py",
    "staff_obligations": "infrastructure/mysql/staff_payable_refresh_writer.py",
    "staff_obligation_installments": "infrastructure/mysql/staff_payable_refresh_writer.py",
    "staff_payable_projections": "infrastructure/mysql/staff_payable_refresh_writer.py",
}
NON_RUNTIME_SCRIPTS = {
    "scripts/seed_line_test_fixtures.py",  # Disposable LINE acceptance fixtures.
    "scripts/backfill_canonical_accounting_projections.py",  # Explicit legacy migration.
}
IDENTIFIER = r'(?:`[a-z_][a-z_0-9]*`|[a-z_][a-z_0-9]*|\{dynamic\})'
TARGET = r'(?P<table>' + "|".join(OWNERS) + r')'
WRITE = re.compile(
    r'\b(?:insert(?:\s+(?:low_priority|delayed|high_priority|ignore))*\s+(?:into\s+)?'
    r'|replace(?:\s+(?:low_priority|delayed))*\s+(?:into\s+)?'
    r'|update(?:\s+(?:low_priority|ignore))*\s+'
    r'|delete(?:\s+(?:low_priority|quick|ignore))*\s+(?:from\s+|'
    + IDENTIFIER + r'\s+from\s+))'
    + rf'(?:{IDENTIFIER}\s*\.\s*)?`?{TARGET}`?(?![a-z_0-9])',
    re.IGNORECASE,
)


def _sql_fragments(node):
    match node:
        case ast.Constant(value=str(value)):
            return {value}
        case ast.JoinedStr(values=parts):
            return {"".join(part.value if isinstance(part, ast.Constant) else "{dynamic}" for part in parts)}
        case ast.BinOp(left=left, op=ast.Add(), right=right):
            return {a + b for a in _sql_fragments(left) for b in _sql_fragments(right)}
        case _:
            return {"{dynamic}"}


def _unauthorized_writes(source: str, path: str) -> set[tuple[int, str]]:
    return {
        (node.lineno, table)
        for node in ast.walk(ast.parse(source, filename=path))
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp))
        for fragment in _sql_fragments(node)
        for hit in WRITE.finditer(fragment)
        if path != OWNERS[table := hit["table"].lower()]
    }


def test_obligation_tables_have_no_runtime_sql_writer_bypasses() -> None:
    violations = []
    for folder in ("api", "domains", "infrastructure", "subsystems", "scripts"):
        for file in (ROOT / folder).rglob("*.py"):
            path = file.relative_to(ROOT).as_posix()
            if path in NON_RUNTIME_SCRIPTS:
                continue
            for line, table in _unauthorized_writes(file.read_text(encoding="utf-8"), path):
                violations.append(f"{path}:{line}: write {table} through {OWNERS[table]}")
    assert not violations, "\n".join(sorted(violations))


def test_guard_rejects_direct_writes_but_keeps_reads_and_owner_writes() -> None:
    source = """
cursor.execute("UPDATE " "staff_obligations SET due_date=%s", values)
cursor.execute(f"DELETE p FROM {schema}.\x60staff_payable_projections\x60 p WHERE p.staff_id=%s", values)
cursor.execute("INSERT IGNORE " + "INTO client_obligations VALUES (1)")
cursor.execute("REPLACE INTO staff_obligation_installments VALUES (1)")
cursor.execute("SELECT * FROM staff_obligations FOR UPDATE")
cursor.execute("UPDATE unrelated SET client_obligations=1")
cursor.execute("INSERT INTO staff_obligations_audit VALUES (1)")
"""
    assert _unauthorized_writes(source, "infrastructure/mysql/some_workflow.py") == {
        (2, "staff_obligations"), (3, "staff_payable_projections"),
        (4, "client_obligations"), (5, "staff_obligation_installments"),
    }
    assert _unauthorized_writes('cursor.execute("UPDATE staff_obligations SET due_date=NULL")',
                                OWNERS["staff_obligations"]) == set()
