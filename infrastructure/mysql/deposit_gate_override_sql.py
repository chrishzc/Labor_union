"""Canonical effective unpaid-deposit override read predicate.

Payment-terms events are append-only. Date-only commands retain the override
decision of the latest *substantive* terms event at or before the projection's
current event; any new substantive terms event expires that decision unless
it is an explicit override. Never fabricate a new override event.
"""
from __future__ import annotations

# These bounded writer identities are reserved for due-date-only changes.
DATE_ONLY_TERMS_EVENT_PREFIXES = (
    "contract_signing_date:",
    "service-date-due-sync:",
    "manual-installment-due-date:",
)
_OVERRIDE_PREFIX = "deposit-gate-override:"


def _has_prefix(alias: str, prefix: str) -> str:
    # SQL LIKE treats underscores (in the existing signing-date prefix) as
    # wildcards. Match the exact reserved prefix instead.
    return f"SUBSTR({alias}.source_event_identity,1,{len(prefix)})='{prefix}'"


def _is_date_only(alias: str) -> str:
    return "(" + " OR ".join(_has_prefix(alias, p) for p in DATE_ONLY_TERMS_EVENT_PREFIXES) + ")"


def _latest_substantive_event_field(alias: str, field: str) -> str:
    # alias/field are trusted SQL fragments supplied by static callers only.
    return (
        f"(SELECT {field} FROM client_payment_terms_events override_basis "
        f"WHERE override_basis.case_no={alias}.case_no AND override_basis.id<={alias}.id "
        f"AND NOT {_is_date_only('override_basis')} "
        "ORDER BY override_basis.id DESC LIMIT 1)"
    )


def deposit_gate_override_active_sql(event_alias: str) -> str:
    """Return one expression for the current terms event's effective override."""
    historical = _latest_substantive_event_field(
        event_alias, _has_prefix("override_basis", _OVERRIDE_PREFIX)
    )
    return (
        f"(CASE WHEN {_is_date_only(event_alias)} THEN COALESCE({historical},0) "
        f"ELSE COALESCE({_has_prefix(event_alias, _OVERRIDE_PREFIX)},0) END)"
    )


def deposit_gate_override_at_sql(event_alias: str) -> str:
    """Retain the substantive decision timestamp, not a later pure date edit."""
    historical = _latest_substantive_event_field(
        event_alias,
        f"CASE WHEN {_has_prefix('override_basis', _OVERRIDE_PREFIX)} THEN override_basis.created_at END",
    )
    return (
        f"(CASE WHEN {_is_date_only(event_alias)} THEN {historical} "
        f"WHEN {_has_prefix(event_alias, _OVERRIDE_PREFIX)} THEN {event_alias}.created_at END)"
    )
