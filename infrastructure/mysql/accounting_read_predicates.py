"""Read-side facts. A Root marker is not proof of a zero balance or a locked detail."""

from collections.abc import Iterable
from typing import Literal

from domains.orders.lifecycle import OrderLifecycleStatus


def lifecycle_statuses_sql(statuses: Iterable[OrderLifecycleStatus]) -> str:
    return "(" + ",".join(f"'{OrderLifecycleStatus(status).value}'" for status in statuses) + ")"


def latest_subsidy_plan_field_sql(
    case_alias: str, field: Literal["scheme", "version"],
) -> str:
    if field not in ("scheme", "version"):
        raise ValueError("invalid subsidy plan field")
    return (
        f"(SELECT pl.{field} FROM finance_case_subsidy_plan_events pl "
        f"WHERE pl.case_no={case_alias}.case_no ORDER BY pl.version DESC LIMIT 1)"
    )


def root_accounting_marker_exists_sql(case_alias: str) -> str:
    return f"EXISTS (SELECT 1 FROM finance_case_accounting_markers m WHERE m.case_no={case_alias}.case_no)"
