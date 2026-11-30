from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, NoReturn

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from domains.client_finance.obligation_planning import ClientChargeDay
from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.order_terms_read_model import (
    resolve_client_pricing_charge_days,
    validate_scheduling_aggregate_state,
)
from infrastructure.mysql.pricing_configuration_repository import (
    ServiceShorteningPricingBasis,
    resolve_service_shortening_pricing_basis,
    valid_service_shortening_charge_days,
)
from infrastructure.mysql.scheduling_holiday_query import parse_holiday_fact
from infrastructure.mysql.service_date_adjustment_repository import (
    FinancialDateRows,
    FinancialServiceDateSource,
    HolidayServiceAttributionError,
    query_formal_service_date_adjustment_receipts_batch,
    resolve_holiday_priced_rows,
    resolve_payroll_service_dates,
)
from subsystems.client_finance.case_accounting_query import (
    collection_terms_allow_planned_days,
)

MAX_CASES = 100
MAX_GENERATIONS_PER_CASE = 32
MAX_ASSIGNMENTS_PER_GENERATION = 128
MAX_SCHEDULE_ROWS_PER_GENERATION = 1000
MAX_LINEAGE_ROWS_PER_ASSIGNMENT = 2
MAX_COMMAND_RECEIPTS_PER_REBUILD = 2
MAX_CASE_HISTORY = 1000
MAX_RECEIPT_BYTES = 8192


@dataclass(frozen=True, slots=True)
class CurrentCaseFinancialDaysSource:
    case_no: str
    charge_days: tuple[ClientChargeDay, ...] = ()
    missing: tuple[str, ...] = ()


class _Order(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    case_no: str
    status: str
    start_date: date | None
    actual_start_date: date | None
    actual_end_date: date | None
    service_days: int | None
    service_hours_per_day: Decimal | None
    effective_generation_id: int | None
    aggregate_version: int
    generation_counter: int
    generation_id: int | None
    lifecycle_count: int
    precision_restarted: int | None


class _Schedule(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    id: int
    assignment_id: int
    staff_id: int
    work_date: date
    is_work_day: int
    effective_marker: int | None
    service_hours_override: int | None


class _Assignment(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    id: int
    staff_id: int
    status: str


class _CommitmentCount(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    case_no: str
    header_count: int


class _FallbackDay(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    case_no: str
    ordinal: int
    service_date: date


class _Generation:
    def __init__(self, case_no: str, generation_id: int) -> None:
        self.case_no = case_no
        self.generation_id = generation_id
        self.schedules: FinancialDateRows = ()
        self.assignments: FinancialDateRows = ()
        self.actual_start: FinancialDateRows = ()
        self.cancellation: FinancialDateRows = ()


class _SourceUnavailable(ValueError):
    pass


_case_ids = TypeAdapter(tuple[str, ...])


def query_current_case_financial_days_batch(
    connection: Any, case_nos: Sequence[str], *, for_collection_terms: bool = False,
) -> dict[str, CurrentCaseFinancialDaysSource | None]:
    """Use the caller's read snapshot and return unknown for any incomplete case.

    Limits apply before filtering history. A sentinel makes the whole case
    unknown. No-generation fallback uses the original pricing resolver.
    Historical actual-service facts remain outside this acquisition.
    """
    try:
        cases = _case_ids.validate_python(
            case_nos if isinstance(case_nos, (str, bytes)) else tuple(case_nos), strict=True,
        )
    except ValidationError as error:
        if any(detail["type"] == "tuple_type" for detail in error.errors()):
            raise ValueError("current_financial_days_case_ids_invalid") from error
        raise
    if len(cases) > MAX_CASES:
        raise ValueError("current_financial_days_batch_too_large")
    if any(not value.strip() or value != value.strip() or len(value) > 50 for value in cases):
        raise ValueError("current_financial_days_case_ids_invalid")
    cases = tuple(dict.fromkeys(cases))
    result: dict[str, CurrentCaseFinancialDaysSource | None] = dict.fromkeys(cases)
    if not cases:
        return result
    requested = " UNION ALL ".join(
        "SELECT CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS case_no" for _ in cases
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT requested.case_no AS requested_case_no,o.case_no,o.status,o.start_date,o.actual_start_date,o.actual_end_date,"
            "o.service_days,o.service_hours_per_day,a.effective_generation_id,g.id AS generation_id,"
            "CAST(COALESCE(a.aggregate_version,0) AS UNSIGNED) AS aggregate_version,"
            "COALESCE(a.generation_counter,0) AS generation_counter,"
            "lifecycle.lifecycle_count,lifecycle.precision_restarted "
            f"FROM ({requested}) requested JOIN orders o ON o.case_no=requested.case_no "
            "LEFT JOIN scheduling_aggregates a ON a.case_no=o.case_no "
            "LEFT JOIN scheduling_generations g ON g.id=a.effective_generation_id "
            "AND g.case_no=o.case_no AND g.status='effective' "
            "LEFT JOIN LATERAL (SELECT COUNT(*) AS lifecycle_count,MAX("
            "event.trigger_event='orders_historical_precision_restart' AND event.after_status=%s"
            ") AS precision_restarted FROM (SELECT history.trigger_event,history.after_status "
            "FROM order_lifecycle_state_events history FORCE INDEX (idx_order_lifecycle_state_event_case_time) "
            f"WHERE history.case_no=o.case_no LIMIT {MAX_CASE_HISTORY + 1}) event) lifecycle ON TRUE",
            cases + (OrderLifecycleStatus.ESTABLISHED.value,),
        )
        raw_orders: FinancialDateRows = cursor.fetchall()
    orders: dict[str, _Order] = {}
    aliases = {str(raw["requested_case_no"]): str(raw["case_no"]) for raw in raw_orders}
    for raw in raw_orders:
        case_no = str(raw["case_no"])
        try:
            order = _Order.model_validate(raw)
        except ValueError:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=("source_invalid",))
            continue
        missing = (
            "historical_actual_service_source_required" if order.status.startswith("歷史") else
            "lifecycle_history_limit" if order.lifecycle_count > MAX_CASE_HISTORY else
            "formal_generation_required" if order.generation_id is None and order.effective_generation_id is not None else
            "service_terms_required" if order.service_days is None or order.service_hours_per_day is None else None
        )
        if missing is not None:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=(missing,))
            continue
        try:
            validate_scheduling_aggregate_state(order.model_dump())
        except ValueError:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=("formal_generation_required",))
            continue
        orders[case_no] = order
    if not orders:
        return {case_no: result.get(aliases.get(case_no, case_no)) for case_no in cases}
    if for_collection_terms:
        shortening: dict[str, ServiceShorteningPricingBasis | None] = dict.fromkeys(orders)
        failures: dict[str, str] = {}
    else:
        shortening, failures = _load_shortening_sources(connection, tuple(orders), orders)
    allow_planned = {
        case_no: collection_terms_allow_planned_days(order.status) if for_collection_terms else shortening[case_no] is None
        for case_no, order in orders.items()
    }
    fallback_orders = {case_no: order for case_no, order in orders.items() if order.generation_id is None}
    if fallback_orders:
        result.update(_load_no_generation_sources(connection, fallback_orders, shortening, failures, allow_planned))
        orders = {case_no: order for case_no, order in orders.items() if order.generation_id is not None}
    if not orders:
        return {case_no: result.get(aliases.get(case_no, case_no)) for case_no in cases}
    generations, acquisition_failures = _load_generation_closure(connection, orders)
    failures.update(acquisition_failures)
    active = {case_no: order.generation_id for case_no, order in orders.items()
              if case_no not in failures and order.generation_id is not None}
    enabled = _load_enabled_holidays(connection, tuple(
        row["work_date"] for case_no, generation_id in active.items()
        for row in generations[generation_id].schedules
        if row["effective_marker"] == 1 and row["is_work_day"] == 1
        and not orders[case_no].precision_restarted
    ))
    needs_receipts = tuple(case_no for case_no, generation_id in active.items()
        if not orders[case_no].precision_restarted and any(
        row["work_date"] in enabled for row in generations[generation_id].schedules
        if row["effective_marker"] == 1 and row["is_work_day"] == 1
    ))
    receipts = query_formal_service_date_adjustment_receipts_batch(connection, needs_receipts)
    source = FinancialServiceDateSource(
        normal_rows=lambda gid: tuple(sorted((row for row in generations[gid].schedules
            if row["is_work_day"] == 1 and row["service_hours_override"] is None),
            key=lambda row: (row["assignment_id"], row["work_date"]))),
        effective_rows=lambda gid: tuple(sorted((row for row in generations[gid].schedules
            if row["effective_marker"] == 1 and row["is_work_day"] == 1),
            key=lambda row: (row["assignment_id"], row["work_date"]))),
        actual_start_lineage=lambda gid: generations[gid].actual_start,
        cancellation_lineage=lambda gid: generations[gid].cancellation,
        all_assignments=lambda gid: generations[gid].assignments,
    )
    for case_no, order in orders.items():
        if case_no in failures:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=(failures[case_no],))
            continue
        generation_id = active[case_no]
        generation = generations[generation_id]
        schedules = tuple(row for row in generation.schedules if row["effective_marker"] == 1)
        assignments = tuple(row for row in generation.assignments if row["status"] not in ("cancelled", "replaced"))

        def financial_days(
            *, order: _Order = order, generation_id: int = generation_id,
            assignments: FinancialDateRows = assignments, schedules: FinancialDateRows = schedules,
            case_no: str = case_no,
        ) -> FinancialDateRows:
            service_days = order.service_days
            assert service_days is not None
            financial = resolve_payroll_service_dates(source, generation_id, assignments, service_days)
            effective = tuple(row for row in schedules if row["is_work_day"] == 1)
            if not effective or not any(row["work_date"] in enabled for row in effective):
                return tuple(dict(row, holiday_hours=Decimal(0), holiday_hour_segments=()) for row in financial)
            receipt_source = receipts[case_no]
            if receipt_source is None:
                raise _SourceUnavailable("formal_receipt_source_required")
            if receipt_source.missing_reasons:
                raise _SourceUnavailable(receipt_source.missing_reasons[0])
            raw_receipts = tuple({
                "id": receipt.receipt_id, "reverse_receipt_id": receipt.reverse_receipt_id,
                "result_snapshot": {
                    "scheduling_version": receipt.scheduling_version,
                    "confirmed_version": receipt.confirmed_version,
                    "removed": [{"service_date": day.service_date.isoformat(), "staff_id": day.staff_id,
                                 "hours_override": day.hours_override} for day in receipt.removed],
                    "inserted": [{"service_date": day.service_date.isoformat(), "staff_id": day.staff_id,
                                  "hours_override": day.hours_override} for day in receipt.inserted],
                },
            } for receipt in receipt_source.receipts)
            return resolve_holiday_priced_rows(financial, effective,
                {int(row["id"]): int(row["staff_id"]) for row in assignments}, raw_receipts,
                Decimal(str(order.service_hours_per_day)), enabled)

        def unavailable_fallback() -> NoReturn:
            raise _SourceUnavailable("formal_effective_days_required")

        try:
            days = resolve_client_pricing_charge_days(
                order.model_dump(), {"id": generation_id}, schedules,
                allow_planned=allow_planned[case_no],
                committed_days=unavailable_fallback, confirmed_dates=unavailable_fallback,
                holiday_excluded=lambda order=order: bool(order.precision_restarted), financial_days=financial_days,
            )
            if shortening[case_no] is not None and not valid_service_shortening_charge_days(order.model_dump(), days):
                raise _SourceUnavailable("shortening_actual_service_dates_required")
        except _SourceUnavailable as error:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=(str(error),))
        except HolidayServiceAttributionError as error:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=(error.code,) + error.missing_mapping)
        except (ValueError, TypeError, KeyError, OverflowError):
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=("source_invalid",))
        else:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, days)
    return {case_no: result.get(aliases.get(case_no, case_no)) for case_no in cases}


def _load_no_generation_sources(
    connection: Any, orders: Mapping[str, _Order],
    shortening: Mapping[str, ServiceShorteningPricingBasis | None], failures: dict[str, str],
    allow_planned: Mapping[str, bool],
) -> dict[str, CurrentCaseFinancialDaysSource]:
    for case_no in orders:
        if case_no in failures:
            continue
        if shortening[case_no] is not None:
            failures[case_no] = "shortening_actual_service_dates_required"
        elif not allow_planned[case_no]:
            failures[case_no] = "formal_effective_days_required"
    cases = tuple(case_no for case_no in orders if case_no not in failures)
    committed: dict[str, tuple[ClientChargeDay, ...]] = dict.fromkeys(cases, ())
    confirmed: dict[str, tuple[date, ...]] = dict.fromkeys(cases, ())
    if cases:
        requested = " UNION ALL ".join(
            "SELECT CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS case_no" for _ in cases
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT requested.case_no,COUNT(header.id) AS header_count "
                f"FROM ({requested}) requested LEFT JOIN LATERAL (SELECT commitment.id "
                "FROM precontract_service_commitments commitment FORCE INDEX (idx_precontract_commitment_case) "
                f"WHERE commitment.case_no=requested.case_no LIMIT {MAX_CASE_HISTORY + 1}) header ON TRUE "
                "GROUP BY requested.case_no", cases,
            )
            headers: FinancialDateRows = cursor.fetchall()
            for row in headers:
                try:
                    header = _CommitmentCount.model_validate(row)
                except ValueError:
                    failures[row["case_no"]] = "source_invalid"
                else:
                    if header.header_count > MAX_CASE_HISTORY:
                        failures[header.case_no] = "commitment_history_limit"
        bounded = tuple(case_no for case_no in cases if case_no not in failures)
        if bounded:
            requested = " UNION ALL ".join(
                "SELECT CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS case_no" for _ in bounded
            )
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT requested.case_no,selected.id AS ordinal,selected.service_date "
                    f"FROM ({requested}) requested LEFT JOIN LATERAL (SELECT STRAIGHT_JOIN day.id,day.service_date "
                    "FROM (SELECT STRAIGHT_JOIN commitment.id FROM precontract_service_commitments commitment "
                    "FORCE INDEX (idx_precontract_commitment_case) "
                    "LEFT JOIN precontract_service_commitment_events terminal FORCE INDEX (uq_precontract_commitment_terminal) "
                    "ON terminal.commitment_id=commitment.id "
                    "WHERE commitment.case_no=requested.case_no AND terminal.id IS NULL "
                    f"LIMIT {MAX_CASE_HISTORY + 1}) header "
                    "JOIN precontract_service_commitment_days day FORCE INDEX (uq_precontract_commitment_segment_date) "
                    "ON day.commitment_id=header.id "
                    f"LIMIT {MAX_CASE_HISTORY + 1}) selected ON TRUE", bounded,
                )
                committed_rows: FinancialDateRows = cursor.fetchall()
            grouped: dict[str, list[_FallbackDay]] = {case_no: [] for case_no in bounded}
            for row in committed_rows:
                if row["ordinal"] is None:
                    continue
                try:
                    day = _FallbackDay.model_validate(row)
                except ValueError:
                    failures[row["case_no"]] = "source_invalid"
                else:
                    grouped[day.case_no].append(day)
            for case_no, days in grouped.items():
                if len(days) > MAX_CASE_HISTORY:
                    failures[case_no] = "commitment_day_limit"
                else:
                    committed[case_no] = tuple(ClientChargeDay(day.service_date, False)
                        for day in sorted(days, key=lambda day: (day.service_date, day.ordinal)))
        needs_confirmation = tuple(case_no for case_no in cases if case_no not in failures and not committed[case_no])
        if needs_confirmation:
            requested = " UNION ALL ".join(
                "SELECT CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS case_no" for _ in needs_confirmation
            )
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT requested.case_no,day.ordinal,day.service_date "
                    f"FROM ({requested}) requested "
                    "LEFT JOIN confirmed_service_date_versions confirmation FORCE INDEX (uq_confirmed_service_date_current) "
                    "ON confirmation.case_no=requested.case_no AND confirmation.is_current=1 "
                    "LEFT JOIN LATERAL (SELECT confirmed_day.ordinal,confirmed_day.service_date FROM confirmed_service_date_days confirmed_day "
                    "FORCE INDEX (PRIMARY) WHERE confirmed_day.confirmed_version_id=confirmation.id "
                    f"LIMIT {MAX_CASE_HISTORY + 1}) day ON TRUE", needs_confirmation,
                )
                confirmed_rows: FinancialDateRows = cursor.fetchall()
            grouped = {case_no: [] for case_no in needs_confirmation}
            for row in confirmed_rows:
                if row["ordinal"] is None:
                    continue
                try:
                    day = _FallbackDay.model_validate(row)
                except ValueError:
                    failures[row["case_no"]] = "source_invalid"
                else:
                    grouped[day.case_no].append(day)
            for case_no, days in grouped.items():
                if len(days) > MAX_CASE_HISTORY:
                    failures[case_no] = "confirmation_day_limit"
                else:
                    confirmed[case_no] = tuple(day.service_date for day in sorted(days, key=lambda day: day.ordinal))
    result: dict[str, CurrentCaseFinancialDaysSource] = {}
    for case_no, order in orders.items():
        if case_no in failures:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=(failures[case_no],))
            continue
        if not committed[case_no] and not confirmed[case_no] and order.service_days is not None and order.service_days > MAX_CASE_HISTORY:
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=("planned_day_limit",))
            continue

        def unavailable_financial_days() -> NoReturn:
            raise _SourceUnavailable("formal_generation_required")

        try:
            days = resolve_client_pricing_charge_days(
                order.model_dump(), None, (), allow_planned=True,
                committed_days=lambda case_no=case_no: committed[case_no],
                confirmed_dates=lambda case_no=case_no: confirmed[case_no],
                holiday_excluded=lambda: False, financial_days=unavailable_financial_days,
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            result[case_no] = CurrentCaseFinancialDaysSource(case_no, missing=("source_invalid",))
        else:
            result[case_no] = (CurrentCaseFinancialDaysSource(case_no, days) if days else
                CurrentCaseFinancialDaysSource(case_no, missing=("formal_effective_days_required",)))
    return result


def _load_shortening_sources(connection: Any, cases: tuple[str, ...], orders: Mapping[str, _Order]) -> tuple[dict[str, ServiceShorteningPricingBasis | None], dict[str, str]]:
    requested = " UNION ALL ".join(
        "SELECT CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS case_no" for _ in cases
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT requested.case_no,receipt.id,receipt.lifecycle_status,receipt.scheduling_version,receipt.order_version,"
            "CAST(JSON_UNQUOTE(JSON_EXTRACT(event.before_terms,'$.service_days')) AS UNSIGNED) AS before_days,"
            "CAST(JSON_UNQUOTE(JSON_EXTRACT(event.after_terms,'$.service_days')) AS UNSIGNED) AS after_days "
            f"FROM ({requested}) requested LEFT JOIN LATERAL (SELECT r.id,r.case_no,r.lifecycle_status,"
            "r.scheduling_version,r.order_version,r.order_terms_event_id FROM order_terms_apply_receipts r "
            f"FORCE INDEX (fk_order_terms_receipt_order) WHERE r.case_no=requested.case_no LIMIT {MAX_CASE_HISTORY + 1}"
            ") receipt ON TRUE LEFT JOIN order_terms_change_events event "
            "ON event.id=receipt.order_terms_event_id AND event.case_no=receipt.case_no", cases,
        )
        rows: FinancialDateRows = cursor.fetchall()
    grouped: dict[str, list[Mapping[str, Any]]] = {case_no: [] for case_no in cases}
    for row in rows:
        if row["id"] is not None:
            grouped[row["case_no"]].append(row)
    result: dict[str, ServiceShorteningPricingBasis | None] = {}
    failures: dict[str, str] = {}
    for case_no, history in grouped.items():
        if len(history) > MAX_CASE_HISTORY:
            failures[case_no] = "terms_history_limit"
            continue
        changed = [row for row in history if row["before_days"] is not None and row["after_days"] is not None
                   and row["before_days"] != row["after_days"]]
        receipt = max(changed, key=lambda row: row["order_version"], default=None)
        result[case_no] = resolve_service_shortening_pricing_basis(orders[case_no].model_dump(), receipt)
    return result, failures


def _load_generation_closure(connection: Any, orders: Mapping[str, _Order]) -> tuple[dict[int, _Generation], dict[str, str]]:
    generations: dict[int, _Generation] = {}
    failures: dict[str, str] = {}
    pending = {case_no: {order.generation_id} for case_no, order in orders.items()
               if order.generation_id is not None}
    seen: dict[str, set[int]] = {case_no: set() for case_no in orders}
    for _ in range(MAX_GENERATIONS_PER_CASE):
        wave = tuple((case_no, min(ids)) for case_no, ids in pending.items() if ids and case_no not in failures)
        if not wave:
            break
        requested = " UNION ALL ".join(
            "SELECT CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS case_no,%s AS generation_id,%s AS financial_required" for _ in wave
        )
        params = tuple(value for case_no, gid in wave for value in (case_no, gid, int(not orders[case_no].precision_restarted)))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT requested.case_no,requested.generation_id,g.id AS bound_generation_id,s.id,s.assignment_id,"
                "s.staff_id,s.work_date,s.is_work_day,s.effective_marker,s.service_hours_override,"
                "(s.case_no=requested.case_no) AS schedule_case_matches,schedule_owner.id AS verified_assignment_id "
                f"FROM ({requested}) requested LEFT JOIN scheduling_generations g "
                "ON g.id=requested.generation_id AND g.case_no=requested.case_no "
                "LEFT JOIN LATERAL (SELECT schedule.id,schedule.case_no,schedule.assignment_id,schedule.staff_id,schedule.work_date,"
                "schedule.is_work_day,schedule.effective_marker,schedule.service_hours_override "
                "FROM staff_schedule schedule FORCE INDEX (uq_staff_schedule_effective_generation_day) "
                "WHERE schedule.generation_id=g.id AND (requested.financial_required=1 OR schedule.effective_marker=1) "
                f"LIMIT {MAX_SCHEDULE_ROWS_PER_GENERATION + 1}) s ON TRUE "
                "LEFT JOIN case_staff_assignments schedule_owner FORCE INDEX (PRIMARY) "
                "ON schedule_owner.id=s.assignment_id AND schedule_owner.generation_id=g.id "
                "AND schedule_owner.case_no=requested.case_no AND schedule_owner.staff_id=s.staff_id", params,
            )
            schedule_rows: FinancialDateRows = cursor.fetchall()
            cursor.execute(
                "SELECT requested.case_no,requested.generation_id,a.id,a.staff_id,a.status,"
                "(a.case_no=requested.case_no) AS assignment_case_matches "
                f"FROM ({requested}) requested JOIN scheduling_generations g "
                "ON g.id=requested.generation_id AND g.case_no=requested.case_no AND requested.financial_required=1 "
                "LEFT JOIN LATERAL (SELECT assignment.id,assignment.staff_id,assignment.status,assignment.case_no "
                "FROM case_staff_assignments assignment FORCE INDEX (uq_case_assignment_generation_sequence) "
                f"WHERE assignment.generation_id=g.id LIMIT {MAX_ASSIGNMENTS_PER_GENERATION + 1}) a ON TRUE", params,
            )
            assignment_rows: FinancialDateRows = cursor.fetchall()
            cursor.execute(
                "SELECT requested.case_no,requested.generation_id,a.id AS current_assignment_id,"
                "lineage.id AS lineage_id,lineage.lineage_ordinal,lineage.new_assignment_id,"
                "old.id AS source_assignment_id,old.generation_id AS source_generation_id,"
                "command.id AS command_id,command.command_family "
                f"FROM ({requested}) requested JOIN scheduling_generations g "
                "ON g.id=requested.generation_id AND g.case_no=requested.case_no AND requested.financial_required=1 "
                "JOIN LATERAL (SELECT assignment.id,assignment.staff_id FROM case_staff_assignments assignment "
                "FORCE INDEX (uq_case_assignment_generation_sequence) "
                f"WHERE assignment.generation_id=g.id LIMIT {MAX_ASSIGNMENTS_PER_GENERATION + 1}) a ON TRUE "
                "LEFT JOIN LATERAL (SELECT l.id,l.lineage_ordinal,l.new_assignment_id,l.old_assignment_identity,"
                "l.rebuild_event_id FROM scheduling_rebuild_lineage l FORCE INDEX (fk_scheduling_rebuild_lineage_assignment) "
                f"WHERE l.new_assignment_id=a.id LIMIT {MAX_LINEAGE_ROWS_PER_ASSIGNMENT + 1}) lineage ON TRUE "
                "LEFT JOIN case_staff_assignments old FORCE INDEX (PRIMARY) "
                "ON old.id=CAST(SUBSTRING(lineage.old_assignment_identity,12) AS UNSIGNED) "
                "AND lineage.old_assignment_identity=CONCAT('assignment:',old.id) "
                "AND old.case_no=requested.case_no AND old.staff_id=a.staff_id "
                "LEFT JOIN LATERAL (SELECT c.id,c.command_family FROM scheduling_command_receipts c "
                "FORCE INDEX (fk_scheduling_receipt_rebuild) "
                f"WHERE c.rebuild_event_id=lineage.rebuild_event_id LIMIT {MAX_COMMAND_RECEIPTS_PER_REBUILD + 1}"
                ") command ON TRUE", params,
            )
            lineage_rows: FinancialDateRows = cursor.fetchall()
        for case_no, generation_id in wave:
            pending[case_no].discard(generation_id)
            seen[case_no].add(generation_id)
            item = _Generation(case_no, generation_id)
            schedules = [row for row in schedule_rows if row["generation_id"] == generation_id]
            assignments = [row for row in assignment_rows if row["generation_id"] == generation_id and row["id"] is not None]
            lineage = [row for row in lineage_rows if row["generation_id"] == generation_id]
            if not schedules or schedules[0]["bound_generation_id"] is None:
                failures[case_no] = "generation_case_binding"
                continue
            if len([row for row in schedules if row["id"] is not None]) > MAX_SCHEDULE_ROWS_PER_GENERATION:
                failures[case_no] = "schedule_history_limit"
                continue
            if any(row["id"] is not None and (row["schedule_case_matches"] != 1
                   or row["verified_assignment_id"] is None) for row in schedules):
                failures[case_no] = "source_invalid"
                continue
            if len(assignments) > MAX_ASSIGNMENTS_PER_GENERATION:
                failures[case_no] = "assignment_history_limit"
                continue
            if any(row["assignment_case_matches"] != 1 for row in assignments):
                failures[case_no] = "source_invalid"
                continue
            by_assignment: dict[int, set[int]] = {}
            by_lineage: dict[int, set[int]] = {}
            for row in lineage:
                if row["lineage_id"] is not None:
                    by_assignment.setdefault(row["current_assignment_id"], set()).add(row["lineage_id"])
                    if row["command_id"] is not None:
                        by_lineage.setdefault(row["lineage_id"], set()).add(row["command_id"])
            if any(len(ids) > MAX_LINEAGE_ROWS_PER_ASSIGNMENT for ids in by_assignment.values()):
                failures[case_no] = "lineage_history_limit"
                continue
            if any(len(ids) > MAX_COMMAND_RECEIPTS_PER_REBUILD for ids in by_lineage.values()):
                failures[case_no] = "command_history_limit"
                continue
            try:
                item.schedules = tuple(sorted((_Schedule.model_validate(row).model_dump() for row in schedules
                    if row["id"] is not None), key=lambda row: (row["work_date"], row["id"])))
                item.assignments = tuple(sorted((_Assignment.model_validate(row).model_dump() for row in assignments),
                                                key=lambda row: row["id"]))
            except ValueError:
                failures[case_no] = "source_invalid"
                continue
            selected = tuple(sorted((row for row in lineage if row["source_assignment_id"] is not None
                and row["command_family"] in ("orders_actual_start_rebuild", "orders_cancellation")),
                key=lambda row: (row["new_assignment_id"], row["lineage_ordinal"])))
            if any(row["source_generation_id"] is None for row in selected):
                failures[case_no] = "source_invalid"
                continue
            item.actual_start = tuple(row for row in selected if row["command_family"] == "orders_actual_start_rebuild")
            item.cancellation = tuple(row for row in selected if row["command_family"] == "orders_cancellation")
            generations[generation_id] = item
            parents = {int(row["source_generation_id"]) for row in selected}
            if len(seen[case_no] | pending[case_no] | parents) > MAX_GENERATIONS_PER_CASE:
                failures[case_no] = "generation_history_limit"
                continue
            pending[case_no].update(parents - seen[case_no])
    for case_no, ids in pending.items():
        if ids and case_no not in failures:
            failures[case_no] = "generation_history_limit"
    return generations, failures


def _load_enabled_holidays(connection: Any, service_dates: tuple[date, ...]) -> frozenset[date]:
    dates = tuple(sorted(set(service_dates)))
    enabled: set[date] = set()
    for offset in range(0, len(dates), MAX_SCHEDULE_ROWS_PER_GENERATION):
        part = dates[offset:offset + MAX_SCHEDULE_ROWS_PER_GENERATION]
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT holiday_date,holiday_name,is_double_pay_default FROM holidays "
                f"WHERE holiday_date IN ({','.join('%s' for _ in part)})", part,
            )
            rows: FinancialDateRows = cursor.fetchall()
            facts = tuple(parse_holiday_fact(row) for row in rows)
        enabled.update(item.holiday_date for item in facts if item.is_double_pay_default)
    return frozenset(enabled)
