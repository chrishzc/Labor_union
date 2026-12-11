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
# Keep the blank check equivalent to Python str.strip(), including tabs and
# full-width spaces. CHAR and REPLACE also work in the SQLite read-model contract.
_BIRTH_COUNT_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f\x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _without_birth_count_whitespace(expression: str) -> str:
    for value in _BIRTH_COUNT_WHITESPACE:
        sql_character = f"CHAR({ord(value)})" if value.isascii() else f"'{value}'"
        expression = f"REPLACE({expression}, {sql_character}, '')"
    return f"TRIM({expression})"


_BIRTH_COUNT_VALUE = (
    "COALESCE("
    "CASE WHEN JSON_VALID(bcs.effective_values_json) "
    "AND JSON_TYPE(JSON_EXTRACT(bcs.effective_values_json, '$.multi_birth_count')) <> 'NULL' "
    f"AND LENGTH({_without_birth_count_whitespace(_CORRECTED_BIRTH_COUNT)}) > 0 "
    f"THEN {_CORRECTED_BIRTH_COUNT} END,"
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
        "WHERE bound_case_no=%s GROUP BY bound_case_no HAVING COUNT(*)=1) source "
        "ON source.bound_case_no=orders.case_no "
        "LEFT JOIN beclass_record_correction_states state ON state.beclass_record_id=source.id "
        "WHERE orders.case_no=%s" + lock_clause,
        (case_no, case_no),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("order_not_found")
    birth_count = _explicit_birth_count(row.get("effective_values_json"))
    if birth_count is None:
        return None
    policy_kind = payroll_policy_kind_for_case(
        str(row["identity_status"]),
        str(birth_count),
    ).value
    service_start = row.get("start_date")
    policies: tuple[Any, ...] = ()
    if use_bound_policy_without_start:
        # Client Finance can resolve the rate against the case's recorded policy
        # version before falling back to date-based policy lookup.
        cursor.execute(
            "SELECT policy.policy_version,policy.policy_kind,policy.hourly_rate_ntd "
            "FROM case_payroll_rate_policy_snapshots snapshot "
            "JOIN payroll_rate_policies policy ON policy.policy_version=snapshot.policy_version "
            "WHERE snapshot.case_no=%s AND policy.policy_kind=%s" + lock_clause,
            (case_no, policy_kind),
        )
        policies = tuple(cursor.fetchall() or ())
    if not policies:
        if isinstance(service_start, date):
            cursor.execute(
                "SELECT policy_version,policy_kind,hourly_rate_ntd "
                "FROM payroll_rate_policies WHERE policy_kind=%s AND effective_from<=%s "
                "AND (effective_until IS NULL OR effective_until>=%s) "
                "ORDER BY effective_from DESC,policy_version DESC LIMIT 2" + lock_clause,
                (policy_kind, service_start, service_start),
            )
            policies = tuple(cursor.fetchall() or ())
        elif not use_bound_policy_without_start:
            raise ValueError("planned_service_start_date_required")
    return _resolved_case_service_rate(policies, birth_count)


def _explicit_birth_count(payload: object) -> str | None:
    value = _mapping(payload).get("multi_birth_count")
    return value if isinstance(value, str) and value in {"單胞胎", "雙胞胎"} else None


def _resolved_case_service_rate(
    policies: tuple[Mapping[str, Any], ...], birth_count: str,
) -> EffectiveCaseServiceRate:
    if len(policies) != 1:
        raise ValueError("payroll_rate_policy_not_found")
    policy = policies[0]
    return EffectiveCaseServiceRate(
        str(policy["policy_version"]),
        str(policy["policy_kind"]),
        int(policy["hourly_rate_ntd"]),
        str(birth_count),
    )


def load_explicit_case_service_rates_batch(
    connection: Any, sources: Mapping[str, Mapping[str, Any]],
) -> dict[str, EffectiveCaseServiceRate | ValueError | None]:
    """Match only explicit birth corrections, preferring a case's bound payroll policy."""
    requests: dict[str, tuple[str, str]] = {}
    results: dict[str, EffectiveCaseServiceRate | ValueError | None] = {}
    for case_no, order in sources.items():
        try:
            if order["rate_client_id"] is None:
                raise ValueError("order_not_found")
            count = None if order["ambiguous_birth_source"] else _explicit_birth_count(order["effective_values_json"])
            if count is not None:
                kind = payroll_policy_kind_for_case(str(order["rate_client_identity"]), count).value
                requests[case_no] = (kind, count)
            else:
                results[case_no] = None
        except ValueError as error:
            results[case_no] = error
    if not requests:
        return results
    target_sql = " UNION ALL ".join("SELECT %s AS case_no,%s AS policy_kind" for _ in requests)
    rows: dict[str, list[Mapping[str, Any]]] = {}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT target.case_no,policy.policy_version,policy.policy_kind,policy.hourly_rate_ntd,"
            "COALESCE(snapshot.policy_version=policy.policy_version,0) AS is_bound "
            f"FROM ({target_sql}) target JOIN orders o ON o.case_no=target.case_no "
            "LEFT JOIN case_payroll_rate_policy_snapshots snapshot ON snapshot.case_no=o.case_no "
            "JOIN payroll_rate_policies policy ON policy.policy_kind=target.policy_kind "
            "AND (policy.policy_version=snapshot.policy_version OR "
            "(policy.effective_from<=o.start_date AND (policy.effective_until IS NULL OR policy.effective_until>=o.start_date)))",
            tuple(value for case_no, (kind, _) in requests.items() for value in (case_no, kind)),
        )
        for row in cursor.fetchall():
            rows.setdefault(str(row["case_no"]), []).append(row)
    for case_no, (_, birth_count) in requests.items():
        try:
            policies = tuple(rows.get(case_no, ()))
            bound = tuple(row for row in policies if row["is_bound"])
            results[case_no] = _resolved_case_service_rate(bound or policies, birth_count)
        except ValueError as error:
            results[case_no] = error
    return results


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


__all__ = ["EffectiveCaseServiceRate", "load_explicit_case_service_rate"]
