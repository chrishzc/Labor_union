"""Preview or fill missing unpaid projections on the explicitly chosen database."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import asdict
from typing import Any

from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates

_MISSING = (
    "(o.staff_payment_due_date IS NULL AND o.status IN "
    "('待補件','洽談中','訂單成立','服務中','歷史訂單－服務中','訂單完成','歷史訂單－服務完成')) "
    "OR EXISTS (SELECT 1 FROM staff_obligations p WHERE p.case_no=o.case_no "
    "AND p.status='open' AND p.direction='payable_to_staff' AND (p.due_date IS NULL OR EXISTS ("
    "SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=p.obligation_identity "
    "AND i.amount_ntd>0 AND i.due_date IS NULL))) "
    "OR EXISTS (SELECT 1 FROM client_obligations r WHERE r.case_no=o.case_no "
    "AND r.obligation_type='refund' AND r.direction='payable_to_client' "
    "AND r.status='open' AND r.due_date IS NULL)"
)


def run(connection: Any, *, apply: bool, database: str | None, batch_size: int, actor: str) -> dict[str, Any]:
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size_must_be_between_1_and_500")
    with connection.cursor() as cursor:
        cursor.execute("SELECT DATABASE() AS database_name")
        connected = cursor.fetchone()["database_name"]
    connection.rollback()
    if apply and (not database or database != connected):
        raise ValueError("apply_requires_exact_confirmed_database")
    if apply and (not actor.strip() or len(actor) > 100):
        raise ValueError("apply_requires_valid_actor")
    counts: Counter[str] = Counter()
    last_case = ""
    while True:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT o.case_no FROM orders o WHERE o.case_no>%s AND ({_MISSING}) "
                "ORDER BY o.case_no LIMIT %s",
                (last_case, batch_size),
            )
            cases = tuple(row["case_no"] for row in cursor.fetchall())
        connection.rollback()
        if not cases:
            break
        for case_no in cases:
            try:
                connection.begin()
                with connection.cursor() as cursor:
                    delta = asdict(sync_unpaid_case_due_dates(
                        cursor, case_no, only_missing=True, dry_run=not apply, actor=actor,
                    ))
                if apply:
                    connection.commit()
                else:
                    connection.rollback()
            except Exception:
                connection.rollback()
                raise
            counts.update(delta)
            counts["cases_examined"] += 1
            if not any(delta.values()):
                counts["cases_without_eligible_change"] += 1
            last_case = case_no
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) AS remaining FROM orders o WHERE {_MISSING}")
        remaining_cases = cursor.fetchone()["remaining"]
    connection.rollback()
    return {
        "database": connected,
        "mode": "apply" if apply else "preview",
        "changes" if apply else "proposed_changes": dict(counts),
        "cases_with_missing_dates_after_run": int(remaining_cases),
    }


def main() -> None:
    from infrastructure.mysql.mysql_adapter import get_connection

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write only missing, eligible unpaid dates.")
    parser.add_argument("--confirm-database", help="Exact current database name; mandatory for --apply.")
    parser.add_argument("--actor", default="", help="Operator identity; mandatory for --apply.")
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()
    connection = get_connection()
    try:
        report = run(connection, apply=args.apply, database=args.confirm_database,
                     batch_size=args.batch_size, actor=args.actor)
        print(json.dumps(report, ensure_ascii=False))
    finally:
        connection.close()


if __name__ == "__main__":
    main()
