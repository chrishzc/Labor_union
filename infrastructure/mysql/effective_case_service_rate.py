"""Resolve an explicit BeClass birth-count correction to the approved service rate."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from domains.bootstrap.case_architecture import payroll_policy_kind_for_case


# These aliases are shared by read models that join the unique BeClass record.
BIRTH_COUNT_JOINS = (
    " LEFT JOIN (SELECT bound_case_no,MAX(id) AS id,MAX(survey_details) AS survey_details "
    "FROM beclass_records WHERE bound_case_no IS NOT NULL GROUP BY bound_case_no HAVING COUNT(*)=1) br "
    "ON br.bound_case_no=o.case_no "
    "LEFT JOIN beclass_record_correction_states bcs ON bcs.beclass_record_id=br.id "
)
_CORRECTED_BIRTH_COUNT = "JSON_UNQUOTE(JSON_EXTRACT(bcs.effective_values_json, '$.multi_birth_count'))"
_SOURCE_BIRTH_COUNT = """TRIM(JSON_UNQUOTE(JSON_EXTRACT(br.survey_details, '$."特殊計費:胎數"')))"""
_BIRTH_COUNT_VALUE = (
    "COALESCE("
    f"CASE WHEN JSON_VALID(bcs.effective_values_json) THEN {_CORRECTED_BIRTH_COUNT} END,"
    f"CASE WHEN JSON_VALID(br.survey_details) THEN {_SOURCE_BIRTH_COUNT} END)"
)
BIRTH_COUNT_SQL = (
    f"CASE WHEN {_BIRTH_COUNT_VALUE} IN ('單胞胎','雙胞胎') THEN {_BIRTH_COUNT_VALUE} END"
)


@dataclass(frozen=True, slots=True)
class EffectiveCaseServiceRate:
    policy_version: str
    policy_kind: str
    hourly_rate_ntd: int
    multi_birth_count: str


def load_explicit_case_service_rate(
    cursor: Any,
    case_no: str,
    *,
    lock: bool = False,
    use_bound_policy_without_start: bool = False,
) -> EffectiveCaseServiceRate | None:
    """Return a rate only when an administrator explicitly corrected birth count."""

    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT clients.identity_status,orders.start_date,state.effective_values_json "
        "FROM orders JOIN clients ON clients.id=orders.client_id "
        "LEFT JOIN (SELECT bound_case_no,MAX(id) AS id FROM beclass_records "
        "WHERE bound_case_no IS NOT NULL GROUP BY bound_case_no HAVING COUNT(*)=1) source "
        "ON source.bound_case_no=orders.case_no "
        "LEFT JOIN beclass_record_correction_states state ON state.beclass_record_id=source.id "
        "WHERE orders.case_no=%s" + lock_clause,
        (case_no,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("order_not_found")
    values = _mapping(row.get("effective_values_json"))
    birth_count = values.get("multi_birth_count")
    if birth_count not in {"單胞胎", "雙胞胎"}:
        return None
    policy_kind = payroll_policy_kind_for_case(
        str(row["identity_status"]),
        str(birth_count),
    ).value
    service_start = row.get("start_date")
    if isinstance(service_start, date):
        cursor.execute(
            "SELECT policy_version,policy_kind,hourly_rate_ntd "
            "FROM payroll_rate_policies WHERE policy_kind=%s AND effective_from<=%s "
            "AND (effective_until IS NULL OR effective_until>=%s) "
            "ORDER BY effective_from DESC,policy_version DESC LIMIT 2" + lock_clause,
            (policy_kind, service_start, service_start),
        )
    elif use_bound_policy_without_start:
        # Client Finance can correct the rate against the case's recorded policy
        # version without inferring a service date or choosing a new policy.
        cursor.execute(
            "SELECT policy.policy_version,policy.policy_kind,policy.hourly_rate_ntd "
            "FROM case_payroll_rate_policy_snapshots snapshot "
            "JOIN payroll_rate_policies policy ON policy.policy_version=snapshot.policy_version "
            "WHERE snapshot.case_no=%s AND policy.policy_kind=%s" + lock_clause,
            (case_no, policy_kind),
        )
    else:
        raise ValueError("planned_service_start_date_required")
    policies = tuple(cursor.fetchall() or ())
    if len(policies) != 1:
        raise ValueError("payroll_rate_policy_not_found")
    policy = policies[0]
    return EffectiveCaseServiceRate(
        str(policy["policy_version"]),
        str(policy["policy_kind"]),
        int(policy["hourly_rate_ntd"]),
        str(birth_count),
    )


def _case_birth_counts_sql(placeholders: str) -> str:
    return (
        "SELECT source_record.bound_case_no AS case_no, COUNT(*) AS source_count, MIN(source_record.id) AS source_id "
        "FROM beclass_records source_record "
        f"WHERE source_record.bound_case_no IN ({placeholders}) GROUP BY source_record.bound_case_no"
    )


def query_case_birth_sources(
    cursor: Any, case_nos: tuple[str, ...],
) -> dict[str, Mapping[str, Any]]:
    """Read one grouped source scan, with detail JSON only for a unique same-case record."""
    if len(case_nos) > 100:
        raise ValueError("case_birth_sources_batch_too_large")
    if not case_nos:
        return {}
    placeholders = ",".join("%s" for _ in case_nos)
    cursor.execute(
        "SELECT canonical.case_no,source.source_count,payload_record.survey_details,payload_correction.effective_values_json "
        f"FROM ({_case_birth_counts_sql(placeholders)}) source "
        "JOIN orders canonical ON canonical.case_no=source.case_no "
        "LEFT JOIN beclass_records payload_record ON payload_record.id=CASE WHEN source.source_count=1 THEN source.source_id END "
        "LEFT JOIN beclass_record_correction_states payload_correction ON payload_correction.beclass_record_id=payload_record.id",
        case_nos,
    )
    return {str(row["case_no"]): row for row in cursor.fetchall()}


def query_explicit_collection_rates_batch(
    cursor: Any, case_nos: tuple[str, ...],
) -> tuple[dict[str, EffectiveCaseServiceRate], frozenset[str]]:
    """Read only the explicit corrections needed by collection terms with a planned start."""
    if len(case_nos) > 100:
        raise ValueError("explicit_collection_rates_batch_too_large")
    if not case_nos:
        return {}, frozenset()

    cases = ",".join("%s" for _ in case_nos)
    cursor.execute(
        "SELECT o.case_no,o.start_date,c.identity_status,state.effective_values_json "
        "FROM orders o JOIN clients c ON c.id=o.client_id "
        f"LEFT JOIN ({_case_birth_counts_sql(cases)}) source ON source.case_no=o.case_no "
        "LEFT JOIN beclass_record_correction_states state ON state.beclass_record_id="
        "CASE WHEN source.source_count=1 THEN source.source_id END "
        f"WHERE o.case_no IN ({cases})", (*case_nos, *case_nos),
    )
    requests: list[tuple[str, str, str, date]] = []
    for row in cursor.fetchall():
        birth_count = _mapping(row["effective_values_json"]).get("multi_birth_count")
        if birth_count in {"單胞胎", "雙胞胎"} and isinstance(row["start_date"], date):
            kind = payroll_policy_kind_for_case(str(row["identity_status"]), str(birth_count)).value
            requests.append((str(row["case_no"]), str(birth_count), kind, row["start_date"]))
    if not requests:
        return {}, frozenset()

    statements = " UNION ALL ".join(
        f"SELECT {index} AS request_index, rates_{index}.* FROM ("
        "SELECT policy_version,policy_kind,hourly_rate_ntd FROM payroll_rate_policies "
        "WHERE policy_kind=%s AND effective_from<=%s AND (effective_until IS NULL OR effective_until>=%s) "
        f"ORDER BY effective_from DESC,policy_version DESC LIMIT 2) rates_{index}"
        for index in range(len(requests))
    )
    cursor.execute(statements, tuple(value for _, _, kind, start in requests for value in (kind, start, start)))
    by_request: dict[int, list[Mapping[str, Any]]] = {}
    for row in cursor.fetchall():
        by_request.setdefault(int(row["request_index"]), []).append(row)
    rates: dict[str, EffectiveCaseServiceRate] = {}
    invalid: set[str] = set()
    for index, (case_no, birth_count, _, _) in enumerate(requests):
        matches = by_request.get(index, ())
        if len(matches) != 1:
            invalid.add(case_no)
            continue
        policy = matches[0]
        rates[case_no] = EffectiveCaseServiceRate(
            str(policy["policy_version"]), str(policy["policy_kind"]),
            int(policy["hourly_rate_ntd"]), birth_count,
        )
    return rates, frozenset(invalid)


def _mapping(value: object) -> dict[str, object]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str):
        return {}
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return dict(decoded) if isinstance(decoded, Mapping) else {}


__all__ = ["EffectiveCaseServiceRate", "load_explicit_case_service_rate", "query_explicit_collection_rates_batch"]
