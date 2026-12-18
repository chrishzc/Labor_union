"""Read customer subsidy-return case facts in one bounded snapshot query."""

from collections import defaultdict
from decimal import Decimal
import json

from domains.client_finance.subsidy_coverage import AgreedVolume, DailyScheduleVolume, HistoricalAggregateVolume
from domains.orders.lifecycle import OrderLifecycleStatus
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from infrastructure.mysql.pricing_configuration_repository import CASE_PRICING_FACTS_SQL
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql

from subsystems.client_finance.subsidy_return_query import SubsidyReturnCaseFacts


class MySqlSubsidyReturnQueryRepository:
    def __init__(self, connection):
        self._connection = connection

    def query_facts(self, *, after_case_no, case_no, search, limit):
        conditions = ["(c.identity_status IN ('一般市民','補助市民','社福','低收入戶','中低收入戶') OR pricing.pricing_rule='citizen')"]
        values = []
        if after_case_no:
            conditions.append('o.case_no > %s')
            values.append(after_case_no)
        if case_no:
            conditions.append('o.case_no = %s')
            values.append(case_no)
        if search:
            conditions.append('(LOCATE(%s,o.case_no)>0 OR LOCATE(%s,c.name)>0)')
            values.extend((search, search))
        values.append(limit)
        sql = _SELECT + ' WHERE ' + ' AND '.join(conditions) + ' ORDER BY o.case_no LIMIT %s'
        with self._connection.cursor() as cursor:
            cursor.execute(sql, tuple(values))
            rows = cursor.fetchall()
        return tuple(_facts(row) for row in rows)


def _facts(row):
    volume, hours = _service_volume(row)
    return SubsidyReturnCaseFacts(
        row['case_no'], row['client_name'], row['order_status'], row['identity_status'],
        None if hours is None else Decimal(str(hours)),
        None if row['floor_fee'] is None else Decimal(str(row['floor_fee'])),
        row['client_hourly_rate_ntd'], row['actual_end_date'],
        bool(row['return_count']),
        None if not row['open_return_count'] else int(row['formal_amount_ntd']),
        row['formal_due_date'] if row['due_date_count'] == 1 and not row['missing_due_count'] else None,
        bool(row['return_count']) and row['settled_return_count'] == row['return_count'],
        _pricing(row), volume,
    )


_HISTORICAL_STATUSES = {
    OrderLifecycleStatus.HISTORICAL_UNSERVED,
    OrderLifecycleStatus.HISTORICAL_IN_SERVICE,
    OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
    OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
}


def _service_volume(row):
    # Adopted totals are authoritative; they do not prove a day-by-day distribution.
    if row['actual_service_hours'] is not None:
        total = Decimal(str(row['actual_service_hours']))
        return HistoricalAggregateVolume(total), total

    if not row.get('historical_adopted') and row['order_status'] not in _HISTORICAL_STATUSES:
        schedule = _schedule_volume(row.get('schedule_days'))
        if schedule is not None:
            return schedule, sum((hours for hours, _ in schedule.days), Decimal(0))
    if row['service_days'] is None or row['service_hours_per_day'] is None:
        return None, None
    days, daily_hours = int(row['service_days']), Decimal(str(row['service_hours_per_day']))
    total = days * daily_hours
    if (row.get('historical_adopted') or row.get('schedule_days') or row['order_status'] in
            _HISTORICAL_STATUSES | {OrderLifecycleStatus.CANCELLED, OrderLifecycleStatus.ESTABLISHED_UNSERVED}):
        return HistoricalAggregateVolume(total), total
    return AgreedVolume(days, daily_hours), total


def _schedule_volume(payload):
    if not payload:
        return None
    days = defaultdict(list)
    for work_date, hours, has_override in json.loads(payload):
        if hours is None:
            return None
        days[work_date].append((Decimal(str(hours)), bool(has_override)))
    # Same-day handovers can share the daily limit only if every partial shift has hours.
    if any(len(shifts) > 1 and not all(explicit for _, explicit in shifts) for shifts in days.values()):
        return None
    return DailyScheduleVolume(tuple(
        (sum((hours for hours, _ in shifts), Decimal(0)), False) for _, shifts in sorted(days.items())
    )) if days else None


def _pricing(row):
    if not row.get('pricing_active'):
        return None
    return CasePricingTerms(row['identity_status'], IdentityRule(row['pricing_rule']),
        Decimal(str(row['pricing_subsidy_hours'])),
        HourlyRates(int(Decimal(str(row['pricing_client_covered']))), int(Decimal(str(row['pricing_client_excess'])))),
        HourlyRates(int(Decimal(str(row['pricing_payroll_covered']))), int(Decimal(str(row['pricing_payroll_excess'])))),
        daily_subsidy_hours=(None if row.get('pricing_daily_subsidy_hours') is None
                            else Decimal(str(row['pricing_daily_subsidy_hours']))))


_SELECT = f"""
SELECT o.case_no,c.name AS client_name,o.status AS order_status,c.identity_status,
       pricing.pricing_active,pricing.pricing_rule,pricing.pricing_subsidy_hours,pricing.pricing_daily_subsidy_hours,
       pricing.pricing_client_covered,pricing.pricing_client_excess,
       pricing.pricing_payroll_covered,pricing.pricing_payroll_excess,
       o.service_days,o.service_hours_per_day,
       EXISTS (SELECT 1 FROM historical_order_adoption_receipts adoption
               WHERE adoption.case_no=o.case_no AND adoption.outcome='adopted') AS historical_adopted,
       (SELECT JSON_ARRAYAGG(JSON_ARRAY(CAST(s.work_date AS CHAR),
                 CAST(COALESCE(s.service_hours_override,o.service_hours_per_day) AS CHAR),
                 s.service_hours_override IS NOT NULL))
          FROM staff_schedule s JOIN case_staff_assignments a
            ON a.id=s.assignment_id AND a.generation_id=s.generation_id
         WHERE s.generation_id=schedule.effective_generation_id AND s.effective_marker=1 AND s.is_work_day=1
           AND a.status NOT IN ('cancelled','replaced')
           AND (o.actual_start_date IS NULL OR s.work_date>=o.actual_start_date)
           AND (o.actual_end_date IS NULL OR s.work_date<=o.actual_end_date)
           AND (o.status<>'訂單取消' OR (o.actual_start_date IS NOT NULL AND o.actual_end_date IS NOT NULL))
       ) AS schedule_days,
       COALESCE(day_event.historical_floor_fee_ntd,o.floor_fee) AS floor_fee,
       day_projection.total_actual_service_hours AS actual_service_hours,
       terms.client_hourly_rate_ntd,COALESCE(o.actual_end_date,o.end_date) AS actual_end_date,
       COALESCE(payable.return_count,0) AS return_count,
       COALESCE(payable.open_return_count,0) AS open_return_count,
       COALESCE(payable.settled_return_count,0) AS settled_return_count,
       payable.formal_amount_ntd,payable.formal_due_date,payable.due_date_count,payable.missing_due_count
FROM orders o JOIN clients c ON c.id=o.client_id
LEFT JOIN ({CASE_PRICING_FACTS_SQL}) pricing ON pricing.case_no=o.case_no
LEFT JOIN scheduling_aggregates schedule ON schedule.case_no=o.case_no
LEFT JOIN client_payment_terms terms ON terms.case_no=o.case_no
LEFT JOIN historical_service_day_projections day_projection ON day_projection.case_no=o.case_no
LEFT JOIN historical_service_day_events day_event ON day_event.id=day_projection.current_event_id
LEFT JOIN (
  SELECT co.case_no,COUNT(*) AS return_count,
         SUM(co.status='open' AND {root_obligation_is_open_sql("co.case_no", "co.obligation_identity", include_legacy=True)}) AS open_return_count,
         SUM(co.status='settled' OR (co.status='open' AND NOT ({root_obligation_is_open_sql("co.case_no", "co.obligation_identity", include_legacy=True)}))) AS settled_return_count,
         SUM(CASE WHEN co.status='open' AND {root_obligation_is_open_sql("co.case_no", "co.obligation_identity", include_legacy=True)} THEN co.amount_due_ntd ELSE 0 END) AS formal_amount_ntd,
         MIN(CASE WHEN co.status='open' AND {root_obligation_is_open_sql("co.case_no", "co.obligation_identity", include_legacy=True)} THEN co.due_date END) AS formal_due_date,
         COUNT(DISTINCT CASE WHEN co.status='open' AND {root_obligation_is_open_sql("co.case_no", "co.obligation_identity", include_legacy=True)} THEN co.due_date END) AS due_date_count,
         SUM(co.status='open' AND {root_obligation_is_open_sql("co.case_no", "co.obligation_identity", include_legacy=True)} AND co.due_date IS NULL) AS missing_due_count
  FROM client_obligations co WHERE co.obligation_type='subsidy_return' AND co.direction='payable_to_client'
  GROUP BY co.case_no
) payable ON payable.case_no=o.case_no
"""
