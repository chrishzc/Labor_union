"""MySQL read adapter for performance; roots and pricing remain with their owners."""
from datetime import date
from decimal import Decimal
import logging

from infrastructure.mysql.pricing_configuration_repository import (
    MySqlPricingConfigurationRepository, find_service_shortening_pricing_basis,
    load_case_ordered_service_plans,
)
from infrastructure.mysql.service_date_adjustment_repository import load_ordered_effective_service_hours
from subsystems.reporting.staff_performance_models import (
    PerformanceCaseOpening, PerformanceHistoricalAssignment, PerformanceServiceDay, PerformanceStaff,
    normalized_performance_hours,
)
from domains.scheduling.assignment_plan import (
    OpeningAssignmentIdentity, OpeningAssignmentLineage,
    OpeningSubstitutionIdentity, resolve_opening_primary_staff,
)


_logger = logging.getLogger(__name__)


_SERVICE_FROM = """
FROM case_staff_assignments a
JOIN scheduling_generations g ON g.id=a.generation_id AND g.effective_marker=1
JOIN staff_schedule ss ON ss.assignment_id=a.id AND ss.generation_id=a.generation_id
    AND ss.effective_marker=1 AND ss.is_work_day=1
JOIN orders o ON o.case_no=a.case_no
WHERE a.status NOT IN ('cancelled','replaced')
"""

_HISTORICAL_OPENING_FROM = """
FROM orders h
JOIN historical_order_adoption_receipts r ON r.id=(
    SELECT MAX(receipt.id) FROM historical_order_adoption_receipts receipt
    WHERE receipt.case_no=h.case_no AND receipt.outcome='adopted')
JOIN historical_order_pairing_evidence p ON p.receipt_id=r.id
    AND h.actual_start_date BETWEEN p.source_start_date AND p.source_end_date
LEFT JOIN case_staff_assignments historical_assignment
    ON historical_assignment.id=p.assignment_id AND historical_assignment.case_no=h.case_no
    AND historical_assignment.staff_id=p.staff_id
    AND historical_assignment.status NOT IN ('cancelled','replaced')
WHERE h.status IN ('歷史訂單－服務中','歷史訂單－服務完成','歷史訂單－帳務完成')
AND NOT EXISTS (SELECT 1 """ + _SERVICE_FROM + """ AND o.case_no=h.case_no)
"""

_HISTORICAL_OPENING_GROUP = """
GROUP BY h.case_no,h.actual_start_date
HAVING COUNT(DISTINCT p.staff_id)=1 AND COUNT(p.staff_id)=COUNT(*)
    AND COUNT(historical_assignment.id)>0
"""

_HISTORICAL_OPENING_SELECT = """
SELECT h.case_no,h.actual_start_date,MIN(p.staff_id) AS primary_staff_id,MAX(r.id) AS receipt_id
"""

_HISTORICAL_ASSIGNMENTS_FROM = """
FROM (""" + _HISTORICAL_OPENING_SELECT + _HISTORICAL_OPENING_FROM + _HISTORICAL_OPENING_GROUP + """) opening
JOIN orders h ON h.case_no=opening.case_no
JOIN clients c ON c.id=h.client_id
JOIN case_staff_assignments a ON a.case_no=h.case_no AND a.generation_id IS NULL
    AND a.status IN ('planned','active','completed')
LEFT JOIN historical_service_day_projections d ON d.case_no=h.case_no
LEFT JOIN historical_service_day_items i ON i.event_id=d.current_event_id
    AND i.assignment_id=a.id AND i.staff_id=a.staff_id
WHERE a.assigned_end_date>=a.assigned_start_date
AND (i.actual_service_days>0 OR (d.current_event_id IS NULL AND EXISTS (
    SELECT 1 FROM historical_order_pairing_evidence p
    WHERE p.receipt_id=opening.receipt_id AND p.assignment_id=a.id AND p.staff_id=a.staff_id
)))
"""


def _safe_reporting_case_amount(repository: MySqlPricingConfigurationRepository, case_no: str) -> int | None:
    try:
        amount = repository.reporting_case_total_amount(case_no)
        if amount is not None and (type(amount) is not int or amount < 0):
            raise ValueError("staff_performance_case_amount_invalid")
        return amount
    except (ValueError, LookupError) as exc:
        # Only case-local facts fall back. Database/transport failures retain
        # the route's typed 500 and request correlation.
        _logger.warning("Staff performance case total unavailable: case_no=%s exception=%s reason=%s",
                        case_no, type(exc).__name__, exc)
        return None


def _safe_service_hours(value, *, case_no: str, source: str) -> float | None:
    if value is None:
        return None
    hours = normalized_performance_hours(value)
    if hours is not None:
        return hours
    _logger.warning("Staff performance hours unavailable: case_no=%s source=%s reason=staff_performance_hours_invalid",
                    case_no, source)
    return None


class MySqlStaffPerformanceQueryRepository:
    def __init__(self, connection):
        self._connection = connection
        self.excluded_anomaly_count = 0

    def list_staff(self):
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT id,union_no,name FROM staff ORDER BY id")
            return tuple(PerformanceStaff(int(row["id"]), row["union_no"], str(row["name"] or "未命名月嫂")) for row in cursor.fetchall())

    def list_years(self):
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT YEAR(ss.work_date) AS service_year " + _SERVICE_FROM
                + " UNION SELECT YEAR(o.actual_start_date) AS service_year " + _SERVICE_FROM
                + " AND o.actual_start_date IS NOT NULL"
                + " UNION SELECT YEAR(h.actual_start_date) AS service_year "
                + _HISTORICAL_OPENING_FROM + _HISTORICAL_OPENING_GROUP + " ORDER BY service_year DESC")
            years = {int(row["service_year"]) for row in cursor.fetchall()}
            cursor.execute("SELECT DISTINCT YEAR(a.assigned_start_date) AS first_year,"
                           "YEAR(a.assigned_end_date) AS last_year " + _HISTORICAL_ASSIGNMENTS_FROM)
            for row in cursor.fetchall():
                years.update(range(int(row["first_year"]), int(row["last_year"]) + 1))
            return tuple(sorted(years, reverse=True))

    def list_case_openings(self, start: date, end: date, service_cases: tuple[str, ...]):
        scheduled = self._list_scheduled_openings(start, end, service_cases)
        service_filter = " OR h.case_no IN (" + ",".join("%s" for _ in service_cases) + ")" if service_cases else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                _HISTORICAL_OPENING_SELECT + _HISTORICAL_OPENING_FROM
                + " AND (h.actual_start_date BETWEEN %s AND %s" + service_filter + ") " + _HISTORICAL_OPENING_GROUP,
                (start, end, *service_cases),
            )
            historical = tuple(
                PerformanceCaseOpening(str(row["case_no"]), row["actual_start_date"], int(row["primary_staff_id"]),
                                       data_source="historical_estimate")
                for row in cursor.fetchall()
            )
        return scheduled + historical

    def _list_scheduled_openings(self, start: date, end: date, service_cases: tuple[str, ...]):
        """Read exact opening principal from formal order/assignment lineage.

        The first current segment survives handover of the remaining service.
        Daily substitution and same-person rebuild history recover its principal
        even if the first service date itself was covered by a substitute.
        """
        service_filter = " OR o.case_no IN (" + ",".join("%s" for _ in service_cases) + ")" if service_cases else ""
        with self._connection.cursor() as cursor:
            cursor.execute("""SELECT o.case_no,o.actual_start_date,a.id AS first_assignment_id
                FROM orders o
                JOIN scheduling_generations g ON g.case_no=o.case_no AND g.effective_marker=1
                JOIN case_staff_assignments a ON a.generation_id=g.id AND a.case_no=o.case_no
                WHERE a.status NOT IN ('cancelled','replaced')
                AND a.id=(SELECT first.id FROM case_staff_assignments first
                    WHERE first.generation_id=g.id AND first.case_no=o.case_no
                    AND first.status NOT IN ('cancelled','replaced')
                    ORDER BY first.assignment_sequence,first.id LIMIT 1)
                AND ((o.actual_start_date BETWEEN %s AND %s)""" + service_filter + """ )
                AND EXISTS (SELECT 1 FROM staff_schedule d WHERE d.generation_id=g.id
                    AND d.effective_marker=1 AND d.is_work_day=1 AND d.work_date<=%s)
                ORDER BY o.case_no""", (start, end, *service_cases, end))
            cases = tuple(cursor.fetchall())
            if not cases:
                return ()
            case_nos = tuple(str(row["case_no"]) for row in cases)
            placeholders = ",".join("%s" for _ in case_nos)
            cursor.execute("""SELECT a.case_no,a.id,a.staff_id,a.assignment_sequence,
                MIN(d.work_date) AS first_service_date FROM case_staff_assignments a
                LEFT JOIN staff_schedule d ON d.assignment_id=a.id AND d.generation_id=a.generation_id AND d.is_work_day=1
                WHERE a.case_no IN (""" + placeholders + """ )
                GROUP BY a.case_no,a.id,a.staff_id,a.assignment_sequence""", case_nos)
            assignment_rows = tuple(cursor.fetchall())
            cursor.execute("""SELECT a.case_no,l.old_assignment_identity,l.new_assignment_id
                FROM scheduling_rebuild_lineage l JOIN case_staff_assignments a ON a.id=l.new_assignment_id
                WHERE a.case_no IN (""" + placeholders + ")", case_nos)
            lineage_rows = tuple(cursor.fetchall())
            cursor.execute("""SELECT r.case_no,o.original_assignment_id,o.original_work_date,
                o.resulting_assignment_id,o.resulting_service_date
                FROM scheduling_leave_substitution_receipts r
                JOIN scheduling_leave_substitution_outcomes o ON o.batch_key=r.batch_key
                WHERE r.case_no IN (""" + placeholders + """ )
                AND o.resulting_assignment_id IS NOT NULL AND o.resulting_service_date IS NOT NULL""", case_nos)
            outcome_rows = tuple(cursor.fetchall())
        result = []
        for case in cases:
            case_no = str(case["case_no"])
            try:
                assignments = tuple(
                    OpeningAssignmentIdentity(int(row["id"]), int(row["staff_id"]), int(row["assignment_sequence"]),
                                              row["first_service_date"])
                    for row in assignment_rows if row["case_no"] == case_no
                )
                lineage = []
                for row in lineage_rows:
                    if row["case_no"] != case_no:
                        continue
                    prefix, separator, identity = str(row["old_assignment_identity"]).partition(":")
                    if prefix != "assignment" or not separator or not identity.isdecimal() or int(identity) <= 0:
                        self.excluded_anomaly_count += 1
                        _logger.warning("Staff performance lineage ignored: case_no=%s reason=opening_assignment_lineage_invalid",
                                        case_no)
                        continue
                    lineage.append(OpeningAssignmentLineage(int(identity), int(row["new_assignment_id"])))
                substitutions = tuple(
                    OpeningSubstitutionIdentity(int(row["original_assignment_id"]), row["original_work_date"],
                                                int(row["resulting_assignment_id"]), row["resulting_service_date"])
                    for row in outcome_rows if row["case_no"] == case_no
                )
                primary_staff_id = resolve_opening_primary_staff(
                    int(case["first_assignment_id"]), assignments, tuple(lineage), substitutions,
                )
            except (TypeError, ValueError, LookupError) as exc:
                # Query counts the unresolved opening. Do not guess the
                # primary caregiver if remaining evidence conflicts.
                _logger.warning("Staff performance opening unavailable: case_no=%s exception=%s reason=%s",
                                case_no, type(exc).__name__, exc)
                primary_staff_id = None
            result.append(PerformanceCaseOpening(case_no, case["actual_start_date"], primary_staff_id))
        return tuple(result)

    def list_service_days(self, start: date, end: date):
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT a.staff_id,a.case_no,ss.work_date,"
                "COALESCE(ss.service_hours_override,o.service_hours_per_day) AS effective_hours,"
                "g.id AS generation_id,o.pricing_override_event_id,o.service_days,"
                "o.service_hours_per_day,o.status AS order_status " + _SERVICE_FROM
                + " AND ss.work_date BETWEEN %s AND %s ORDER BY ss.work_date,a.staff_id,a.case_no,effective_hours",
                (start, end),
            )
            rows = tuple(dict(row) for row in cursor.fetchall())
            ordered_hours: dict[tuple[str, int], dict[date, Decimal] | None] = {}
            result = []
            for row in rows:
                case_no = str(row["case_no"])
                hours = row["effective_hours"]
                if row.get("pricing_override_event_id") is not None:
                    key = (case_no, int(row["generation_id"]))
                    if key not in ordered_hours:
                        try:
                            plans = load_case_ordered_service_plans(cursor, row, lock=False)
                            ordered_hours[key] = load_ordered_effective_service_hours(
                                cursor, case_no, key[1], int(row["service_days"]),
                                Decimal(str(row["service_hours_per_day"])), tuple(plan.quota for plan in plans),
                                lock=False, confirmed_plan_shortening=find_service_shortening_pricing_basis(
                                    cursor, {**row, "status": row["order_status"]}, lock=False,
                                ) is not None,
                            ) if plans else None
                        except (ValueError, LookupError) as exc:
                            # Invalid case-local lineage is missing evidence, never
                            # permission to copy the first plan or invent zero hours.
                            _logger.warning("Staff performance ordered hours unavailable: case_no=%s exception=%s",
                                            case_no, type(exc).__name__)
                            ordered_hours[key] = {}
                    resolved = ordered_hours[key]
                    if resolved is not None:
                        hours = resolved.get(row["work_date"])
                result.append(PerformanceServiceDay(
                    int(row["staff_id"]), case_no, row["work_date"],
                    _safe_service_hours(hours, case_no=case_no, source="formal"),
                ))
            return tuple(result)

    def list_historical_assignments(self, start: date, end: date):
        with self._connection.cursor() as cursor:
            cursor.execute(
                """SELECT h.case_no,h.actual_start_date,h.service_days,h.service_hours_per_day,
                c.service_type,a.staff_id,a.assigned_start_date,a.assigned_end_date,i.actual_service_days """
                + _HISTORICAL_ASSIGNMENTS_FROM + """
                AND opening.actual_start_date<=%s AND EXISTS (
                    SELECT 1 FROM case_staff_assignments span WHERE span.case_no=h.case_no
                    AND span.assigned_start_date<=%s AND span.assigned_end_date>=%s
                )
                """,
                (end, end, start),
            )
            return tuple(
                PerformanceHistoricalAssignment(
                    int(row["staff_id"]), str(row["case_no"]),
                    max(row["assigned_start_date"], row["actual_start_date"]), row["assigned_end_date"],
                    row["service_type"], _safe_service_hours(row["service_hours_per_day"], case_no=str(row["case_no"]),
                                                           source="historical_estimate"), int(row["service_days"] or 0),
                    None if row["actual_service_days"] is None else int(row["actual_service_days"]),
                )
                for row in cursor.fetchall() if row["assigned_end_date"] >= row["actual_start_date"]
            )

    def case_amounts(self, case_nos: tuple[str, ...]):
        repository = MySqlPricingConfigurationRepository(self._connection)
        return {case_no: _safe_reporting_case_amount(repository, case_no) for case_no in case_nos}
