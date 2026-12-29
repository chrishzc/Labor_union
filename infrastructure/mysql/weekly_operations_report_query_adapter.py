"""
File: weekly_operations_report_query_adapter.py
Description: 從 MySQL 唯讀取得營運週報案件、effective 正式排班與當年度補助 owner 資料。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.mysql.case_category_query import CASE_CATEGORY_SQL
from infrastructure.mysql.order_establishment_read_model import establishment_event_exists_sql
from infrastructure.mysql.ordered_formal_service_query import load_ordered_formal_hours
from subsystems.government_subsidy import reconciliation_register_query
from subsystems.reporting.weekly_operations_report_query import (
    SubsidyFact,
    SubsidyFacts,
    WeeklyCaseFact,
    WeeklyServiceFact,
)
from subsystems.reporting.weekly_report_metrics_service import (
    WeeklyReportMetric,
    WeeklyReportMetricsService,
)


class MySqlWeeklyOperationsReportQueryAdapter:
    def __init__(self, connection) -> None:
        self._connection = connection

    def list_case_years(self) -> list[int]:
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT DISTINCT YEAR(c.created_at) AS application_year FROM clients c "
                           "LEFT JOIN orders o ON o.client_id=c.id AND o.case_no=c.case_no "
                           "WHERE c.created_at IS NOT NULL AND " + _REPORT_CASE_CATEGORY_SQL + "='subsidy' ORDER BY application_year DESC")
            return [int(row["application_year"]) for row in cursor.fetchall() if 1 <= int(row["application_year"]) <= 9998]

    def list_non_citizen_case_years(self) -> list[int]:
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT DISTINCT YEAR(created_local) AS application_year "
                           + _NON_CITIZEN_CASES_FROM_SQL
                           + " WHERE created_local IS NOT NULL ORDER BY application_year DESC")
            return [int(row["application_year"]) for row in cursor.fetchall()]

    def list_non_citizen_case_statistics_facts(self, start_date: date, end_date: date) -> list[WeeklyCaseFact]:
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT client_id,identity_status,order_status,created_local,has_establishment_evidence "
                           + _NON_CITIZEN_CASES_FROM_SQL
                           + " WHERE created_local >= %s AND created_local < %s ORDER BY created_local,client_id",
                           (datetime.combine(start_date, datetime.min.time()),
                            datetime.combine(end_date + timedelta(days=1), datetime.min.time())))
            rows = cursor.fetchall()
        return [WeeklyCaseFact(
            client_id=int(row["client_id"]), case_no=None, created_at=_datetime(row["created_local"]),
            applicant_name=None, identity_status=_optional_text(row.get("identity_status")), hcm_review_status=None,
            district=None, order_status=_optional_text(row.get("order_status")), service_days=None,
            service_hours_per_day=None, planned_start_date=None, planned_end_date=None, case_category="non_citizen",
            has_establishment_evidence=bool(row["has_establishment_evidence"]),
        ) for row in rows]

    def list_case_statistics_facts(self, start_date: date, end_date: date) -> list[WeeklyCaseFact]:
        # 計數只需要資格、狀態與日期；不讀取姓名、地址或原始拒絕原因。
        with self._connection.cursor() as cursor:
            cursor.execute(_CASE_STATISTICS_FACTS_SQL, (start_date, end_date + timedelta(days=1)))
            rows = cursor.fetchall()
        return [WeeklyCaseFact(
            client_id=int(row["client_id"]), case_no=None,
            created_at=_datetime(row["application_created_at"]), applicant_name=None,
            identity_status=_optional_text(row.get("identity_status")),
            hcm_review_status=row["hcm_review_status"],
            district=None, order_status=_optional_text(row.get("order_status")),
            service_days=None, service_hours_per_day=None, planned_start_date=None, planned_end_date=None,
            case_category=row.get("case_category"),
            has_establishment_evidence=bool(row["has_establishment_evidence"]),
        ) for row in rows]

    def list_case_facts(self, start_date: date, end_date: date) -> list[WeeklyCaseFact]:
        with self._connection.cursor() as cursor:
            cursor.execute(_CASE_FACTS_SQL, (start_date, end_date + timedelta(days=1)))
            rows = cursor.fetchall()
        return [
            WeeklyCaseFact(
                client_id=int(row["client_id"]),
                case_no=_optional_text(row.get("case_no")),
                created_at=_datetime(row["application_created_at"]),
                applicant_name=_optional_text(row.get("applicant_name")),
                identity_status=_optional_text(row.get("identity_status")),
                hcm_review_status=row["hcm_review_status"],
                district=_optional_text(row.get("district")),
                order_status=_optional_text(row.get("order_status")),
                service_days=_optional_int(row.get("service_days")),
                service_hours_per_day=_optional_half_hour(row.get("service_hours_per_day")),
                planned_start_date=_optional_date(row.get("planned_start_date")),
                planned_end_date=_optional_date(row.get("planned_end_date")),
                seq_num=_optional_int(row.get("seq_num")),
                case_category=row.get("case_category"),
                cancel_reason=_optional_text(row.get("cancel_reason")),
                has_establishment_evidence=bool(row["has_establishment_evidence"]),
            )
            for row in rows
        ]

    def list_service_facts(self, start_date: date, end_date: date) -> list[WeeklyServiceFact]:
        with self._connection.cursor() as cursor:
            cursor.execute(_SERVICE_FACTS_SQL, (start_date, end_date))
            rows = cursor.fetchall()
            cache: dict[tuple[str, int], dict[date, Decimal] | None] = {}
            projected_rows = []
            for row in rows:
                # Do not recompute historical/single-plan SQL totals.
                if row.get("pricing_override_event_id") is not None:
                    key = (row["case_no"], row["generation_id"])
                    if key not in cache:
                        cache[key] = load_ordered_formal_hours(cursor, {
                            **row, "status": row["order_status"],
                            "service_hours_per_day": row["order_daily_hours"],
                        }, row["generation_id"])
                    hours = cache[key]
                    if hours is not None:
                        # These are the original SQL group's exact work dates;
                        # quotas were assigned before filtering by report week/staff.
                        values = tuple(hours[_date(day)] for day in row["work_dates"].split(","))
                        if len(values) != row["weekly_work_days"]:
                            raise ValueError("ordered_weekly_service_days_mismatch")
                        row = dict(row, weekly_hours=sum(values, Decimal(0)),
                                   service_hours_per_day=values[0] if len(set(values)) == 1 else None)
                projected_rows.append(row)
        return [
            WeeklyServiceFact(
                assignment_id=int(row["assignment_id"]),
                case_no=str(row["case_no"]),
                client_name=_optional_text(row.get("client_name")),
                staff_name=_optional_text(row.get("staff_name")),
                staff_union_no=_optional_text(row.get("staff_union_no")),
                service_start_date=_optional_date(row.get("service_start_date")),
                service_end_date=_optional_date(row.get("service_end_date")),
                service_hours_per_day=_optional_half_hour(row.get("service_hours_per_day")),
                weekly_work_days=int(row["weekly_work_days"]),
                weekly_hours=_optional_half_hour(row.get("weekly_hours")),
                week_start_date=_date(row["week_start_date"]),
                week_end_date=_date(row["week_end_date"]),
                order_status=str(row["order_status"]),
                assignment_status=str(row["assignment_status"]),
                weekly_rest_days=_json_rest_days(row.get("weekly_rest_days")),
                case_last_service_date=_optional_date(row.get("case_last_service_date")),
            )
            for row in projected_rows
        ]

    def list_subsidy_facts(self, start_date: date, end_date: date) -> SubsidyFacts:
        del start_date
        report = reconciliation_register_query.build_operations_report_annual_subsidy_rows(
            end_date.year,
            get_connection,
        )
        return SubsidyFacts(
            general=tuple(_subsidy_fact(row) for row in report["general_citizen_rows"]),
            subsidized=tuple(_subsidy_fact(row) for row in report["subsidized_citizen_rows"]),
            indigenous=tuple(_subsidy_fact(row) for row in report.get("indigenous_citizen_rows", ())),
        )

    def list_weekly_metrics(self, start_date: date, end_date: date) -> list[WeeklyReportMetric]:
        return WeeklyReportMetricsService(self._connection).list_metrics(start_date, end_date)


def _subsidy_fact(row: dict[str, object]) -> SubsidyFact:
    case_no = str(row["市府訂單號碼"])
    return SubsidyFact(
        serial_number=int(row["序號"]),
        case_no=case_no,
        eligibility=str(row["補助資格"]),
        service_start=_date(row["服務開始"]),
        service_end=_date(row["服務結束"]),
        subsidy_hours=Decimal(row["補助時數"]),
        subsidy_days=Decimal(row["補助天數"]),
        service_days=int(row["服務天數"]),
        subsidy_amount_ntd=int(Decimal(row["補助款金額"])),
        unit_price_ntd=int(Decimal(row["單價"])),
        employer_name=_optional_text(row.get("雇主")),
        staff_name=_optional_text(row.get("服務人員")),
        assigned_staff_names=tuple(
            str(name).strip()
            for name in (row.get("綁定月嫂列表") or ())
            if str(name).strip()
        ),
        staff_union_no=_optional_text(row.get("公會編號")),
        identity_card=_optional_text(row.get("身分證字號")),
        address=_optional_text(row.get("地址")),
        district=_optional_text(row.get("區域")),
        application_roc_year=_case_application_roc_year(case_no),
        claim_period_label=str(row.get("核銷月份") or ""),
        reconciliation_status=str(row.get("核銷狀態") or ""),
        notes=_format_service_hours_per_day(
            row.get("每日服務時數") if "每日服務時數" in row else row.get("service_hours_per_day")
        ),
    )


def _format_service_hours_per_day(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    dec = Decimal(text)
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec.normalize(), "f").rstrip("0").rstrip(".")


def _case_application_roc_year(case_no: str) -> int | None:
    return (
        int(case_no[:3])
        if len(case_no) == 9 and case_no.isdigit() and case_no[3:6] == "000"
        else None
    )


def _optional_text(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None


def _optional_int(value: object) -> int | None:
    return None if value is None else int(value)


def _optional_half_hour(value: object) -> float | None:
    if value is None:
        return None
    result = float(value)
    if result < 0 or not (result * 2).is_integer():
        raise ValueError("service hours per day must use half-hour precision")
    return result


def _date(value: object) -> date:
    result = _optional_date(value)
    if result is None:
        raise ValueError("weekly_operations_report_date_invalid")
    return result


def _optional_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    return date.fromisoformat(str(value)[:10])


def _datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    return datetime.fromisoformat(str(value))


def _json_rest_days(value: object) -> list[int] | None:
    if value is None:
        return None
    if isinstance(value, list):
        return [int(item) for item in value if isinstance(item, (int, str)) and str(item).isdigit()]
    if isinstance(value, str):
        try:
            import json
            data = json.loads(value)
            if isinstance(data, list):
                return [int(item) for item in data if isinstance(item, (int, str)) and str(item).isdigit()]
        except Exception:
            return None
    return None


_REPORT_CASE_CATEGORY_SQL = (
    "CASE WHEN c.hcm_review_status='不符合' THEN 'subsidy' ELSE " + CASE_CATEGORY_SQL + " END"
)

# LIFF approval is UTC. The manual import's immutable snapshot contains the
# Taipei timestamp used to allocate the case number in the same transaction.
_NON_CITIZEN_CASES_FROM_SQL = f"""FROM (
    SELECT c.id AS client_id,c.identity_status,o.status AS order_status,
           {establishment_event_exists_sql("o.case_no")} AS has_establishment_evidence,
           CASE WHEN e.registration_id IS NOT NULL
                THEN DATE_ADD(r.approved_at_utc,INTERVAL 8 HOUR)
                ELSE CAST(REPLACE(JSON_UNQUOTE(JSON_EXTRACT(m.source_snapshot,'$.client_attributes.created_at')),'T',' ') AS DATETIME(6))
           END AS created_local
    FROM orders o JOIN clients c ON c.id=o.client_id
    LEFT JOIN provisional_registration_case_issue_events e ON e.case_no=o.case_no AND e.client_id=c.id
    LEFT JOIN provisional_client_registrations r ON r.id=e.registration_id
    LEFT JOIN case_import_events m ON m.case_no=o.case_no AND m.client_id=c.id
        AND m.idempotency_key=CONCAT('manual-non-citizen:',o.case_no)
    WHERE {_REPORT_CASE_CATEGORY_SQL}='non_citizen'
) AS formal_cases"""

_CASE_FACTS_SQL = f"""
SELECT c.id AS client_id,c.seq_num,c.case_no,c.created_at AS application_created_at,
       c.name AS applicant_name,c.identity_status,c.hcm_review_status,c.city,c.district,c.address,
       {_REPORT_CASE_CATEGORY_SQL} AS case_category,o.status AS order_status,o.service_days,o.service_hours_per_day,
       o.start_date AS planned_start_date,o.end_date AS planned_end_date,
       {establishment_event_exists_sql("o.case_no")} AS has_establishment_evidence,
       CASE
         WHEN o.status = '成立後未服務' THEN COALESCE(
           (SELECT JSON_UNQUOTE(JSON_EXTRACT(e.facts_snapshot,'$.historical_unserved_correction.reason'))
              FROM order_lifecycle_state_events e
             WHERE e.case_no=o.case_no AND e.trigger_event='order_cancellation_applied'
               AND e.after_status='成立後未服務'
               AND JSON_CONTAINS_PATH(e.facts_snapshot,'one','$.historical_unserved_correction.reason')
             ORDER BY e.id DESC LIMIT 1),
           cancellation.reason
         )
         WHEN o.status = '訂單取消' THEN COALESCE(cancellation.reason,o.cancel_reason)
       END AS cancel_reason
FROM clients c
LEFT JOIN orders o ON o.client_id=c.id AND o.case_no=c.case_no
LEFT JOIN order_lifecycle_control_state cancellation_state
       ON cancellation_state.case_no=o.case_no AND cancellation_state.control_type='cancellation'
       AND cancellation_state.control_key='order_cancelled' AND cancellation_state.state='active'
LEFT JOIN order_lifecycle_control_events cancellation_control
       ON cancellation_control.id=cancellation_state.current_event_id
       AND cancellation_control.case_no=cancellation_state.case_no
LEFT JOIN order_cancellation_events cancellation
       ON cancellation.idempotency_key=cancellation_control.idempotency_key
       AND cancellation.case_no=cancellation_control.case_no
WHERE {_REPORT_CASE_CATEGORY_SQL}='subsidy' AND c.created_at >= %s AND c.created_at < %s
ORDER BY c.created_at,c.id
"""

_CASE_STATISTICS_FACTS_SQL = f"""
SELECT c.id AS client_id,c.created_at AS application_created_at,c.identity_status,
       c.hcm_review_status,
       {_REPORT_CASE_CATEGORY_SQL} AS case_category,o.status AS order_status,
       {establishment_event_exists_sql("o.case_no")} AS has_establishment_evidence
FROM clients c
LEFT JOIN orders o ON o.client_id=c.id AND o.case_no=c.case_no
WHERE {_REPORT_CASE_CATEGORY_SQL}='subsidy' AND c.created_at >= %s AND c.created_at < %s
ORDER BY c.created_at,c.id
"""


_SERVICE_FACTS_SQL = """
SELECT MIN(a.id) AS assignment_id,a.case_no,c.name AS client_name,s.name AS staff_name,s.union_no AS staff_union_no,
       MIN(ss.work_date) AS service_start_date,MAX(ss.work_date) AS service_end_date,
       CASE WHEN COUNT(DISTINCT COALESCE(ss.service_hours_override,o.service_hours_per_day)) = 1
            THEN MIN(COALESCE(ss.service_hours_override,o.service_hours_per_day)) END AS service_hours_per_day,
       COUNT(DISTINCT ss.work_date) AS weekly_work_days,
       CASE WHEN COUNT(COALESCE(ss.service_hours_override,o.service_hours_per_day)) = COUNT(*)
            THEN SUM(COALESCE(ss.service_hours_override,o.service_hours_per_day)) END AS weekly_hours,
       DATE_SUB(ss.work_date, INTERVAL WEEKDAY(ss.work_date) DAY) AS week_start_date,
       DATE_ADD(DATE_SUB(ss.work_date, INTERVAL WEEKDAY(ss.work_date) DAY), INTERVAL 6 DAY) AS week_end_date,
       o.status AS order_status,MAX(a.status) AS assignment_status,
       s.weekly_rest_days,
       case_last.case_last_service_date,
       o.pricing_override_event_id, o.service_days,
       o.service_hours_per_day AS order_daily_hours, g.id AS generation_id,
       GROUP_CONCAT(DISTINCT ss.work_date ORDER BY ss.work_date SEPARATOR ',') AS work_dates
FROM case_staff_assignments a
JOIN scheduling_generations g ON g.id=a.generation_id AND g.effective_marker=1
JOIN staff_schedule ss ON ss.assignment_id=a.id AND ss.generation_id=a.generation_id
    AND ss.effective_marker=1 AND ss.is_work_day=1
JOIN orders o ON o.case_no=a.case_no
JOIN clients c ON c.id=o.client_id
JOIN staff s ON s.id=a.staff_id
LEFT JOIN (
    SELECT a2.case_no, MAX(ss2.work_date) AS case_last_service_date
    FROM case_staff_assignments a2
    JOIN scheduling_generations g2 ON g2.id=a2.generation_id AND g2.effective_marker=1
    JOIN staff_schedule ss2 ON ss2.assignment_id=a2.id AND ss2.generation_id=a2.generation_id
        AND ss2.effective_marker=1 AND ss2.is_work_day=1
    WHERE a2.status NOT IN ('cancelled','replaced')
    GROUP BY a2.case_no
) case_last ON case_last.case_no=a.case_no
WHERE a.status NOT IN ('cancelled','replaced')
  AND ss.work_date >= %s AND ss.work_date <= %s
GROUP BY a.case_no,c.name,s.id,s.name,s.union_no,o.status,s.weekly_rest_days,
         week_start_date,week_end_date,case_last.case_last_service_date,
         o.pricing_override_event_id,o.service_days,o.service_hours_per_day,g.id
ORDER BY week_start_date,assignment_id
"""


__all__ = ["MySqlWeeklyOperationsReportQueryAdapter"]
