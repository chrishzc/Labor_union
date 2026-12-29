"""Identify an effective rest-mode edit newer than the current date confirmation."""
from __future__ import annotations

from domains.orders.terms import canonical_service_mode


def requires_precontract_date_reconfirmation(cursor, order, *, lock=False) -> bool:
    """Preserve the confirmed dates until the user resolves a proven conflict.

    Confirmation dates can intentionally differ from a generated schedule.
    Only an audited change of the canonical rest mode *after* confirmation
    is evidence of a new conflict. Returning to the confirmed era's mode
    or explicitly confirming again clears this condition without rewriting
    immutable history.
    """
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,confirmed_at_utc FROM confirmed_service_date_versions "
        "WHERE case_no=%s AND is_current=1 AND invalidated_at_utc IS NULL" + suffix,
        (order["case_no"],),
    )
    current = cursor.fetchone()
    if current is None:
        return False

    cursor.execute(
        "SELECT NULLIF(JSON_UNQUOTE(JSON_EXTRACT(e.before_values_json,'$.service_type')),'null') AS before_mode,"
        "NULLIF(JSON_UNQUOTE(JSON_EXTRACT(e.after_values_json,'$.service_type')),'null') AS after_mode "
        "FROM client_profile_admin_change_events e "
        "JOIN orders o ON o.client_id=e.client_id "
        "WHERE o.case_no=%s AND e.created_at_utc>%s "
        "AND JSON_CONTAINS_PATH(e.before_values_json,'one','$.service_type') "
        "AND JSON_CONTAINS_PATH(e.after_values_json,'one','$.service_type') "
        "ORDER BY e.resulting_version" + suffix,
        (order["case_no"], current["confirmed_at_utc"]),
    )

    first_mode = last_mode = None
    for event in cursor.fetchall():
        before = canonical_service_mode(event["before_mode"])
        after = canonical_service_mode(event["after_mode"])
        if before is None or after is None:
            # Unknown historical values cannot prove which mode was confirmed.
            return False
        if last_mode is not None and before != last_mode:
            # An incomplete sequence is not proof of the confirmed baseline.
            return False
        if first_mode is None:
            first_mode = before
        last_mode = after

    actual_mode = canonical_service_mode(order.get("service_type"))
    if first_mode is None or actual_mode != last_mode or actual_mode == first_mode:
        return False

    from infrastructure.mysql.contract_full_preview_repository import _expected_service_dates

    expected = _expected_service_dates(order)
    if not expected:
        # The caller independently rejects incomplete/invalid date terms.
        return False
    cursor.execute(
        "SELECT service_date FROM confirmed_service_date_days "
        "WHERE confirmed_version_id=%s ORDER BY ordinal" + suffix,
        (current["id"],),
    )
    confirmed = tuple(row["service_date"] for row in cursor.fetchall())
    return bool(confirmed and confirmed != expected)
