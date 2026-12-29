"""Classify changes to the persisted-data boundary for CI service jobs."""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
from pathlib import Path
import subprocess

_DATABASE_PATHS = (
    "db/*",
    "*.sql",
    "infrastructure/mysql/*",
    "infrastructure/db/*",
    "infrastructure/database.py",
    "api/dependencies/database.py",
    "scripts/*mysql*.py",
    "scripts/*database*.py",
    "scripts/*schema*.py",
    # Subsystems that still issue raw SQL outside the persistence adapters.
    "subsystems/client_finance/virtual_account_resolution.py",
    "subsystems/finance_import/*",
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
    "subsystems/scheduling/candidate_contact_pool_workflow.py",
    "subsystems/scheduling/matching_plan_protection.py",
    "subsystems/scheduling/matching_communication_workflow.py",
    "subsystems/scheduling/availability_lock_release_workflow.py",
    "tests/ci_gates/mysql_contracts/*",
    "tests/*mysql*.py",
    "tests/*sql*.py",
    "tests/*schema*.py",
    # Historical accounting backend tests without a database-related filename.
    "tests/domains/payroll/subsystems/payroll/integration/test_projected_payroll_terms_due_dates.py",
    "tests/domains/staff-payables/subsystems/staff-payables/integration/test_accounts_payable_export_sources.py",
    "tests/domains/staff-payables/subsystems/staff-payables/integration/test_accounts_payable_export_workflow.py",
    "tests/domains/staff-payables/subsystems/staff-payables/integration/test_case_staff_payable_audit_route.py",
    "tests/conftest.py",
    "validation/datasets/*",
    "deploy/*mysql*",
    "deploy/*database*",
    "config/*db*",
    "config/*mysql*",
    "pyproject.toml",
    "requirements.txt",
    "uv.lock",
    "scripts/ci_database_changes.py",
    ".github/workflows/database-change-scope.yml",
    ".github/workflows/ci-gates.yml",
    ".github/workflows/historical-accounting.yml",
)


def database_paths(paths: list[str]) -> list[str]:
    """Include both sides of renames (the caller diff disables rename detection)."""
    return sorted({path for path in paths if any(fnmatchcase(path, pattern) for pattern in _DATABASE_PATHS)})


def changed_paths(base: str, head: str, *, merge_base: bool) -> list[str]:
    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], stderr=subprocess.PIPE)

    # Resolve both refs before passing them to diff; only full commit SHAs go to diff.
    left, right = (
        git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
        for ref in (base, head)
    )
    if merge_base:
        left = git("merge-base", left, right).decode().strip()
    raw = git("diff", "--name-only", "-z", "--no-renames", left, right, "--")
    return [path for path in raw.decode(errors="surrogateescape").split("\0") if path]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True, choices=("pull_request", "push", "workflow_dispatch"))
    parser.add_argument("--base", default="")
    parser.add_argument("--head", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    if args.event == "workflow_dispatch":
        run_db, reason = True, "manual run"
    else:
        try:
            affected = database_paths(changed_paths(args.base, args.head, merge_base=args.event == "pull_request"))
        except subprocess.CalledProcessError:
            run_db, reason = True, "revision range could not be verified; run DB jobs"
        else:
            run_db = bool(affected)
            reason = f"database paths: {affected!r}" if affected else "no database paths changed"

    has_contracts = any(Path("tests/ci_gates/mysql_contracts").rglob("test_*.py"))
    print(f"DB job selection: {reason}. Drop-in MySQL tests present: {has_contracts}")
    with args.output.open("a", encoding="utf-8") as output:
        output.write(f"database={str(run_db).lower()}\n")
        output.write(f"mysql_contracts={str(has_contracts).lower()}\n")


if __name__ == "__main__":
    main()
