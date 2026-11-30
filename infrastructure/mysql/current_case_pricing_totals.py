"""Compose current case totals from the original pricing, freeze and charge-day sources."""

from decimal import Decimal
from typing import Any

from infrastructure.mysql.current_case_financial_days import query_current_case_financial_days_batch
from infrastructure.mysql.current_case_pricing_freezes import query_current_case_pricing_freezes
from infrastructure.mysql.current_case_pricing_terms import query_current_case_pricing_terms
from infrastructure.mysql.pricing_configuration_repository import calculate_current_case_pricing_total


def query_current_case_pricing_totals(
    connection: Any, case_nos: tuple[str, ...],
) -> dict[str, int | None]:
    """Return current T when supported by the same read snapshot; unknown is not zero."""
    terms = query_current_case_pricing_terms(connection, case_nos)
    totals: dict[str, int | None] = dict.fromkeys(terms)
    priced = tuple(case_no for case_no, source in terms.items() if source.pricing is not None)
    if not priced:
        return totals

    freezes = query_current_case_pricing_freezes(connection, priced)
    for case_no, frozen in freezes.items():
        if frozen.status == 'current' and frozen.frozen_total_ntd is not None:
            totals[case_no] = frozen.frozen_total_ntd

    unfrozen = tuple(case_no for case_no in priced
                     if freezes[case_no].status == 'current' and totals[case_no] is None)
    days = query_current_case_financial_days_batch(connection, unfrozen)
    ready = tuple(case_no for case_no, source in days.items()
                  if source is not None and not source.missing and source.charge_days)
    if not ready:
        return totals

    args = ','.join('%s' for _ in ready)
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT case_no,service_hours_per_day,floor_fee FROM orders '
            f'WHERE case_no IN ({args})', ready,
        )
        for row in cursor.fetchall():
            case_no = row['case_no']
            if row['service_hours_per_day'] is None or row['floor_fee'] is None:
                continue
            source = days[case_no]
            pricing = terms[case_no].pricing
            if source is None or pricing is None:
                continue
            try:
                totals[case_no] = calculate_current_case_pricing_total(
                    pricing, Decimal(str(row['service_hours_per_day'])),
                    int(row['floor_fee']), source.charge_days,
                )
            except ValueError:
                continue
    return totals
