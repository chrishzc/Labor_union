"""Strict MySQL readers for the Orders Cancellation transaction."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from infrastructure.mysql.order_establishment_read_model import load_order_establishment_evidence
from typing import Any, TypedDict

from domains.orders.cancellation import (
    CancellationAssignmentFacts,
    CancellationOrderFacts,
    CancellationSchedulingFacts,
)
from domains.orders.historical_unserved_correction import is_historical_unserved_correctable
from domains.orders.lifecycle import OrderLifecycleStatus
from subsystems.scheduling.occupancy_mutex import lock_staff_occupancy_mutex
from subsystems.orders.cancellation_workflow import CancellationWorkflowFacts
from shared_kernel.money import MoneyNTD
from .client_ledger_allocation_sql import SUBSIDY_PAYOUT_TYPES_SQL
from .client_payments_query_repository import query_case_net_cash
from .original_deposit_read_model import confirm_zero_deposit_before_cancellation

from .order_terms_read_model import (
    _load_client_finance,
    load_confirmed_split_cash_for_service_change,
    _load_payroll,
    _load_lifecycle,
    _order_facts,
    _order_plans_from_row,
    _select_generation,
    _select_assignments,
    _select_schedules,
    _lock_dated_occupancy,
    _validate_scheduling_aggregate_state,
    _SCHEDULING_AGGREGATE_SQL,
    preflight_staff_ids,
    select_order,
)


class CaregiverOptionRow(TypedDict):
    staff_id: int
    display_name: str


def list_active_caregiver_options(cursor: Any) -> tuple[CaregiverOptionRow, ...]:
    """Backward-compatible active-only caregiver query."""

    cursor.execute(
        "SELECT id,name FROM staff WHERE status='active' ORDER BY id",
        (),
    )
    return tuple(_caregiver_option(row) for row in cursor.fetchall())


def list_caregiver_options(
    cursor: Any,
    case_no: str,
) -> tuple[CaregiverOptionRow, ...]:
    """Include inactive staff only when this historical case proves the pairing."""

    if not _historical_cancellation_origin(cursor, case_no):
        return list_active_caregiver_options(cursor)
    cursor.execute(
        "SELECT s.id,s.name,MAX(CASE WHEN a.id IS NULL THEN 0 ELSE 1 END) "
        "AS historical_evidence FROM staff s "
        "LEFT JOIN case_staff_assignments a ON a.staff_id=s.id "
        "AND a.case_no=%s AND a.generation_id IS NULL "
        "AND a.status='completed' "
        "WHERE s.status='active' OR a.id IS NOT NULL "
        "GROUP BY s.id,s.name ORDER BY historical_evidence DESC,s.id",
        (case_no,),
    )
    return tuple(_caregiver_option(row) for row in cursor.fetchall())


def _caregiver_option(row) -> CaregiverOptionRow:
    display_name = row["name"]
    if (
        not isinstance(display_name, str)
        or not display_name
        or display_name != display_name.strip()
    ):
        raise ValueError("staff_display_name_invalid")
    return {"staff_id": int(row["id"]), "display_name": display_name}


def load_cancellation_preview_facts(
    cursor: Any,
    case_no: str,
    requested_staff_ids: tuple[int, ...],
    *,
    allow_missing_payroll_rates: bool = False,
) -> CancellationWorkflowFacts:
    _require_canonical_staff_ids(requested_staff_ids)
    order_row = select_order(cursor, case_no, lock=False)
    historical_origin = _historical_cancellation_origin(cursor, case_no)
    _require_selectable_staff(
        cursor,
        case_no,
        requested_staff_ids,
        historical_origin=historical_origin,
    )
    aggregate_row = _select_cancellation_aggregate(cursor, case_no, lock=False)
    return _assemble_cancellation_facts(
        cursor,
        order_row,
        aggregate_row,
        lock=False,
        historical_origin=historical_origin,
        allow_missing_payroll_rates=allow_missing_payroll_rates,
    )


def load_cancellation_locked_facts(
    cursor: Any,
    case_no: str,
    preflight_staff_ids: tuple[int, ...],
    requested_staff_ids: tuple[int, ...],
    *,
    allow_missing_payroll_rates: bool = False,
) -> CancellationWorkflowFacts:
    _require_canonical_staff_ids(preflight_staff_ids)
    _require_canonical_staff_ids(requested_staff_ids)
    order_row = select_order(cursor, case_no, lock=True)
    aggregate_row = _select_cancellation_aggregate(cursor, case_no, lock=True)
    historical_origin = _historical_cancellation_origin(cursor, case_no)
    _lock_staff(
        cursor,
        preflight_staff_ids,
        requested_staff_ids=requested_staff_ids,
        case_no=case_no,
        historical_origin=historical_origin,
    )
    return _assemble_cancellation_facts(
        cursor,
        order_row,
        aggregate_row,
        lock=True,
        historical_origin=historical_origin,
        allow_missing_payroll_rates=allow_missing_payroll_rates,
    )


def cancellation_preflight_staff_ids(
    cursor: Any,
    case_no: str,
    requested_staff_ids: tuple[int, ...],
) -> tuple[int, ...]:
    _require_canonical_staff_ids(requested_staff_ids)
    from infrastructure.mysql.historical_unserved_correction_read_model import preflight_historical_unserved_staff_ids
    current_ids = preflight_staff_ids(cursor, case_no)
    historical_ids = preflight_historical_unserved_staff_ids(cursor, case_no)
    return tuple(sorted(set(current_ids).union(requested_staff_ids, historical_ids)))


def _assemble_cancellation_facts(
    cursor,
    order_row,
    aggregate_row,
    *,
    lock,
    historical_origin=None,
    allow_missing_payroll_rates: bool = False,
):
    case_no = str(order_row["case_no"])
    if aggregate_row is None:
        cursor.execute("SELECT id FROM scheduling_generations WHERE case_no=%s" + _lock_clause(lock), (case_no,))
        if cursor.fetchone() is not None:
            raise ValueError("cancellation_scheduling_facts_inconsistent")
    generation = _select_generation(cursor, aggregate_row, lock) if aggregate_row else None
    assignment_rows = _select_assignments(cursor, generation, lock)
    if lock:
        _select_schedules(cursor, generation, lock)
    assignments = _load_cancellation_assignments(cursor, aggregate_row, lock=lock) if aggregate_row else ()
    from infrastructure.mysql.historical_unserved_correction_read_model import load_historical_unserved_evidence
    historical_unserved_evidence = load_historical_unserved_evidence(
        cursor, case_no, order_row["status"], lock=lock,
        actual_start_date=order_row.get("actual_start_date"), actual_end_date=order_row["actual_end_date"],
    )
    if allow_missing_payroll_rates:
        status = OrderLifecycleStatus(order_row["status"])
        allow_missing_payroll_rates = (
            status is OrderLifecycleStatus.ESTABLISHED_UNSERVED
            or is_historical_unserved_correctable(status)
        )
    finance_present, payroll_present = _validate_cancellation_owner_presence(
        cursor, case_no, lock, allow_missing_payroll_rates=allow_missing_payroll_rates,
    )
    if assignments and not (finance_present and payroll_present):
        raise ValueError("cancellation_financial_roots_inconsistent")
    if aggregate_row is None and payroll_present and historical_unserved_evidence is None:
        raise ValueError("cancellation_scheduling_facts_inconsistent")
    finance = _load_client_finance(cursor, order_row, lock) if finance_present else None
    if finance is not None and order_row.get("actual_start_date") is not None:
        finance = load_confirmed_split_cash_for_service_change(cursor, finance, lock=lock)
    net_cash_received = MoneyNTD(query_case_net_cash(cursor, case_no)) if finance is not None else None
    payroll = _load_payroll(
        cursor, order_row, assignment_rows, lock,
        allow_missing_payroll_rates=allow_missing_payroll_rates,
    ) if payroll_present else None
    if payroll is not None and generation is not None and payroll.source_terms:
        payroll = _with_financial_assignment_identities(
            cursor, payroll, generation["id"], assignment_rows, int(order_row["service_days"]), lock=lock,
        )
    lifecycle = replace(
        _load_lifecycle(cursor, order_row, lock),
        establishment_evidence=load_order_establishment_evidence(
            cursor, case_no, order_row["status"], lock=lock,
        ),
    )
    order, assignments = _cancellation_service_volume(cursor, order_row, generation, assignments, lock=lock)
    if lock and generation is not None:
        _lock_dated_occupancy(cursor, generation)
    if historical_origin is None:
        historical_origin = _historical_cancellation_origin(cursor, case_no)
    if historical_origin and finance is not None and finance.existing_subsidy_return_count:
        if _historical_subsidy_return_needs_preservation(cursor, case_no, lock=lock):
            # Retain the posted payable verbatim. A correction must not create a recovery here.
            finance = replace(finance, existing_subsidy_return_count=0)
    return CancellationWorkflowFacts(
        CancellationOrderFacts(
            case_no, order.version, order.terms.service_days,
            order.terms.service_hours_per_day, lifecycle.actual_start_date,
            lifecycle.actual_start_date is not None and bool(assignments),
            order.service_data_locked,
            service_day_quotas=order.terms.service_day_quotas,
        ),
        order.terms,
        CancellationSchedulingFacts(
            case_no,
            int(aggregate_row["aggregate_version"]) if aggregate_row else None,
            int(generation["generation_number"]) if generation else (0 if aggregate_row else None),
            assignments,
        ),
        finance, payroll, lifecycle, historical_origin, net_cash_received,
        _initial_cancellation_client_terms(cursor, order_row, lock) if finance is None and not assignments else None,
        historical_unserved_evidence,
        finance_present and confirm_zero_deposit_before_cancellation(cursor, order_row, lock=lock),
    )



def _cancellation_service_volume(cursor, row, generation, assignments, *, lock):
    """Read exact physical hours from the whole-case financial receipt owner."""
    plans = _order_plans_from_row(row)
    if not plans:
        return _order_facts(row), assignments
    from infrastructure.mysql.pricing_configuration_repository import find_service_shortening_pricing_basis
    from infrastructure.mysql.service_date_adjustment_repository import load_ordered_effective_service_hours

    service_days = int(row["service_days"])
    quotas = tuple(plan.quota for plan in plans)
    original_days = sum(plan.service_days for plan in plans)
    shortened = (
        service_days < original_days
        and find_service_shortening_pricing_basis(cursor, row, lock=lock) is not None
    )
    if service_days != original_days and not shortened:
        raise ValueError("pricing_service_plan_days_mismatch")
    terms_row = row
    if shortened:
        remaining = service_days
        trimmed = []
        for plan in plans:
            if remaining <= 0:
                break
            retained = min(remaining, plan.service_days)
            trimmed.append(replace(plan, service_days=retained))
            remaining -= retained
        terms_row = {**row, "ordered_service_plans": tuple(trimmed)}
    order = _order_facts(terms_row)
    dates = {day for assignment in assignments for day in assignment.service_dates}
    if not dates:
        return order, assignments
    if generation is None:
        raise ValueError("cancellation_scheduling_facts_inconsistent")
    effective_hours = load_ordered_effective_service_hours(
        cursor, str(row["case_no"]), int(generation["id"]), service_days,
        Decimal(str(row["service_hours_per_day"])), quotas, lock=lock,
        confirmed_plan_shortening=shortened,
    )
    if set(effective_hours) != dates:
        raise ValueError("cancellation_scheduling_facts_inconsistent")
    return order, tuple(
        replace(item, service_hours_by_date=tuple((day, effective_hours[day]) for day in item.service_dates))
        for item in assignments
    )

def _historical_subsidy_return_needs_preservation(cursor, case_no, *, lock):
    cursor.execute(
        "SELECT o.status,EXISTS(SELECT 1 FROM client_ledger_obligation_allocations allocation "
        "JOIN client_ledger_entries ledger ON ledger.id=allocation.ledger_entry_id "
        "WHERE allocation.obligation_identity=o.obligation_identity "
        f"AND ledger.entry_type IN ({SUBSIDY_PAYOUT_TYPES_SQL})) AS payout_issued "
        "FROM client_obligations o WHERE o.case_no=%s AND o.obligation_type='subsidy_return' "
        "AND o.direction='payable_to_client' AND o.status<>'cancelled' "
        "ORDER BY o.obligation_identity" + _lock_clause(lock),
        (case_no,),
    )
    return any(row["status"] != "open" or row["payout_issued"] for row in cursor.fetchall())


def _initial_cancellation_client_terms(cursor, order, lock):
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing
    from subsystems.case_import.hcm_adapter import build_approved_case_architecture_bootstrap_intent

    cursor.execute("SELECT created_at FROM clients WHERE case_no=%s" + _lock_clause(lock), (order["case_no"],))
    client = cursor.fetchone()
    if not client or client["created_at"] is None or order["start_date"] is None:
        return None
    try:
        pricing = load_case_pricing(cursor, order, lock=lock)
        intent = build_approved_case_architecture_bootstrap_intent(
            str(order["case_no"]), order["client_identity_status"], client["created_at"],
            order["start_date"], pricing.rule.value if pricing else None,
        )
        terms = intent.client_payment_terms
        rate = terms.client_hourly_rate if pricing is None else MoneyNTD(
            pricing.client.covered if pricing.subsidy_hours > 0 else pricing.client.excess
        )
        days = pricing.deposit_service_days if pricing and pricing.deposit_service_days is not None else terms.deposit_service_days
        return replace(terms, client_hourly_rate=rate, deposit_service_days=min(days, order["service_days"]))
    except ValueError:
        return None


def _select_cancellation_aggregate(cursor, case_no, *, lock):
    cursor.execute(_SCHEDULING_AGGREGATE_SQL + _lock_clause(lock), (case_no,))
    row = cursor.fetchone()
    if row is not None:
        _validate_scheduling_aggregate_state(row)
    return row


def _validate_cancellation_owner_presence(cursor, case_no, lock, *, allow_missing_payroll_rates: bool = False):
    """Preserve owner integrity when a historical zero-service read lacks rates."""
    def exists(table, column="case_no"):
        cursor.execute(f"SELECT {column} FROM {table} WHERE case_no=%s" + _lock_clause(lock), (case_no,))
        return cursor.fetchone() is not None

    finance = exists("client_finance_accounts")
    if finance != exists("client_payment_terms"):
        raise ValueError("invalid_client_finance_facts")
    if not finance and any(exists(table) for table in ("client_obligations", "client_obligation_events", "client_ledger_entries")):
        raise ValueError("invalid_client_finance_facts")
    payroll = exists("payroll_case_accounts")
    payroll_policy = exists("case_payroll_rate_policy_snapshots")
    if (payroll_policy and not payroll) or (payroll and not payroll_policy and not allow_missing_payroll_rates):
        raise ValueError("invalid_payroll_facts")
    if not payroll and any(exists(table) for table in ("staff_obligations", "staff_obligation_events")):
        raise ValueError("invalid_payroll_facts")
    return finance, payroll


def _historical_cancellation_origin(cursor, case_no) -> bool:
    cursor.execute(
        "SELECT "
        "EXISTS(SELECT 1 FROM order_lifecycle_control_state s "
        "WHERE s.case_no=%s AND s.control_type='cancellation' "
        "AND s.control_key='order_cancelled' AND s.state='active' "
        "AND s.reason LIKE 'historical_order_adoption:%%') "
        "AS historical_control_active,"
        "EXISTS(SELECT 1 FROM order_cancellation_events c "
        "WHERE c.case_no=%s) AS canonical_cancellation_exists",
        (case_no, case_no),
    )
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("historical_cancellation_origin_readback_missing")
    return bool(row["historical_control_active"]) and not bool(
        row["canonical_cancellation_exists"]
    )


def _load_cancellation_assignments(cursor, aggregate_row, *, lock):
    cursor.execute(
        _CANCELLATION_ASSIGNMENTS_SQL + _lock_clause(lock),
        (aggregate_row["effective_generation_id"],),
    )
    rows = tuple(cursor.fetchall())
    return _cancellation_assignments(rows)


def _cancellation_assignments(rows):
    grouped: dict[int, dict[str, object]] = {}
    for row in rows:
        assignment_id = int(row["assignment_id"])
        grouped.setdefault(assignment_id, _assignment_root(row))
        if row["work_date"] is not None:
            grouped[assignment_id]["service_dates"].append(row["work_date"])
            if (override := row.get("service_hours_override")) is not None:
                if override not in (4, 8):
                    raise ValueError("invalid assignment daily service hours")
                grouped[assignment_id]["service_hours_overrides"].append((row["work_date"], int(override)))
    return tuple(_cancellation_assignment(value) for value in grouped.values())


def _assignment_root(row):
    return {
        "assignment_id": int(row["assignment_id"]),
        "staff_id": int(row["staff_id"]),
        "sequence": int(row["assignment_sequence"]),
        "service_dates": [],
        "service_hours_overrides": [],
    }


def _cancellation_assignment(value):
    return CancellationAssignmentFacts(
        value["assignment_id"],
        value["staff_id"],
        value["sequence"],
        tuple(value["service_dates"]),
        service_hours_overrides=tuple(value["service_hours_overrides"]),
    )


def _lock_staff(
    cursor,
    staff_ids,
    *,
    requested_staff_ids,
    case_no=None,
    historical_origin=False,
) -> None:
    # Old assignments still need occupancy locks when zero-service termination removes them.
    # Only staff explicitly receiving confirmed service days require current eligibility.
    if not set(requested_staff_ids).issubset(staff_ids):
        raise ValueError("requested staff must be included in impacted staff locks")
    if not staff_ids:
        return
    locked_ids = tuple(lock_staff_occupancy_mutex(cursor, list(staff_ids)))
    if locked_ids != staff_ids:
        raise ValueError("scheduling_staff_not_found")
    if historical_origin and not isinstance(case_no, str):
        raise ValueError("historical cancellation case number is required")
    _require_selectable_staff(
        cursor,
        case_no,
        requested_staff_ids,
        historical_origin=historical_origin,
    )


def _require_selectable_staff(
    cursor,
    case_no,
    staff_ids,
    *,
    historical_origin,
) -> None:
    if not staff_ids:
        return
    placeholders = ",".join("%s" for _ in staff_ids)
    if historical_origin:
        cursor.execute(
            f"SELECT s.id FROM staff s WHERE s.id IN ({placeholders}) "
            "AND (s.status='active' OR EXISTS(SELECT 1 "
            "FROM case_staff_assignments a WHERE a.case_no=%s "
            "AND a.staff_id=s.id AND a.generation_id IS NULL "
            "AND a.status='completed')) ORDER BY s.id",
            (*staff_ids, case_no),
        )
    else:
        cursor.execute(
            f"SELECT id FROM staff WHERE id IN ({placeholders}) "
            "AND status='active' ORDER BY id",
            staff_ids,
        )
    locked_ids = tuple(int(row["id"]) for row in cursor.fetchall())
    if locked_ids != staff_ids:
        raise ValueError("scheduling_staff_not_found")


def _require_canonical_staff_ids(staff_ids) -> None:
    if staff_ids != tuple(sorted(set(staff_ids))):
        raise ValueError("staff ids must be canonical")
    if any(isinstance(value, bool) or value <= 0 for value in staff_ids):
        raise ValueError("staff ids must be positive integers")


def _lock_clause(lock: bool) -> str:
    return " FOR UPDATE" if lock else ""


_CANCELLATION_ASSIGNMENTS_SQL = (
    "SELECT a.id AS assignment_id,a.staff_id,a.assignment_sequence,"
    "s.work_date,s.service_hours_override FROM case_staff_assignments a "
    "LEFT JOIN staff_schedule s ON s.assignment_id=a.id "
    "AND s.generation_id=a.generation_id AND s.effective_marker=1 "
    "AND s.is_work_day=1 WHERE a.generation_id=%s "
    "AND a.status NOT IN ('cancelled','replaced') "
    "ORDER BY a.assignment_sequence,a.id,s.work_date,s.id"
)

__all__ = [
    "CaregiverOptionRow",
    "cancellation_preflight_staff_ids",
    "list_active_caregiver_options",
    "list_caregiver_options",
    "load_cancellation_locked_facts",
    "load_cancellation_preview_facts",
]


def _with_financial_assignment_identities(cursor, payroll, generation_id, assignments, service_days, *, lock):
    from infrastructure.mysql.service_date_adjustment_repository import load_payroll_service_dates

    rows = load_payroll_service_dates(cursor, generation_id, assignments, service_days, lock=lock)
    identities = {int(row["assignment_id"]): row["financial_assignment_identity"]
                  for row in rows if row.get("financial_assignment_identity") is not None}
    return replace(payroll, source_terms=tuple(
        replace(item, financial_assignment_identity=identities.get(item.source_assignment_id))
        for item in payroll.source_terms
    ))
