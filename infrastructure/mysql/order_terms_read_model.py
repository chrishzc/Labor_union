"""
File: order_terms_read_model.py
Description: 提供 Orders Terms transaction 與 borrowed owner facts 的嚴格 MySQL readers。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, time, timedelta
from decimal import Decimal
import json
from typing import Any, Callable, TYPE_CHECKING

from pymysql.cursors import DictCursor

from domains.client_finance.obligation_planning import (
    ClientChargeDay,
    ClientFinanceTermsFacts,
    ClientFinanceTermsSourceFacts,
    ClientPaymentTerms,
    ExistingClientStageObligation,
    payment_terms_inputs_changed,
)
from domains.client_finance.reconciliation import PaymentStage
from domains.client_finance.ordered_service_pricing import (
    ServicePricingPlanChoice, resolve_ordered_pricing_plan_choices,
)
from domains.client_finance.subsidy_coverage import derive_subsidy_coverage
from domains.orders.financial_service_slices import FinancialServiceSlice
from domains.orders.terms import (
    OrderAggregateFacts,
    OrderTerms,
    ServiceTimeTerms,
    is_unique_cooking_requirement_correction,
)
from domains.orders.lifecycle import (
    OrderLifecycleRootFacts,
    OrderLifecycleStatus,
)
from domains.payroll.calculation import PayrollPolicyKind
from domains.scheduling.generation import (
    EffectiveAssignmentSegment,
    SchedulingGenerationFacts,
)
from shared_kernel.money import MoneyNTD
from infrastructure.mysql.accounting_due_date import effective_end_date_sql, staff_payout_evidence_sql
from infrastructure.mysql.deposit_gate_override_sql import deposit_gate_override_active_sql
from infrastructure.mysql.effective_case_service_rate import (
    load_explicit_case_service_rate,
)
from subsystems.orders.calendar_detail_query import normalize_service_mode
from subsystems.orders.terms_workflow import (
    HistoricalFinancialVersions, OrderedPricingChange,
    OrderTermsQueryFacts, OrderTermsRegistryFacts, TermsWorkflowFacts,
    service_quantity_lock_reason,
)
from subsystems.orders.actual_start_workflow import ActualStartPayrollVersionFacts
from subsystems.payroll.terms_impact import (
    CasePayrollPolicyTerms,
    ExistingStaffObligationTermsFact,
    PayrollTermsSourceFacts,
    PayrollRecoveryBalance,
    SourceAssignmentPayrollTerms,
    StaffObligationDirection,
    StaffObligationKind,
    can_project_unpaid_due_date,
    projected_staff_payment_due_date,
)

if TYPE_CHECKING:
    from infrastructure.mysql.service_date_adjustment_repository import BatchHolidayServiceDates


def load_preview_facts(
    cursor: Any, case_no: str, *, office_first_schedule=False, freeze_payroll_if_intervened: bool = False,
) -> TermsWorkflowFacts:
    order_row = select_order(cursor, case_no, lock=False)
    aggregate_row = select_scheduling_aggregate(cursor, case_no, lock=False)
    return _assemble_facts(
        cursor, order_row, aggregate_row, lock=False, office_first_schedule=office_first_schedule,
        freeze_payroll_if_intervened=freeze_payroll_if_intervened,
    )


def load_actual_start_preview_facts(cursor: Any, case_no: str) -> TermsWorkflowFacts:
    order_row = select_order(cursor, case_no, lock=False)
    aggregate_row = select_scheduling_aggregate(cursor, case_no, lock=False)
    return _assemble_facts(
        cursor, order_row, aggregate_row, lock=False,
        omit_payroll_details=True,
    )


def load_terms_preview_facts(cursor: Any, case_no: str, proposed_terms=None, *,
                             floor_fee_correction: bool = False, allow_started_service_change: bool = False,
                             has_replacement_service_dates: bool = False) -> TermsWorkflowFacts:
    """Load only downstream facts that an Orders Terms preview can affect."""

    order_row = select_order(cursor, case_no, lock=False)
    aggregate_row = select_scheduling_aggregate(cursor, case_no, lock=False)
    return _assemble_facts(
        cursor,
        order_row,
        aggregate_row,
        lock=False,
        omit_preassignment_downstream=True,
        proposed_terms=proposed_terms,
        floor_fee_correction=floor_fee_correction,
        allow_started_service_change=allow_started_service_change,
        has_replacement_service_dates=has_replacement_service_dates,
    )


def load_terms_query_facts(cursor: Any, case_no: str) -> OrderTermsQueryFacts:
    """Read current terms without enforcing mutation eligibility."""

    order_row = select_order(cursor, case_no, lock=False, include_service_mode=True)
    aggregate = select_scheduling_aggregate(cursor, case_no, lock=False)
    generation = _select_generation(cursor, aggregate, lock=False)
    assignments = _select_assignments(cursor, generation, lock=False)
    schedules = _select_schedules(cursor, generation, lock=False)
    segments = _segments(assignments, _service_dates_by_assignment(schedules), schedules)
    confirmed_version, confirmed_dates = _select_confirmed_service_dates(
        cursor, case_no, False,
    )
    adjusted_source_days, adjusted_source_required = _adjusted_source_day_query(
        cursor, order_row, generation, assignments, schedules)
    return OrderTermsQueryFacts(
        registry=_registry_terms_facts(cursor, order_row, aggregate, generation),
        assignments=segments,
        confirmed_service_date_version=confirmed_version,
        confirmed_service_dates=confirmed_dates,
        service_quantity_lock_reason=service_quantity_lock_reason(
            _service_started(order_row["actual_start_date"], segments, order_row["status"]), order_row["status"],
        ),
        actual_start_date=order_row["actual_start_date"],
        service_mode=normalize_service_mode(order_row.get("service_mode")),
        ordered_pricing_options=_ordered_plan_options(cursor, order_row),
        adjusted_service_source_days=adjusted_source_days,
        adjusted_service_source_days_required=adjusted_source_required,
    )


def load_order_facts(
    cursor: Any, case_no: str, *, for_update: bool = False
) -> OrderAggregateFacts:
    """Load only the Orders root through a borrowed transaction cursor."""

    return _order_facts(select_order(cursor, case_no, lock=for_update))


def load_registry_terms_facts(cursor: Any, case_no: str) -> OrderTermsRegistryFacts:
    """Read persisted terms and versions without mutation eligibility checks."""

    order_row = select_order(cursor, case_no, lock=False)
    aggregate = select_scheduling_aggregate(cursor, case_no, lock=False)
    generation = _select_generation(cursor, aggregate, lock=False)
    return _registry_terms_facts(cursor, order_row, aggregate, generation)


def _registry_terms_facts(cursor, order_row, aggregate, generation, *, lock: bool = False):
    case_no = str(order_row["case_no"])
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s" + suffix,
        (case_no,),
    )
    finance = cursor.fetchone()
    cursor.execute(
        "SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s" + suffix,
        (case_no,),
    )
    payroll = cursor.fetchone()
    order = _order_facts(order_row)
    pending: tuple[str, ...] = ()
    if order.historical_terms_correction_available:
        from infrastructure.mysql.pricing_configuration_repository import load_historical_terms_accounting

        accounting = load_historical_terms_accounting(cursor, order_row, lock=lock)
        pending = tuple(accounting.get("pending", ()))
    return OrderTermsRegistryFacts(
        order=order,
        scheduling_version=int(aggregate["aggregate_version"]),
        scheduling_generation=int(generation["generation_number"]) if generation else 0,
        client_finance_version=int(finance["aggregate_version"]) if finance else None,
        payroll_version=int(payroll["aggregate_version"]) if payroll else None,
        historical_accounting_pending=pending,
    )


# Kept cohesive because schedule and Finance roots must share one cursor snapshot.
def load_contract_client_finance_facts(
    cursor: Any,
    order_row: Mapping[str, Any],
    *,
    lock: bool,
    historical_registry: bool = False,
) -> ClientFinanceTermsFacts:
    case_no = str(order_row["case_no"])
    aggregate_row = select_scheduling_aggregate(cursor, case_no, lock=lock)
    generation_row = _select_generation(cursor, aggregate_row, lock)
    schedule_rows = _select_schedules(cursor, generation_row, lock)
    charge_days = _contract_charge_days(cursor, case_no, schedule_rows, lock)
    slices = _ordered_current_financial_slices(cursor, order_row, generation_row, lock)
    adjusted, shortened = (None, False) if slices is not None else _ordered_adjusted_financial_days(
        cursor, order_row, generation_row, schedule_rows, lock)
    if slices is not None:
        charge_days = _slice_charge_days(slices, include_holidays=False)
    elif adjusted is not None:
        # Contract facts have never introduced holiday premiums; only their
        # financial day ownership must survive a neutral date adjustment.
        charge_days = _financial_charge_days(adjusted)
    source = _load_client_finance(cursor, order_row, lock, historical_registry=historical_registry)
    source = _with_authorized_read_shortening(cursor, order_row, charge_days, source, lock, shortened=shortened)
    return _materialize_contract_client_finance_facts(order_row, charge_days, source)


def _materialize_contract_client_finance_facts(
    order_row: Mapping[str, Any],
    charge_days: tuple[ClientChargeDay, ...],
    source: ClientFinanceTermsSourceFacts,
) -> ClientFinanceTermsFacts:
    case_no = str(order_row["case_no"])
    if source.case_no != case_no:
        raise ValueError("Client Finance and Orders case numbers must match")
    service_hours_per_day = float(order_row["service_hours_per_day"])
    floor_fee = MoneyNTD(_integer_ntd(order_row["floor_fee"]))
    client_service_charge_waived = False
    if source.identity_status is not None and source.pricing is None:
        coverage = derive_subsidy_coverage(
            source.identity_status,
            sum((day.hours(service_hours_per_day) for day in charge_days), Decimal(0)),
            Decimal(floor_fee.amount),
        )
        client_service_charge_waived = coverage.is_full_subsidy_order
    return ClientFinanceTermsFacts(
        case_no=case_no,
        account_version=source.account_version,
        service_hours_per_day=service_hours_per_day,
        floor_fee=floor_fee,
        charge_days=charge_days,
        payment_terms=source.payment_terms,
        existing_obligations=source.existing_obligations,
        open_nonstage_obligation_count=source.open_nonstage_obligation_count,
        client_service_charge_waived=client_service_charge_waived,
        identity_status=source.identity_status,
        pricing=source.pricing,
        existing_subsidy_return_count=source.existing_subsidy_return_count,
        full_subsidy_client_cash=source.full_subsidy_client_cash,
        actual_end_date=source.actual_end_date,
        formal_correction_net=(source.formal_correction_net if order_row.get("status") == "訂單完成" else None),
        ordered_pricing_plans=source.ordered_pricing_plans or _order_plans_from_row(order_row),
        confirmed_plan_shortening=source.confirmed_plan_shortening,
        allocate_by_hours=source.allocate_by_hours,
    )


def _effective_charge_days(schedule_rows: Sequence[Mapping[str, Any]]) -> tuple[ClientChargeDay, ...]:
    return tuple(
        ClientChargeDay(row["work_date"], False, service_hours=Decimal(str(override)) if (
            override := row.get("service_hours_override")) is not None else None)
        for row in schedule_rows if row["is_work_day"]
    )


def _financial_charge_days(
    financial: Sequence[Mapping[str, Any]], *, chronological: bool = True,
) -> tuple[ClientChargeDay, ...]:
    rows = sorted(financial, key=lambda row: row["work_date"]) if chronological else financial
    return tuple(
        ClientChargeDay(row["work_date"], False, row.get("holiday_hours", Decimal(0)),
                        row.get("holiday_hour_segments", ()),
                        Decimal(str(override)) if (override := row.get("service_hours_override")) is not None else None)
        for row in rows
    )


def _charge_days_with_holiday_provenance(
    effective: tuple[ClientChargeDay, ...], financial: Sequence[Mapping[str, Any]],
) -> tuple[ClientChargeDay, ...]:
    # Holiday replay owns split/merge attribution in original financial hours.
    # A generation without premium does not need that original date projection.
    if effective and not any(row["holiday_hours"] for row in financial):
        return effective
    return _financial_charge_days(financial, chronological=False)


def _initial_ordered_adjustment_slices(cursor, order, generation, assignments, schedules, *, lock, include_floor=False):
    from domains.scheduling.leave_substitution import OfficialScheduleFact
    from infrastructure.mysql.leave_financial_slices import load_initial_ordered_leave_slices

    staff_by_assignment = {int(row["id"]): int(row["staff_id"]) for row in assignments}
    effective = tuple(OfficialScheduleFact(
        int(row["id"]), int(row["assignment_id"]), staff_by_assignment[int(row["assignment_id"])],
        row["work_date"], service_hours_override=row.get("service_hours_override"),
    ) for row in schedules if row["is_work_day"])
    if not effective:
        return (None, ()) if include_floor else None
    if include_floor:
        from infrastructure.mysql.leave_financial_floor_fees import load_initial_ordered_leave_financial_basis
        return load_initial_ordered_leave_financial_basis(
            cursor, order, int(generation["id"]), effective, lock=lock)
    return load_initial_ordered_leave_slices(cursor, order, int(generation["id"]), effective, lock=lock)


def _adjusted_source_day_query(cursor, order, generation, assignments, schedules):
    if generation is None or not _order_plans_from_row(order):
        return None, False
    effective = tuple(row for row in schedules if row["is_work_day"])
    if not effective:
        return None, False
    required = len(effective) != int(order["service_days"]) or any(
        row.get("service_hours_override") is not None for row in effective)
    try:
        slices = _ordered_current_financial_slices(cursor, order, generation, False)
        if slices is None and required:
            slices = _initial_ordered_adjustment_slices(
                cursor, _order_facts(order), generation, assignments, schedules, lock=False)
        if slices is None:
            return None, required
        return _physical_source_days(slices, assignments, effective), True
    except (ValueError, KeyError):
        # Keep the ordinary read panel usable, while ensuring an incomplete
        # provenance cannot enable an unrelated physical-date shortening.
        return None, True


def _physical_source_days(slices, assignments, schedules):
    from domains.orders.financial_service_slices import validate_financial_service_slices

    by_date = {row["work_date"]: int(row["assignment_id"]) for row in schedules}
    if len(by_date) != len(schedules) or set(by_date) != {part.effective_date for part in slices}:
        raise ValueError("official_service_ownership_conflict")
    staff = {int(row["id"]): int(row["staff_id"]) for row in assignments}
    projected = []
    for source_date, parts in validate_financial_service_slices(slices).items():
        physical = {}
        for part in parts:
            assignment_id = by_date[part.effective_date]
            if staff[assignment_id] != part.effective_staff_id:
                raise ValueError("official_service_ownership_conflict")
            key = (part.effective_date, assignment_id, part.effective_staff_id)
            physical[key] = physical.get(key, Decimal(0)) + part.hours
        projected.append({
            "source_date": source_date, "source_day_hours": parts[0].source_day_hours,
            "physical_days": tuple({
                "service_date": day, "assignment_id": assignment_id, "staff_id": staff_id, "hours": hours,
            } for (day, assignment_id, staff_id), hours in sorted(physical.items())),
        })
    return tuple(projected)


def _ordered_current_financial_slices(cursor, order, generation, lock):
    if generation is None or not _order_plans_from_row(order):
        return None
    from infrastructure.mysql.terms_financial_slices import load_current_financial_slices
    return load_current_financial_slices(cursor, str(order["case_no"]), int(generation["id"]), lock=lock)


def project_financial_slice_holidays(slices, enabled_dates):
    # The immutable receipt proves attribution and quantity. Holiday policy
    # remains owned by Scheduling's current calendar, not the receipt's bool.
    enabled = frozenset(enabled_dates)
    return tuple(replace(part, double_pay=part.effective_date in enabled) for part in slices)


def load_financial_slice_holidays(connection, slices, *, lock):
    if not slices:
        return slices
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    dates = tuple(part.effective_date for part in slices)
    calendar = MySqlSchedulingHolidayQuery(connection).query(min(dates), max(dates), lock=lock)
    return project_financial_slice_holidays(
        slices, (day.holiday_date for day in calendar.holidays if day.is_double_pay_default))


def _slice_charge_days(slices, *, include_holidays=True):
    from domains.client_finance.obligation_planning import financial_slice_charge_days
    days = financial_slice_charge_days(slices)
    if not include_holidays:
        return tuple(replace(day, holiday_hours=Decimal(0), holiday_hour_segments=()) for day in days)
    return days


def _ordered_adjusted_financial_days(cursor, order, generation, schedules, lock):
    plans = _order_plans_from_row(order)
    effective = tuple(row for row in schedules if row["is_work_day"])
    if not plans or generation is None or not effective:
        return None, False
    from infrastructure.mysql.pricing_configuration_repository import find_service_shortening_pricing_basis
    from infrastructure.mysql.service_date_adjustment_repository import load_adjusted_financial_service_days

    shortened = find_service_shortening_pricing_basis(cursor, order, lock=lock) is not None
    authorized_days = int(order["service_days"]) if shortened else sum(plan.service_days for plan in plans)
    adjusted = load_adjusted_financial_service_days(
        cursor, str(order["case_no"]), int(generation["id"]), effective,
        tuple(plan.quota for plan in plans), lock=lock, confirmed_plan_shortening=shortened,
        financial_service_days=authorized_days,
    )
    if adjusted is not None and len(adjusted) != authorized_days:
        raise ValueError("pricing_service_plan_days_mismatch")
    return adjusted, shortened


def _with_authorized_read_shortening(cursor, order, days, source, lock, *, shortened=False):
    """Only the existing formal shortening receipt permits a reduced quota."""
    plans = source.ordered_pricing_plans or _order_plans_from_row(order)
    if (not plans or source.confirmed_plan_shortening or len(days) != order.get("service_days")
            or len(days) >= sum(plan.service_days for plan in plans)):
        return source
    from infrastructure.mysql.pricing_configuration_repository import find_service_shortening_pricing_basis
    if shortened or find_service_shortening_pricing_basis(cursor, order, lock=lock) is not None:
        return replace(source, confirmed_plan_shortening=True)
    return source


def _contract_charge_days(cursor, case_no, schedule_rows, lock):
    scheduled_days = _effective_charge_days(schedule_rows)
    if scheduled_days:
        return scheduled_days
    return _committed_charge_days(cursor, case_no, lock)


def load_calculable_client_finance_facts(
    cursor, order_row, *, lock: bool, allow_planned: bool = True,
    preserve_payment_due_dates: bool = False,
):
    """Price confirmed/planned days without creating official Scheduling facts."""
    days = load_client_pricing_charge_days(cursor, order_row, lock=lock, allow_planned=allow_planned)
    if not days and not allow_planned:
        return None, None
    source = _load_client_finance(cursor, order_row, lock)
    source = _with_authorized_read_shortening(cursor, order_row, days, source, lock)
    return _calculable_client_finance_facts(order_row, days, source, preserve_payment_due_dates)


def _calculable_client_finance_facts(
    order_row: Mapping[str, Any], days: tuple[ClientChargeDay, ...], source: ClientFinanceTermsSourceFacts,
    preserve_payment_due_dates: bool,
) -> tuple[ClientFinanceTermsFacts, ClientFinanceTermsSourceFacts]:
    # The batched order source already carries the canonical shortening receipt.
    if not source.confirmed_plan_shortening and order_row.get("shortening_receipt_id") is not None:
        plans = source.ordered_pricing_plans or _order_plans_from_row(order_row)
        if plans and len(days) == order_row["service_days"] < sum(plan.service_days for plan in plans):
            from infrastructure.mysql.pricing_configuration_repository import CaseListPricingFacts
            if CaseListPricingFacts(order_row, None, None).shortening is not None:
                source = replace(source, confirmed_plan_shortening=True)
    if not preserve_payment_due_dates and order_row.get("actual_start_date") is not None:
        source = replace(source, effective_start_date=order_row["actual_start_date"],
            payment_terms=replace(source.payment_terms, first_payment_due_date=order_row["actual_start_date"]))
    return _materialize_contract_client_finance_facts(order_row, days, source), source


def find_formal_service_shortening_receipt_id(cursor, case_no: str, service_days: int) -> int | None:
    cursor.execute(
        "SELECT receipt.id FROM order_terms_apply_receipts receipt "
        "JOIN order_terms_change_events event ON event.id=receipt.order_terms_event_id "
        "AND event.case_no=receipt.case_no "
        "JOIN scheduling_aggregates aggregate ON aggregate.case_no=receipt.case_no "
        "JOIN scheduling_generations generation ON generation.id=aggregate.effective_generation_id "
        "AND generation.case_no=receipt.case_no AND generation.generation_number=receipt.scheduling_generation "
        "WHERE receipt.case_no=%s AND receipt.lifecycle_status IN ('服務中','訂單完成') "
        "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(event.before_terms,'$.service_days')) AS UNSIGNED)>"
        "CAST(JSON_UNQUOTE(JSON_EXTRACT(event.after_terms,'$.service_days')) AS UNSIGNED) "
        "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(event.after_terms,'$.service_days')) AS UNSIGNED)=%s "
        "ORDER BY receipt.id DESC LIMIT 1",
        (case_no, service_days),
    )
    receipt = cursor.fetchone()
    return int(receipt['id']) if receipt else None


def load_client_pricing_charge_days(cursor, order_row, *, lock: bool, allow_planned: bool = True) -> tuple[ClientChargeDay, ...]:
    case_no = str(order_row["case_no"])
    aggregate = select_scheduling_aggregate(cursor, case_no, lock=lock)
    generation = _select_generation(cursor, aggregate, lock)
    schedules = _select_schedules(cursor, generation, lock)
    days = (_contract_charge_days(cursor, case_no, schedules, lock) if allow_planned else
            _effective_charge_days(schedules))
    if not days and not allow_planned:
        return ()
    if not days:
        _, dates = _select_confirmed_service_dates(cursor, case_no, lock)
        days = _planned_pricing_charge_days(order_row, dates)
    slices = _ordered_current_financial_slices(cursor, order_row, generation, lock)
    if slices is not None:
        excluded = is_holiday_pricing_excluded(cursor, order_row, lock=lock)
        return _slice_charge_days(
            slices if excluded else load_financial_slice_holidays(cursor.connection, slices, lock=lock),
            include_holidays=not excluded,
        )
    adjusted, shortened = _ordered_adjusted_financial_days(cursor, order_row, generation, schedules, lock)
    if generation is not None and not is_holiday_pricing_excluded(cursor, order_row, lock=lock):
        from infrastructure.mysql.service_date_adjustment_repository import load_holiday_priced_service_dates
        assignments = _select_assignments(cursor, generation, lock)
        financial_days = load_holiday_priced_service_dates(
            cursor, int(generation["id"]), assignments, int(order_row["service_days"]),
            Decimal(str(order_row["service_hours_per_day"])), lock=lock,
            **({"service_day_quotas": tuple(plan.quota for plan in _order_plans_from_row(order_row)),
                "include_service_hours": True, "confirmed_plan_shortening": shortened}
               if _order_plans_from_row(order_row) else {}),
        )
        days = (_financial_charge_days(financial_days) if adjusted is not None
                else _charge_days_with_holiday_provenance(days, financial_days))
    elif adjusted is not None:
        days = _financial_charge_days(adjusted)
    return days


def _planned_pricing_charge_days(
    order: Mapping[str, Any], dates: tuple[date, ...],
) -> tuple[ClientChargeDay, ...]:
    if not dates:
        start_date = order.get("start_date")
        service_days = order.get("service_days")
        if start_date is None:
            raise ValueError("order_terms_start_date_required")
        if service_days is None:
            raise ValueError("order_terms_service_days_required")
        dates = tuple(start_date + timedelta(days=i) for i in range(int(service_days)))
    return tuple(ClientChargeDay(value, False) for value in dates)


@dataclass(frozen=True, slots=True)
class BatchClientPricingService:
    effective: tuple[Mapping[str, Any], ...]
    committed: tuple[date, ...]
    confirmed: tuple[date, ...]
    holidays: "BatchHolidayServiceDates | None"
    financial_slices: tuple[FinancialServiceSlice, ...] | None = None
    financial_slice_error: ValueError | None = None


def load_case_list_service_facts(
    connection: Any, orders: Mapping[str, Mapping[str, Any]],
) -> dict[str, BatchClientPricingService]:
    from infrastructure.mysql.service_date_adjustment_repository import load_batch_holiday_service_dates

    if not orders:
        return {}
    scheduled_cases = tuple(case_no for case_no, row in orders.items() if row["valid_generation_id"] is not None)
    schedules: dict[int, list[Mapping[str, Any]]] = {}
    committed: dict[str, list[date]] = {}
    confirmed: dict[str, list[date]] = {}
    with connection.cursor() as cursor:
        if scheduled_cases:
            marks = ",".join("%s" for _ in scheduled_cases)
            cursor.execute(
                "SELECT s.id,s.generation_id,s.assignment_id,s.staff_id,s.work_date,s.is_work_day,"
                "s.effective_marker,s.service_hours_override FROM scheduling_generations g "
                "JOIN staff_schedule s ON s.generation_id=g.id "
                f"WHERE g.case_no IN ({marks}) ORDER BY s.work_date,s.id",
                scheduled_cases,
            )
            for row in cursor.fetchall():
                schedules.setdefault(int(row["generation_id"]), []).append(row)
        effective = {
            case_no: tuple(row for row in schedules.get(order["valid_generation_id"], ()) if row["effective_marker"] == 1)
            for case_no, order in orders.items()
        }
        needs_dates = tuple(case_no for case_no, rows in effective.items() if not any(row["is_work_day"] for row in rows))
        if needs_dates:
            marks = ",".join("%s" for _ in needs_dates)
            cursor.execute(
                "SELECT case_no,service_date,is_confirmed FROM ("
                "SELECT commitment.case_no,day.service_date,0 AS is_confirmed,day.id AS ordinal "
                "FROM precontract_service_commitment_days day "
                "JOIN precontract_service_commitments commitment ON commitment.id=day.commitment_id "
                f"WHERE commitment.case_no IN ({marks}) AND NOT EXISTS (SELECT 1 "
                "FROM precontract_service_commitment_events event WHERE event.commitment_id=commitment.id) "
                "UNION ALL SELECT version.case_no,day.service_date,1 AS is_confirmed,day.ordinal "
                "FROM confirmed_service_date_versions version JOIN confirmed_service_date_days day "
                f"ON day.confirmed_version_id=version.id WHERE version.case_no IN ({marks}) AND version.is_current=1 "
                ") service_days "
                "ORDER BY is_confirmed,CASE WHEN is_confirmed=0 THEN service_date END,ordinal",
                (*needs_dates, *needs_dates),
            )
            for row in cursor.fetchall():
                grouped = confirmed if row["is_confirmed"] else committed
                grouped.setdefault(str(row["case_no"]), []).append(row["service_date"])

    holiday_cases = tuple(case_no for case_no in scheduled_cases if not orders[case_no]["holiday_excluded"])
    ordered_cases = tuple(case_no for case_no in scheduled_cases if (
        orders[case_no].get("ordered_service_plans") or orders[case_no].get("ordered_service_plans_json") is not None
    ))
    # Exact current generation receipts take precedence over legacy date-only
    # replay. Do not run the legacy owner barrier for verified handovers.
    slices_by_case = {}
    slice_errors = {}
    if ordered_cases:
        from infrastructure.mysql.terms_financial_slices import load_current_financial_slices
        with connection.cursor() as cursor:
            for case_no in ordered_cases:
                try:
                    slices = load_current_financial_slices(
                        cursor, case_no, int(orders[case_no]["valid_generation_id"]), lock=False)
                except ValueError as error:
                    # Preserve each case's typed validation failure without
                    # breaking other rows or silently using physical pricing.
                    slice_errors[case_no] = error
                else:
                    if slices is not None:
                        slices_by_case[case_no] = slices
    holiday_slice_cases = tuple(case_no for case_no in slices_by_case if case_no in holiday_cases)
    if holiday_slice_cases:
        from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
        dates = tuple(part.effective_date for case_no in holiday_slice_cases for part in slices_by_case[case_no])
        calendar = MySqlSchedulingHolidayQuery(connection).query(min(dates), max(dates), lock=False)
        enabled = tuple(day.holiday_date for day in calendar.holidays if day.is_double_pay_default)
        for case_no in holiday_slice_cases:
            slices_by_case[case_no] = project_financial_slice_holidays(slices_by_case[case_no], enabled)
    attribution_cases = tuple(case_no for case_no in dict.fromkeys((*holiday_cases, *ordered_cases))
                              if case_no not in slices_by_case and case_no not in slice_errors)
    ordered_cases = tuple(case_no for case_no in ordered_cases
                          if case_no not in slices_by_case and case_no not in slice_errors)
    holidays = load_batch_holiday_service_dates(
        connection, attribution_cases, schedules,
        **({"receipt_case_nos": ordered_cases, "include_holidays": bool(holiday_cases)} if ordered_cases else {}),
    )
    return {
        case_no: BatchClientPricingService(
            effective[case_no], tuple(committed.get(case_no, ())), tuple(confirmed.get(case_no, ())),
            holidays if case_no in attribution_cases else None, slices_by_case.get(case_no),
            slice_errors.get(case_no),
        )
        for case_no in orders
    }


def client_pricing_charge_days_from_batch(
    order: Mapping[str, Any], source: BatchClientPricingService, *, allow_planned: bool,
) -> tuple[ClientChargeDay, ...]:
    case_no = str(order["case_no"])
    _scheduling_aggregate_from_row(case_no, order if order["scheduling_case_no"] is not None else None)
    generation_id = order["effective_generation_id"]
    if generation_id is not None and order["valid_generation_id"] is None:
        raise ValueError("scheduling_effective_generation_invalid")
    if source.financial_slice_error is not None:
        raise source.financial_slice_error
    if source.financial_slices is not None:
        return _slice_charge_days(source.financial_slices, include_holidays=not order.get("holiday_excluded", False))
    days = _effective_charge_days(source.effective)
    if not days:
        if not allow_planned:
            return ()
        days = (
            tuple(ClientChargeDay(day, False) for day in source.committed)
            if source.committed else _planned_pricing_charge_days(order, source.confirmed)
        )
    if generation_id is not None and source.holidays is not None:
        plans = _order_plans_from_row(order)
        if plans and any(row["is_work_day"] for row in source.effective):
            from infrastructure.mysql.pricing_configuration_repository import CaseListPricingFacts
            shortened = CaseListPricingFacts(order, None, None).shortening is not None
            adjusted = source.holidays.adjusted_priced_days(
                int(generation_id), tuple(plan.quota for plan in plans), source.effective,
                confirmed_plan_shortening=shortened, include_holidays=not order.get("holiday_excluded", False),
                financial_service_days=int(order["service_days"]) if shortened else None,
            )
            if adjusted is not None:
                return _financial_charge_days(adjusted)
        if order.get("holiday_excluded", False):
            return days
        rows = source.holidays.priced_days(
            int(generation_id), int(order["service_days"]),
            Decimal(str(order["service_hours_per_day"])), source.effective,
            **({"service_day_quotas": tuple(plan.quota for plan in _order_plans_from_row(order))}
               if _order_plans_from_row(order) else {}),
        )
        days = _charge_days_with_holiday_provenance(days, rows)
    return days


def _committed_charge_days(cursor, case_no, lock):
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT day.service_date FROM precontract_service_commitment_days day "
        "JOIN precontract_service_commitments commitment ON commitment.id=day.commitment_id "
        "WHERE commitment.case_no=%s AND NOT EXISTS (SELECT 1 "
        "FROM precontract_service_commitment_events event "
        "WHERE event.commitment_id=commitment.id) "
        "ORDER BY day.service_date,day.id" + lock_clause,
        (case_no,),
    )
    return tuple(
        ClientChargeDay(row["service_date"], False)
        for row in cursor.fetchall()
    )


def load_locked_facts(
    cursor: Any,
    case_no: str,
    preflight_staff_ids: tuple[int, ...],
    after_staff_lock: Callable[[Any], None] | None = None,
    *, office_first_schedule=False, freeze_payroll_if_intervened: bool = False,
) -> TermsWorkflowFacts:
    assemble = lock_terms_facts_for_apply(
        cursor, case_no, preflight_staff_ids, office_first_schedule=office_first_schedule,
        freeze_payroll_if_intervened=freeze_payroll_if_intervened,
    )
    if after_staff_lock is not None:
        after_staff_lock(cursor)
    return assemble()


def lock_terms_facts_for_apply(
    cursor: Any,
    case_no: str,
    preflight_staff_ids: tuple[int, ...],
    *,
    office_first_schedule: bool = False,
    freeze_payroll_if_intervened: bool = False,
) -> Callable[[], TermsWorkflowFacts]:
    """Keep the lock order while separating it from downstream fact assembly."""
    order_row = select_order(cursor, case_no, lock=True)
    aggregate_row = select_scheduling_aggregate(cursor, case_no, lock=True)
    lock_staff_mutexes(cursor, preflight_staff_ids)

    def assemble() -> TermsWorkflowFacts:
        return _assemble_facts(
            cursor, order_row, aggregate_row, lock=True, office_first_schedule=office_first_schedule,
            freeze_payroll_if_intervened=freeze_payroll_if_intervened,
        )

    return assemble


def load_actual_start_locked_facts(
    cursor: Any, case_no: str, preflight_staff_ids: tuple[int, ...],
) -> TermsWorkflowFacts:
    order_row = select_order(cursor, case_no, lock=True)
    aggregate_row = select_scheduling_aggregate(cursor, case_no, lock=True)
    lock_staff_mutexes(cursor, preflight_staff_ids)
    return _assemble_facts(
        cursor, order_row, aggregate_row, lock=True,
        omit_payroll_details=True,
    )


def load_terms_locked_facts(
    cursor: Any,
    case_no: str,
    preflight_staff_ids: tuple[int, ...],
    after_staff_lock: Callable[[Any], None] | None = None,
    proposed_terms: OrderTerms | None = None,
    floor_fee_correction: bool = False,
    allow_started_service_change: bool = False,
    has_replacement_service_dates: bool = False,
) -> TermsWorkflowFacts:
    """Lock the current Terms impact set without requiring unrelated roots."""

    order_row = select_order(cursor, case_no, lock=True)
    aggregate_row = select_scheduling_aggregate(cursor, case_no, lock=True)
    lock_staff_mutexes(cursor, preflight_staff_ids)
    if after_staff_lock is not None:
        after_staff_lock(cursor)
    return _assemble_facts(
        cursor,
        order_row,
        aggregate_row,
        lock=True,
        omit_preassignment_downstream=True,
        proposed_terms=proposed_terms,
        floor_fee_correction=floor_fee_correction,
        allow_started_service_change=allow_started_service_change,
        has_replacement_service_dates=has_replacement_service_dates,
    )


def select_order(cursor: Any, case_no: str, *, lock: bool, include_service_mode: bool = False) -> Mapping[str, Any]:
    lock_clause = " FOR UPDATE" if lock else ""
    query = (_ORDER_SELECT + ",clients.service_type AS service_mode" + _ORDER_FROM + " WHERE o.case_no=%s"
             if include_service_mode else _ORDER_SQL)
    cursor.execute(query + lock_clause, (case_no,))
    order_row = cursor.fetchone()
    if not isinstance(order_row, Mapping):
        raise ValueError("order_not_found")
    if order_row.get("pricing_override_event_id") is not None:
        from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans

        plans = load_case_ordered_service_plans(cursor, order_row, lock=lock)
        if plans:
            return dict(order_row, ordered_service_plans=plans)
    return order_row


def select_scheduling_aggregate(
    cursor: Any,
    case_no: str,
    *,
    lock: bool,
) -> Mapping[str, Any]:
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(_SCHEDULING_AGGREGATE_SQL + lock_clause, (case_no,))
    return _scheduling_aggregate_from_row(case_no, cursor.fetchone())


def select_scheduling_aggregate_batch(
    connection: Any, case_nos: tuple[str, ...], *,
    preloaded_orders: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Mapping[str, Any] | ValueError]:
    if not case_nos:
        return {}
    if preloaded_orders is None:
        marks = ",".join("%s" for _ in case_nos)
        with connection.cursor() as cursor:
            cursor.execute(
                _SCHEDULING_AGGREGATE_SELECT + f" WHERE case_no IN ({marks})", case_nos,
            )
            rows = {str(row["case_no"]): row for row in cursor.fetchall()}
    else:
        rows = {
            case_no: {field: row[field] for field in (
                "case_no", "aggregate_version", "generation_counter", "effective_generation_id",
            )}
            for case_no, row in preloaded_orders.items() if row["scheduling_case_no"] is not None
        }
    result: dict[str, Mapping[str, Any] | ValueError] = {}
    for case_no in case_nos:
        try:
            result[case_no] = _scheduling_aggregate_from_row(case_no, rows.get(case_no))
        except ValueError as error:
            result[case_no] = error
    return result


def _scheduling_aggregate_from_row(
    case_no: str, aggregate_row: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    if not isinstance(aggregate_row, Mapping):
        return _empty_scheduling_aggregate(case_no)
    _validate_scheduling_aggregate_state(aggregate_row)
    return aggregate_row


def preflight_staff_ids(cursor: Any, case_no: str) -> tuple[int, ...]:
    cursor.execute(_PREFLIGHT_STAFF_SQL, (case_no, case_no))
    return tuple(sorted({int(row["staff_id"]) for row in cursor.fetchall()}))


def lock_staff_mutexes(cursor: Any, staff_ids: tuple[int, ...]) -> None:
    if staff_ids != tuple(sorted(set(staff_ids))):
        raise ValueError("staff mutex ids must be canonical")
    if not staff_ids:
        return
    placeholders = ",".join("%s" for _ in staff_ids)
    cursor.execute(
        f"SELECT id FROM staff WHERE id IN ({placeholders}) ORDER BY id FOR UPDATE",
        staff_ids,
    )
    locked_ids = tuple(int(row["id"]) for row in cursor.fetchall())
    if locked_ids != staff_ids:
        raise ValueError("scheduling_staff_not_found")


def _ordered_plan_options(cursor, order_row):
    from infrastructure.mysql.pricing_configuration_repository import load_ordered_plan_options
    return load_ordered_plan_options(cursor, order_row)


def _prepare_ordered_terms(cursor, order_row, current, proposed, *, lock):
    """Bind requested rates to the case before planning any downstream impacts."""
    if proposed is None or current is None:
        return proposed, None
    existing = _order_plans_from_row(order_row)
    choices = proposed.ordered_pricing_choices
    if not choices:
        if not existing:
            return proposed, None
        if proposed.service_days != current.service_days or proposed.service_hours_per_day != current.service_hours_per_day:
            raise ValueError("pricing_service_plan_days_mismatch")
        return replace(proposed, service_day_quotas=current.service_day_quotas,
                       ordered_pricing_choices=current.ordered_pricing_choices), None
    if existing and choices == current.ordered_pricing_choices:
        return proposed, None
    from infrastructure.mysql.pricing_configuration_repository import load_ordered_plan_authorities
    entitlement, policy, twins = load_ordered_plan_authorities(cursor, order_row, lock=lock)
    if entitlement is None:
        raise ValueError("pricing_service_plan_entitlement_mismatch")
    plans = resolve_ordered_pricing_plan_choices(choices, entitlement, policy, twins=twins)
    proposed = replace(proposed, ordered_pricing_choices=tuple(ServicePricingPlanChoice.from_snapshot(plan) for plan in plans),
                       service_day_quotas=tuple(plan.quota for plan in plans))
    change = (OrderedPricingChange(int(order_row["pricing_revision"]), entitlement, plans)
              if plans != existing else None)
    return proposed, change


# Kept cohesive because every reader must share one locking snapshot.
def _assemble_facts(
    cursor: Any,
    order_row: Mapping[str, Any],
    aggregate_row: Mapping[str, Any],
    *,
    lock: bool,
    omit_preassignment_downstream: bool = False,
    omit_payroll_details: bool = False,
    freeze_payroll_if_intervened: bool = False,
    proposed_terms: OrderTerms | None = None,
    office_first_schedule: bool = False,
    floor_fee_correction: bool = False,
    allow_started_service_change: bool = False,
    has_replacement_service_dates: bool = False,
) -> TermsWorkflowFacts:
    current_order = _order_facts(order_row) if proposed_terms is not None else None
    proposed_terms, ordered_pricing_change = _prepare_ordered_terms(
        cursor, order_row, current_order.terms if current_order is not None else None, proposed_terms, lock=lock,
    )
    if (proposed_terms is not None and current_order is not None
            and (current_order.service_data_locked or current_order.historical_service_completed)
            and is_unique_cooking_requirement_correction(current_order.terms, proposed_terms)
            and (not current_order.historical_terms_correction_available
                or current_order.terms.requires_cooking != proposed_terms.requires_cooking)):
        generation = _select_generation(cursor, aggregate_row, lock)
        versions = _registry_terms_facts(cursor, order_row, aggregate_row, generation, lock=lock)
        finance = (HistoricalFinancialVersions(versions.client_finance_version, None)
                   if versions.client_finance_version is not None else None)
        payroll = (HistoricalFinancialVersions(0, versions.payroll_version)
                   if versions.payroll_version is not None else None)
        facts = _facts_from_rows(order_row, aggregate_row, generation, (), (), finance, payroll,
            _load_lifecycle(cursor, order_row, lock), None, ())
        return replace(facts, prepared_order_terms=proposed_terms) if proposed_terms.ordered_pricing_choices else facts
    historical_in_service_floor_fee = (
        current_order is not None and proposed_terms is not None
        and current_order.is_historical_in_service_floor_fee_change(proposed_terms)
    )
    historical_closed_statuses = ('歷史訂單－服務完成', '歷史訂單－帳務完成')
    if omit_preassignment_downstream and (
        str(order_row.get('status')) in historical_closed_statuses or historical_in_service_floor_fee
    ):
        if ordered_pricing_change is not None:
            raise ValueError("historical_terms_scheduling_change_conflict")
        cursor.execute("SELECT COLUMN_TYPE FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='order_terms_apply_receipts' AND column_name='lifecycle_status'")
        column = cursor.fetchone()
        receipt_statuses = ((str(OrderLifecycleStatus.HISTORICAL_IN_SERVICE),)
                            if historical_in_service_floor_fee else historical_closed_statuses)
        if column is None or any(status not in column['COLUMN_TYPE'] for status in receipt_statuses):
            raise ValueError('historical_floor_fee_schema_upgrade_required')
        from infrastructure.mysql.pricing_configuration_repository import (
            historical_deposit_floor_fee_plan,
            historical_terms_accounting_plan,
            include_historical_payroll_floor_fee,
        )
        terms = proposed_terms if proposed_terms is not None else _order_facts(order_row).terms
        generation = _select_generation(cursor, aggregate_row, lock)
        schedule_rows = ()
        if current_order is not None and current_order.historical_terms_correction_available and not floor_fee_correction:
            schedule_rows = _select_schedules(cursor, generation, lock)
            registry = _registry_terms_facts(cursor, order_row, aggregate_row, generation, lock=lock)
            plan = historical_terms_accounting_plan(
                cursor, order_row, current_order.terms, terms,
                client_version=registry.client_finance_version,
                payroll_version=registry.payroll_version, lock=lock,
            )
            finance = (HistoricalFinancialVersions(registry.client_finance_version, None)
                       if registry.client_finance_version is not None else None)
            payroll_version = plan.payroll_version if plan is not None else registry.payroll_version
            payroll = HistoricalFinancialVersions(0, payroll_version) if payroll_version is not None else None
        else:
            plan = historical_deposit_floor_fee_plan(cursor, order_row, terms.floor_fee, lock=lock)
            if current_order is not None:
                plan = include_historical_payroll_floor_fee(
                    cursor, order_row, current_order.terms, terms, plan, lock=lock,
                )
            finance = HistoricalFinancialVersions(plan.client_version, None)
            payroll = (HistoricalFinancialVersions(0, plan.payroll_version)
                       if plan.payroll_version is not None else None)
        facts = _facts_from_rows(order_row, aggregate_row, generation, (), schedule_rows, finance, payroll,
            _load_lifecycle(cursor, order_row, lock), None, ())
        return replace(facts, historical_correction=plan)
    generation_row = _select_generation(cursor, aggregate_row, lock)
    assignment_rows = _select_assignments(cursor, generation_row, lock)
    schedule_rows = _select_schedules(cursor, generation_row, lock)
    confirmed_service_date_version, confirmed_service_dates = (
        _select_confirmed_service_dates(cursor, str(order_row["case_no"]), lock)
    )
    accounting_frozen = False
    started_volume_candidate = bool(
        omit_preassignment_downstream and assignment_rows and proposed_terms is not None
        and order_row.get("status") == OrderLifecycleStatus.IN_SERVICE
        and (allow_started_service_change or proposed_terms.service_days < int(order_row["service_days"]))
    )
    early_end_allowed = None
    protected_payroll_ids = frozenset()
    if omit_preassignment_downstream and not assignment_rows:
        client_finance = None
        payroll = None
        current_terms = current_order.terms if current_order is not None else None
        service_time_only_changed = (
            current_terms is not None
            and proposed_terms is not None
            and current_terms.service_time != proposed_terms.service_time
            and replace(current_terms, service_time=proposed_terms.service_time) == proposed_terms
        )
        if not service_time_only_changed:
            payment_inputs_changed = (
                current_terms is not None
                and proposed_terms is not None
                and payment_terms_inputs_changed(current_terms, proposed_terms)
            )
            finance_present = _validate_preassignment_downstream_state(
                cursor,
                str(order_row["case_no"]),
                lock,
                # Pure replacement checks the existing amount/history boundary
                # without constructing a new obligation amount candidate.
                allow_client_obligations=(payment_inputs_changed or (
                    has_replacement_service_dates and confirmed_service_date_version is not None
                    and order_row.get("status") == OrderLifecycleStatus.DISCUSSION
                )),
            )
            if finance_present and payment_inputs_changed:
                client_finance = _load_client_finance(cursor, order_row, lock)
    else:
        client_finance = _load_client_finance(cursor, order_row, lock)
        case_no = str(order_row["case_no"])
        accounting_frozen = freeze_payroll_if_intervened and _is_accounting_frozen(cursor, case_no, lock)
        payroll = (
            _load_payroll_version(
                cursor, case_no, staff_payment_due_date=order_row.get("staff_payment_due_date"),
                lock=lock and accounting_frozen,
            )
            if omit_payroll_details or (accounting_frozen and not started_volume_candidate)
            else _load_payroll(cursor, order_row, assignment_rows, lock)
        )
    lifecycle = _load_lifecycle(cursor, order_row, lock)
    if client_finance is not None:
        lifecycle = replace(
            lifecycle,
            deposit_gate_override_active=client_finance.deposit_gate_override_active,
        )
    if lock and generation_row is not None:
        _lock_dated_occupancy(cursor, generation_row)
    if office_first_schedule:
        dated_assignments = _service_dates_by_assignment(schedule_rows)
        assignment_rows = tuple(row for row in assignment_rows if row["id"] in dated_assignments)
    if started_volume_candidate and client_finance is not None and not omit_payroll_details:
        from infrastructure.mysql.accounting_freeze import (
            classify_staff_obligation_mutability, has_client_manual_override, has_root_accounting_marker,
        )
        from infrastructure.mysql.full_subsidy_client_cash import load_full_subsidy_client_cash

        case_no = client_finance.case_no
        cash = load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no)
        early_end_allowed = (
            not has_root_accounting_marker(cursor, case_no, lock=lock)
            and not has_client_manual_override(cursor, case_no, lock=lock)
            and cash is not None and not cash.unsupported_history
        )
        if early_end_allowed:
            client_finance = replace(client_finance, full_subsidy_client_cash=cash)
            client_finance = load_confirmed_split_cash_for_service_change(
                cursor, client_finance, lock=lock, early_end=True,
                current_order_version=order_row["lifecycle_version"],
                current_scheduling_version=aggregate_row["aggregate_version"],
            )
            mutability = classify_staff_obligation_mutability(cursor, case_no, lock=lock)
            protected_payroll_ids = frozenset(
                identity for identity, decision in mutability.obligations.items() if not decision.mutable
            )
    elif (omit_preassignment_downstream and assignment_rows and not omit_payroll_details
            and client_finance is not None and proposed_terms is not None
            and proposed_terms.service_days < int(order_row["service_days"])):
        client_finance = load_confirmed_split_cash_for_service_change(cursor, client_finance, lock=lock)
    if generation_row is not None and (client_finance is not None or isinstance(payroll, PayrollTermsSourceFacts)):
        slices = _ordered_current_financial_slices(cursor, order_row, generation_row, lock)
        original_floor_fees = None
        # A started-service shortening can be the first owner-changing
        # operation after Step 5 split/merge. Resolve its original-day ledger
        # from active adjustment receipts before the candidate is built.
        if (slices is None and started_volume_candidate and proposed_terms is not None
                and proposed_terms.service_days < int(order_row["service_days"])
                and _order_plans_from_row(order_row)):
            slices, original_floor_fees = _initial_ordered_adjustment_slices(
                cursor, current_order or _order_facts(order_row), generation_row,
                assignment_rows, schedule_rows, lock=lock, include_floor=True)
        if slices is not None:
            if client_finance is not None:
                slices = project_financial_slice_holidays(slices, client_finance.double_pay_dates)
                client_finance = replace(client_finance, financial_service_slices=slices)
            elif is_holiday_pricing_excluded(cursor, order_row, lock=lock):
                slices = project_financial_slice_holidays(slices, ())
            else:
                slices = load_financial_slice_holidays(cursor.connection, slices, lock=lock)
            if isinstance(payroll, PayrollTermsSourceFacts):
                if original_floor_fees is None:
                    if _integer_ntd(order_row["floor_fee"]):
                        from infrastructure.mysql.terms_financial_slices import load_current_financial_floor_fees
                        original_floor_fees = load_current_financial_floor_fees(
                            cursor, str(order_row["case_no"]), int(generation_row["id"]), lock=lock)
                    if original_floor_fees is None:
                        original_floor_fees = ()
                if _integer_ntd(order_row["floor_fee"]) and not original_floor_fees:
                    raise ValueError("payroll_financial_slice_floor_fee_basis_required")
                payroll = replace(payroll, financial_service_slices=slices,
                                  original_assignment_floor_fees=original_floor_fees)
    if ordered_pricing_change is not None:
        if client_finance is not None:
            client_finance = replace(client_finance, pricing=ordered_pricing_change.entitlement,
                                     ordered_pricing_plans=ordered_pricing_change.plans)
        if payroll is not None and hasattr(payroll, "ordered_pricing_plans"):
            payroll = replace(payroll, pricing_entitlement=ordered_pricing_change.entitlement,
                              ordered_pricing_plans=ordered_pricing_change.plans)
    facts = _facts_from_rows(
        order_row,
        aggregate_row,
        generation_row,
        assignment_rows,
        schedule_rows,
        client_finance,
        payroll,
        lifecycle,
        confirmed_service_date_version,
        confirmed_service_dates,
    )
    if (omit_preassignment_downstream and not assignment_rows and client_finance is not None
            and proposed_terms is not None and confirmed_service_date_version is None):
        projected_dates = _load_preassignment_finance_service_dates(
            cursor, str(order_row["case_no"]), proposed_terms, lock=lock,
        )
        facts = replace(facts, preassignment_finance_service_dates=projected_dates)
    if proposed_terms is not None and proposed_terms.ordered_pricing_choices:
        facts = replace(facts, prepared_order_terms=proposed_terms, ordered_pricing_change=ordered_pricing_change)
    if omit_preassignment_downstream and assignment_rows and not omit_payroll_details:
        accounting_frozen = _is_accounting_frozen(cursor, str(order_row["case_no"]), lock)
    if early_end_allowed is not None:
        return replace(facts, accounting_frozen=accounting_frozen,
                       early_end_reconciliation_allowed=early_end_allowed,
                       protected_payroll_obligation_ids=protected_payroll_ids)
    return replace(facts, accounting_frozen=True) if accounting_frozen else facts


def _load_preassignment_finance_service_dates(cursor, case_no, proposed_terms, *, lock):
    # This is the same candidate calendar resolver used by matching/contract.
    # The caller already read confirmation; this branch has none.
    cursor.execute(
        "SELECT o.custom_rest_dates,c.service_type FROM orders o "
        "JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s" + _lock_clause(lock),
        (case_no,),
    )
    calendar = cursor.fetchone()
    if not isinstance(calendar, Mapping):
        raise ValueError("order_not_found")
    from infrastructure.mysql.contract_full_preview_repository import resolve_authoritative_precontract_service_dates
    return resolve_authoritative_precontract_service_dates(
        cursor,
        {"case_no": case_no, "start_date": proposed_terms.planned_start_date,
         "service_days": proposed_terms.service_days, **calendar},
        lock=lock, prefer_confirmed_dates=False,
    )


def _is_accounting_frozen(cursor: Any, case_no: str, lock: bool) -> bool:
    from infrastructure.mysql.accounting_freeze import is_case_accounting_intervened

    return is_case_accounting_intervened(cursor, case_no, lock=lock)


@dataclass(frozen=True, slots=True)
class _UnchangedPayrollFacts(ActualStartPayrollVersionFacts):
    staff_payment_due_date: date | None


def _load_payroll_version(cursor, case_no, *, staff_payment_due_date: date | None, lock: bool):
    cursor.execute(
        "SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s" + (" FOR UPDATE" if lock else ""),
        (case_no,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("payroll_bootstrap_required")
    return _UnchangedPayrollFacts(int(row["aggregate_version"]), staff_payment_due_date)


def _validate_preassignment_downstream_state(
    cursor, case_no: str, lock: bool, *, allow_client_obligations: bool = False,
) -> bool:
    client_account_present = _row_exists(
        cursor,
        "SELECT case_no FROM client_finance_accounts WHERE case_no=%s",
        case_no,
        lock,
    )
    client_terms_present = _row_exists(
        cursor,
        "SELECT case_no FROM client_payment_terms WHERE case_no=%s",
        case_no,
        lock,
    )
    if client_account_present != client_terms_present:
        raise ValueError("invalid_client_finance_facts")
    if _row_exists(
        cursor,
        "SELECT obligation_identity FROM client_obligations WHERE case_no=%s",
        case_no,
        lock,
    ) and not (allow_client_obligations and client_account_present):
        raise ValueError("preassignment_client_finance_obligation_conflict")

    payroll_account_present = _row_exists(
        cursor,
        "SELECT case_no FROM payroll_case_accounts WHERE case_no=%s",
        case_no,
        lock,
    )
    payroll_policy_present = _row_exists(
        cursor,
        "SELECT case_no FROM case_payroll_rate_policy_snapshots WHERE case_no=%s",
        case_no,
        lock,
    )
    if payroll_account_present != payroll_policy_present:
        raise ValueError("invalid_payroll_facts")
    if _row_exists(
        cursor,
        "SELECT obligation_identity FROM staff_obligations WHERE case_no=%s",
        case_no,
        lock,
    ):
        raise ValueError("preassignment_payroll_obligation_conflict")
    return client_account_present


def _row_exists(cursor, sql: str, case_no: str, lock: bool) -> bool:
    cursor.execute(sql + _lock_clause(lock), (case_no,))
    return cursor.fetchone() is not None


def _select_confirmed_service_dates(cursor: Any, case_no: str, lock: bool):
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,version FROM confirmed_service_date_versions "
        "WHERE case_no=%s AND is_current=1 AND invalidated_at_utc IS NULL" + lock_clause,
        (case_no,),
    )
    current = cursor.fetchone()
    if not isinstance(current, Mapping):
        return None, ()
    cursor.execute(
        "SELECT service_date FROM confirmed_service_date_days "
        "WHERE confirmed_version_id=%s ORDER BY ordinal" + lock_clause,
        (current["id"],),
    )
    return int(current["version"]), tuple(
        row["service_date"] for row in cursor.fetchall()
    )


def _select_generation(cursor: Any, aggregate_row, lock: bool):
    if aggregate_row["effective_generation_id"] is None:
        return None
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,generation_number FROM scheduling_generations "
        "WHERE id=%s AND case_no=%s AND status='effective'" + lock_clause,
        (
            aggregate_row["effective_generation_id"],
            aggregate_row["case_no"],
        ),
    )
    generation_row = cursor.fetchone()
    if not isinstance(generation_row, Mapping):
        raise ValueError("scheduling_effective_generation_invalid")
    return generation_row


# Historical adoption writes the same assignment root without inventing daily
# schedules. Its latest adopted binding selects that root for the current view.
_CURRENT_ASSIGNMENTS_QUERY_SQL = """
SELECT assignment.id,assignment.staff_id,assignment.assignment_sequence,
       assignment.assigned_start_date,assignment.assigned_end_date
FROM case_staff_assignments assignment
WHERE assignment.case_no=%s AND assignment.status IN ('planned','active','completed')
  AND (assignment.generation_id=%s OR (
       assignment.generation_id IS NULL AND (EXISTS (
           SELECT 1 FROM historical_order_pairing_evidence evidence
           JOIN historical_order_adoption_receipts receipt ON receipt.id=evidence.receipt_id
           JOIN orders historical_order ON historical_order.case_no=receipt.case_no
           WHERE receipt.case_no=assignment.case_no
             AND receipt.outcome='adopted'
             AND receipt.id=(SELECT MAX(latest.id) FROM historical_order_adoption_receipts latest
                             WHERE latest.case_no=assignment.case_no AND latest.outcome='adopted')
             AND evidence.assignment_id=assignment.id AND evidence.staff_id=assignment.staff_id
             AND historical_order.status IN ('歷史訂單－服務中','歷史訂單－服務完成','歷史訂單－帳務完成')
       ) OR EXISTS (
           SELECT 1 FROM historical_service_day_projections projection
           JOIN historical_service_day_items item ON item.event_id=projection.current_event_id
           JOIN orders historical_order ON historical_order.case_no=projection.case_no
           WHERE projection.case_no=assignment.case_no
             AND item.assignment_id=assignment.id AND item.staff_id=assignment.staff_id
             AND historical_order.status IN ('歷史訂單－服務中','歷史訂單－服務完成','歷史訂單－帳務完成')
       ))))
ORDER BY assignment.assignment_sequence,assignment.id
"""


def select_current_assignments(cursor: Any, case_no: str, effective_generation_id: int | None):
    """Read canonical current assignments without requiring reconstructed schedules."""
    cursor.execute(_CURRENT_ASSIGNMENTS_QUERY_SQL, (case_no, effective_generation_id))
    return tuple(cursor.fetchall())


def _select_assignments(cursor: Any, generation_row, lock: bool):
    if generation_row is None:
        return ()
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,staff_id,assignment_sequence,assigned_start_date,"
        "assigned_end_date FROM case_staff_assignments "
        "WHERE generation_id=%s AND status NOT IN ('cancelled','replaced') "
        "ORDER BY id" + lock_clause,
        (generation_row["id"],),
    )
    return tuple(cursor.fetchall())


def _select_schedules(cursor: Any, generation_row, lock: bool):
    if generation_row is None:
        return ()
    lock_clause = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT id,assignment_id,work_date,is_work_day,service_hours_override "
        "FROM staff_schedule "
        "WHERE generation_id=%s AND effective_marker=1 "
        "ORDER BY work_date,id" + lock_clause,
        (generation_row["id"],),
    )
    return tuple(cursor.fetchall())


def _lock_dated_occupancy(cursor: Any, generation_row) -> None:
    cursor.execute(
        "SELECT id FROM scheduling_buffer_days WHERE generation_id=%s "
        "ORDER BY buffer_date,id FOR UPDATE",
        (generation_row["id"],),
    )
    cursor.fetchall()
    cursor.execute(
        "SELECT staff_id,occupancy_date FROM scheduling_effective_occupancy "
        "WHERE generation_id=%s ORDER BY occupancy_date,staff_id FOR UPDATE",
        (generation_row["id"],),
    )
    cursor.fetchall()


# Kept cohesive because these rows form one immutable cross-Domain snapshot.
def _facts_from_rows(
    order_row,
    aggregate_row,
    generation_row,
    assignment_rows,
    schedule_rows,
    client_finance,
    payroll,
    lifecycle,
    confirmed_service_date_version,
    confirmed_service_dates,
) -> TermsWorkflowFacts:
    service_dates_by_assignment = _service_dates_by_assignment(schedule_rows)
    segments = _segments(assignment_rows, service_dates_by_assignment, schedule_rows)
    official_dates = tuple(
        row["work_date"] for row in schedule_rows if bool(row["is_work_day"])
    )
    return TermsWorkflowFacts(
        order=_order_facts(order_row),
        scheduling=SchedulingGenerationFacts(
            case_no=str(order_row["case_no"]),
            aggregate_version=int(aggregate_row["aggregate_version"]),
            generation_number=(
                int(generation_row["generation_number"])
                if generation_row is not None
                else 0
            ),
            segments=segments,
            service_started=_service_started(
                order_row["actual_start_date"],
                segments,
                order_row["status"],
            ),
        ),
        planned_service_dates=official_dates,
        planned_end_date=order_row["end_date"],
        actual_end_date=order_row.get("actual_end_date"),
        client_finance=client_finance,
        payroll=payroll,
        lifecycle=lifecycle,
        confirmed_service_date_version=confirmed_service_date_version,
        confirmed_service_dates=confirmed_service_dates,
    )


def _empty_scheduling_aggregate(case_no: str) -> dict[str, object]:
    return {
        "case_no": case_no,
        "aggregate_version": 0,
        "generation_counter": 0,
        "effective_generation_id": None,
    }


def _service_started(
    actual_start_date: date | None,
    segments: Sequence[object],
    status: str,
) -> bool:
    return actual_start_date is not None and bool(segments) and status in {
        OrderLifecycleStatus.IN_SERVICE,
        OrderLifecycleStatus.COMPLETED,
        OrderLifecycleStatus.HISTORICAL_IN_SERVICE,
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
        OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
    }


def _validate_scheduling_aggregate_state(aggregate_row) -> None:
    if aggregate_row["effective_generation_id"] is not None:
        return
    if (
        int(aggregate_row["aggregate_version"]) == 0
        and int(aggregate_row["generation_counter"]) == 0
    ):
        return
    raise ValueError("scheduling_generation_conflict")


def _load_client_finance(cursor, order_row, lock, *, historical_registry=False):
    terms_row = _select_client_payment_terms(
        cursor,
        str(order_row["case_no"]),
        lock,
    )
    # The historical registry reads stage amounts directly from the ledger
    # projection, including cases with multiple evidenced rows in a stage.
    obligation_rows = () if historical_registry else _select_client_obligations(
        cursor, str(order_row["case_no"]), lock,
    )
    rate_override = load_explicit_case_service_rate(
        cursor, str(order_row["case_no"]), lock=lock, use_bound_policy_without_start=True,
    )
    source = _client_finance_source(
        terms_row, obligation_rows, rate_override, actual_end_date=order_row.get('actual_end_date'),
    )
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing
    pricing = load_case_pricing(cursor, order_row, lock=lock)
    source = _with_client_pricing(source, pricing)
    source = replace(source, ordered_pricing_plans=_order_plans_from_row(order_row))
    if source.identity_status in {'補助市民', '原住民'} and any(
        item.formal_history_exists for item in source.existing_obligations
    ):
        from infrastructure.mysql.full_subsidy_client_cash import load_full_subsidy_client_cash

        cash = load_full_subsidy_client_cash(cursor, (source.case_no,)).get(source.case_no)
        source = replace(source, full_subsidy_client_cash=cash)
    return replace(source, effective_start_date=order_row.get('actual_start_date'),
                   double_pay_dates=_enabled_holiday_dates(cursor, order_row, lock))


def load_confirmed_split_cash_for_service_change(
    cursor: Any, source: ClientFinanceTermsSourceFacts, *, lock: bool, early_end: bool = False,
    current_order_version: int | None = None, current_scheduling_version: int | None = None,
) -> ClientFinanceTermsSourceFacts:
    """Read the selected scheme without mistaking an inferred scheme for a decision."""
    if early_end:
        from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
        from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount

        plan = MySqlAccountingWorkspaceState(cursor.connection).subsidy_plan(
            source.case_no, for_update=lock,
        )
        selected = plan.selected_scheme
        source = replace(source, early_end_scheme=selected, early_end_scheme_version=plan.version)
        if selected != "split" or source.pricing is None or source.existing_subsidy_return_count:
            return source
        # Cash and root protection were checked in the Terms snapshot.
        # A protected staff installment does not make client history unsafe.
        subsidy = query_case_subsidy_amount(cursor.connection, source.case_no, lock=lock)
        from infrastructure.mysql.payroll_installments import unestablished_split_funding_deferred

        funding_deferred = (
            current_order_version is not None and current_scheduling_version is not None
            and unestablished_split_funding_deferred(
                cursor, source.case_no, plan.version, order_version=current_order_version,
                scheduling_version=current_scheduling_version, lock=lock,
            )
        )
        return replace(source, confirmed_split_subsidy_ntd=subsidy.amount_ntd,
                       early_end_subsidy_manually_controlled=subsidy.manually_controlled,
                       unestablished_split_funding_deferred=funding_deferred)
    if (source.pricing is None or source.existing_subsidy_return_count
            or any(item.manual_amount is not None for item in source.existing_obligations)
            or not any(item.net_receipt_amount and item.net_receipt_amount.amount > 0 for item in source.existing_obligations)):
        return source
    from infrastructure.mysql.accounting_freeze import (
        is_staff_payroll_accounting_frozen, is_subsidy_plan_accounting_frozen,
    )
    from infrastructure.mysql.accounting_workspace_repository import (
        MySqlAccountingWorkspaceState, query_reconciled_subsidy_evidence,
    )
    from infrastructure.mysql.full_subsidy_client_cash import load_full_subsidy_client_cash
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount

    case_no = source.case_no
    state = MySqlAccountingWorkspaceState(cursor.connection)
    if state.subsidy_plan(case_no, for_update=lock).selected_scheme != "split":
        return source
    cursor.execute("SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s"
                   + (" FOR UPDATE" if lock else ""), (case_no,))
    if (cursor.fetchone() is not None or is_staff_payroll_accounting_frozen(cursor, case_no, lock=lock)
            or is_subsidy_plan_accounting_frozen(cursor, case_no, lock=lock)):
        return source
    cash = load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no)
    if cash is None or not cash.can_settle:
        return source
    evidence = query_reconciled_subsidy_evidence(cursor.connection, case_no, for_update=lock)
    if evidence.ambiguous or evidence.customer_refunds or evidence.staff_payouts or evidence.customer_received != cash.net_received_ntd:
        return source
    subsidy = query_case_subsidy_amount(cursor.connection, case_no, lock=lock).amount_ntd
    if subsidy is None or subsidy <= 0:
        return source
    return replace(source, full_subsidy_client_cash=cash, confirmed_split_subsidy_ntd=subsidy)


def _with_client_pricing(
    source: ClientFinanceTermsSourceFacts, pricing: Any,
) -> ClientFinanceTermsSourceFacts:
    if pricing is not None:
        rate = pricing.client.covered if pricing.subsidy_hours > 0 else pricing.client.excess
        source = replace(source, payment_terms=replace(source.payment_terms, client_hourly_rate=MoneyNTD(rate)), pricing=pricing)
    return source


def load_client_stage_obligations_batch(
    connection: Any, case_nos: tuple[str, ...],
) -> dict[str, list[Mapping[str, Any]]]:
    if not case_nos:
        return {}
    marks = ",".join("%s" for _ in case_nos)
    result: dict[str, list[Mapping[str, Any]]] = {}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.case_no," + _CLIENT_OBLIGATIONS_SELECT
            + f"WHERE o.case_no IN ({marks}) " + _CLIENT_OBLIGATIONS_FILTER,
            case_nos,
        )
        for row in cursor.fetchall():
            result.setdefault(str(row["case_no"]), []).append(row)
    return result



def _enabled_holiday_dates(cursor: Any, order_row: Mapping[str, object], lock: bool) -> tuple[date, ...]:
    if is_holiday_pricing_excluded(cursor, order_row, lock=lock):
        return ()
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    calendar = MySqlSchedulingHolidayQuery(cursor.connection).query(date(1000, 1, 1), date.max, lock=lock)
    return tuple(day.holiday_date for day in calendar.holidays if day.is_double_pay_default)

def _select_client_payment_terms(cursor, case_no, lock):
    cursor.execute(
        _CLIENT_PAYMENT_TERMS_SQL + _lock_clause(lock),
        (case_no,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("client_finance_bootstrap_required")
    return row


def _select_client_obligations(cursor, case_no, lock):
    cursor.execute(
        _CLIENT_OBLIGATIONS_SQL + _lock_clause(lock),
        (case_no,),
    )
    return tuple(cursor.fetchall())


def _client_finance_source(
    terms_row, obligation_rows, rate_override=None, *, actual_end_date=None,
):
    correction_net = terms_row.get("formal_correction_net_ntd")
    return ClientFinanceTermsSourceFacts(
        case_no=str(terms_row["case_no"]),
        actual_end_date=actual_end_date,
        formal_correction_net=MoneyNTD(_integer_ntd(correction_net)) if correction_net is not None else None,
        account_version=int(terms_row["aggregate_version"]),
        payment_terms=ClientPaymentTerms(
            int(terms_row["deposit_service_days"]),
            MoneyNTD(
                rate_override.hourly_rate_ntd
                if rate_override is not None
                else _integer_ntd(terms_row["client_hourly_rate_ntd"])
            ),
            terms_row["deposit_due_date"],
            terms_row["first_payment_due_date"],
            terms_row["second_payment_due_date"],
        ),
        double_pay_dates=(),
        existing_obligations=tuple(
            _client_obligation(row) for row in obligation_rows
        ),
        open_nonstage_obligation_count=int(
            terms_row["open_nonstage_obligation_count"]
        ),
        deposit_gate_override_active=bool(
            terms_row.get("deposit_gate_override_active", False)
        ),
        identity_status=(
            str(terms_row["identity_status"])
            if terms_row.get("identity_status") is not None
            else None
        ),
        existing_subsidy_return_count=int(
            terms_row.get("existing_subsidy_return_count") or 0
        ),
    )


def _client_obligation(row):
    stage = PaymentStage(str(row["obligation_type"]))
    if str(row["direction"]) != "receivable_from_client":
        raise ValueError("invalid_client_finance_facts")
    return ExistingClientStageObligation(
        obligation_identity=str(row["obligation_identity"]),
        payment_stage=stage,
        contracted_amount=MoneyNTD(_integer_ntd(row["contracted_amount_ntd"])),
        net_settled_amount=MoneyNTD(_integer_ntd(row["net_settled_amount_ntd"])),
        due_date=row["due_date"],
        is_cancelled=row.get("status") == "cancelled",
        formal_history_exists=bool(row["formal_history_exists"]),
        net_receipt_amount=MoneyNTD(_integer_ntd(row["net_receipt_amount_ntd"])),
        automatic_amount=(MoneyNTD(_integer_ntd(row["automatic_amount_ntd"]))
                          if row["automatic_amount_ntd"] is not None else None),
        manual_amount=(MoneyNTD(_integer_ntd(row["manual_amount_ntd"]))
                       if row["manual_amount_ntd"] is not None else None),
    )


def _load_payroll(cursor, order_row, assignment_rows, lock, *, allow_missing_payroll_rates: bool = False):
    case_no = str(order_row["case_no"])
    account_row = _select_payroll_account(cursor, case_no, lock)
    case_policy = _select_case_payroll_policy(
        cursor,
        case_no,
        lock,
        required=not assignment_rows and not allow_missing_payroll_rates,
    )
    assignment_ids = tuple(int(row["id"]) for row in assignment_rows)
    ancestry = _select_payroll_assignment_ancestry(cursor, case_no, assignment_rows, lock)
    payroll_lineage_ids = tuple(sorted(set(assignment_ids) | {
        ancestor for same_staff in ancestry.values() for ancestor in same_staff
    }))
    rate_rows = _select_assignment_rates(cursor, assignment_ids, lock)
    directly_rated = {int(row["assignment_id"]) for row in rate_rows}
    frozen_leave_ids = _select_frozen_leave_rate_inheritance(
        cursor,
        tuple(assignment_id for assignment_id in assignment_ids
              if assignment_id not in directly_rated and ancestry.get(assignment_id)),
        lock,
    )
    historical_formal_ids = _select_historical_formal_rate_inheritance(
        cursor,
        tuple(identity for identity in assignment_ids if identity not in directly_rated
              and identity not in frozen_leave_ids and ancestry.get(identity)),
        lock,
    )
    inheritance_ids = frozen_leave_ids | historical_formal_ids
    inherited_rate_ids = tuple(sorted({
        ancestor for assignment_id in inheritance_ids for ancestor in ancestry[assignment_id]
    } - directly_rated))
    rate_rows += _select_assignment_rates(cursor, inherited_rate_ids, lock)
    adjustments = _select_payroll_adjustments(cursor, payroll_lineage_ids, lock)
    obligations = _select_staff_obligations(cursor, case_no, lock)
    rate_override = load_explicit_case_service_rate(cursor, case_no, lock=lock)
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing, payroll_tiers
    pricing = load_case_pricing(cursor, order_row, lock=lock)
    source = _payroll_source(
        order_row,
        account_row,
        assignment_rows,
        rate_rows,
        adjustments,
        obligations,
        case_policy,
        rate_override,
        ancestry,
        allow_missing_payroll_rates=allow_missing_payroll_rates,
        frozen_leave_ids=inheritance_ids,
        subsidy_hour_cap=pricing.subsidy_hours if pricing is not None else None,
    )
    if pricing is not None:
        tiers = payroll_tiers(pricing)
        source = replace(source,
            source_terms=tuple(replace(item, hourly_rate=MoneyNTD(tiers.base_rate), tiered=tiers) for item in source.source_terms),
            case_policy=replace(source.case_policy, hourly_rate=MoneyNTD(tiers.base_rate), tiered=tiers) if source.case_policy else None,
            ordered_pricing_plans=_order_plans_from_row(order_row), pricing_entitlement=pricing)
    cursor.execute(
        "SELECT recovery.staff_id,SUM(recovery.remaining_amount_ntd) AS remaining_ntd "
        "FROM staff_overpayment_recoveries recovery "
        "WHERE recovery.status IN ('open','partially_recovered') "
        "AND EXISTS ("
        "  SELECT 1 FROM staff_obligations o "
        "  WHERE o.case_no=%s "
        "  AND JSON_CONTAINS(recovery.source_obligation_identities, JSON_QUOTE(o.obligation_identity))"
        ") "

        "GROUP BY recovery.staff_id" + _lock_clause(lock), (case_no,),
    )
    recovery_balances = tuple(
        PayrollRecoveryBalance(int(row["staff_id"]), MoneyNTD(_integer_ntd(row["remaining_ntd"])))
        for row in cursor.fetchall()
    )
    return replace(
        source,
        double_pay_dates=_enabled_holiday_dates(cursor, order_row, lock),
        recovery_balances=recovery_balances,
    )


def _select_payroll_assignment_ancestry(cursor, case_no, assignments, lock):
    cursor.execute(
        "SELECT lineage.new_assignment_id,lineage.old_assignment_identity,"
        "old.staff_id AS old_staff_id FROM scheduling_rebuild_lineage lineage "
        "JOIN case_staff_assignments current_assignment ON current_assignment.id=lineage.new_assignment_id "
        "JOIN case_staff_assignments old ON lineage.old_assignment_identity=CONCAT('assignment:',old.id) "
        "WHERE current_assignment.case_no=%s AND old.case_no=current_assignment.case_no "
        "ORDER BY lineage.new_assignment_id,lineage.lineage_ordinal" + _lock_clause(lock),
        (case_no,),
    )
    return resolve_payroll_assignment_ancestry(assignments, cursor.fetchall())


def resolve_payroll_assignment_ancestry(assignments, lineage_rows):
    parents = {}
    for row in lineage_rows:
        parents.setdefault(int(row["new_assignment_id"]), []).append((
            int(str(row["old_assignment_identity"]).removeprefix("assignment:")), int(row["old_staff_id"]),
        ))
    result = {}
    for assignment in assignments:
        visited, colors = set(), {}
        pending = [(int(assignment["id"]), False)]
        while pending:
            current, completed = pending.pop()
            if completed:
                colors[current] = "complete"
                continue
            if colors.get(current) == "visiting":
                raise ValueError("payroll_assignment_lineage_invalid")
            if colors.get(current) == "complete":
                continue
            colors[current] = "visiting"
            pending.append((current, True))
            for ancestor, staff_id in parents.get(current, ()):
                # A new caregiver starts a new payment family, even when that
                # person served this case before an intervening replacement.
                if staff_id != int(assignment["staff_id"]):
                    continue
                visited.add(ancestor)
                pending.append((ancestor, False))
        result[int(assignment["id"])] = tuple(sorted(visited))
    return result


def _select_payroll_account(cursor, case_no, lock):
    cursor.execute(
        "SELECT case_no,aggregate_version FROM payroll_case_accounts "
        "WHERE case_no=%s" + _lock_clause(lock),
        (case_no,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise ValueError("payroll_bootstrap_required")
    return row


def _select_case_payroll_policy(cursor, case_no, lock, *, required):
    cursor.execute(
        "SELECT policy_version,policy_kind,hourly_rate_ntd "
        "FROM case_payroll_rate_policy_snapshots WHERE case_no=%s"
        + _lock_clause(lock),
        (case_no,),
    )
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        if required:
            raise ValueError("payroll_case_policy_bootstrap_required")
        return None
    return CasePayrollPolicyTerms(
        str(row["policy_version"]),
        PayrollPolicyKind(str(row["policy_kind"])),
        MoneyNTD(_integer_ntd(row["hourly_rate_ntd"])) if row.get("hourly_rate_ntd") is not None else None,
    )


def _select_frozen_leave_rate_inheritance(cursor, assignment_ids, lock):
    rows = _select_for_assignment_ids(
        cursor,
        "SELECT assignment.id FROM case_staff_assignments assignment "
        "JOIN scheduling_generations generation ON generation.id=assignment.generation_id "
        "JOIN scheduling_leave_substitution_receipts receipt "
        "ON receipt.case_no=generation.case_no "
        "AND receipt.resulting_generation_number=generation.generation_number "
        "AND receipt.resulting_scheduling_version=generation.resulting_aggregate_version "
        "AND receipt.resulting_payroll_version=receipt.expected_payroll_version "
        "WHERE assignment.id IN ({}) ORDER BY assignment.id",
        assignment_ids,
        lock,
    )
    return frozenset(int(row["id"]) for row in rows)


def _select_historical_formal_rate_inheritance(cursor, assignment_ids, lock):
    """Recognize only effective successors from a formal historical attribution receipt."""
    from subsystems.orders.historical_service_accounting_workflow import HISTORICAL_COMPLETED_SCHEDULE_FAMILY

    return frozenset(int(row["id"]) for row in _select_for_assignment_ids(
        cursor,
        "SELECT assignment.id FROM case_staff_assignments assignment "
        "JOIN scheduling_aggregates agg ON agg.case_no=assignment.case_no "
        "AND agg.effective_generation_id=assignment.generation_id "
        "WHERE EXISTS(SELECT 1 FROM scheduling_command_receipts receipt "
        "WHERE receipt.case_no=agg.case_no AND receipt.resulting_generation_id=agg.effective_generation_id "
        f"AND receipt.command_family='{HISTORICAL_COMPLETED_SCHEDULE_FAMILY}') "
        "AND assignment.id IN ({}) ORDER BY assignment.id",
        assignment_ids,
        lock,
    ))


def _select_assignment_rates(cursor, assignment_ids, lock):
    return _select_for_assignment_ids(
        cursor,
        "SELECT rate.assignment_id,rate.policy_version,rate.policy_kind,rate.hourly_rate_ntd,"
        "COALESCE(generation.generation_number,0) AS generation_number "
        "FROM assignment_payroll_rate_snapshots rate "
        "JOIN case_staff_assignments assignment ON assignment.id=rate.assignment_id "
        "LEFT JOIN scheduling_generations generation ON generation.id=assignment.generation_id "
        "WHERE rate.assignment_id IN ({})",
        assignment_ids,
        lock,
    )


def _select_payroll_adjustments(cursor, assignment_ids, lock):
    rows = _select_for_assignment_ids(
        cursor,
        "SELECT a.assignment_id,COALESCE(SUM(a.amount_ntd),0) amount_ntd "
        "FROM payroll_adjustment_allocations a "
        "WHERE a.assignment_id IN ({}) GROUP BY a.assignment_id",
        assignment_ids,
        lock,
    )
    return {
        int(row["assignment_id"]): MoneyNTD(_integer_ntd(row["amount_ntd"]))
        for row in rows
    }


def _select_staff_obligations(cursor, case_no, lock):
    cursor.execute(
        _STAFF_OBLIGATIONS_SQL + _lock_clause(lock),
        (case_no,),
    )
    return tuple(cursor.fetchall())


def _select_for_assignment_ids(cursor, sql_template, assignment_ids, lock):
    if not assignment_ids:
        return ()
    placeholders = ",".join("%s" for _ in assignment_ids)
    cursor.execute(
        sql_template.format(placeholders) + _lock_clause(lock),
        assignment_ids,
    )
    return tuple(cursor.fetchall())


def _payroll_source(
    order_row,
    account_row,
    assignment_rows,
    rate_rows,
    adjustments,
    obligations,
    case_policy,
    rate_override=None,
    ancestry=None,
    *,
    allow_missing_payroll_rates: bool = False,
    frozen_leave_ids: frozenset[int] = frozenset(),
    subsidy_hour_cap: Decimal | None = None,
):
    effective_case_policy = (
        CasePayrollPolicyTerms(
            rate_override.policy_version,
            PayrollPolicyKind(rate_override.policy_kind),
            MoneyNTD(rate_override.hourly_rate_ntd),
        )
        if rate_override is not None
        else case_policy
    )
    rates = {int(row["assignment_id"]): row for row in rate_rows}
    source_terms = []
    for row in assignment_rows:
        assignment_id = int(row["id"])
        same_staff_ancestors = (ancestry or {}).get(assignment_id, ())
        rate = _resolve_assignment_rate(
            assignment_id, rates, same_staff_ancestors,
            inheritance_confirmed=assignment_id in frozen_leave_ids,
        )
        if rate is None:
            if allow_missing_payroll_rates:
                continue
            raise ValueError("payroll_rate_policy_not_found")
        source_terms.append(_source_assignment_terms(
            row, rate, adjustments, effective_case_policy if rate_override is not None else None, same_staff_ancestors,
        ))
    source = PayrollTermsSourceFacts(
        case_no=str(order_row["case_no"]),
        payroll_version=int(account_row["aggregate_version"]),
        source_terms=tuple(source_terms),
        existing_obligations=tuple(
            _staff_obligation(row) for row in obligations
        ),
        staff_payment_due_date=order_row["staff_payment_due_date"],
        case_policy=effective_case_policy,
        identity_status=order_row["client_identity_status"],
        project_due_dates=order_row.get("status") in {
            OrderLifecycleStatus.PENDING_COMPLETION, OrderLifecycleStatus.DISCUSSION,
            OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.IN_SERVICE,
            OrderLifecycleStatus.HISTORICAL_IN_SERVICE,
        },
        actual_service_end=order_row.get("actual_end_date"),
        subsidy_hour_cap=subsidy_hour_cap,
    )
    ends_on = order_row.get("effective_end_date") or source.actual_service_end or order_row.get("end_date")
    if source.project_due_dates and ends_on is not None and can_project_unpaid_due_date(source):
        return replace(source, staff_payment_due_date=projected_staff_payment_due_date(
            ends_on, identity_status=source.identity_status, subsidy_hour_cap=subsidy_hour_cap,
            service_days=order_row.get("service_days"), hours_per_day=order_row.get("service_hours_per_day"),
            floor_fee=order_row.get("floor_fee"),
        ))
    return source


def _resolve_assignment_rate(assignment_id, rates, same_staff_ancestors, *, inheritance_confirmed: bool):
    direct = rates.get(assignment_id)
    if direct is not None or not inheritance_confirmed:
        return direct
    # Older verified replacements may lack a snapshot. Inherit only a
    # unique latest snapshot in the same payment family.
    inherited = [rates[ancestor] for ancestor in same_staff_ancestors if ancestor in rates]
    if not inherited:
        return None
    latest_generation = max(int(rate["generation_number"]) for rate in inherited)
    latest = [rate for rate in inherited if int(rate["generation_number"]) == latest_generation]
    return latest[0] if len(latest) == 1 else None


def _source_assignment_terms(
    row, rate, adjustments, rate_override, same_staff_ancestors,
):
    assignment_id = int(row["id"])
    return SourceAssignmentPayrollTerms(
        assignment_id,
        int(row["staff_id"]),
        (
            rate_override.policy_version
            if rate_override is not None
            else str(rate["policy_version"])
        ),
        (
            PayrollPolicyKind(rate_override.policy_kind)
            if rate_override is not None
            else PayrollPolicyKind(str(rate["policy_kind"]))
        ),
        (),
        MoneyNTD(sum(adjustments.get(identity, MoneyNTD(0)).amount
                     for identity in (assignment_id,) + same_staff_ancestors)),
        same_staff_ancestors,
        rate_override.hourly_rate if rate_override else (
            MoneyNTD(_integer_ntd(rate["hourly_rate_ntd"])) if rate.get("hourly_rate_ntd") is not None else None
        ),
    )


def _staff_obligation(row):
    return ExistingStaffObligationTermsFact(
        obligation_identity=str(row["obligation_identity"]),
        source_assignment_id=int(row["assignment_id"]),
        staff_id=int(row["staff_id"]),
        obligation_kind=StaffObligationKind(str(row["obligation_kind"])),
        direction=StaffObligationDirection(str(row["direction"])),
        contractual_amount=MoneyNTD(_integer_ntd(row["contracted_amount_ntd"])),
        outstanding_amount=MoneyNTD(_integer_ntd(row["amount_due_ntd"])),
        paid_net_amount=MoneyNTD(_integer_ntd(row["paid_net_amount_ntd"])),
        payout_history_exists=bool(row["payout_history_exists"]),
        due_date=row["due_date"],
        source_obligation_identity=row.get("source_obligation_identity"),
        historically_settled=bool(row.get("historically_settled", False)),
        confirmed_subsidy_installment_ntd=int(row.get("confirmed_subsidy_installment_ntd") or 0),
        amount_manually_controlled=bool(row.get("amount_manually_controlled")),
    )


def _lock_clause(lock: bool) -> str:
    return " FOR UPDATE" if lock else ""


def _load_lifecycle(cursor, order_row, lock):
    contract_completed = _contract_completed(
        cursor,
        str(order_row["case_no"]),
        lock,
    )
    control_rows = _lifecycle_control_rows(
        cursor,
        str(order_row["case_no"]),
        lock,
    )
    controls = {str(row["control_type"]): row for row in control_rows}
    return OrderLifecycleRootFacts(
        case_no=str(order_row["case_no"]),
        current_status=OrderLifecycleStatus(str(order_row["status"])),
        contract_completed=contract_completed,
        actual_start_date=order_row["actual_start_date"],
        actual_start_reconfirmed=_actual_start_reconfirmed(order_row, controls),
        cancellation_effective=_cancellation_effective(controls),
        service_data_locked=bool(order_row["service_data_locked"]),
        historical_precision_restarted=_historical_precision_restarted(
            cursor,
            str(order_row["case_no"]),
            lock,
        ),
    )


def _contract_completed(cursor, case_no, lock):
    cursor.execute(
        "SELECT id FROM order_contract_flow_events "
        "WHERE case_no=%s AND event_type='contract_completed'"
        + _lock_clause(lock),
        (case_no,),
    )
    return cursor.fetchone() is not None


def is_holiday_pricing_excluded(
    cursor: DictCursor, order_row: Mapping[str, object], *, lock: bool,
) -> bool:
    """A precise restart keeps its historical pricing provenance after establishment."""
    return str(order_row.get("status", "")).startswith("歷史") or _historical_precision_restarted(
        cursor, str(order_row["case_no"]), lock,
    )


def _historical_precision_restarted(cursor, case_no, lock):
    cursor.execute(
        "SELECT id FROM order_lifecycle_state_events "
        "WHERE case_no=%s AND trigger_event='orders_historical_precision_restart' "
        "AND after_status=%s ORDER BY id DESC LIMIT 1"
        + _lock_clause(lock),
        (case_no, OrderLifecycleStatus.ESTABLISHED.value),
    )
    return cursor.fetchone() is not None


def _lifecycle_control_rows(cursor, case_no, lock):
    cursor.execute(
        "SELECT control_type,state,confirmed_start_date "
        "FROM order_lifecycle_control_state "
        "WHERE case_no=%s AND control_type IN "
        "('cancellation','actual_start_reconfirmation') "
        "ORDER BY control_type" + _lock_clause(lock),
        (case_no,),
    )
    return tuple(cursor.fetchall())


def _actual_start_reconfirmed(order_row, controls):
    actual_start_date = order_row["actual_start_date"]
    if actual_start_date is None:
        return False
    control = controls.get("actual_start_reconfirmation")
    if control is None:
        return True
    return (
        str(control["state"]) == "cleared"
        and control["confirmed_start_date"] == actual_start_date
    )


def _cancellation_effective(controls):
    control = controls.get("cancellation")
    return control is not None and str(control["state"]) == "active"


def _service_dates_by_assignment(schedule_rows) -> dict[int, tuple]:
    service_dates: dict[int, list] = {}
    for row in schedule_rows:
        if not bool(row["is_work_day"]):
            continue
        assignment_id = int(row["assignment_id"])
        service_dates.setdefault(assignment_id, []).append(row["work_date"])
    return {
        assignment_id: tuple(dates)
        for assignment_id, dates in service_dates.items()
    }


def _segments(assignment_rows, service_dates_by_assignment, schedule_rows=()):
    ordered_rows = sorted(
        assignment_rows,
        key=lambda row: int(row["assignment_sequence"]),
    )
    overrides = {}
    for row in schedule_rows:
        if bool(row["is_work_day"]) and row.get("service_hours_override") is not None:
            overrides.setdefault(int(row["assignment_id"]), []).append((row["work_date"], int(row["service_hours_override"])))
    return tuple(_segment(row, service_dates_by_assignment, tuple(overrides.get(int(row["id"]), ())), bool(overrides))
                 for row in ordered_rows)


def _segment(row, service_dates_by_assignment, overrides=(), date_adjusted=False) -> EffectiveAssignmentSegment:
    assignment_id = int(row["id"])
    service_dates = service_dates_by_assignment.get(assignment_id, ())
    if not service_dates and not date_adjusted:
        raise ValueError("assignment_service_days_required")
    return EffectiveAssignmentSegment(
        assignment_id=assignment_id,
        staff_id=int(row["staff_id"]),
        sequence=int(row["assignment_sequence"]),
        service_day_count=len(service_dates),
        assigned_start_date=service_dates[0] if date_adjusted and service_dates else row["assigned_start_date"],
        assigned_end_date=service_dates[-1] if date_adjusted and service_dates else row["assigned_end_date"],
        official_service_dates=service_dates,
        service_hours_overrides=overrides,
        date_adjusted=date_adjusted,
    )


def _order_plans_from_row(row: Mapping[str, Any]):
    # The selected event is the authority, not an independently mutable
    # date/volume table. Absent field is the unsegmented legacy path.
    if "ordered_service_plans" in row:
        return row["ordered_service_plans"]
    raw = row.get("ordered_service_plans_json")
    if raw is None:
        return ()
    from infrastructure.mysql.pricing_configuration_repository import ordered_plans_from_payload

    rows = raw if isinstance(raw, list) else json.loads(raw)
    return ordered_plans_from_payload({"ordered_service_plans": rows})


def _order_facts(row: Mapping[str, Any]) -> OrderAggregateFacts:
    for field in ("start_date", "service_days", "service_hours_per_day", "floor_fee"):
        if row[field] is None:
            raise ValueError(f"order_terms_{field}_required")
    terms = OrderTerms(
        planned_start_date=row["start_date"],
        service_days=int(row["service_days"]),
        service_hours_per_day=float(row["service_hours_per_day"]),
        floor_fee=MoneyNTD(_integer_ntd(row["floor_fee"])),
        service_time=ServiceTimeTerms(
            _mysql_time(row.get("service_start_time")),
            _mysql_time(row.get("service_end_time")),
            row.get("service_end_day_offset"),
        ),
        requires_cooking=(
            None
            if row.get("requires_cooking") is None
            else bool(row["requires_cooking"])
        ),
        service_day_quotas=tuple(plan.quota for plan in _order_plans_from_row(row)),
        ordered_pricing_choices=tuple(ServicePricingPlanChoice.from_snapshot(plan) for plan in _order_plans_from_row(row)),
    )
    return OrderAggregateFacts(
        str(row["case_no"]),
        int(row["lifecycle_version"]),
        terms,
        bool(row["service_data_locked"]),
        str(row["client_identity_status"]),
        str(row.get('status')) in ('歷史訂單－服務完成','歷史訂單－帳務完成'),
        row.get("status") == OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
        historical_service_in_progress=row.get("status") == OrderLifecycleStatus.HISTORICAL_IN_SERVICE,
    )


def _integer_ntd(value: Any) -> int:
    decimal_value = Decimal(str(value))
    if decimal_value != decimal_value.to_integral_value():
        raise ValueError("non_integer_order_money")
    return int(decimal_value)


def _mysql_time(value: Any) -> time | None:
    if value is None or isinstance(value, time):
        return value
    if not isinstance(value, timedelta):
        raise TypeError("unsupported MySQL TIME value")
    seconds = int(value.total_seconds())
    if seconds < 0 or seconds >= 86_400:
        raise ValueError("invalid MySQL TIME value")
    return time(seconds // 3600, seconds % 3600 // 60, seconds % 60)


def read_service_time_terms(row) -> ServiceTimeTerms | None:
    """Decode an optional complete Orders clock tuple from a joined fact."""
    try:
        terms = ServiceTimeTerms(
            _mysql_time(row.get("service_start_time")),
            _mysql_time(row.get("service_end_time")),
            row.get("service_end_day_offset"),
        )
        return terms if terms.complete else None
    except (TypeError, ValueError):
        return None


_ORDER_SELECT = (
    "SELECT o.case_no,o.status,o.lifecycle_version,o.start_date,o.end_date,o.actual_end_date,o.service_days,"
    "o.service_hours_per_day,o.requires_cooking,o.floor_fee,o.service_start_time,"
    "o.service_end_time,o.service_end_day_offset,o.actual_start_date,"
    "o.staff_payment_due_date,o.pricing_policy_id,o.pricing_override_event_id,o.pricing_revision,clients.identity_status AS client_identity_status,"
    "EXISTS(SELECT 1 FROM order_service_data_locks l "
    "WHERE l.case_no=o.case_no) AS service_data_locked,"
    f"{effective_end_date_sql('o')} AS effective_end_date"
)
_ORDER_FROM = " FROM orders o JOIN clients ON clients.id=o.client_id"
_ORDER_SQL = _ORDER_SELECT + _ORDER_FROM + " WHERE o.case_no=%s"

_SCHEDULING_AGGREGATE_SELECT = (
    "SELECT case_no,aggregate_version,generation_counter,"
    "effective_generation_id FROM scheduling_aggregates"
)
_SCHEDULING_AGGREGATE_SQL = _SCHEDULING_AGGREGATE_SELECT + " WHERE case_no=%s"

_PREFLIGHT_STAFF_SQL = (
    "SELECT a.staff_id FROM scheduling_aggregates g "
    "JOIN case_staff_assignments a "
    "ON a.generation_id=g.effective_generation_id "
    "WHERE g.case_no=%s AND a.status NOT IN ('cancelled','replaced') "
    "UNION SELECT d.staff_id FROM caregiver_availability_lock_days d "
    "JOIN caregiver_availability_locks l ON l.id=d.lock_id "
    "JOIN caregiver_matching_plans p ON p.id=l.plan_id "
    "WHERE p.case_no=%s AND d.active_marker=1"
)

# Face amount of the current formal obligation event, not its unpaid balance.
# This keeps reconciled correction rows and never treats a cash refund as a new correction.
_FORMAL_CLIENT_CORRECTION_NET_SQL = (
    "(SELECT SUM(CASE WHEN correction.direction='receivable_from_client' "
    "THEN event.after_amount_ntd ELSE -event.after_amount_ntd END) "
    "FROM client_obligations correction JOIN client_obligation_events event "
    "ON event.id=correction.current_event_id AND event.case_no=correction.case_no "
    "AND event.obligation_identity=correction.obligation_identity "
    "JOIN client_obligations source ON source.obligation_identity=correction.source_obligation_identity "
    "AND source.case_no=correction.case_no AND source.obligation_type IN ('deposit','first','second') "
    "WHERE correction.case_no=a.case_no AND correction.status IN ('open','settled') "
    "AND correction.obligation_identity LIKE 'client-correction:%%' "
    "AND NOT EXISTS(SELECT 1 FROM client_receipt_overage_dispositions disposition "
    "WHERE disposition.refund_obligation_identity=correction.obligation_identity) AND "
    "((correction.obligation_type='adjustment' AND correction.direction='receivable_from_client') OR "
    "(correction.obligation_type='refund' AND correction.direction='payable_to_client')))"
)
_CLIENT_PAYMENT_TERMS_FIELDS = (
    "t.policy_version,"
    "t.client_hourly_rate_ntd,t.deposit_service_days,t.deposit_due_date,"
    "t.first_payment_due_date,t.second_payment_due_date,"
    "(SELECT COUNT(*) FROM client_obligations o "
    "WHERE o.case_no=a.case_no AND o.status='open' "
    "AND o.obligation_type NOT IN ('deposit','first','second','subsidy_return')) "
    "AS open_nonstage_obligation_count,"
    "(SELECT COUNT(*) FROM client_obligations subsidy_return "
    "WHERE subsidy_return.case_no=a.case_no "
    "AND subsidy_return.obligation_type='subsidy_return' "
    "AND subsidy_return.status<>'cancelled') AS existing_subsidy_return_count,"
    f"{deposit_gate_override_active_sql('e')} "
    "AS deposit_gate_override_active"
    "," + _FORMAL_CLIENT_CORRECTION_NET_SQL + " AS formal_correction_net_ntd"
)
_CLIENT_PAYMENT_TERMS_SQL = (
    "SELECT a.case_no,a.aggregate_version,clients.identity_status," + _CLIENT_PAYMENT_TERMS_FIELDS +
    " "
    "FROM client_finance_accounts a "
    "JOIN client_payment_terms t ON t.case_no=a.case_no "
    "JOIN orders o ON o.case_no=a.case_no "
    "JOIN clients ON clients.id=o.client_id "
    "JOIN client_payment_terms_events e ON e.id=t.current_event_id "
    "WHERE a.case_no=%s"
)

# An amount correction preserves allocations made before that correction.
# The immutable allocated principal remains the lower bound of the old source;
# its excess is represented by a separate payable, never by rewriting cash.
_CLIENT_ACCOUNTED_AMOUNT_SQL = (
    "COALESCE((SELECT SUM(CASE l.entry_type "
    "WHEN 'receipt' THEN a.amount_ntd WHEN 'adjustment' THEN a.amount_ntd "
    "WHEN 'refund' THEN -a.amount_ntd WHEN 'reversal' THEN -a.amount_ntd END) "
    "FROM client_ledger_obligation_allocations a JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
    "WHERE a.obligation_identity=o.obligation_identity),0) + "
    "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n WHERE n.target_identity=o.obligation_identity),0)"
)
_CLIENT_NET_RECEIPT_AMOUNT_SQL = (
    "COALESCE((SELECT SUM(CASE WHEN l.entry_type='receipt' THEN a.amount_ntd "
    "WHEN l.entry_type='reversal' AND original.entry_type='receipt' THEN -a.amount_ntd END) "
    "FROM client_ledger_obligation_allocations a JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
    "LEFT JOIN client_ledger_entries original ON original.id=l.reversal_of_entry_id AND original.case_no=l.case_no "
    "WHERE a.obligation_identity=o.obligation_identity AND l.case_no=o.case_no),0)"
)
_CLIENT_OBLIGATIONS_SELECT = (
    "o.obligation_identity,o.obligation_type,o.direction,o.due_date,o.status,"
    "CASE WHEN c.amount_mode='automatic' THEN c.effective_ntd END AS automatic_amount_ntd,"
    "CASE WHEN c.amount_mode='manual' THEN c.effective_ntd END AS manual_amount_ntd,"
    + _CLIENT_NET_RECEIPT_AMOUNT_SQL + " AS net_receipt_amount_ntd,"
    "CASE WHEN c.obligation_identity IS NOT NULL "
    "THEN GREATEST(e.after_amount_ntd," + _CLIENT_ACCOUNTED_AMOUNT_SQL + ") ELSE e.after_amount_ntd END AS contracted_amount_ntd,"
    + _CLIENT_ACCOUNTED_AMOUNT_SQL + " AS net_settled_amount_ntd,"
    "(EXISTS(SELECT 1 FROM client_ledger_obligation_allocations a WHERE a.obligation_identity=o.obligation_identity) "
    "OR EXISTS(SELECT 1 FROM client_finance_noncash_events n WHERE n.target_identity=o.obligation_identity)) AS formal_history_exists "
    "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
    "LEFT JOIN client_finance_amount_controls c ON c.obligation_identity=o.obligation_identity "
)
_CLIENT_OBLIGATIONS_FILTER = (
    "AND o.obligation_type IN ('deposit','first','second') "
    "ORDER BY o.obligation_type,o.obligation_identity"
)
_CLIENT_OBLIGATIONS_SQL = (
    "SELECT " + _CLIENT_OBLIGATIONS_SELECT + "WHERE o.case_no=%s " + _CLIENT_OBLIGATIONS_FILTER
)

_STAFF_OBLIGATIONS_SQL = (
    "SELECT o.obligation_identity,o.assignment_id,o.staff_id,"
    "o.obligation_kind,o.direction,o.amount_due_ntd,o.due_date,o.source_obligation_identity,o.status,"
    f"({staff_payout_evidence_sql('o')}) AS payout_history_exists,"
    "e.after_amount_ntd AS contracted_amount_ntd,"
    "CASE WHEN (SELECT plan.scheme FROM finance_case_subsidy_plan_events plan "
    "WHERE plan.case_no=o.case_no ORDER BY plan.version DESC LIMIT 1)='split' THEN "
    "(SELECT i.amount_ntd FROM staff_obligation_installments i WHERE i.obligation_identity=o.obligation_identity "
    "AND i.funding_kind='subsidy') END AS confirmed_subsidy_installment_ntd,"
    "EXISTS(SELECT 1 FROM payroll_amount_controls c WHERE c.obligation_identity=o.obligation_identity "
    "AND c.amount_mode='manual') AS amount_manually_controlled,"
    "COALESCE((SELECT SUM(CASE p.event_type WHEN 'payout' "
    "THEN l.allocated_amount_ntd WHEN 'return' THEN -l.allocated_amount_ntd "
    "WHEN 'reversal' THEN -l.allocated_amount_ntd END) "
    "FROM staff_payout_obligation_links l "
    "JOIN staff_payout_events p ON p.id=l.payout_event_id "
    "WHERE l.obligation_identity=o.obligation_identity),0) "
    "AS paid_net_amount_ntd,"
    "EXISTS(SELECT 1 FROM historical_staff_payout_projections historical "
    "WHERE historical.obligation_identity=o.obligation_identity "
    "AND historical.amount_snapshot_ntd=o.amount_due_ntd "
    "AND historical.obligation_payroll_version=o.payroll_version) AS historically_settled "
    "FROM staff_obligations o "
    "JOIN staff_obligation_events e ON e.id=o.current_event_id "
    "WHERE o.case_no=%s AND o.status<>'cancelled' "
    "ORDER BY o.assignment_id,o.obligation_identity"
)
