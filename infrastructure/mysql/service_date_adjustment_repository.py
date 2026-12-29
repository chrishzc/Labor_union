"""Persist Scheduling date adjustments without replacing assignment or financial facts."""

import json
from dataclasses import asdict
from subsystems.scheduling.holiday_maintenance import HolidayCaseRepricingResult
from dataclasses import dataclass, field
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict
from pymysql.cursors import DictCursor
from datetime import UTC, date
from decimal import Decimal

from pymysql.err import IntegrityError

from domains.orders.service_day_quota import ServiceDayQuota, assign_service_day_quotas
from domains.scheduling.assignment_plan import shift_occupancy_conflict
from domains.scheduling.service_date_adjustment import ServiceDateAdjustment, ServiceDay
from infrastructure.mysql.matching_schedule_confirmation_repository import MySqlMatchingScheduleConfirmationRepository
from infrastructure.mysql.order_terms_read_model import lock_staff_mutexes, select_scheduling_aggregate
from infrastructure.mysql.scheduling_occupancy_facts import load_case_service_time, load_occupancy_snapshot
from subsystems.scheduling.service_date_adjustment import (
    ServiceDateAdjustmentFacts,
    ServiceDateAdjustmentHistoryEntry,
    ServiceDateAdjustmentPair,
    ServiceDateAdjustmentReceipt,
    service_day_payload,
)


class MySqlServiceDateAdjustmentRepository:
    def __init__(self, connection):
        self._connection = connection

    def load(self, case_no, *, lock=False):
        suffix = " FOR UPDATE" if lock else ""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,o.pricing_override_event_id,o.lifecycle_version,o.service_hours_per_day,COALESCE(a.aggregate_version,0) AS scheduling_version,"
                "a.effective_generation_id,o.service_days,o.start_date,o.actual_start_date,o.status "
                "FROM orders o LEFT JOIN scheduling_aggregates a ON a.case_no=o.case_no "
                "WHERE o.case_no=%s" + suffix, (case_no,),
            )
            order = cursor.fetchone()
            if order is None:
                raise ValueError("service_date_adjustment_case_not_found")
            cursor.execute(
                "SELECT id,version,scheduling_version FROM confirmed_service_date_versions WHERE case_no=%s AND is_current=1" + suffix,
                (case_no,),
            )
            confirmed_version = cursor.fetchone()
            generation_id = order["effective_generation_id"]
            staff_rows = _formal_staff(cursor, generation_id, suffix) if generation_id else ()
            formal = _formal_days(cursor, generation_id, suffix) if generation_id else ()
            if formal:
                receipts = _load_formal_receipts(cursor, case_no, confirmed_version, suffix)
                days = formal
                selectable, planned_owners = (), ()
            else:
                generation_id = None
                staff_rows = _planned_staff(cursor, case_no, suffix)
                days = _planned_days(cursor, confirmed_version["id"], staff_rows, suffix) if confirmed_version else ()
                receipts = _load_planned_receipts(cursor, case_no, confirmed_version, suffix)
                from infrastructure.mysql.service_date_confirmation_repository import MySqlServiceDateConfirmationRepository
                selectable = MySqlServiceDateConfirmationRepository._selectable_dates(order)
                planned_owners = tuple((day, owner) for day in selectable
                                       if (owner := _planned_owner(day, staff_rows)) is not None)
            from infrastructure.mysql.pricing_configuration_repository import (
                find_service_shortening_pricing_basis, load_case_ordered_service_plans,
            )
            quotas = tuple(plan.quota for plan in load_case_ordered_service_plans(cursor, order, lock=lock))
            shortened = bool(quotas and generation_id is not None and
                             find_service_shortening_pricing_basis(cursor, order, lock=lock) is not None)
            slices = None
            if generation_id is not None and quotas:
                from infrastructure.mysql.terms_financial_slices import load_current_financial_slices
                slices = load_current_financial_slices(cursor, case_no, int(generation_id), lock=lock)
            if slices is not None:
                from infrastructure.mysql.financial_slice_date_replay import (
                    slice_quota_maps, subsequent_adjustment_receipts,
                )
                cursor.execute("SELECT resulting_aggregate_version FROM scheduling_generations WHERE id=%s AND case_no=%s" + suffix,
                               (generation_id, case_no))
                version = int(cursor.fetchone()["resulting_aggregate_version"])
                receipts = subsequent_adjustment_receipts(cursor, case_no, generation_id, version, suffix=suffix)
                nominal_hours, plan_indices = slice_quota_maps(slices, quotas, confirmed_shortening=shortened)
            else:
                nominal_hours, plan_indices = _adjustment_quota_maps(days, receipts, quotas, confirmed_shortening=shortened)
            pairs = _active_pairs(receipts, days)
            first_schedule_days = (
                _original_schedule(days, receipts, int(confirmed_version["version"]), int(confirmed_version["scheduling_version"]))
                if generation_id is None and confirmed_version and any(day.hours_override is not None for day in days)
                else ()
            )
        return ServiceDateAdjustmentFacts(
            case_no, int(order["lifecycle_version"] or 0), int(order["scheduling_version"]),
            int(confirmed_version["version"]) if confirmed_version else None,
            int(generation_id) if generation_id else None, Decimal(str(order["service_hours_per_day"] or 0)),
            days, tuple(dict.fromkeys((int(row["staff_id"]), str(row["name"])) for row in staff_rows)), pairs,
            int(order["service_days"]), selectable, planned_owners,
            first_schedule_days,
            (HolidayCaseRepricingResult(**{**latest_result, "missing_mapping": tuple(latest_result.get("missing_mapping", ()))}) if receipts and
                (latest_result := _parse_snapshot(receipts[-1]["result_snapshot"]).get("case_result")) else None),
            actual_start_date=order["actual_start_date"],
            order_status=order["status"],
            service_day_quotas=quotas,
            nominal_hours_by_date=nominal_hours,
            plan_indices_by_date=plan_indices,
            confirmed_shortening=shortened,
        )

    def history(self, case_no: str) -> tuple[ServiceDateAdjustmentHistoryEntry, ...]:
        """Read the receipt trail independently of the active generation and active pairs."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT r.id,r.actor_id,r.created_at_utc,r.reverse_receipt_id,r.result_snapshot "
                "FROM orders o LEFT JOIN service_date_adjustment_receipts r ON r.case_no=o.case_no "
                "WHERE o.case_no=%s ORDER BY r.created_at_utc DESC,r.id DESC", (case_no,),
            )
            rows = cursor.fetchall()
        if not rows:
            raise ValueError("service_date_adjustment_case_not_found")
        return tuple(_history_entry(row) for row in rows if row["id"] is not None)

    def lock_case_and_staff(self, case_no, staff_ids):
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
            if cursor.fetchone() is None:
                raise ValueError("service_date_adjustment_case_not_found")
            aggregate = select_scheduling_aggregate(cursor, case_no, lock=True)
            generation_id = aggregate["effective_generation_id"]
            rows = (_formal_staff(cursor, generation_id, "")
                    if generation_id and _formal_days(cursor, generation_id, "")
                    else _planned_staff(cursor, case_no, ""))
            fresh_staff_ids = {int(row["staff_id"]) for row in rows}
            if not fresh_staff_ids.issubset(staff_ids):
                raise ValueError("scheduling_lock_set_stale")
            lock_staff_mutexes(cursor, staff_ids)

    def replay(self, key, fingerprint, *, lock=False):
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT id,command_fingerprint,result_snapshot FROM service_date_adjustment_receipts "
                "WHERE idempotency_key=%s" + (" FOR UPDATE" if lock else ""), (key,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        if row["command_fingerprint"] != fingerprint:
            raise ValueError("service_date_adjustment_idempotency_conflict")
        snapshot = _parse_snapshot(row["result_snapshot"])
        return ServiceDateAdjustmentReceipt(int(row["id"]), snapshot["scheduling_version"], snapshot["confirmed_version"],
            HolidayCaseRepricingResult(**{**snapshot["case_result"],
                "missing_mapping": tuple(snapshot["case_result"].get("missing_mapping", ()))}) if snapshot.get("case_result") else None)

    def validate_availability(self, facts, change, *, lock):
        with self._connection.cursor() as cursor:
            if facts.generation_id is not None and facts.service_day_quotas and len(change.removed) == 1:
                from infrastructure.mysql.terms_financial_slices import load_current_financial_slices
                slices = load_current_financial_slices(cursor, facts.case_no, facts.generation_id, lock=lock)
                if slices is not None and not any(
                        pair.change.inserted == change.removed and pair.change.removed == change.inserted
                        for pair in facts.pairs):
                    sources = {(part.source_assignment_identity, part.source_date) for part in slices
                               if part.effective_date == change.removed[0].service_date}
                    if len(sources) != 1:
                        raise ValueError("service_date_adjustment_financial_slice_lineage_invalid")
            _validate_formal_targets(
                cursor, facts.case_no, facts.generation_id, change.removed, change.inserted, lock=lock,
                nominal_hours_by_date=dict(facts.nominal_hours_by_date) if facts.service_day_quotas else None,
            )

    def save(self, preview, request, *, key, fingerprint, actor):
        facts, change = preview.facts, preview.change
        from infrastructure.mysql.holiday_repricing import MySqlHolidayRepricing
        repricing = MySqlHolidayRepricing(self._connection)
        frozen_total = repricing.prepare_case(facts.case_no) if facts.generation_id is not None else None
        with self._connection.cursor() as cursor:
            if facts.generation_id is None:
                # Before the first formal workday, this adjusts confirmed planning dates.
                # The first formal schedule publishes the Orders start and end projection.
                scheduling_version, confirmed_version = facts.scheduling_version, _write_confirmed(
                    cursor, preview, actor,
                )
                MySqlMatchingScheduleConfirmationRepository(self._connection).invalidate_current_snapshot(facts.case_no)
            else:
                _write_formal(cursor, facts.case_no, facts.generation_id, change, restore=request.reverse_receipt_id is not None)
                scheduling_version, confirmed_version = facts.scheduling_version + 1, facts.confirmed_version
                cursor.execute(
                    "UPDATE scheduling_aggregates SET aggregate_version=%s WHERE case_no=%s "
                    "AND aggregate_version=%s AND effective_generation_id=%s",
                    (scheduling_version, facts.case_no, facts.scheduling_version, facts.generation_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("service_date_adjustment_stale_version")
            snapshot = {
                "frozen_case_total_amount": frozen_total,
                "removed": [service_day_payload(day) for day in change.removed],
                "inserted": [service_day_payload(day) for day in change.inserted],
                "scheduling_version": scheduling_version,
                "confirmed_version": confirmed_version,
            }
            try:
                cursor.execute(
                    "INSERT INTO service_date_adjustment_receipts (case_no,idempotency_key,command_fingerprint,"
                    "actor_id,reverse_receipt_id,result_snapshot) VALUES (%s,%s,%s,%s,%s,%s)",
                    (facts.case_no, key, fingerprint, actor, request.reverse_receipt_id, json.dumps(snapshot)),
                )
            except IntegrityError as error:
                if error.args[0] == 1062:
                    raise ValueError("service_date_adjustment_idempotency_conflict") from error
                raise
            receipt_id = int(cursor.lastrowid)
            if facts.generation_id is not None:
                from infrastructure.mysql.order_lifecycle_impact_writer import persist_order_scheduled_date_projection

                try:
                    persist_order_scheduled_date_projection(
                        cursor, case_no=facts.case_no, previous_actual_start_date=facts.actual_start_date,
                        actual_start_date=min(day.service_date for day in change.days),
                        actual_end_date=max(day.service_date for day in change.days),
                        expected_order_version=facts.order_version, adjustment_receipt_id=receipt_id, actor=actor,
                    )
                except RuntimeError as error:
                    if str(error) == "order_version_conflict":
                        raise ValueError("service_date_adjustment_stale_version") from error
                    raise
            case_result = repricing.reprice_case(
                facts.case_no, key, actor, preserve_payment_due_dates=True,
            ) if facts.generation_id is not None else None
            snapshot["case_result"] = asdict(case_result) if case_result is not None else None
            cursor.execute("UPDATE service_date_adjustment_receipts SET result_snapshot=%s WHERE id=%s",
                (json.dumps(snapshot), receipt_id))
            return ServiceDateAdjustmentReceipt(receipt_id, scheduling_version, confirmed_version, case_result)



def _adjustment_nominal_hours(days, receipts, quotas: tuple[ServiceDayQuota, ...],
                              *, confirmed_shortening: bool = False):
    return _adjustment_quota_maps(days, receipts, quotas, confirmed_shortening=confirmed_shortening)[0]


def _adjustment_quota_maps(days, receipts, quotas: tuple[ServiceDayQuota, ...],
                           *, confirmed_shortening: bool = False):
    """Allocate quotas to the original dates, not their edited calendar positions.

    Adjustment receipts explicitly record overrides, so walking the retained
    receipt chain back restores the nominal dates even after a split/merge.
    An override always supersedes the nominal duration on the displayed date.
    """
    if not quotas or not days:
        return (), ()
    original = {day.service_date: day for day in days}
    for receipt in reversed(receipts):
        snapshot = _parse_snapshot(receipt["result_snapshot"])
        for day in _snapshot_days(snapshot["inserted"]):
            present = original.pop(day.service_date, None)
            if present is None or present.hours_override != day.hours_override:
                raise ValueError("service_date_adjustment_stale_pair")
        for day in _snapshot_days(snapshot["removed"]):
            if day.service_date in original:
                raise ValueError("service_date_adjustment_ownership_conflict")
            original[day.service_date] = day
    allocation = assign_service_day_quotas(
        quotas, tuple(sorted(original)),
        confirmed_shortening=confirmed_shortening,
    )
    nominal = {row.occurred_on: row.nominal_hours for row in allocation}
    plan_indices = {row.occurred_on: (row.quota_index,) for row in allocation}
    operations: dict[int, dict[date, tuple[int, ...]]] = {}
    # A legacy one-to-one move with no override retains its original duration.
    # Merge/split targets have explicit 4/8 overrides; a reverse restores the
    # source nominal day instead of ranking the new day into another plan.
    for receipt in receipts:
        snapshot = _parse_snapshot(receipt["result_snapshot"])
        removed, inserted = _snapshot_days(snapshot["removed"]), _snapshot_days(snapshot["inserted"])
        if len(removed) == len(inserted) == 1 and removed[0].hours_override is None and inserted[0].hours_override is None:
            source_hours = nominal.get(removed[0].service_date)
            existing_hours = nominal.get(inserted[0].service_date)
            if source_hours is None or existing_hours not in (None, source_hours):
                raise ValueError("service_date_adjustment_hours_conflict")
            nominal[inserted[0].service_date] = source_hours

        # Old cross-plan merges can have multiple source indices. Keep those
        # for readback and exact restoration; do not invent new attribution.
        try:
            source = {day.service_date: plan_indices.pop(day.service_date) for day in removed}
        except KeyError as error:
            raise ValueError("service_date_adjustment_stale_pair") from error
        reverse_id = receipt.get("reverse_receipt_id")
        if reverse_id is not None:
            targets = operations.get(int(reverse_id))
            if targets is None or targets.keys() != {day.service_date for day in inserted}:
                raise ValueError("service_date_adjustment_stale_pair")
        else:
            indices = tuple(sorted({index for values in source.values() for index in values}))
            targets = {day.service_date: indices for day in inserted}
        if plan_indices.keys() & targets.keys():
            raise ValueError("service_date_adjustment_ownership_conflict")
        plan_indices.update(targets)
        operations[int(receipt["id"])] = source
    return tuple(sorted(nominal.items())), tuple(sorted(plan_indices.items()))


def _formal_days(cursor, generation_id, suffix):
    cursor.execute(
        "SELECT work_date AS service_date,staff_id,service_hours_override FROM staff_schedule "
        "WHERE generation_id=%s AND is_work_day=1 AND effective_marker=1 ORDER BY work_date" + suffix,
        (generation_id,),
    )
    return tuple(_service_day(row) for row in cursor.fetchall())


def load_payroll_service_dates(cursor, generation_id, assignments, service_days, *, lock,
                               include_service_hours: bool = False):
    """Keep date-only adjustments separate from the assignment's financial basis."""
    original = load_unadjusted_service_dates(
        cursor, generation_id, tuple(int(row["id"]) for row in assignments), service_days, lock=lock,
    )
    if original:
        return _cancellation_floor_identities(cursor, generation_id, service_days, original, lock=lock)
    # Financial corrections own a new basis. Do not freeze it across non-neutral rebuilds.
    cursor.execute(
        "SELECT assignment_id,work_date" + (",service_hours_override" if include_service_hours else "")
        + " FROM staff_schedule WHERE generation_id=%s AND effective_marker=1 AND is_work_day=1 "
        "ORDER BY assignment_id,work_date" + (" FOR UPDATE" if lock else ""), (generation_id,),
    )
    rows = tuple(cursor.fetchall())
    return _cancellation_floor_identities(cursor, generation_id, service_days, rows, lock=lock)



class HolidayPricedServiceDate(TypedDict):
    assignment_id: int
    work_date: date
    financial_assignment_identity: NotRequired[str]
    service_hours_override: NotRequired[Literal[4, 8] | None]
    holiday_hours: Decimal
    holiday_hour_segments: tuple[tuple[Decimal, Decimal], ...]


class HolidayServiceAttributionError(ValueError):
    code = "holiday_service_attribution_ambiguous"

    def __init__(self, *missing_mapping: str) -> None:
        super().__init__(self.code)
        self.missing_mapping = tuple(missing_mapping)


@dataclass(frozen=True, slots=True)
class _FinancialHourToken:
    financial_row: int
    offset: Decimal
    hours: Decimal


@dataclass(frozen=True, slots=True)
class _AttributedServiceDay:
    day: ServiceDay
    tokens: tuple[_FinancialHourToken, ...]


def load_holiday_priced_service_dates(
    cursor: DictCursor, generation_id: int, assignments: Sequence[Mapping[str, int]],
    service_days: int, hours_per_day: Decimal, *, lock: bool, include_service_hours: bool = False,
    service_day_quotas: tuple[ServiceDayQuota, ...] = (),
    confirmed_plan_shortening: bool = False,
) -> tuple[HolidayPricedServiceDate, ...]:
    """Replay explicit date receipts without transferring financial ownership."""
    financial = load_payroll_service_dates(
        cursor, generation_id, assignments, service_days, lock=lock,
        include_service_hours=include_service_hours or bool(service_day_quotas),
    )
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT assignment_id,staff_id,work_date,service_hours_override FROM staff_schedule "
        "WHERE generation_id=%s AND effective_marker=1 AND is_work_day=1 "
        "ORDER BY work_date,id" + suffix, (generation_id,),
    )
    effective = tuple(cursor.fetchall())
    if not effective:
        return tuple(dict(row, holiday_hours=Decimal(0), holiday_hour_segments=()) for row in financial)
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    calendar = MySqlSchedulingHolidayQuery(cursor.connection).query(
        min(row["work_date"] for row in effective), max(row["work_date"] for row in effective), lock=lock,
    )
    enabled = frozenset(day.holiday_date for day in calendar.holidays if day.is_double_pay_default)
    if not any(row["work_date"] in enabled for row in effective):
        return tuple(dict(row, holiday_hours=Decimal(0), holiday_hour_segments=()) for row in financial)
    cursor.execute("SELECT case_no FROM case_staff_assignments WHERE generation_id=%s ORDER BY id LIMIT 1" + suffix,
                   (generation_id,))
    case = cursor.fetchone()
    if case is None:
        raise HolidayServiceAttributionError("generation_case_binding")
    cursor.execute("SELECT id,version,scheduling_version FROM confirmed_service_date_versions "
                   "WHERE case_no=%s AND is_current=1" + suffix, (case["case_no"],))
    confirmation = cursor.fetchone()
    receipts = _load_formal_receipts(cursor, case["case_no"], confirmation, suffix)
    return _holiday_priced_rows(financial, effective,
        {int(row["id"]): int(row["staff_id"]) for row in assignments}, receipts, hours_per_day, enabled,
        service_day_quotas=service_day_quotas, confirmed_plan_shortening=confirmed_plan_shortening)


def load_ordered_effective_service_hours(
    cursor, case_no: str, generation_id: int, service_days: int, hours_per_day: Decimal,
    service_day_quotas: tuple[ServiceDayQuota, ...], *, lock: bool,
    confirmed_plan_shortening: bool = False,
) -> dict[date, Decimal]:
    """Resolve effective occupancy from financial tokens of the same generation.

    All staff are read before assigning quotas. A date-only adjustment preserves
    its financial source's nominal duration, even if a move reverses date order.
    Existing 4/8 overrides remain separately marked on the occupancy rows.
    """
    from infrastructure.mysql.terms_financial_slices import load_current_financial_slices
    slices = load_current_financial_slices(cursor, case_no, generation_id, lock=lock)
    if slices is not None:
        totals = {}
        for part in slices:
            totals[part.effective_date] = totals.get(part.effective_date, Decimal(0)) + part.hours
        return totals
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,staff_id FROM case_staff_assignments WHERE case_no=%s AND generation_id=%s "
        "AND status IN ('planned','active','completed') ORDER BY id" + suffix,
        (case_no, generation_id),
    )
    assignments = tuple(cursor.fetchall())
    financial = load_payroll_service_dates(
        cursor, generation_id, assignments, service_days, lock=lock, include_service_hours=True,
    )
    cursor.execute(
        "SELECT assignment_id,staff_id,work_date,service_hours_override FROM staff_schedule "
        "WHERE case_no=%s AND generation_id=%s AND effective_marker=1 AND is_work_day=1 "
        "ORDER BY work_date,id" + suffix, (case_no, generation_id),
    )
    effective = tuple(cursor.fetchall())
    cursor.execute("SELECT id,version,scheduling_version FROM confirmed_service_date_versions "
                   "WHERE case_no=%s AND is_current=1" + suffix, (case_no,))
    confirmation = cursor.fetchone()
    receipts = _load_formal_receipts(cursor, case_no, confirmation, suffix)
    ledger = _attributed_service_days(
        financial, effective, {int(row["id"]): int(row["staff_id"]) for row in assignments},
        receipts, hours_per_day, service_day_quotas=service_day_quotas,
        confirmed_plan_shortening=confirmed_plan_shortening,
    )
    return {day: sum((token.hours for token in row.tokens), Decimal(0)) for day, row in ledger.items()}


def load_adjusted_financial_service_days(
    cursor, case_no: str, generation_id: int, effective: Sequence[Mapping[str, Any]],
    service_day_quotas: tuple[ServiceDayQuota, ...], *, lock: bool,
    confirmed_plan_shortening: bool = False,
    financial_service_days: int | None = None,
) -> tuple[dict, ...] | None:
    """Keep the original financial dates for a proven date-only adjustment.

    The same receipt/financial token owner used by occupancy and holiday
    repricing must verify current execution before consumers retain the
    original period, quantities and payment assignment. Ordinary explicit
    overrides without an adjustment receipt retain their current date basis.
    """
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute("SELECT id,version,scheduling_version FROM confirmed_service_date_versions "
                   "WHERE case_no=%s AND is_current=1" + suffix, (case_no,))
    receipts = _load_formal_receipts(cursor, case_no, cursor.fetchone(), suffix)
    if not receipts:
        return None
    cursor.execute("SELECT id,staff_id FROM case_staff_assignments WHERE case_no=%s AND generation_id=%s "
                   "AND status IN ('planned','active','completed') ORDER BY id" + suffix,
                   (case_no, generation_id))
    assignments = tuple(cursor.fetchall())
    staff = {int(row["id"]): int(row["staff_id"]) for row in assignments}
    financial = load_payroll_service_dates(
        cursor, generation_id, assignments,
        financial_service_days if financial_service_days is not None else sum(quota.service_days for quota in service_day_quotas),
        lock=lock, include_service_hours=True,
    )
    _attributed_service_days(
        financial, effective, staff, receipts, service_day_quotas[0].daily_hours,
        service_day_quotas=service_day_quotas, confirmed_plan_shortening=confirmed_plan_shortening,
    )
    return tuple({**row, "staff_id": staff[int(row["assignment_id"])],
                  "service_hours_override": row.get("service_hours_override")} for row in financial)


def _attribution_integer(value: object, field: str) -> int:
    if type(value) is not int:
        raise HolidayServiceAttributionError(field)
    return value


def _attribution_date(value: object) -> date:
    if not isinstance(value, date):
        raise HolidayServiceAttributionError("service_date")
    return value


def _attribution_override(value: object) -> Literal[4, 8] | None:
    if value is None:
        return None
    if type(value) is int and value == 4:
        return 4
    if type(value) is int and value == 8:
        return 8
    raise HolidayServiceAttributionError("service_hours_override")


def _receipt_attribution_days(value: object) -> tuple[ServiceDay, ...]:
    if not isinstance(value, list):
        raise HolidayServiceAttributionError("receipt_service_days")
    days = []
    for row in value:
        if not isinstance(row, dict) or not isinstance(row.get("service_date"), str):
            raise HolidayServiceAttributionError("receipt_service_day")
        try:
            occurred_on = date.fromisoformat(row["service_date"])
        except ValueError as error:
            raise HolidayServiceAttributionError("receipt_service_date") from error
        staff_id = _attribution_integer(row.get("staff_id"), "receipt_staff_binding")
        hours = _attribution_override(row.get("hours_override"))
        days.append(ServiceDay(occurred_on, staff_id, hours))
    return tuple(days)


def _coalesce_hour_tokens(tokens: tuple[_FinancialHourToken, ...]) -> tuple[_FinancialHourToken, ...]:
    """Compare a split and its exact reverse without losing source identity."""
    result: list[_FinancialHourToken] = []
    for token in tokens:
        if result and result[-1].financial_row == token.financial_row and result[-1].offset + result[-1].hours == token.offset:
            previous = result[-1]
            result[-1] = _FinancialHourToken(previous.financial_row, previous.offset, previous.hours + token.hours)
        else:
            result.append(token)
    return tuple(result)


def _attributed_service_days(
    financial: Sequence[Mapping[str, object]], effective: Sequence[Mapping[str, object]],
    assignment_staff: Mapping[int, int], receipts: Sequence[Mapping[str, object]],
    hours_per_day: Decimal,
    *, service_day_quotas: tuple[ServiceDayQuota, ...] = (),
    confirmed_plan_shortening: bool = False,
) -> dict[date, _AttributedServiceDay]:
    nominal = {
        row.occurred_on: row.nominal_hours for row in assign_service_day_quotas(
            service_day_quotas,
            tuple(sorted(_attribution_date(row.get("work_date")) for row in financial)),
            confirmed_shortening=confirmed_plan_shortening,
        )
    } if service_day_quotas else {}
    ledger: dict[date, _AttributedServiceDay] = {}
    for index, row in enumerate(financial):
        assignment_id = _attribution_integer(row.get("assignment_id"), "financial_assignment")
        occurred_on = _attribution_date(row.get("work_date"))
        if assignment_id not in assignment_staff or occurred_on in ledger:
            raise HolidayServiceAttributionError("unique_financial_date_and_staff")
        day = ServiceDay(occurred_on, assignment_staff[assignment_id],
                         _attribution_override(row.get("service_hours_override")))
        ledger[occurred_on] = _AttributedServiceDay(
            day, (_FinancialHourToken(index, Decimal(0), day.hours(nominal.get(occurred_on, hours_per_day))),),
        )
    operations: dict[int, tuple[_AttributedServiceDay, ...]] = {}
    for receipt in receipts:
        snapshot = receipt.get("result_snapshot")
        if isinstance(snapshot, (str, bytes)):
            snapshot = json.loads(snapshot)
        if not isinstance(snapshot, dict):
            raise HolidayServiceAttributionError("receipt_snapshot")
        removed = _receipt_attribution_days(snapshot.get("removed"))
        inserted = _receipt_attribution_days(snapshot.get("inserted"))
        sources = []
        for day in removed:
            source = ledger.get(day.service_date)
            if (source is None or source.day.staff_id != day.staff_id
                    or (source.day.hours_override != day.hours_override if service_day_quotas
                        else source.day.hours(hours_per_day) != day.hours(hours_per_day))):
                raise HolidayServiceAttributionError("receipt_source_financial_pair", day.service_date.isoformat())
            sources.append(source)
        tokens = tuple(token for source in sources for token in source.tokens)
        token_hours = sum((token.hours for token in tokens), Decimal(0))
        reverse_id = receipt.get("reverse_receipt_id")
        if not service_day_quotas and token_hours != sum((day.hours(hours_per_day) for day in inserted), Decimal(0)):
            raise HolidayServiceAttributionError("receipt_conserved_service_hours")
        if reverse_id is not None:
            restored = operations.get(_attribution_integer(reverse_id, "reverse_receipt_id"))
            if restored is None or {item.day for item in restored} != set(inserted):
                raise HolidayServiceAttributionError("exact_reverse_financial_pair")
            if service_day_quotas and _coalesce_hour_tokens(tokens) != _coalesce_hour_tokens(tuple(token for item in restored for token in item.tokens)):
                raise HolidayServiceAttributionError("exact_reverse_financial_pair")
            replacements = restored
        elif len(inserted) == 1:
            target = inserted[0]
            if service_day_quotas:
                # A date-only one-to-one move preserves the known source
                # hours. For an explicit 4/8-hour target compare its real
                # quantity; ambiguous legacy merge without an hours receipt
                # cannot invent a plan duration.
                if target.hours_override is not None:
                    expected_hours = Decimal(target.hours_override)
                elif len(sources) == 1 and sources[0].day.hours_override is None:
                    expected_hours = token_hours
                else:
                    raise HolidayServiceAttributionError("per_financial_source_to_target_hour_mapping")
                if token_hours != expected_hours:
                    raise HolidayServiceAttributionError("receipt_conserved_service_hours")
            replacements = (_AttributedServiceDay(target, tokens),)
        elif (service_day_quotas and len(tokens) == 1 and token_hours == 8
                and len(inserted) == 2 and all(day.hours_override == 4 for day in inserted)):
            token = tokens[0]
            replacements = tuple(_AttributedServiceDay(day, (
                _FinancialHourToken(token.financial_row, token.offset + Decimal(4 * index), Decimal(4)),
            )) for index, day in enumerate(inserted))
        else:
            raise HolidayServiceAttributionError("per_financial_source_to_target_hour_mapping")
        for day in removed:
            del ledger[day.service_date]
        for replacement in replacements:
            if replacement.day.service_date in ledger:
                raise HolidayServiceAttributionError("unique_effective_service_date")
            ledger[replacement.day.service_date] = replacement
        operations[_attribution_integer(receipt.get("id"), "receipt_id")] = tuple(sources)
    current = {}
    for row in effective:
        day = _attribution_date(row.get("work_date"))
        override = _attribution_override(row.get("service_hours_override"))
        if day in current:
            raise HolidayServiceAttributionError("unique_effective_date_and_hours")
        current[day] = ServiceDay(day, _attribution_integer(row.get("staff_id"), "effective_staff_binding"), override)
    if (set(current) != set(ledger) or any(
        current[day].staff_id != item.day.staff_id
        or (current[day].hours_override != item.day.hours_override if service_day_quotas
            else current[day].hours(hours_per_day) != item.day.hours(hours_per_day))
        for day, item in ledger.items()
    )):
        raise HolidayServiceAttributionError("effective_day_to_receipt_chain")
    return ledger


def _holiday_priced_rows(
    financial: Sequence[Mapping[str, object]], effective: Sequence[Mapping[str, object]],
    assignment_staff: Mapping[int, int], receipts: Sequence[Mapping[str, object]],
    hours_per_day: Decimal, enabled_dates: frozenset[date],
    *, service_day_quotas: tuple[ServiceDayQuota, ...] = (),
    confirmed_plan_shortening: bool = False,
) -> tuple[HolidayPricedServiceDate, ...]:
    ledger = _attributed_service_days(
        financial, effective, assignment_staff, receipts, hours_per_day,
        service_day_quotas=service_day_quotas, confirmed_plan_shortening=confirmed_plan_shortening,
    )
    segments: dict[int, list[tuple[Decimal, Decimal]]] = {index: [] for index in range(len(financial))}
    for day, item in ledger.items():
        if day in enabled_dates:
            for token in item.tokens:
                segments[token.financial_row].append((token.offset, token.hours))
    result = []
    for index, row in enumerate(financial):
        parts = tuple(segments[index])
        result_row: HolidayPricedServiceDate = {
            "assignment_id": _attribution_integer(row.get("assignment_id"), "financial_assignment"),
            "work_date": _attribution_date(row.get("work_date")),
            "holiday_hours": sum((hours for _, hours in parts), Decimal(0)),
            "holiday_hour_segments": parts,
        }
        if "service_hours_override" in row:
            result_row["service_hours_override"] = _attribution_override(row["service_hours_override"])
        identity = row.get("financial_assignment_identity")
        if isinstance(identity, str):
            result_row["financial_assignment_identity"] = identity
        result.append(result_row)
    return tuple(result)


def load_unadjusted_service_dates(cursor, generation_id, assignment_ids, service_days, *, lock):
    """Read normal-day history and its one-to-one path to current assignments."""
    suffix = " FOR UPDATE" if lock else ""

    def read_dates(generation: int) -> tuple[Mapping[str, Any], ...]:
        cursor.execute(
            "SELECT assignment_id,work_date FROM staff_schedule "
            "WHERE generation_id=%s AND is_work_day=1 AND service_hours_override IS NULL "
            "ORDER BY assignment_id,work_date" + suffix, (generation,),
        )
        return tuple(cursor.fetchall())

    def read_lineage(generation: int) -> tuple[Mapping[str, Any], ...]:
        cursor.execute(_SERVICE_DATE_LINEAGE_SELECT + _SERVICE_DATE_REBUILD_WHERE + suffix, (generation,))
        return tuple(cursor.fetchall())

    return _unadjusted_service_dates(generation_id, assignment_ids, service_days, read_dates, read_lineage)


_SERVICE_DATE_LINEAGE_SELECT = (
    "SELECT lineage.new_assignment_id,old.id AS source_assignment_id,old.generation_id AS source_generation_id "
    "FROM scheduling_rebuild_lineage lineage "
    "JOIN scheduling_command_receipts receipt ON receipt.rebuild_event_id=lineage.rebuild_event_id "
    "JOIN case_staff_assignments current_assignment ON current_assignment.id=lineage.new_assignment_id "
    "JOIN case_staff_assignments old ON lineage.old_assignment_identity=CONCAT('assignment:',old.id)"
)
_SERVICE_DATE_LINEAGE_WHERE = (
    " WHERE current_assignment.generation_id=%s AND old.case_no=current_assignment.case_no "
    "AND old.staff_id=current_assignment.staff_id"
)
_SERVICE_DATE_LINEAGE_ORDER = " ORDER BY lineage.new_assignment_id,lineage.lineage_ordinal"
_SERVICE_DATE_REBUILD_WHERE = (
    _SERVICE_DATE_LINEAGE_WHERE + " AND receipt.command_family='orders_actual_start_rebuild'" + _SERVICE_DATE_LINEAGE_ORDER
)


def _unadjusted_service_dates(
    generation_id: int, assignment_ids: tuple[int, ...], service_days: int,
    read_dates: Callable[[int], tuple[Mapping[str, Any], ...]],
    read_lineage: Callable[[int], tuple[Mapping[str, Any], ...]],
) -> tuple[Mapping[str, Any], ...]:
    current_generation = generation_id
    identities = {assignment_id: assignment_id for assignment_id in assignment_ids}
    visited = set()
    while current_generation not in visited:
        visited.add(current_generation)
        original = read_dates(current_generation)
        if len(original) == service_days:
            current_by_source = {source: current for current, source in identities.items()}
            if all(int(row["assignment_id"]) in current_by_source for row in original):
                return tuple({"assignment_id": current_by_source[int(row["assignment_id"])],
                              "financial_assignment_identity": f"assignment:{int(row['assignment_id'])}",
                              "work_date": row["work_date"]} for row in original)
        sources = read_lineage(current_generation)
        by_assignment = {int(row["new_assignment_id"]): int(row["source_assignment_id"]) for row in sources}
        source_generations = {int(row["source_generation_id"]) for row in sources}
        if (len(by_assignment) != len(sources) or len(set(by_assignment.values())) != len(sources)
                or len(source_generations) != 1
                or set(by_assignment) != set(identities.values())):
            break
        identities = {current: by_assignment[source] for current, source in identities.items()}
        current_generation = next(iter(source_generations))
    return ()


def _cancellation_floor_identities(cursor, generation_id, service_days, rows, *, lock):
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        _SERVICE_DATE_LINEAGE_SELECT + _SERVICE_DATE_LINEAGE_WHERE
        + " AND receipt.command_family='orders_cancellation'" + _SERVICE_DATE_LINEAGE_ORDER + suffix, (generation_id,),
    )
    lineage = tuple(cursor.fetchall())

    def read_parent(parent_generation: int) -> tuple[Mapping[str, Any], ...]:
        cursor.execute(
            "SELECT id,staff_id FROM case_staff_assignments WHERE generation_id=%s ORDER BY id" + suffix,
            (parent_generation,),
        )
        return load_payroll_service_dates(cursor, parent_generation, tuple(cursor.fetchall()), service_days, lock=lock)

    return _with_cancellation_floor_identities(generation_id, rows, lineage, read_parent)


def _with_cancellation_floor_identities(
    generation_id: int, rows: tuple[Mapping[str, Any], ...], lineage: tuple[Mapping[str, Any], ...],
    read_parent: Callable[[int], tuple[Mapping[str, Any], ...]],
) -> tuple[Mapping[str, Any], ...]:
    if not lineage:
        return rows
    parents = {int(row["new_assignment_id"]): int(row["source_assignment_id"]) for row in lineage}
    generations = {int(row["source_generation_id"]) for row in lineage}
    if len(parents) != len(lineage) or len(generations) != 1:
        raise ValueError("payroll_assignment_lineage_invalid")
    parent_generation = next(iter(generations))
    if parent_generation >= generation_id:
        raise ValueError("payroll_assignment_lineage_invalid")
    basis = read_parent(parent_generation)
    identities = {int(row["assignment_id"]): row.get("financial_assignment_identity", f"assignment:{row['assignment_id']}")
                  for row in basis}
    return tuple(dict(row, financial_assignment_identity=identities.get(
        parents.get(int(row["assignment_id"])),
        f"assignment:{parents[int(row['assignment_id'])]}" if int(row["assignment_id"]) in parents
        else row.get("financial_assignment_identity", f"assignment:{row['assignment_id']}"),
    )) for row in rows)


@dataclass(frozen=True, slots=True)
class BatchHolidayServiceDates:
    schedules: Mapping[int, Sequence[Mapping[str, Any]]]
    assignments: Mapping[int, Sequence[Mapping[str, Any]]]
    rebuild_lineage: Mapping[int, Sequence[Mapping[str, Any]]]
    cancellation_lineage: Mapping[int, Sequence[Mapping[str, Any]]]
    receipts: Mapping[str, Sequence[Mapping[str, Any]]]
    confirmations: Mapping[str, Sequence[Mapping[str, Any]]]
    barriers: Mapping[str, int]
    enabled_dates: frozenset[date]
    leave_barriers: Mapping[str, int] = field(default_factory=dict)

    def _active_receipts(self, case_no: str):
        versions = self.confirmations.get(case_no, ())
        current = next((row for row in versions if row["is_current"]), None)
        receipts = _current_formal_receipts(
            tuple(self.receipts.get(case_no, ())), current,
            {row["version"]: row["scheduling_version"] for row in versions}, self.barriers.get(case_no),
        )
        leave_version = self.leave_barriers.get(case_no)
        return (_after_restored_leave_barrier(receipts, leave_version)
                if leave_version is not None else receipts)

    def _payroll_dates(
        self, generation_id: int, assignments: Sequence[Mapping[str, Any]], service_days: int,
    ) -> tuple[Mapping[str, Any], ...]:
        def days(generation: int, *, original: bool) -> tuple[Mapping[str, Any], ...]:
            return tuple(sorted((
                row for row in self.schedules.get(generation, ())
                if row["is_work_day"] and (
                    row["service_hours_override"] is None if original else row["effective_marker"] == 1
                )
            ), key=lambda row: (row["assignment_id"], row["work_date"])))

        original = _unadjusted_service_dates(
            generation_id, tuple(int(row["id"]) for row in assignments), service_days,
            lambda generation: days(generation, original=True),
            lambda generation: tuple(self.rebuild_lineage.get(generation, ())),
        )
        return _with_cancellation_floor_identities(
            generation_id, original or days(generation_id, original=False),
            tuple(self.cancellation_lineage.get(generation_id, ())),
            lambda parent: self._payroll_dates(parent, self.assignments.get(parent, ()), service_days),
        )

    def adjusted_priced_days(
        self, generation_id: int, service_day_quotas: tuple[ServiceDayQuota, ...],
        effective_schedules: Sequence[Mapping[str, Any]], *,
        confirmed_plan_shortening: bool = False, include_holidays: bool = True,
        financial_service_days: int | None = None,
    ) -> tuple[HolidayPricedServiceDate, ...] | None:
        """Batch-equivalent proof of a neutral adjustment using financial tokens."""
        assignments = tuple(row for row in self.assignments.get(generation_id, ())
                            if row["status"] in {"planned", "active", "completed"})
        if not assignments:
            return None
        case_no = str(assignments[0]["case_no"])
        receipts = self._active_receipts(case_no)
        if not receipts:
            return None
        authorized_days = (financial_service_days if financial_service_days is not None
                           else sum(quota.service_days for quota in service_day_quotas))
        financial = self._payroll_dates(generation_id, assignments, authorized_days)
        if len(financial) != authorized_days:
            raise ValueError("pricing_service_plan_days_mismatch")
        return _holiday_priced_rows(
            financial, tuple(row for row in effective_schedules if row["is_work_day"]),
            {int(row["id"]): int(row["staff_id"]) for row in assignments},
            receipts, service_day_quotas[0].daily_hours, self.enabled_dates if include_holidays else frozenset(),
            service_day_quotas=service_day_quotas, confirmed_plan_shortening=confirmed_plan_shortening,
        )


    def priced_days(
        self, generation_id: int, service_days: int, hours_per_day: Decimal,
        effective_schedules: Sequence[Mapping[str, Any]],
        *, service_day_quotas: tuple[ServiceDayQuota, ...] = (),
        confirmed_plan_shortening: bool = False,
    ) -> tuple[HolidayPricedServiceDate, ...]:
        all_assignments = self.assignments.get(generation_id, ())
        assignments = tuple(row for row in all_assignments if row["status"] not in {"cancelled", "replaced"})
        financial = self._payroll_dates(generation_id, assignments, service_days)
        effective = tuple(row for row in effective_schedules if row["is_work_day"])
        if not any(row["work_date"] in self.enabled_dates for row in effective):
            return tuple(dict(row, holiday_hours=Decimal(0), holiday_hour_segments=()) for row in financial)
        if not all_assignments:
            raise HolidayServiceAttributionError("generation_case_binding")
        bound_case = str(all_assignments[0]["case_no"])
        receipts = self._active_receipts(bound_case)
        return _holiday_priced_rows(
            financial, effective, {int(row["id"]): int(row["staff_id"]) for row in assignments},
            receipts, hours_per_day, self.enabled_dates, service_day_quotas=service_day_quotas,
            confirmed_plan_shortening=confirmed_plan_shortening,
        )


def load_batch_holiday_service_dates(
    connection: Any, case_nos: tuple[str, ...], schedules: Mapping[int, Sequence[Mapping[str, Any]]],
    *, receipt_case_nos: tuple[str, ...] = (), include_holidays: bool = True,
) -> BatchHolidayServiceDates | None:
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery

    if not case_nos:
        return None
    marks = ",".join("%s" for _ in case_nos)
    assignments: dict[int, list[Mapping[str, Any]]] = {}
    rebuild: dict[int, list[Mapping[str, Any]]] = {}
    cancellation: dict[int, list[Mapping[str, Any]]] = {}
    receipts: dict[str, list[Mapping[str, Any]]] = {}
    versions: dict[str, list[Mapping[str, Any]]] = {}
    barriers: dict[str, int] = {}
    leave_barriers: dict[str, int] = {}
    dates = {row["work_date"] for rows in schedules.values() for row in rows
             if row["is_work_day"] and row["effective_marker"] == 1}
    enabled = frozenset()
    if dates and include_holidays:
        calendar = MySqlSchedulingHolidayQuery(connection).query(min(dates), max(dates), lock=False)
        enabled = frozenset(day.holiday_date for day in calendar.holidays if day.is_double_pay_default)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT id,case_no,generation_id,staff_id,status FROM case_staff_assignments "
            f"WHERE case_no IN ({marks}) AND generation_id IS NOT NULL ORDER BY id",
            case_nos,
        )
        for row in cursor.fetchall():
            assignments.setdefault(int(row["generation_id"]), []).append(row)
        cursor.execute(
            _SERVICE_DATE_LINEAGE_SELECT.replace(
                "SELECT ", "SELECT current_assignment.generation_id,receipt.command_family,", 1,
            )
            + f" WHERE current_assignment.case_no IN ({marks}) AND old.case_no=current_assignment.case_no "
            "AND old.staff_id=current_assignment.staff_id "
            "AND receipt.command_family IN ('orders_actual_start_rebuild','orders_cancellation')"
            + _SERVICE_DATE_LINEAGE_ORDER,
            case_nos,
        )
        for row in cursor.fetchall():
            grouped = rebuild if row["command_family"] == "orders_actual_start_rebuild" else cancellation
            grouped.setdefault(int(row["generation_id"]), []).append(row)
        receipt_cases = case_nos if not dates.isdisjoint(enabled) else receipt_case_nos
        if receipt_cases:
            receipt_marks = ",".join("%s" for _ in receipt_cases)
            cursor.execute(
                "SELECT case_no,id,reverse_receipt_id,result_snapshot,NULL AS version,NULL AS scheduling_version,"
                "0 AS is_current,'receipt' AS kind FROM service_date_adjustment_receipts "
                f"WHERE case_no IN ({receipt_marks}) "
                "UNION ALL SELECT case_no,id,NULL,NULL,version,scheduling_version,is_current,'version' "
                f"FROM confirmed_service_date_versions WHERE case_no IN ({receipt_marks}) "
                "UNION ALL SELECT receipt.case_no,NULL,NULL,NULL,NULL,MAX(receipt.resulting_scheduling_version),0,'barrier' "
                "FROM scheduling_command_receipts receipt JOIN order_actual_start_apply_receipts actual_receipt "
                "ON actual_receipt.scheduling_command_receipt_id=receipt.id AND actual_receipt.case_no=receipt.case_no "
                f"WHERE receipt.case_no IN ({receipt_marks}) AND receipt.command_family='orders_actual_start_rebuild' "
                "AND JSON_CONTAINS_PATH(actual_receipt.result_snapshot,'one','$.service_date_adjustment_reset')=1 "
                "GROUP BY receipt.case_no ORDER BY id",
                (*receipt_cases, *receipt_cases, *receipt_cases),
            )
            for row in cursor.fetchall():
                case_no = str(row["case_no"])
                if row["kind"] == "receipt":
                    receipts.setdefault(case_no, []).append(row)
                elif row["kind"] == "version":
                    versions.setdefault(case_no, []).append(row)
                else:
                    barriers[case_no] = int(row["scheduling_version"])
        leave_cases = tuple(case_no for case_no, rows in receipts.items()
                            if any(row["reverse_receipt_id"] is not None for row in rows))
        if leave_cases:
            leave_marks = ",".join("%s" for _ in leave_cases)
            cursor.execute(
                "SELECT receipt.case_no,MAX(receipt.resulting_scheduling_version) AS resulting_scheduling_version "
                + _RESTORED_LEAVE_BARRIER_SOURCE + f" AND receipt.case_no IN ({leave_marks}) "
                "GROUP BY receipt.case_no", leave_cases,
            )
            leave_barriers.update({str(row["case_no"]): int(row["resulting_scheduling_version"])
                                   for row in cursor.fetchall()})
    return BatchHolidayServiceDates(schedules, assignments, rebuild, cancellation, receipts,
                                    versions, barriers, enabled, leave_barriers)


def _validate_formal_targets(
    cursor: DictCursor, case_no: str, generation_id: int | None,
    removed: tuple[ServiceDay, ...], days: tuple[ServiceDay, ...], *, lock: bool,
    nominal_hours_by_date: Mapping[date, Decimal] | None = None,
) -> None:
    staff_ids = tuple(sorted({day.staff_id for day in days if day.staff_id is not None}))
    current, _ = load_occupancy_snapshot(cursor, staff_ids, case_no, lock=lock)
    terms = load_case_service_time(cursor, case_no, lock=lock)
    replaced = {(day.staff_id, day.service_date, day.hours_override) for day in removed}
    for day in days:
        for item in current:
            if item.staff_id != day.staff_id:
                continue
            if (item.source_confirmed and generation_id is not None and item.generation_id == generation_id
                    and item.source_case_no == case_no
                    and (item.staff_id, item.occupancy_date, item.service_hours_override) in replaced):
                continue
            target_terms = None if day.hours_override is not None else terms
            if target_terms is not None and nominal_hours_by_date is not None:
                target_terms = target_terms.for_daily_hours(nominal_hours_by_date[day.service_date])
            if shift_occupancy_conflict(day.service_date, target_terms, item):
                raise ValueError("service_date_adjustment_staff_availability_conflict")


def _formal_staff(cursor, generation_id, suffix):
    cursor.execute(
        "SELECT a.id AS assignment_id,a.staff_id,s.name FROM case_staff_assignments a JOIN staff s ON s.id=a.staff_id "
        "WHERE a.generation_id=%s AND a.status NOT IN ('cancelled','replaced') "
        "ORDER BY a.assignment_sequence,a.id" + suffix, (generation_id,),
    )
    return cursor.fetchall()


def _planned_staff(cursor, case_no, suffix):
    cursor.execute(
        "SELECT s.id AS staff_id,s.name,segment.assigned_start_date,segment.assigned_end_date "
        "FROM caregiver_matching_plan_segments segment JOIN caregiver_matching_plans p ON p.id=segment.plan_id "
        "JOIN staff s ON s.id=segment.staff_id WHERE p.case_no=%s AND p.is_active=1 "
        "ORDER BY segment.segment_order" + suffix, (case_no,),
    )
    rows = cursor.fetchall()
    if rows:
        return rows
    cursor.execute(
        "SELECT s.id AS staff_id,s.name,a.assigned_start_date,a.assigned_end_date "
        "FROM case_staff_assignments a JOIN staff s ON s.id=a.staff_id "
        "WHERE a.case_no=%s AND a.status NOT IN ('cancelled','replaced') ORDER BY a.id" + suffix, (case_no,),
    )
    return cursor.fetchall()


def _planned_days(cursor, confirmed_id, staff_rows, suffix):
    cursor.execute(
        "SELECT service_date,staff_id,service_hours_override FROM confirmed_service_date_days "
        "WHERE confirmed_version_id=%s ORDER BY ordinal" + suffix, (confirmed_id,),
    )
    result = []
    for row in cursor.fetchall():
        day = _service_day(row)
        if day.staff_id is None:
            day = ServiceDay(day.service_date, _planned_owner(day.service_date, staff_rows), day.hours_override)
        result.append(day)
    return tuple(result)


def _planned_owner(day, staff_rows):
    matching = {int(staff["staff_id"]) for staff in staff_rows
                if staff["assigned_start_date"] and staff["assigned_end_date"]
                and staff["assigned_start_date"] <= day <= staff["assigned_end_date"]}
    distinct = {int(staff["staff_id"]) for staff in staff_rows}
    owners = matching if len(matching) == 1 else distinct
    return next(iter(owners)) if len(owners) == 1 else None


def _service_day(row):
    return ServiceDay(row["service_date"], int(row["staff_id"]) if row["staff_id"] is not None else None,
                      row["service_hours_override"])


def _parse_snapshot(raw):
    return json.loads(raw) if isinstance(raw, (str, bytes)) else raw


def _snapshot_days(rows):
    return tuple(ServiceDay(date.fromisoformat(row["service_date"]), row["staff_id"], row["hours_override"]) for row in rows)


def _history_entry(row) -> ServiceDateAdjustmentHistoryEntry:
    snapshot = _parse_snapshot(row["result_snapshot"])
    source = _snapshot_days(snapshot["removed"])
    target = _snapshot_days(snapshot["inserted"])
    reverse_receipt_id = row["reverse_receipt_id"]
    operation: Literal["merge", "split", "reverse"]
    if reverse_receipt_id is not None:
        operation = "reverse"
    elif (len(source), len(target)) == (2, 1):
        operation = "merge"
    elif (len(source), len(target)) == (1, 2):
        operation = "split"
    else:
        raise RuntimeError("service_date_adjustment_receipt_shape_invalid")
    return ServiceDateAdjustmentHistoryEntry(
        receipt_id=int(row["id"]),
        operation=operation,
        created_at=row["created_at_utc"].replace(tzinfo=UTC),
        actor=row["actor_id"],
        source=source,
        target=target,
        reverse_receipt_id=int(reverse_receipt_id) if reverse_receipt_id is not None else None,
    )


def _load_receipts(cursor, case_no, suffix):
    cursor.execute(
        "SELECT id,reverse_receipt_id,result_snapshot FROM service_date_adjustment_receipts "
        "WHERE case_no=%s ORDER BY id" + suffix, (case_no,),
    )
    return tuple(cursor.fetchall())


# Both direct and batched receipt owners require the same actual leave
# generation, command/batch fingerprints, and complete immutable outcomes.
_RESTORED_LEAVE_BARRIER_SOURCE = (
    "FROM scheduling_command_receipts receipt "
    "JOIN scheduling_leave_substitution_batches leave_batch "
    "ON leave_batch.batch_key=receipt.idempotency_key AND leave_batch.case_no=receipt.case_no "
    "AND leave_batch.command_fingerprint=receipt.command_fingerprint "
    "AND leave_batch.preview_fingerprint=receipt.preview_fingerprint "
    "JOIN scheduling_generations generation ON generation.id=receipt.resulting_generation_id "
    "AND generation.case_no=receipt.case_no AND generation.resulting_aggregate_version=receipt.resulting_scheduling_version "
    "WHERE receipt.command_family='scheduling_leave_substitution' "
    "AND leave_batch.item_count=(SELECT COUNT(*) FROM scheduling_leave_substitution_outcomes outcome "
    "JOIN case_staff_assignments assignment ON assignment.id=outcome.resulting_assignment_id "
    "AND assignment.case_no=receipt.case_no AND assignment.generation_id=generation.id "
    "WHERE outcome.batch_key=leave_batch.batch_key) "
    "AND NOT EXISTS(SELECT 1 FROM scheduling_leave_substitution_outcomes outcome "
    "WHERE outcome.batch_key=leave_batch.batch_key AND outcome.item_index>=leave_batch.item_count) "
)


def _load_formal_receipts(cursor, case_no, current_confirmation, suffix):
    cursor.execute(
        "SELECT receipt.resulting_scheduling_version FROM scheduling_command_receipts receipt "
        "JOIN order_actual_start_apply_receipts actual_receipt "
        "ON actual_receipt.scheduling_command_receipt_id=receipt.id AND actual_receipt.case_no=receipt.case_no "
        "WHERE receipt.case_no=%s AND receipt.command_family='orders_actual_start_rebuild' "
        "AND JSON_CONTAINS_PATH(actual_receipt.result_snapshot,'one','$.service_date_adjustment_reset')=1 "
        "ORDER BY receipt.resulting_scheduling_version DESC LIMIT 1" + suffix, (case_no,),
    )
    rebuild_barrier = cursor.fetchone()
    receipts = _load_receipts(cursor, case_no, suffix)
    if not receipts:
        return ()
    # A planned receipt shares the exact Scheduling version of the confirmation
    # it created. Preserve only planned receipts still carried by the current
    # confirmation. This also applies after a reset followed by first scheduling.
    cursor.execute(
        "SELECT version,scheduling_version FROM confirmed_service_date_versions "
        "WHERE case_no=%s" + suffix, (case_no,),
    )
    confirmation_versions = {row["version"]: row["scheduling_version"] for row in cursor.fetchall()}
    active = _current_formal_receipts(
        receipts, current_confirmation, confirmation_versions,
        rebuild_barrier["resulting_scheduling_version"] if rebuild_barrier is not None else None,
    )
    if not any(row["reverse_receipt_id"] is not None for row in active):
        return active
    # A later canonical leave generation owns a new financial/date basis only
    # after every earlier date-adjustment pair was exactly restored. History
    # remains immutable; replaying the cancelled pair on the new owner or
    # shifted date would instead invalidate otherwise valid attribution. A complete
    # scheduling receipt + immutable batch/outcomes is already established before
    # finance impacts (the final workflow receipt is saved after them in the same UoW).
    cursor.execute(
        "SELECT receipt.resulting_scheduling_version " + _RESTORED_LEAVE_BARRIER_SOURCE
        + " AND receipt.case_no=%s ORDER BY receipt.resulting_scheduling_version DESC LIMIT 1" + suffix,
        (case_no,),
    )
    leave_barrier = cursor.fetchone()
    if leave_barrier is None:
        return active
    return _after_restored_leave_barrier(active, int(leave_barrier["resulting_scheduling_version"]))


def _after_restored_leave_barrier(receipts, leave_version):
    earlier = tuple(row for row in receipts
                    if _parse_snapshot(row["result_snapshot"])["scheduling_version"] < leave_version)
    if not earlier or not _receipts_wholly_reversed(earlier):
        return receipts
    earlier_ids = {row["id"] for row in earlier}
    return tuple(row for row in receipts if row["id"] not in earlier_ids)


def _receipts_wholly_reversed(receipts):
    pending = {}
    seen = set()
    try:
        for row in receipts:
            receipt_id = row["id"]
            if receipt_id in seen:
                return False
            seen.add(receipt_id)
            snapshot = _parse_snapshot(row["result_snapshot"])
            removed = _snapshot_days(snapshot["removed"])
            inserted = _snapshot_days(snapshot["inserted"])
            if not removed or not inserted:
                return False
            reverse_id = row["reverse_receipt_id"]
            if reverse_id is None:
                pending[receipt_id] = (removed, inserted)
            elif pending.pop(reverse_id, None) != (inserted, removed):
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return not pending


def ordered_leave_transition_requires_restore(
    cursor, case_no, generation_id, service_days, hours_per_day, quotas, schedules, *, lock,
):
    """A non-neutral owner/date replacement cannot reinterpret active date-only tokens."""
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute("SELECT id,version,scheduling_version FROM confirmed_service_date_versions "
                   "WHERE case_no=%s AND is_current=1" + suffix, (case_no,))
    confirmation = cursor.fetchone()
    receipts = _load_formal_receipts(cursor, case_no, confirmation, suffix)
    if receipts and not _receipts_wholly_reversed(receipts):
        return True
    dates = tuple(row.work_date for row in schedules)
    try:
        nominal = {row.occurred_on: row.nominal_hours for row in assign_service_day_quotas(quotas, dates)}
        canonical_hours = {row.work_date: Decimal(row.service_hours_override) if row.service_hours_override is not None
                           else nominal[row.work_date] for row in schedules}
        actual_hours = load_ordered_effective_service_hours(
            cursor, case_no, generation_id, service_days, Decimal(str(hours_per_day)), quotas, lock=lock,
        )
        return actual_hours != canonical_hours
    except (HolidayServiceAttributionError, ValueError):
        return True


def _current_formal_receipts(
    receipts: tuple[Mapping[str, Any], ...], current_confirmation: Mapping[str, Any] | None,
    confirmation_versions: Mapping[int, int], barrier: int | None,
) -> tuple[Mapping[str, Any], ...]:
    active_planned = {row["id"] for row in _planned_receipt_chain(receipts, current_confirmation)}
    active = []
    for row in receipts:
        snapshot = _parse_snapshot(row["result_snapshot"])
        if snapshot["scheduling_version"] == confirmation_versions.get(snapshot["confirmed_version"]):
            if row["id"] in active_planned:
                active.append(row)
            continue
        if barrier is None or snapshot["scheduling_version"] > barrier:
            active.append(row)
    return tuple(active)


def _load_planned_receipts(cursor, case_no, current, suffix):
    if current is None:
        return ()
    return _planned_receipt_chain(_load_receipts(cursor, case_no, suffix), current)


def _planned_receipt_chain(receipts, current):
    if current is None:
        return ()
    by_version = {}
    for row in receipts:
        snapshot = _parse_snapshot(row["result_snapshot"])
        if snapshot["scheduling_version"] == current["scheduling_version"]:
            by_version.setdefault(snapshot["confirmed_version"], row)
    version = int(current["version"])
    chain = []
    while version in by_version:
        chain.append(by_version[version])
        version -= 1
    return tuple(reversed(chain))


def _active_pairs(receipts, days):
    pairs = {}
    pairing_by_day = {}
    displaced = {}
    for row in receipts:
        receipt_id = int(row["id"])
        snapshot = _parse_snapshot(row["result_snapshot"])
        removed, inserted = _snapshot_days(snapshot["removed"]), _snapshot_days(snapshot["inserted"])
        for day in removed:
            previous = pairing_by_day.pop(day.service_date, None)
            if previous is not None:
                displaced.setdefault(receipt_id, {})[day.service_date] = previous
        if row["reverse_receipt_id"] is not None:
            pairing_by_day.update(displaced.get(row["reverse_receipt_id"], {}))
        else:
            pairs[receipt_id] = ServiceDateAdjustmentPair(
                receipt_id, ServiceDateAdjustment(removed, inserted, (), Decimal(0)),
            )
            pairing_by_day.update((day.service_date, receipt_id) for day in inserted)
    current = {day.service_date: day for day in days}
    return tuple(pair for key, pair in pairs.items()
                 if all(pairing_by_day.get(day.service_date) == key and current.get(day.service_date) == day
                        for day in pair.change.inserted))


def _original_schedule(days, receipts, confirmed_version, scheduling_version):
    original = {day.service_date: day for day in days}
    snapshots_by_version = {}
    for row in receipts:
        snapshot = _parse_snapshot(row["result_snapshot"])
        if snapshot["scheduling_version"] == scheduling_version:
            snapshots_by_version[snapshot["confirmed_version"]] = snapshot
    if confirmed_version not in snapshots_by_version:
        raise ValueError("service_date_adjustment_stale_first_schedule")
    while confirmed_version in snapshots_by_version:
        snapshot = snapshots_by_version[confirmed_version]
        for day in _snapshot_days(snapshot["inserted"]):
            if original.get(day.service_date) != day:
                raise ValueError("service_date_adjustment_stale_first_schedule")
            del original[day.service_date]
        for day in _snapshot_days(snapshot["removed"]):
            if day.service_date in original:
                raise ValueError("service_date_adjustment_stale_first_schedule")
            original[day.service_date] = day
        confirmed_version -= 1
    return tuple(original[key] for key in sorted(original))


def load_first_schedule_dates(cursor, case_no, *, lock):
    """Read the unchanged execution basis and its current planned date adjustments."""
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT v.id,v.version,v.scheduling_version FROM confirmed_service_date_versions v WHERE v.case_no=%s AND v.is_current=1 "
        "AND EXISTS (SELECT 1 FROM confirmed_service_date_days day WHERE day.confirmed_version_id=v.id "
        "AND day.service_hours_override IS NOT NULL)" + suffix, (case_no,),
    )
    current = cursor.fetchone()
    if not current:
        return (), ()
    staff = _planned_staff(cursor, case_no, suffix)
    days = _planned_days(cursor, current["id"], staff, suffix)
    receipts = _load_planned_receipts(cursor, case_no, current, suffix)
    return _original_schedule(days, receipts, int(current["version"]), int(current["scheduling_version"])), days


def carry_first_schedule_dates(cursor, case_no, generation_id, days):
    current = _formal_days(cursor, generation_id, " FOR UPDATE")
    before, after = ({day.service_date: day for day in part} for part in (current, days))
    if any(day.staff_id is None for day in days):
        after = {key: day if day.staff_id is not None else before.get(key, day) for key, day in after.items()}
    removed = tuple(day for key, day in before.items() if day != after.get(key))
    inserted = tuple(day for key, day in after.items() if day != before.get(key))
    _validate_formal_targets(cursor, case_no, generation_id, removed, inserted, lock=True)
    _write_formal(cursor, case_no, generation_id, ServiceDateAdjustment(removed, inserted, (), Decimal(0)), restore=False)


def _write_confirmed(cursor, preview, actor):
    facts, change = preview.facts, preview.change
    cursor.execute(
        "UPDATE confirmed_service_date_versions SET is_current=NULL,invalidated_at_utc=UTC_TIMESTAMP(6) "
        "WHERE case_no=%s AND is_current=1", (facts.case_no,),
    )
    cursor.execute("SELECT COALESCE(MAX(version),0) AS version FROM confirmed_service_date_versions WHERE case_no=%s",
                   (facts.case_no,))
    next_version = int(cursor.fetchone()["version"]) + 1
    cursor.execute(
        "INSERT INTO confirmed_service_date_versions (case_no,version,order_version,scheduling_version,"
        "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) VALUES (%s,%s,%s,%s,%s,%s,1,%s)",
        (facts.case_no, next_version, facts.order_version, facts.scheduling_version, len(change.days), preview.fingerprint, actor),
    )
    confirmed_id = cursor.lastrowid
    cursor.executemany(
        "INSERT INTO confirmed_service_date_days (confirmed_version_id,ordinal,service_date,staff_id,service_hours_override) "
        "VALUES (%s,%s,%s,%s,%s)",
        [(confirmed_id, ordinal, day.service_date, day.staff_id, day.hours_override)
         for ordinal, day in enumerate(change.days, start=1)],
    )
    return next_version


def _write_formal(cursor, case_no, generation_id, change, *, restore):
    staff = _formal_staff(cursor, generation_id, " FOR UPDATE")
    by_staff = {int(row["staff_id"]): int(row["assignment_id"]) for row in reversed(staff)}
    if any(day.staff_id not in by_staff for day in change.inserted):
        raise ValueError("service_date_adjustment_staff_ownership_conflict")
    for day in change.removed:
        cursor.execute(
            "UPDATE staff_schedule SET effective_marker=NULL WHERE generation_id=%s AND work_date=%s "
            "AND is_work_day=1 AND effective_marker=1 AND staff_id=%s AND service_hours_override <=> %s",
            (generation_id, day.service_date, day.staff_id, day.hours_override),
        )
        if cursor.rowcount != 1:
            raise ValueError("service_date_adjustment_stale_source")
        cursor.execute(
            "DELETE FROM scheduling_effective_occupancy WHERE generation_id=%s AND staff_id=%s AND occupancy_date=%s "
            "AND occupancy_type='assignment_interval'", (generation_id, day.staff_id, day.service_date),
        )
    for day in change.inserted:
        assignment_id = by_staff[day.staff_id]
        cursor.execute(
            "UPDATE staff_schedule SET effective_marker=NULL WHERE generation_id=%s AND work_date=%s "
            "AND is_work_day=0 AND effective_marker=1", (generation_id, day.service_date),
        )
        schedule_id = None
        if restore:
            cursor.execute(
                "SELECT id,assignment_id FROM staff_schedule WHERE generation_id=%s AND work_date=%s AND staff_id=%s "
                "AND service_hours_override <=> %s AND is_work_day=1 AND effective_marker IS NULL "
                "ORDER BY id DESC LIMIT 1 FOR UPDATE", (generation_id, day.service_date, day.staff_id, day.hours_override),
            )
            previous = cursor.fetchone()
            if previous is not None:
                schedule_id, assignment_id = previous["id"], previous["assignment_id"]
        if schedule_id is None:
            cursor.execute(
                "INSERT INTO staff_schedule (case_no,staff_id,work_date,assignment_id,generation_id,"
                "is_work_day,is_double_pay,effective_marker,service_hours_override) VALUES (%s,%s,%s,%s,%s,1,0,1,%s)",
                (case_no, day.staff_id, day.service_date, assignment_id, generation_id, day.hours_override),
            )
        else:
            cursor.execute("UPDATE staff_schedule SET effective_marker=1 WHERE id=%s", (schedule_id,))
        cursor.execute(
            "INSERT INTO scheduling_effective_occupancy (staff_id,occupancy_date,generation_id,assignment_id,"
            "occupancy_type) VALUES (%s,%s,%s,%s,'assignment_interval') "
            "ON DUPLICATE KEY UPDATE assignment_id=VALUES(assignment_id)",
            (day.staff_id, day.service_date, generation_id, assignment_id),
        )
