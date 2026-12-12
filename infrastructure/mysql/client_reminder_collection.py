"""Bounded reminder reads share the existing effective client-collection projection."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CollectionFence:
    finance: int | None
    subsidy: tuple[int, str] | None
    arrangement: tuple[int, str] | None

    @property
    def candidate(self) -> bool:
        return bool(
            self.subsidy and self.subsidy[1] in {"split", "direct"}
            or self.arrangement and self.arrangement[1] == "confirm_direct"
        )


def read_collection_fence(cursor, case_no: str, *, lock: bool = False) -> CollectionFence:
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s" + suffix, (case_no,)
    )
    finance = cursor.fetchone()
    cursor.execute(
        "SELECT version,scheme FROM finance_case_subsidy_plan_events WHERE case_no=%s "
        "ORDER BY version DESC LIMIT 1" + suffix, (case_no,),
    )
    subsidy = cursor.fetchone()
    cursor.execute(
        "SELECT version,action FROM finance_case_arrangement_events WHERE case_no=%s "
        "ORDER BY version DESC LIMIT 1" + suffix, (case_no,),
    )
    arrangement = cursor.fetchone()
    return CollectionFence(
        int(finance["aggregate_version"]) if finance is not None else None,
        (int(subsidy["version"]), str(subsidy["scheme"])) if subsidy is not None else None,
        (int(arrangement["version"]), str(arrangement["action"])) if arrangement is not None else None,
    )


def reminder_subsidy_candidate_sql(order_alias: str) -> str:
    """Saved evidence bounds projection reads; it does not waive any balance."""
    return (
        f"(COALESCE((SELECT plan.scheme FROM finance_case_subsidy_plan_events plan "
        f"WHERE plan.case_no={order_alias}.case_no ORDER BY plan.version DESC LIMIT 1),'') "
        "IN ('split','direct') OR COALESCE((SELECT arrangement.action FROM finance_case_arrangement_events arrangement "
        f"WHERE arrangement.case_no={order_alias}.case_no ORDER BY arrangement.version DESC LIMIT 1),'')="
        "'confirm_direct')"
    )


def _collection_sources(connection: Any, cases: dict[str, str]):
    from infrastructure.mysql.case_list_accounting_repository import query_case_list_accounting_batch

    return query_case_list_accounting_batch(connection, cases)


def effective_reminder_rows(connection: Any, rows: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
    cases = {row["case_no"]: row["case_status"] for row in rows if row["subsidy_candidate"]}
    if not cases:
        return tuple(rows)
    sources = _collection_sources(connection, cases)
    return tuple(
        _effective_reminder_row(row, sources.get(row["case_no"])) if row["case_no"] in cases else row
        for row in rows
    )


def _effective_reminder_row(row, source):
    if source is None or source.accounting_read_failed:
        return {**row, "collection_unavailable": True}
    projected = next(
        (item.remaining_ntd for item in source.customer_collection if item.identity == row["obligation_identity"]),
        row["amount_due_ntd"],
    )
    return {**row, "amount_due_ntd": min(projected, row["amount_due_ntd"])}


def effective_locked_reminder_row(connection: Any, row: Mapping[str, Any], fence: CollectionFence) -> Mapping[str, Any] | None:
    if fence.candidate or row["subsidy_candidate"]:
        with connection.cursor() as cursor:
            # A queue/provider transaction can already have opened an older
            # consistent-read snapshot. Do not prepare a reminder from it.
            if read_collection_fence(cursor, str(row["case_no"])) != fence:
                return None
    (effective,) = effective_reminder_rows(connection, ({**row, "subsidy_candidate": fence.candidate},))
    return effective if not effective.get("collection_unavailable") else None
