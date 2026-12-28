"""
File: reconciliation_register_query.py
Description: 依既有補助公式建立成立訂單的季度、年度、營運年度統計及正式送件期間唯讀核銷資料。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from typing import Any, Callable

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from domains.case_import.order_information import project_order_information
from domains.client_finance.subsidy_coverage import (
    AgreedVolume,
    DailyScheduleVolume,
    HistoricalAggregateVolume,
    allocate_subsidy_hours,
    default_daily_subsidy_hour_cap,
    default_subsidy_hour_cap,
    is_full_subsidy_case,
    normalize_subsidy_policy_identity,
)
from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.accounting_due_date import effective_end_date_sql
from infrastructure.mysql.order_staff_display_sql import (
    BOUND_STAFF_ASSIGNMENTS_JSON_SQL,
    BOUND_STAFF_HISTORICAL_JSON_SQL,
    resolve_bound_staff_names,
)
from infrastructure.mysql.pricing_configuration_repository import CASE_PRICING_FACTS_SQL
from infrastructure.mysql.ordered_government_subsidy_source import attach_ordered_subsidy_source

QUARTERLY_HEADERS = (
    "\u5e8f\u865f", "\u5e02\u5e9c\u8a02\u55ae\u865f\u78bc", "\u88dc\u52a9\u8cc7\u683c", "\u670d\u52d9\u958b\u59cb", "\u670d\u52d9\u7d50\u675f",
    "\u88dc\u52a9\u6642\u6578", "\u88dc\u52a9\u5929\u6578", "\u670d\u52d9\u5929\u6578", "\u88dc\u52a9\u6b3e\u91d1\u984d", "\u55ae\u50f9",
    "\u96c7\u4e3b", "\u670d\u52d9\u4eba\u54e1", "\u8eab\u5206\u8b49\u5b57\u865f", "\u5730\u5740", "\u7c3d\u9818",
)
ANNUAL_HEADERS = (
    "\u5e8f\u865f", "\u5e02\u5e9c\u8a02\u55ae\u865f\u78bc", "\u88dc\u52a9\u8cc7\u683c", "\u670d\u52d9\u958b\u59cb", "\u670d\u52d9\u7d50\u675f",
    "\u670d\u52d9\u5929\u6578", "\u88dc\u52a9\u6b3e\u91d1\u984d", "\u55ae\u50f9", "\u96c7\u4e3b", "\u670d\u52d9\u4eba\u54e1",
)

GENERAL_CITIZEN = "一般市民"
SUBSIDIZED_CITIZEN = "補助市民"
INDIGENOUS_CITIZEN = "原住民"
IDENTITY_CARD_KEY = "\u8eab\u5206\u8b49\u5b57\u865f"
CLAIMED_BATCH_STATUSES = ("submitted", "approved", "partially_paid", "paid")
ESTABLISHED_ORDER_STATUSES = (
    "訂單成立",
    "服務中",
    "訂單完成",
    "訂單取消",
    "歷史訂單－未服務",
    "歷史訂單－服務中",
    "歷史訂單－服務完成",
    "歷史訂單－帳務完成",
)
OPERATIONS_REPORT_ORDER_STATUSES = (*ESTABLISHED_ORDER_STATUSES, OrderLifecycleStatus.ESTABLISHED_UNSERVED)
COMPLETED_ORDER_STATUSES = (
    "訂單完成",
    "歷史訂單－服務完成",
    "歷史訂單－帳務完成",
)
HISTORICAL_ORDER_STATUSES = frozenset(
    status for status in ESTABLISHED_ORDER_STATUSES if status.startswith("歷史訂單－")
)
RECONCILIATION_QUARTER_LABELS = ("第一季", "第二季", "第三季", "第四季")


def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.strptime(value[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _validate_year_and_quarter(application_year: int, quarter: int) -> None:
    if not isinstance(application_year, int) or application_year < 1912:
        raise ValueError("application_year must be a Gregorian year")
    if quarter not in (1, 2, 3, 4):
        raise ValueError("quarter must be 1, 2, 3, or 4")


def _decode_legacy_key(key: object) -> str:
    text = str(key)
    for encoding in ("latin1", "cp1252"):
        try:
            decoded = text.encode(encoding).decode("utf-8")
        except (UnicodeDecodeError, UnicodeEncodeError):
            continue
        if IDENTITY_CARD_KEY in decoded:
            return decoded
    return text


def extract_employer_identity_card(survey_details: object) -> str:
    """Read the employer identity card from current or legacy-encoded survey JSON."""
    if isinstance(survey_details, str):
        try:
            survey_details = json.loads(survey_details)
        except json.JSONDecodeError:
            return ""
    if not isinstance(survey_details, dict):
        return ""
    for key, value in survey_details.items():
        if IDENTITY_CARD_KEY in _decode_legacy_key(key):
            return str(value or "").strip()
    return ""


_CASE_PAYROLL_RATE_SQL = """CASE WHEN LEFT(o.status,2)='歷史' THEN COALESCE(
    (SELECT MAX(rate.hourly_rate_ntd)
     FROM historical_order_pairing_evidence evidence
     JOIN historical_order_adoption_receipts receipt ON receipt.id=evidence.receipt_id
       AND receipt.case_no=o.case_no AND receipt.outcome='adopted'
     JOIN case_staff_assignments assignment ON assignment.id=evidence.assignment_id
       AND assignment.case_no=o.case_no AND assignment.staff_id=evidence.staff_id
       AND assignment.status IN ('planned','active','completed')
     LEFT JOIN assignment_payroll_rate_snapshots rate ON rate.assignment_id=assignment.id
     WHERE receipt.id=(SELECT MAX(latest.id) FROM historical_order_adoption_receipts latest
       WHERE latest.case_no=o.case_no AND latest.outcome='adopted')
     HAVING COUNT(DISTINCT assignment.id)=1), payroll_policy.hourly_rate_ntd)
    ELSE payroll_policy.hourly_rate_ntd END"""


_ORDER_REGISTER_STAFF_JOINS = """
                LEFT JOIN staff s ON s.id = o.staff_id
                LEFT JOIN staff assigned_staff ON assigned_staff.id = (
                    SELECT csa.staff_id
                    FROM case_staff_assignments csa
                    WHERE csa.case_no = o.case_no
                      AND csa.status IN ('planned', 'active', 'completed')
                    ORDER BY csa.assignment_sequence DESC, csa.id DESC
                    LIMIT 1
                ) AND s.id IS NULL
"""
_ORDER_REGISTER_STAFF_COLUMNS = f"""COALESCE(s.name, assigned_staff.name, '') AS staff_name,
                       CASE WHEN s.id IS NULL THEN assigned_staff.union_no ELSE s.union_no END AS staff_union_no,
                       {BOUND_STAFF_ASSIGNMENTS_JSON_SQL} AS assigned_staff_names,
                       {BOUND_STAFF_HISTORICAL_JSON_SQL} AS historical_staff_names"""


# Effective work days are the same scheduling facts for the register, period,
# and order projection. A null override means the order's agreed daily hours.
OFFICIAL_DAILY_SERVICE_HOURS_SQL = """
    (SELECT JSON_ARRAYAGG(JSON_ARRAY(schedule.work_date,
                                    COALESCE(schedule.service_hours_override, o.service_hours_per_day)))
     FROM case_staff_assignments assignment
     JOIN scheduling_generations generation ON generation.id=assignment.generation_id
     JOIN staff_schedule schedule ON schedule.assignment_id=assignment.id
         AND schedule.generation_id=assignment.generation_id
     WHERE assignment.case_no=o.case_no AND generation.effective_marker=1
         AND schedule.effective_marker=1 AND schedule.is_work_day=1)
"""


def _fetch_completed_cases(connection_factory: Callable[[], Any]) -> list[dict]:
    conn = connection_factory()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT o.case_no, o.status AS order_status, c.identity_status, o.actual_start_date,
                       o.pricing_override_event_id,o.pricing_policy_id,
                       pricing.pricing_active,pricing.pricing_rule,pricing.pricing_subsidy_hours,
                       pricing.pricing_daily_subsidy_hours,
                       pricing.pricing_override_active,pricing.pricing_payroll_covered,pricing.pricing_twins_payroll_covered,
                       o.actual_end_date, o.service_days, o.service_hours_per_day,
                       c.name AS employer_name, c.district AS employer_district, c.address AS employer_address,
                       {_ORDER_REGISTER_STAFF_COLUMNS}, br.survey_details,
                       correction.effective_values_json AS beclass_effective_values,
                       {_CASE_PAYROLL_RATE_SQL} AS payroll_hourly_rate_ntd,
                       historical_service.total_actual_service_days AS historical_actual_service_days,
                       historical_service.total_actual_service_hours AS historical_actual_service_hours,
                       {OFFICIAL_DAILY_SERVICE_HOURS_SQL} AS official_daily_service_hours
                FROM orders o
                LEFT JOIN ({CASE_PRICING_FACTS_SQL}) pricing ON pricing.case_no=o.case_no
                JOIN clients c ON c.id = o.client_id
                LEFT JOIN scheduling_aggregates current_schedule ON current_schedule.case_no=o.case_no
                LEFT JOIN scheduling_generations current_generation
                    ON current_generation.id=current_schedule.effective_generation_id
                {_ORDER_REGISTER_STAFF_JOINS}
                LEFT JOIN beclass_records br ON br.bound_case_no = o.case_no
                    OR (br.bound_case_no IS NULL AND br.query_no = o.case_no)
                LEFT JOIN beclass_record_correction_states correction
                    ON correction.beclass_record_id = br.id
                LEFT JOIN case_payroll_rate_policy_snapshots payroll_policy
                    ON payroll_policy.case_no = o.case_no
                LEFT JOIN historical_service_day_projections historical_service
                    ON historical_service.case_no = o.case_no
                WHERE o.actual_end_date IS NOT NULL
                  AND ((c.identity_status IN (%s, %s) OR c.identity_status IN ('社福','低收入戶','中低收入戶','原住民','原民','原住民市民')) OR pricing.pricing_active=1)
                ORDER BY o.case_no
                """,
                (GENERAL_CITIZEN, SUBSIDIZED_CITIZEN),
            )
            return [attach_ordered_subsidy_source(cursor, row) for row in cursor.fetchall()]
    finally:
        conn.close()


def _fetch_established_cases(
    period_start: date | None,
    period_end: date | None,
    connection_factory: Callable[[], Any],
    order_statuses: tuple[str, ...] = ESTABLISHED_ORDER_STATUSES,
) -> list[dict]:
    conn = connection_factory()
    try:
        return _select_established_cases(
            conn,
            period_start,
            period_end,
            order_statuses,
        )
    finally:
        conn.close()


def _select_established_cases(
    conn: Any,
    period_start: date | None,
    period_end: date | None,
    order_statuses: tuple[str, ...] = ESTABLISHED_ORDER_STATUSES,
    *, lock: bool = False, case_no: str | None = None, case_nos: tuple[str, ...] | None = None,
) -> list[dict]:
    if (period_start is None) != (period_end is None):
        raise ValueError("period_start and period_end must both be provided or omitted")
    status_placeholders = ", ".join("%s" for _ in order_statuses)
    if case_nos is not None:
        if not case_nos:
            return []
        scope_clause = "o.case_no IN (" + ",".join("%s" for _ in case_nos) + ")"
        scope_params = case_nos
    elif case_no is not None:
        scope_clause, scope_params = "o.case_no=%s", (case_no,)
    else:
        scope_clause, scope_params = f"o.status IN ({status_placeholders})", order_statuses
    period_clause = ""
    period_params: tuple[date, ...] = ()
    if period_start is not None and period_end is not None:
        period_clause = f"""
                  AND (({effective_end_date_sql('o')} >= %s
                        AND {effective_end_date_sql('o')} < %s)
                       OR o.pricing_override_event_id IS NOT NULL)"""
        period_params = (period_start, period_end)
    with conn.cursor() as cursor:
        cursor.execute(
                f"""
                SELECT o.case_no, o.status AS order_status, c.identity_status,
                       o.pricing_override_event_id,o.pricing_policy_id,
                       pricing.pricing_active,pricing.pricing_rule,pricing.pricing_subsidy_hours,
                       pricing.pricing_daily_subsidy_hours,
                       pricing.pricing_override_active,pricing.pricing_payroll_covered,pricing.pricing_twins_payroll_covered,
                       COALESCE(o.actual_start_date, o.start_date) AS actual_start_date,
                       {effective_end_date_sql('o')} AS actual_end_date,
                       o.service_days, o.service_hours_per_day, o.floor_fee,
                       (current_schedule.effective_generation_id IS NOT NULL
                        AND (current_generation.id IS NULL
                             OR current_generation.case_no<>o.case_no
                             OR current_generation.status<>'effective')) AS scheduling_source_invalid,
                       c.name AS employer_name, c.district AS employer_district, c.address AS employer_address,
                       {_ORDER_REGISTER_STAFF_COLUMNS},
                       br.survey_details,
                       correction.effective_values_json AS beclass_effective_values,
                        {_CASE_PAYROLL_RATE_SQL} AS payroll_hourly_rate_ntd,
                       historical_service.total_actual_service_days AS historical_actual_service_days,
                       historical_service.total_actual_service_hours AS historical_actual_service_hours,
                       historical_event.historical_floor_fee_ntd,
                       {OFFICIAL_DAILY_SERVICE_HOURS_SQL} AS official_daily_service_hours
                FROM orders o
                LEFT JOIN ({CASE_PRICING_FACTS_SQL}) pricing ON pricing.case_no=o.case_no
                JOIN clients c ON c.id = o.client_id AND c.case_no = o.case_no
                LEFT JOIN scheduling_aggregates current_schedule ON current_schedule.case_no=o.case_no
                LEFT JOIN scheduling_generations current_generation
                    ON current_generation.id=current_schedule.effective_generation_id
                {_ORDER_REGISTER_STAFF_JOINS}
                LEFT JOIN beclass_records br
                    ON (br.query_no = o.case_no OR br.bound_case_no = o.case_no)
                LEFT JOIN beclass_record_correction_states correction
                    ON correction.beclass_record_id = br.id
                LEFT JOIN case_payroll_rate_policy_snapshots payroll_policy
                    ON payroll_policy.case_no = o.case_no
                LEFT JOIN historical_service_day_projections historical_service
                    ON historical_service.case_no = o.case_no
                LEFT JOIN historical_service_day_events historical_event
                    ON historical_event.id=historical_service.current_event_id AND historical_event.case_no=o.case_no
                WHERE {scope_clause}
                  AND ((c.identity_status IN (%s, %s) OR c.identity_status IN ('社福','低收入戶','中低收入戶','原住民','原民','原住民市民')) OR pricing.pricing_active=1)
                {period_clause}
                ORDER BY o.case_no {"FOR UPDATE" if lock else ""}
                """,
                (
                    *scope_params,
                    GENERAL_CITIZEN,
                    SUBSIDIZED_CITIZEN,
                    *period_params,
                ),
        )
        result = [attach_ordered_subsidy_source(cursor, row, lock=lock) for row in cursor.fetchall()]
        if period_start is not None:
            # A segmented case can finish self-pay in a later quarter/year.
            # SQL selects the superset; only the shared projection determines
            # the eligible service end. Never fall back to the case end on an
            # invalid segmented snapshot, which could authorize a wrong period.
            for row in result:
                if row.get("ordered_subsidy_error"):
                    raise ValueError(row["ordered_subsidy_error"])
            result = [row for row in result if (end := _as_date(row.get("actual_end_date")))
                      is not None and period_start <= end < period_end]
        return result


def build_operations_report_subsidy_rows_by_case(
    case_nos: tuple[str, ...],
    connection: Any,
) -> dict[str, dict]:
    """Return the operations-report subsidy projection for selected established cases."""
    selected_case_nos = frozenset(str(case_no) for case_no in case_nos)
    if not selected_case_nos:
        return {}
    result: dict[str, dict] = {}
    for source in _select_established_cases(
        connection,
        None,
        None,
        ESTABLISHED_ORDER_STATUSES,
    ):
        case_no = str(source.get("case_no") or "")
        if case_no not in selected_case_nos:
            continue
        row = _to_register_row(source)
        if row is not None:
            result[case_no] = row
    return result


def _fetch_claim_submission_period_cases(
    period_start: date,
    period_end: date,
    connection_factory: Callable[[], Any],
) -> list[dict]:
    conn = connection_factory()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT o.case_no, c.identity_status,o.status AS order_status,
                       o.pricing_override_event_id,o.pricing_policy_id,item.assignment_id,
                       COALESCE(o.actual_start_date, a.assigned_start_date) AS actual_start_date,
                       COALESCE(o.actual_end_date, a.assigned_end_date) AS actual_end_date,
                       o.service_days, o.service_hours_per_day,
                       (current_schedule.effective_generation_id IS NOT NULL
                        AND (current_generation.id IS NULL
                             OR current_generation.case_no<>o.case_no
                             OR current_generation.status<>'effective')) AS scheduling_source_invalid,
                       c.name AS employer_name, c.district AS employer_district, c.address AS employer_address,
                       s.name AS staff_name, s.union_no AS staff_union_no, br.survey_details,
                       item.claimed_hours, item.unit_price,
                       item.requested_amount, batch.application_year,
                       batch.quarter, batch.status AS claim_status,
                       batch.submitted_at AS claim_submitted_at
                FROM subsidy_claim_batch_items item
                JOIN subsidy_claim_batches batch ON batch.id = item.batch_id
                JOIN orders o ON o.case_no = item.case_no
                JOIN clients c ON c.id = o.client_id
                LEFT JOIN scheduling_aggregates current_schedule ON current_schedule.case_no=o.case_no
                LEFT JOIN scheduling_generations current_generation
                    ON current_generation.id=current_schedule.effective_generation_id
                JOIN case_staff_assignments a ON a.id = item.assignment_id
                    AND a.case_no = item.case_no
                LEFT JOIN staff s ON s.id = item.staff_id
                LEFT JOIN beclass_records br
                    ON (br.query_no = o.case_no OR br.bound_case_no = o.case_no)
                WHERE batch.status IN (%s, %s, %s, %s)
                  AND batch.submitted_at >= %s
                  AND batch.submitted_at < %s
                  AND batch.revision = (
                      SELECT MAX(latest.revision)
                      FROM subsidy_claim_batches latest
                      WHERE latest.application_year = batch.application_year
                        AND latest.quarter = batch.quarter
                        AND latest.status IN (%s, %s, %s, %s)
                  )
                  AND (c.identity_status IN (%s, %s) OR c.identity_status IN ('社福','低收入戶','中低收入戶','原住民','原民','原住民市民'))
                ORDER BY o.case_no, item.id
                """,
                (
                    *CLAIMED_BATCH_STATUSES,
                    period_start,
                    period_end + timedelta(days=1),
                    *CLAIMED_BATCH_STATUSES,
                    GENERAL_CITIZEN,
                    SUBSIDIZED_CITIZEN,
                ),
            )
            return [attach_ordered_subsidy_source(cursor, row) for row in cursor.fetchall()]
    finally:
        conn.close()


def _fetch_claim_batch_cases(
    application_year: int,
    quarter: int | None,
    connection_factory: Callable[[], Any],
) -> list[dict]:
    conn = connection_factory()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT o.case_no, c.identity_status,o.status AS order_status,
                       o.pricing_override_event_id,o.pricing_policy_id,item.assignment_id,
                       COALESCE(o.actual_start_date, a.assigned_start_date) AS actual_start_date,
                       COALESCE(o.actual_end_date, a.assigned_end_date) AS actual_end_date,
                       o.service_days, o.service_hours_per_day,
                       c.name AS employer_name, c.district AS employer_district, c.address AS employer_address,
                       s.name AS staff_name, s.union_no AS staff_union_no, br.survey_details,
                       item.claimed_hours, item.unit_price,
                       item.requested_amount, batch.application_year,
                       batch.quarter, batch.status AS claim_status,
                       batch.submitted_at AS claim_submitted_at
                FROM subsidy_claim_batch_items item
                JOIN subsidy_claim_batches batch ON batch.id = item.batch_id
                JOIN orders o ON o.case_no = item.case_no
                JOIN clients c ON c.id = o.client_id
                JOIN case_staff_assignments a ON a.id = item.assignment_id
                    AND a.case_no = item.case_no
                LEFT JOIN staff s ON s.id = item.staff_id
                LEFT JOIN beclass_records br
                    ON (br.query_no = o.case_no OR br.bound_case_no = o.case_no)
                WHERE batch.status IN (%s, %s, %s, %s)
                  AND batch.application_year = %s
                  AND (%s IS NULL OR batch.quarter = %s)
                  AND batch.revision = (
                      SELECT MAX(latest.revision)
                      FROM subsidy_claim_batches latest
                      WHERE latest.application_year = batch.application_year
                        AND latest.quarter = batch.quarter
                        AND latest.status IN (%s, %s, %s, %s)
                  )
                  AND (c.identity_status IN (%s, %s) OR c.identity_status IN ('社福','低收入戶','中低收入戶','原住民','原民','原住民市民'))
                ORDER BY batch.quarter, o.case_no, item.id
                """,
                (
                    *CLAIMED_BATCH_STATUSES,
                    application_year,
                    quarter,
                    quarter,
                    *CLAIMED_BATCH_STATUSES,
                    GENERAL_CITIZEN,
                    SUBSIDIZED_CITIZEN,
                ),
            )
            return [attach_ordered_subsidy_source(cursor, row) for row in cursor.fetchall()]
    finally:
        conn.close()


def _subsidy_terms(
    eligibility: str,
    total_service_hours: Decimal,
    payroll_hourly_rate_ntd: object | None = None,
    subsidy_hour_limit: object | None = None,
    *,
    service_days: Decimal | None = None,
    daily_hours: Decimal | None = None,
    daily_subsidy_hours: object | None = None,
    official_daily_volume: DailyScheduleVolume | None = None,
) -> tuple[Decimal, Decimal]:
    hour_limit = _subsidy_hour_limit(eligibility) if subsidy_hour_limit is None else Decimal(str(subsidy_hour_limit))
    if hour_limit <= 0:
        return Decimal("0"), Decimal("0")
    daily_cap = default_daily_subsidy_hour_cap(eligibility) if daily_subsidy_hours is None else Decimal(str(daily_subsidy_hours))
    if official_daily_volume is not None:
        allocation = allocate_subsidy_hours(
            official_daily_volume, subsidy_limit=hour_limit, daily_subsidy_limit=daily_cap,
        )
    elif service_days is not None and daily_hours is not None:
        if min(daily_hours, daily_cap) <= 0 or service_days <= 0:
            return Decimal("0"), Decimal("0")
        allocation = allocate_subsidy_hours(
            AgreedVolume(int(service_days), daily_hours),
            subsidy_limit=hour_limit,
            daily_subsidy_limit=daily_cap,
        )
    else:
        allocation = allocate_subsidy_hours(
            HistoricalAggregateVolume(total_service_hours),
            subsidy_limit=hour_limit,
        )
    subsidy_hours = allocation.covered_hours
    if payroll_hourly_rate_ntd is None:
        raise ValueError("government_subsidy_payroll_rate_snapshot_missing")
    return subsidy_hours, Decimal(str(payroll_hourly_rate_ntd))


@dataclass(frozen=True, slots=True)
class SubsidyReceivableEstimate:
    amount_ntd: int | None
    unavailable_reason: str | None
    manually_controlled: bool = False


def project_receivable_estimate(source: dict, *, require_frozen_rate: bool = False) -> SubsidyReceivableEstimate:
    """Reuse the register's service-volume, eligibility and frozen-rate rules.

    This is a read-only estimate, never a claim, approval or receivable root.
    Missing facts stay unknown instead of becoming a zero-value subsidy.
    """
    if source.get("order_status") == "成立後未服務":
        return SubsidyReceivableEstimate(0, None)
    if source.get("scheduling_source_invalid"):
        return SubsidyReceivableEstimate(None, "scheduling_effective_generation_invalid")
    if source.get("ordered_subsidy_error"):
        return SubsidyReceivableEstimate(None, source["ordered_subsidy_error"])
    if ordered := source.get("ordered_subsidy_source"):
        return SubsidyReceivableEstimate(ordered.projection.amount_ntd, None)
    if source.get("pricing_active") and source.get("pricing_rule") == "non_citizen":
        return SubsidyReceivableEstimate(0, None)
    if source.get("pricing_active") and source.get("pricing_subsidy_hours") is None:
        return SubsidyReceivableEstimate(None, "pricing_policy_source_missing")
    if not source.get("pricing_active") and normalize_subsidy_policy_identity(source.get("identity_status") or "") not in {
        GENERAL_CITIZEN, SUBSIDIZED_CITIZEN, INDIGENOUS_CITIZEN,
    }:
        return SubsidyReceivableEstimate(None, "eligibility_pending")
    days = source.get("service_days")
    hours = source.get("service_hours_per_day")
    if days is None or hours is None:
        return SubsidyReceivableEstimate(None, "service_volume_pending")
    days, hours = Decimal(str(days)), Decimal(str(hours))
    if not days.is_finite() or not hours.is_finite() or days <= 0 or hours <= 0:
        return SubsidyReceivableEstimate(None, "service_volume_pending")
    try:
        official_volume = _official_daily_volume(source)
    except ValueError:
        return SubsidyReceivableEstimate(None, "scheduling_effective_generation_invalid")
    total_hours, effective_days = _service_volume(source, hours, days, official_volume)
    rate = _effective_payroll_rate(source, require_frozen_rate=require_frozen_rate)
    if rate is None:
        return SubsidyReceivableEstimate(None, "rate_snapshot_missing")
    rate = Decimal(str(rate))
    if not rate.is_finite() or rate <= 0:
        return SubsidyReceivableEstimate(None, "rate_snapshot_missing")
    legacy_full_subsidy = (
        source.get("order_status") in HISTORICAL_ORDER_STATUSES
        and not source.get("pricing_active")
        and is_full_subsidy_case(source["identity_status"], total_hours, _subsidy_hour_limit(source["identity_status"]))
    )
    subsidy_hours, unit_price = _subsidy_terms(
        source["identity_status"],
        total_hours,
        rate,
        source.get("pricing_subsidy_hours"),
        service_days=None if legacy_full_subsidy else Decimal(str(effective_days or 0)),
        daily_hours=hours,
        daily_subsidy_hours=source.get("pricing_daily_subsidy_hours"),
        official_daily_volume=official_volume,
    )
    amount = subsidy_hours * unit_price
    if not amount.is_finite() or amount != amount.to_integral_value():
        return SubsidyReceivableEstimate(None, "amount_not_integer")
    return SubsidyReceivableEstimate(int(amount), None)


def _subsidy_hour_limit(eligibility: object) -> Decimal:
    return default_subsidy_hour_cap(str(eligibility or ""))


def _official_daily_volume(source: dict) -> DailyScheduleVolume | None:
    # Historical adopted aggregates retain their own volume/rate rules.
    if source.get("order_status") in HISTORICAL_ORDER_STATUSES:
        return None
    raw = source.get("official_daily_service_hours")
    if raw is None:
        return None
    try:
        rows = json.loads(raw, parse_float=Decimal)
        if not isinstance(rows, list):
            raise ValueError("invalid JSON result")
        daily: dict[date, Decimal] = {}
        for raw_date, raw_hours in rows:
            work_date = date.fromisoformat(raw_date)
            hours = Decimal(str(raw_hours))
            if work_date in daily or not hours.is_finite() or hours <= 0:
                raise ValueError("ambiguous date or invalid hours")
            daily[work_date] = hours
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("scheduling_effective_generation_invalid") from exc
    return DailyScheduleVolume(tuple((daily[day], False) for day in sorted(daily))) if daily else None


def _service_volume(
    source: dict,
    daily_hours: Decimal,
    contracted_service_days: Decimal,
    official_volume: DailyScheduleVolume | None = None,
) -> tuple[Decimal, object]:
    if source.get("order_status") == "成立後未服務":
        return Decimal(0), 0
    if official_volume is not None:
        return sum((hours for hours, _ in official_volume.days), Decimal(0)), len(official_volume.days)
    if source.get("order_status") == "訂單取消":
        actual_days = Decimal(str(source.get("official_service_days") or 0))
        return actual_days * daily_hours, int(actual_days)
    if source.get("order_status") not in HISTORICAL_ORDER_STATUSES:
        return contracted_service_days * daily_hours, source.get("service_days") or 0
    actual_hours = source.get("historical_actual_service_hours")
    if actual_hours is None:
        return contracted_service_days * daily_hours, source.get("service_days") or 0
    return (
        Decimal(str(actual_hours)),
        source.get("historical_actual_service_days") or 0,
    )


def _effective_payroll_rate(source: dict, *, require_frozen_rate: bool = False) -> object | None:
    if (
        require_frozen_rate and not source.get("pricing_active") and not source.get("pricing_override_active")
        and source.get("payroll_hourly_rate_ntd") is not None
    ):
        return source["payroll_hourly_rate_ntd"]
    if source.get("pricing_override_active"):
        return source.get("pricing_payroll_covered")
    order_information = project_order_information(source.get("survey_details"))
    effective_values = source.get("beclass_effective_values")
    if isinstance(effective_values, str):
        try:
            effective_values = json.loads(effective_values)
        except (TypeError, ValueError):
            effective_values = {}
    has_corrected_birth_count = (
        isinstance(effective_values, dict) and "multi_birth_count" in effective_values
    )
    corrected_birth_count = (
        effective_values.get("multi_birth_count") if has_corrected_birth_count else None
    )
    if (
        corrected_birth_count == "雙胞胎"
        or (
            not has_corrected_birth_count
            and order_information.issues.get("multi_birth_count") is None
            and order_information.values.get("multi_birth_count") == "雙胞胎"
        )
    ):
        return source.get("pricing_twins_payroll_covered") if source.get("pricing_active") else Decimal("450")
    return source.get("pricing_payroll_covered") if source.get("pricing_active") else source.get("payroll_hourly_rate_ntd")


def _register_eligibility(source: dict) -> str:
    identity = normalize_subsidy_policy_identity(source["identity_status"])
    if source.get("pricing_active") and identity in {GENERAL_CITIZEN, SUBSIDIZED_CITIZEN}:
        return {"citizen": GENERAL_CITIZEN, "social": SUBSIDIZED_CITIZEN}.get(source.get("pricing_rule"), identity)
    return identity


def _to_register_row(source: dict) -> dict | None:
    if source.get("order_status") == "成立後未服務":
        return None
    if source.get("scheduling_source_invalid"):
        raise ValueError("scheduling_effective_generation_invalid")
    if source.get("ordered_subsidy_error"):
        raise ValueError(source["ordered_subsidy_error"])
    if ordered := source.get("ordered_subsidy_source"):
        projection = ordered.projection
        if not projection.covered_hours or projection.service_end is None:
            return None
        row = _register_row(
            source, projection.service_start, projection.service_end, projection.covered_hours,
            ordered.subsidy_days, projection.service_days, ordered.unit_price,
        )
        row["補助款金額"] = Decimal(projection.amount_ntd)
        row["每日服務時數"] = ordered.daily_hours
        return row
    if source.get("pricing_active") and source.get("pricing_subsidy_hours") is None:
        raise ValueError("pricing_policy_source_missing")
    actual_start = _as_date(source.get("actual_start_date"))
    actual_end = _as_date(source.get("actual_end_date"))
    daily_hours = Decimal(str(source.get("service_hours_per_day") or 0))
    service_days = Decimal(str(source.get("service_days") or 0))
    if not actual_start or not actual_end or daily_hours <= 0 or service_days <= 0:
        return None
    official_volume = _official_daily_volume(source)
    total_service_hours, displayed_service_days = _service_volume(
        source,
        daily_hours,
        service_days,
        official_volume,
    )
    daily_cap = (
        default_daily_subsidy_hour_cap(source.get("identity_status"))
        if source.get("pricing_daily_subsidy_hours") is None
        else Decimal(str(source.get("pricing_daily_subsidy_hours")))
    )
    effective_daily = min(daily_hours, daily_cap)
    subsidy_hours, unit_price = _subsidy_terms(
        source.get("identity_status"),
        total_service_hours,
        _effective_payroll_rate(source),
        source.get("pricing_subsidy_hours"),
        service_days=Decimal(str(displayed_service_days or 0)),
        daily_hours=daily_hours,
        daily_subsidy_hours=source.get("pricing_daily_subsidy_hours"),
        official_daily_volume=official_volume,
    )
    if (
        subsidy_hours <= 0
        or unit_price <= 0
        or effective_daily <= 0
    ):
        return None

    return _register_row(
        source, actual_start, actual_end, subsidy_hours,
        (subsidy_hours / effective_daily).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        displayed_service_days, unit_price,
    )


def _assigned_staff_names(source: dict) -> tuple[str, ...]:
    return resolve_bound_staff_names(
        source.get("assigned_staff_names"),
        source.get("historical_staff_names"),
        source.get("staff_name"),
    )


def _register_row(
    source: dict, service_start: date, service_end: date, subsidy_hours: Decimal,
    subsidy_days: Decimal, service_days: object, unit_price: Decimal,
) -> dict:
    return {
        "市府訂單號碼": str(source["case_no"]),
        "補助資格": _register_eligibility(source),
        "服務開始": service_start,
        "服務結束": service_end,
        "補助時數": subsidy_hours,
        "補助天數": subsidy_days,
        "服務天數": service_days,
        "補助款金額": subsidy_hours * unit_price,
        "單價": unit_price,
        "雇主": source.get("employer_name") or "",
        "服務人員": source.get("staff_name") or "",
        "綁定月嫂列表": _assigned_staff_names(source),
        "公會編號": source.get("staff_union_no"),
        "身分證字號": extract_employer_identity_card(source.get("survey_details")),
        "地址": source.get("employer_address") or "",
        "區域": source.get("employer_district"),
        "簽領": "",
        "訂單狀態": source.get("order_status") or "",
        "每日服務時數": source.get("service_hours_per_day"),
    }


def _to_claim_register_row(source: dict) -> dict | None:
    actual_start = _as_date(source.get("actual_start_date"))
    actual_end = _as_date(source.get("actual_end_date"))
    submitted_at = _as_date(source.get("claim_submitted_at"))
    claimed_hours = Decimal(str(source.get("claimed_hours") or 0))
    daily_hours = Decimal(str(source.get("service_hours_per_day") or 0))
    unit_price = Decimal(str(source.get("unit_price") or 0))
    requested_amount = Decimal(str(source.get("requested_amount") or 0))
    if (
        actual_start is None
        or actual_end is None
        or submitted_at is None
        or claimed_hours <= 0
        or daily_hours <= 0
        or unit_price <= 0
        or requested_amount < 0
    ):
        return None
    subsidy_days = (claimed_hours / daily_hours).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    service_days = int(source.get("service_days") or subsidy_days)
    if source.get("ordered_subsidy_error"):
        raise ValueError(source["ordered_subsidy_error"])
    if ordered := source.get("ordered_subsidy_source"):
        projection, subsidy_days = ordered.assignment_projection(int(source["assignment_id"]))
        # The claim's immutable hours, rate, amount and submission timestamp
        # remain authoritative. Only use segment metadata if its exact proof
        # matches the stored item; never silently reprice a submitted claim.
        if (
            projection.service_end is None
            or projection.covered_hours_by_rate != ((int(unit_price), claimed_hours),)
            or projection.amount_ntd != requested_amount
        ):
            raise ValueError("government_subsidy_ordered_claim_snapshot_mismatch")
        actual_start, actual_end = projection.service_start, projection.service_end
        service_days = projection.service_days
    return {
        "市府訂單號碼": str(source["case_no"]),
        "補助資格": normalize_subsidy_policy_identity(source["identity_status"]),
        "服務開始": actual_start,
        "服務結束": actual_end,
        "補助時數": claimed_hours,
        "補助天數": subsidy_days,
        "服務天數": service_days,
        "補助款金額": requested_amount,
        "單價": unit_price,
        "雇主": source.get("employer_name") or "",
        "服務人員": source.get("staff_name") or "",
        "公會編號": source.get("staff_union_no"),
        "身分證字號": extract_employer_identity_card(source.get("survey_details")),
        "地址": source.get("employer_address") or "",
        "區域": source.get("employer_district"),
        "簽領": "",
        "核銷月份": f"{submitted_at.year:04d}-{submitted_at.month:02d}",
        "核銷狀態": _claim_status_label(source.get("claim_status")),
    }


def _claim_status_label(value: object) -> str:
    return {
        "submitted": "已送件",
        "approved": "已核准",
        "partially_paid": "部分撥款",
        "paid": "已撥款",
    }.get(str(value or ""), "已送件")


def _partition_rows(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    general = []
    subsidized = []
    for row in rows:
        (subsidized if row["補助資格"] == SUBSIDIZED_CITIZEN else general).append(row)
    return general, subsidized


def _partition_operations_report_rows(rows: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    general, subsidized, indigenous = [], [], []
    for row in rows:
        if row["補助資格"] == SUBSIDIZED_CITIZEN:
            subsidized.append(row)
        elif row["補助資格"] == INDIGENOUS_CITIZEN:
            indigenous.append(row)
        else:
            general.append(row)
    return general, subsidized, indigenous


def _with_serials(rows: list[dict]) -> list[dict]:
    return [{"序號": index, **row} for index, row in enumerate(rows, start=1)]


def _populate_subsidy_sheet(
    worksheet,
    headers: tuple[str, ...],
    general_rows: list[dict],
    subsidized_rows: list[dict],
) -> None:
    yellow_fill = PatternFill(fill_type="solid", fgColor="FFFF00")

    def append_section(rows: list[dict], label: str) -> None:
        worksheet.append((label,))
        worksheet.append(headers)
        header_row = worksheet.max_row
        for cell in worksheet[header_row]:
            cell.fill = yellow_fill
            cell.font = Font(bold=True)
        for row in rows:
            worksheet.append(tuple(row.get(header, "") for header in headers))
            if "補助天數" in headers:
                worksheet.cell(worksheet.max_row, headers.index("補助天數") + 1).number_format = "0.00"

    append_section(general_rows, GENERAL_CITIZEN)
    if subsidized_rows:
        worksheet.append(())
        append_section(subsidized_rows, SUBSIDIZED_CITIZEN)

    worksheet.freeze_panes = "A3"
    for column in ("D", "E"):
        worksheet.column_dimensions[column].width = 14
    for column in ("B", "K", "L", "M", "N", "O"):
        worksheet.column_dimensions[column].width = 18


def _build_workbook(headers: tuple[str, ...], general_rows: list[dict], subsidized_rows: list[dict], title: str) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = title
    _populate_subsidy_sheet(worksheet, headers, general_rows, subsidized_rows)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _established_order_rows(
    application_year: int,
    quarter: int | None,
    connection_factory: Callable[[], Any],
    order_statuses: tuple[str, ...] = ESTABLISHED_ORDER_STATUSES,
) -> tuple[list[dict], list[dict]]:
    start_month = (quarter - 1) * 3 + 1 if quarter is not None else 1
    period_start = date(application_year, start_month, 1)
    if quarter is None or quarter == 4:
        period_end = date(application_year + 1, 1, 1)
    else:
        period_end = date(application_year, start_month + 3, 1)
    rows = []
    for source in _fetch_established_cases(
        period_start,
        period_end,
        connection_factory,
        order_statuses,
    ):
        row = _to_register_row(source)
        if row is None:
            continue
        service_end = row["服務結束"]
        if not period_start <= service_end < period_end:
            continue
        rows.append(row)
    rows.sort(key=lambda row: row["\u5e02\u5e9c\u8a02\u55ae\u865f\u78bc"])
    general, subsidized = _partition_rows(rows)
    return _with_serials(general), _with_serials(subsidized)


def build_year_to_date_subsidy_rows(
    application_year: int,
    cutoff_date: date,
    connection_factory: Callable[[], Any],
) -> dict:
    """Return owner-calculated rows completed from January 1 through cutoff_date."""
    if not isinstance(application_year, int) or application_year < 1912:
        raise ValueError("application_year must be a Gregorian year")
    if not isinstance(cutoff_date, date) or cutoff_date < date(application_year, 1, 1):
        raise ValueError("cutoff_date must not precede application_year")
    rows = []
    for source in _fetch_completed_cases(connection_factory):
        row = _to_register_row(source)
        if row is None:
            continue
        completion = row["服務結束"]
        if completion.year == application_year and completion <= cutoff_date:
            rows.append(row)
    rows.sort(key=lambda row: row["市府訂單號碼"])
    general, subsidized = _partition_rows(rows)
    return {
        "general_citizen_rows": _with_serials(general),
        "subsidized_citizen_rows": _with_serials(subsidized),
    }


def build_claim_submission_period_subsidy_rows(
    period_start: date,
    period_end: date,
    connection_factory: Callable[[], Any],
) -> dict:
    """Return formal claim items submitted inside the selected inclusive period."""
    if (
        not isinstance(period_start, date)
        or not isinstance(period_end, date)
        or period_start > period_end
    ):
        raise ValueError("period_start must not follow period_end")
    rows = [
        row
        for source in _fetch_claim_submission_period_cases(
            period_start, period_end, connection_factory
        )
        if (row := _to_claim_register_row(source)) is not None
    ]
    rows.sort(key=lambda row: row["市府訂單號碼"])
    general, subsidized = _partition_rows(rows)
    return {
        "general_citizen_rows": _with_serials(general),
        "subsidized_citizen_rows": _with_serials(subsidized),
    }


def build_quarterly_subsidy_register(
    application_year: int,
    quarter: int,
    connection_factory: Callable[[], Any],
) -> dict:
    """Build a register for established orders ending in the selected quarter."""
    _validate_year_and_quarter(application_year, quarter)
    general_rows, subsidized_rows = _established_order_rows(
        application_year, quarter, connection_factory
    )
    return {
        "general_citizen_rows": general_rows,
        "subsidized_citizen_rows": subsidized_rows,
        "xlsx_bytes": _build_workbook(QUARTERLY_HEADERS, general_rows, subsidized_rows, "\u5206\u5b63\u6838\u92b7"),
    }


def build_annual_subsidy_summary(
    application_year: int,
    connection_factory: Callable[[], Any],
) -> dict:
    """Build an annual summary for established orders ending in that year."""
    if not isinstance(application_year, int) or application_year < 1912:
        raise ValueError("application_year must be a Gregorian year")
    general_rows, subsidized_rows = _established_order_rows(
        application_year, None, connection_factory
    )
    return {
        "general_citizen_rows": general_rows,
        "subsidized_citizen_rows": subsidized_rows,
        "xlsx_bytes": _build_workbook(ANNUAL_HEADERS, general_rows, subsidized_rows, "\u5e74\u5ea6\u7e3d\u8868"),
    }


def build_operations_report_annual_subsidy_rows(
    report_year: int,
    connection_factory: Callable[[], Any],
) -> dict:
    """Return the operations-report annual candidate in its dedicated row format."""
    if not isinstance(report_year, int) or report_year < 1912:
        raise ValueError("report_year must be a Gregorian year")
    general_rows, subsidized_rows, indigenous_rows = _operations_report_order_rows(
        report_year, connection_factory
    )

    return {
        "general_citizen_rows": general_rows,
        "subsidized_citizen_rows": subsidized_rows,
        "indigenous_citizen_rows": indigenous_rows,
    }


def _operations_report_register_row(source: dict) -> dict | None:
    if source.get("order_status") != OrderLifecycleStatus.ESTABLISHED_UNSERVED:
        return _to_register_row(source)
    if _register_eligibility(source) not in {GENERAL_CITIZEN, SUBSIDIZED_CITIZEN, INDIGENOUS_CITIZEN}:
        return None
    if source.get("ordered_subsidy_source") and source["ordered_subsidy_source"].projection.service_end is None:
        return None
    if source.get("pricing_active") and source.get("pricing_rule") == "non_citizen":
        return None
    service_start = _as_date(source.get("actual_start_date"))
    service_end = _as_date(source.get("actual_end_date"))
    if service_start is None or service_end is None:
        return None
    # Reporting only: effective (planned if no actual) dates attribute the row;
    # the terminal zero-service outcome needs neither a schedule nor a rate.
    zero = Decimal(0)
    return _register_row(source, service_start, service_end, zero, zero, 0, zero)


def _operations_report_order_rows(
    report_year: int,
    connection_factory: Callable[[], Any],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Select the operations-report's annual cases by application and reconciliation year."""
    report_roc_year = report_year - 1911
    rows = []
    unserved_seen: set[str] = set()
    for source in _fetch_established_cases(
        None,
        None,
        connection_factory,
        OPERATIONS_REPORT_ORDER_STATUSES,
    ):
        if source.get("order_status") == OrderLifecycleStatus.CANCELLED:
            continue
        source_case_no = str(source.get("case_no") or "")
        application_roc_year = _case_application_roc_year(source_case_no)
        source_end = _as_date(source.get("actual_end_date"))
        if application_roc_year != report_roc_year and not (
            application_roc_year == report_roc_year - 1
            and source_end is not None
            and source_end.year == report_year
        ):
            continue
        row = _operations_report_register_row(source)
        if row is None:
            continue
        reconciliation_year, reconciliation_period = _operations_reconciliation_period(
            row["服務結束"]
        )
        if application_roc_year != report_roc_year and not (
            application_roc_year == report_roc_year - 1
            and reconciliation_year == report_year
        ):
            continue
        row["核銷月份"] = reconciliation_period
        if row["訂單狀態"] == OrderLifecycleStatus.ESTABLISHED_UNSERVED:
            if source_case_no in unserved_seen:
                continue
            unserved_seen.add(source_case_no)
            row["核銷狀態"] = OrderLifecycleStatus.ESTABLISHED_UNSERVED.value
        else:
            row["核銷狀態"] = (
                "結案" if row["訂單狀態"] in COMPLETED_ORDER_STATUSES else ""
            )
        rows.append(row)
    rows.sort(key=lambda row: row["市府訂單號碼"])
    general, subsidized, indigenous = _partition_operations_report_rows(rows)
    return _with_serials(general), _with_serials(subsidized), _with_serials(indigenous)


def _case_application_roc_year(case_no: str) -> int | None:
    return (
        int(case_no[:3])
        if len(case_no) == 9 and case_no.isdigit() and case_no[3:6] == "000"
        else None
    )


def _operations_reconciliation_period(service_end: date) -> tuple[int, str]:
    quarter_index = (service_end.month - 1) // 3
    return service_end.year, f"{service_end.year}年{RECONCILIATION_QUARTER_LABELS[quarter_index]}"


def build_combined_subsidy_register(
    application_year: int,
    quarter: int,
    connection_factory: Callable[[], Any],
) -> dict:
    """Build a combined workbook with both quarterly and annual reconciliation sheets."""
    _validate_year_and_quarter(application_year, quarter)
    q_general, q_subsidized = _established_order_rows(
        application_year, quarter, connection_factory
    )
    a_general, a_subsidized = _established_order_rows(
        application_year, None, connection_factory
    )
    workbook = Workbook()
    ws_quarterly = workbook.active
    ws_quarterly.title = "季核銷"
    _populate_subsidy_sheet(ws_quarterly, QUARTERLY_HEADERS, q_general, q_subsidized)
    ws_annual = workbook.create_sheet(title="年度總表")
    _populate_subsidy_sheet(ws_annual, ANNUAL_HEADERS, a_general, a_subsidized)
    output = BytesIO()
    workbook.save(output)
    return {
        "application_year": application_year,
        "quarter": quarter,
        "quarterly_general_rows": q_general,
        "quarterly_subsidized_rows": q_subsidized,
        "annual_general_rows": a_general,
        "annual_subsidized_rows": a_subsidized,
        "xlsx_bytes": output.getvalue(),
    }
