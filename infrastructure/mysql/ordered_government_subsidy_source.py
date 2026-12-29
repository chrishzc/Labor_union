"""Read the Government Subsidy projection from the bound plan and calendar.

An order's scalar daily duration is intentionally not used for a segmented
case. Explicit service-hour overrides still belong to Scheduling.
"""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from domains.client_finance.ordered_service_pricing import (
    AllocatedPricingDay, EffectivePricingDay, ServicePricingPlan, allocate_ordered_pricing_days,
)
from domains.client_finance.pricing_policy import CasePricingTerms, IdentityRule
from domains.government_subsidy.ordered_service_projection import OrderedSubsidyProjection, project_ordered_subsidy
from domains.orders.service_day_quota import assign_service_day_quotas
from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans, load_case_pricing


@dataclass(frozen=True, slots=True)
class OrderedSubsidySource:
    projection: OrderedSubsidyProjection
    allocations: tuple[AllocatedPricingDay, ...]
    assignments: tuple[tuple[date, int, int], ...]
    subsidy_days: Decimal
    daily_hours: Decimal | None
    nominal_daily_hours: tuple[Decimal, ...]
    payee_allocations: tuple[tuple[int, AllocatedPricingDay], ...] = ()

    def assignment_projection(self, assignment_id: int) -> tuple[OrderedSubsidyProjection, Decimal]:
        if self.payee_allocations:
            # A source day can be split between explicit payees. Multiple
            # fragments owned by one payee are one financial day, not new caps.
            grouped = {}
            for owner, part in self.payee_allocations:
                if owner != assignment_id:
                    continue
                previous = grouped.get(part.occurred_on)
                grouped[part.occurred_on] = part if previous is None else replace(
                    previous, hours=previous.hours + part.hours,
                    covered_hours=previous.covered_hours + part.covered_hours,
                    excess_hours=previous.excess_hours + part.excess_hours,
                )
            allocation = tuple(grouped[day] for day in sorted(grouped))
        else:
            dates = {day for day, owner, _ in self.assignments if owner == assignment_id}
            allocation = tuple(day for day in self.allocations if day.occurred_on in dates)
        return project_ordered_subsidy(allocation), _subsidy_days(allocation, self.nominal_daily_hours)

    @property
    def unit_price(self) -> Decimal:
        rates = self.projection.covered_hours_by_rate
        if len(rates) != 1:
            raise ValueError("government_subsidy_ordered_unit_price_ambiguous")
        return Decimal(rates[0][0])


def project_ordered_subsidy_source(
    plans: tuple[ServicePricingPlan, ...],
    entitlement: CasePricingTerms,
    rows: tuple[dict, ...],
    *,
    confirmed_shortening: bool = False,
) -> OrderedSubsidySource:
    """Map ordered quotas onto the actual ordered work dates exactly once."""
    def work_date(row):
        value = row["work_date"]
        return date.fromisoformat(value) if isinstance(value, str) else value

    by_date = {work_date(row): row for row in rows}
    membership = assign_service_day_quotas(
        tuple(plan.quota for plan in plans), tuple(sorted(by_date)),
        confirmed_shortening=confirmed_shortening,
    )
    if len(by_date) != len(rows):
        raise ValueError("scheduling_effective_generation_invalid")
    days = tuple(EffectivePricingDay(
        member.occurred_on,
        member.nominal_hours if by_date[member.occurred_on]["service_hours_override"] is None
        else Decimal(str(by_date[member.occurred_on]["service_hours_override"])),
    ) for member in membership)
    allocations = allocate_ordered_pricing_days(plans, days, entitlement,
        confirmed_shortening=confirmed_shortening)
    projection = project_ordered_subsidy(allocations)
    nominal = tuple(plan.daily_hours for plan in plans)
    daily = {nominal[item.plan_index] for item in allocations
             if item.terms.rule is not IdentityRule.NON_CITIZEN}
    return OrderedSubsidySource(
        projection, allocations,
        tuple((day, row["assignment_id"], row["staff_id"]) for day, row in sorted(by_date.items())
              if row.get("assignment_id") is not None),
        _subsidy_days(allocations, nominal),
        next(iter(daily)) if len(daily) == 1 else None, nominal,
    )


def project_ordered_subsidy_slices(plans, entitlement, slices, *, confirmed_shortening=False):
    from domains.client_finance.ordered_service_pricing import allocate_financial_service_slices
    allocations, parts = allocate_financial_service_slices(
        plans, slices, entitlement, confirmed_shortening=confirmed_shortening)
    nominal = tuple(plan.daily_hours for plan in plans)
    daily = {nominal[item.plan_index] for item in allocations
             if item.terms.rule is not IdentityRule.NON_CITIZEN}
    assignments = tuple(dict.fromkeys(
        (part.source_date, _payee_id(part.payee_assignment_identity), part.payee_staff_id)
        for part, _ in parts))
    return OrderedSubsidySource(
        project_ordered_subsidy(allocations), allocations, assignments,
        _subsidy_days(allocations, nominal),
        next(iter(daily)) if len(daily) == 1 else None, nominal,
        tuple((_payee_id(part.payee_assignment_identity), allocation) for part, allocation in parts),
    )


def _payee_id(identity):
    prefix = "assignment:"
    value = identity.removeprefix(prefix)
    if not identity.startswith(prefix) or not value.isdigit() or int(value) <= 0:
        raise ValueError("official_service_ownership_conflict")
    return int(value)


def _subsidy_days(allocations: tuple[AllocatedPricingDay, ...], nominal_daily_hours: tuple[Decimal, ...]) -> Decimal:
    total = Decimal(0)
    for item in allocations:
        if item.terms.rule is IdentityRule.NON_CITIZEN:
            continue
        nominal = nominal_daily_hours[item.plan_index]
        cap = item.terms.daily_subsidy_hours
        daily = min(nominal, cap) if cap is not None else nominal
        if daily > 0:
            total += item.covered_hours / daily
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def load_ordered_subsidy_source(cursor, order_row, *, lock: bool = False) -> OrderedSubsidySource | None:
    plans = load_case_ordered_service_plans(cursor, order_row, lock=lock)
    if not plans:
        return None
    if "identity_status" not in order_row and "client_identity_status" not in order_row:
        cursor.execute("SELECT c.identity_status FROM orders o JOIN clients c ON c.id=o.client_id "
                       "WHERE o.case_no=%s", (order_row["case_no"],))
        identity = cursor.fetchone()
        if identity is None:
            raise ValueError("pricing_service_plan_entitlement_mismatch")
        order_row = {**order_row, **identity}
    entitlement = load_case_pricing(cursor, order_row, lock=lock)
    if entitlement is None:
        raise ValueError("pricing_service_plan_entitlement_mismatch")
    if order_row.get("scheduling_source_invalid"):
        raise ValueError("scheduling_effective_generation_invalid")
    suffix = " FOR UPDATE" if lock else ""
    if "scheduling_source_invalid" not in order_row:
        cursor.execute("SELECT root.effective_generation_id,g.id AS generation_id,"
                       "g.case_no AS generation_case_no,g.status AS generation_status "
                       "FROM scheduling_aggregates root LEFT JOIN scheduling_generations g "
                       "ON g.id=root.effective_generation_id WHERE root.case_no=%s" + suffix,
                       (order_row["case_no"],))
        current = cursor.fetchone()
        if current and current["effective_generation_id"] is not None and (
            current["generation_id"] != current["effective_generation_id"]
            or current["generation_case_no"] != order_row["case_no"]
            or current["generation_status"] != "effective"
        ):
            raise ValueError("scheduling_effective_generation_invalid")
    cursor.execute(
        "SELECT s.work_date,s.service_hours_override,a.id AS assignment_id,a.staff_id,g.id AS generation_id "
        "FROM scheduling_aggregates root "
        "JOIN scheduling_generations g ON g.id=root.effective_generation_id AND g.case_no=root.case_no "
        "JOIN case_staff_assignments a ON a.generation_id=g.id AND a.case_no=root.case_no "
        "JOIN staff_schedule s ON s.generation_id=g.id AND s.assignment_id=a.id "
        "WHERE root.case_no=%s AND g.status='effective' AND g.effective_marker=1 "
        "AND a.status NOT IN ('cancelled','replaced') AND s.effective_marker=1 AND s.is_work_day=1 "
        "ORDER BY s.work_date,s.id" + suffix,
        (order_row["case_no"],),
    )
    rows = tuple(cursor.fetchall())
    status = order_row.get("order_status", order_row.get("status"))
    shortened = status in {"訂單取消", "成立後未服務"}
    contracted_days = sum(plan.service_days for plan in plans)
    current_days = order_row.get("service_days")
    authorized_days = None
    if status in {"服務中", "訂單完成"} and type(current_days) is int and 0 < current_days < contracted_days:
        from infrastructure.mysql.pricing_configuration_repository import find_service_shortening_pricing_basis
        if find_service_shortening_pricing_basis(cursor, {**order_row, "status": status}, lock=lock) is None:
            raise ValueError("pricing_service_plan_days_mismatch")
        shortened = True
        authorized_days = current_days
    if rows:
        from infrastructure.mysql.terms_financial_slices import load_current_financial_slices
        slices = load_current_financial_slices(
            cursor, str(order_row["case_no"]), int(rows[0]["generation_id"]), lock=lock)
        if slices is not None:
            return project_ordered_subsidy_slices(
                plans, entitlement, slices, confirmed_shortening=shortened)
    if rows and (len(rows) != contracted_days
                 or any(row["service_hours_override"] is not None for row in rows)):
        # Date-only merge/split retains the original subsidy financial basis.
        # Never apply ordered quotas afresh to the edited number of dates.
        from infrastructure.mysql.service_date_adjustment_repository import load_adjusted_financial_service_days
        financial = load_adjusted_financial_service_days(
            cursor, str(order_row["case_no"]), int(rows[0]["generation_id"]), rows,
            tuple(plan.quota for plan in plans), lock=lock, confirmed_plan_shortening=shortened,
            financial_service_days=authorized_days,
        )
        if financial is not None:
            rows = financial
    if authorized_days is not None and len(rows) != authorized_days:
        raise ValueError("pricing_service_plan_days_mismatch")
    if not rows and not shortened:
        # Pre-contract commitment dates are the same fallback that Client
        # Finance uses. A projected pre-assignment day cannot become a claim.
        from infrastructure.mysql.order_terms_read_model import _committed_charge_days
        committed = _committed_charge_days(cursor, order_row["case_no"], lock)
        rows = tuple({"work_date": day.service_date, "service_hours_override": None,
                      "assignment_id": None, "staff_id": None} for day in committed)
        if not rows:
            raise ValueError("ordered_subsidy_service_dates_pending")
    return project_ordered_subsidy_source(
        plans, entitlement, rows, confirmed_shortening=shortened,
    )


# Database row adapter shared by estimates, report lists, and period selection.
def attach_ordered_subsidy_source(cursor, source, *, lock: bool = False) -> dict:
    if source.get("pricing_override_event_id") is None:
        return source
    try:
        ordered = load_ordered_subsidy_source(cursor, source, lock=lock)
    except ValueError as error:
        return {**source, "ordered_subsidy_error": str(error)}
    if ordered is None:
        return source
    return {**source, "ordered_subsidy_source": ordered,
            "actual_end_date": ordered.projection.service_end}
