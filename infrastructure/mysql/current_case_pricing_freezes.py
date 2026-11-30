"""Batch the receipt basis for current pricing; this is not a complete T reader."""

from dataclasses import dataclass, replace
import json
from typing import Any, Literal

from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.pricing_configuration_repository import ServiceShorteningPricingBasis


@dataclass(frozen=True, slots=True)
class CurrentCasePricingFreeze:
    case_no: str
    status: Literal['current', 'not_current', 'missing']
    shortening: ServiceShorteningPricingBasis | None = None
    frozen_total_ntd: int | None = None


def query_current_case_pricing_freezes(
    connection: Any, case_nos: tuple[str, ...],
) -> dict[str, CurrentCasePricingFreeze]:
    """Read at most 100 cases in four SELECTs, scanning the holiday family once.

    A frozen value still requires the canonical pricing-source validation before
    it can become T. None means no applicable freeze, not a zero total. Unfrozen
    cases still need effective charge days, hours, floor fee and pricing terms.
    Historical totals are deliberately outside this projection.
    """
    if len(case_nos) > 100:
        raise ValueError('current_pricing_freeze_batch_too_large')
    if not case_nos:
        return {}
    if (any(not isinstance(case_no, str) or not case_no.strip() for case_no in case_nos)
            or len(set(case_nos)) != len(case_nos)):
        raise ValueError('current_pricing_freeze_case_ids_invalid')
    placeholders = ','.join('%s' for _ in case_nos)
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT case_no,status,service_days FROM orders '
            f'WHERE case_no IN ({placeholders})', case_nos,
        )
        orders = {str(row['case_no']): row for row in cursor.fetchall()}
        result = {
            case_no: CurrentCasePricingFreeze(
                case_no, 'missing' if case_no not in orders else
                'not_current' if str(orders[case_no]['status']).startswith('歷史') else 'current',
            ) for case_no in case_nos
        }
        current = tuple(case_no for case_no in case_nos if result[case_no].status == 'current')
        if not current:
            return result
        current_placeholders = ','.join('%s' for _ in current)
        cursor.execute(
            'SELECT case_no,id,lifecycle_status,scheduling_version,before_days,after_days FROM ('
            'SELECT receipt.case_no,receipt.id,receipt.lifecycle_status,receipt.scheduling_version,'
            "CAST(JSON_UNQUOTE(JSON_EXTRACT(event.before_terms,'$.service_days')) AS UNSIGNED) AS before_days,"
            "CAST(JSON_UNQUOTE(JSON_EXTRACT(event.after_terms,'$.service_days')) AS UNSIGNED) AS after_days,"
            'ROW_NUMBER() OVER (PARTITION BY receipt.case_no ORDER BY receipt.order_version DESC) AS change_rank '
            'FROM order_terms_apply_receipts receipt JOIN order_terms_change_events event '
            'ON event.id=receipt.order_terms_event_id AND event.case_no=receipt.case_no '
            f'WHERE receipt.case_no IN ({current_placeholders}) '
            "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(event.before_terms,'$.service_days')) AS UNSIGNED)"
            "<>CAST(JSON_UNQUOTE(JSON_EXTRACT(event.after_terms,'$.service_days')) AS UNSIGNED)"
            ') changes WHERE change_rank=1', current,
        )
        eligible = (OrderLifecycleStatus.IN_SERVICE, OrderLifecycleStatus.COMPLETED)
        for row in cursor.fetchall():
            case_no = str(row['case_no'])
            order = orders[case_no]
            service_days = order['service_days']
            if (isinstance(service_days, int) and order['status'] in eligible
                    and row['after_days'] == service_days and row['before_days'] > service_days
                    and row['lifecycle_status'] in eligible):
                result[case_no] = replace(result[case_no], shortening=ServiceShorteningPricingBasis(
                    int(row['id']), int(row['scheduling_version']),
                ))

        cursor.execute(
            'SELECT result_snapshot FROM admin_command_receipts '
            'WHERE command_family=%s ORDER BY id DESC', ('scheduling_holiday_maintenance/v2',),
        )
        for row in cursor.fetchall():
            payload = _snapshot(row['result_snapshot'])
            for candidate in payload.get('case_results', ()):
                case_no = candidate['case_no']
                if case_no not in result or result[case_no].status != 'current':
                    continue
                basis = result[case_no]
                if basis.frozen_total_ntd is not None:
                    continue
                if (basis.shortening is not None and payload.get('service_shortening_receipts', {}).get(case_no)
                        != basis.shortening.receipt_id):
                    continue
                if candidate.get('case_total_amount') is not None:
                    result[case_no] = replace(basis, frozen_total_ntd=int(candidate['case_total_amount']))

        unresolved = tuple(case_no for case_no in current if result[case_no].frozen_total_ntd is None)
        if not unresolved:
            return result
        date_placeholders = ','.join('%s' for _ in unresolved)
        cursor.execute(
            'SELECT case_no,result_snapshot FROM service_date_adjustment_receipts '
            f'WHERE case_no IN ({date_placeholders}) ORDER BY id DESC', unresolved,
        )
        for row in cursor.fetchall():
            case_no = str(row['case_no'])
            basis = result[case_no]
            if basis.frozen_total_ntd is not None:
                continue
            payload = _snapshot(row['result_snapshot'])
            if (basis.shortening is not None
                    and payload.get('scheduling_version', -1) <= basis.shortening.scheduling_version):
                continue
            if payload.get('frozen_case_total_amount') is not None:
                result[case_no] = replace(basis, frozen_total_ntd=int(payload['frozen_case_total_amount']))
    return result


def _snapshot(value: Any) -> dict[str, Any]:
    return json.loads(value) if isinstance(value, str) else value
