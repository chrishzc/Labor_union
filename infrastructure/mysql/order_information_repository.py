"""MySQL adapter for the typed staff order-information projection."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, time, timedelta
from decimal import Decimal
import json
from typing import Any

from domains.case_import.order_information import project_order_information
from domains.payroll.payment_due_date import calculate_staff_payment_due_date
from domains.orders.floor_fee import allocate_largest_remainder
from infrastructure.mysql.order_terms_read_model import load_preview_facts
from infrastructure.mysql.special_leave_read_model import load_special_leave_reminders
from infrastructure.mysql.effective_case_service_rate import (
    load_explicit_case_service_rate,
)
from infrastructure.mysql.contract_full_preview_repository import (
    MySqlFullContractProjectionRepository,
    ordered_service_terms_display,
)
from shared_kernel.money import MoneyNTD
from domains.case_import.refund_account import refund_fields_from_survey
from domains.case_import.registration_details import project_registration_details
from subsystems.line.case_information_query import ClientVerificationProfile, CustomerCaseInformation
from subsystems.orders.order_information import (
    OrderInformationOwnerSnapshot,
    projection_fingerprint,
    build_candidate_information,
    build_order_information_message,
    build_formal_information_sections,
    build_case_information,
    bind_weekly_information,
)


class MySqlOrderInformationRepository:
    """Read-only exact-case/assignment adapter.

    BeClass source data is read only for the Case Import owner projection.  It
    is parsed into named scalar facts before this adapter returns anything;
    raw survey data never crosses the repository boundary.
    """

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def load_owner_snapshot(
        self, case_no: str, assignment_id: int | None = None
    ) -> OrderInformationOwnerSnapshot | None:
        with self._connection.cursor() as cursor:
            cursor.execute(_CASE_SQL, (case_no,))
            case = cursor.fetchone()
            if not isinstance(case, Mapping):
                return None
            case = _apply_explicit_rate_correction(cursor, case, case_no)
            cursor.execute(_ASSIGNMENTS_SQL, (case_no,))
            assignments = tuple(cursor.fetchall() or ())
        selected = _select_assignment(assignments, assignment_id)
        if selected is None:
            return None
        facts, field_issues = _facts(case, selected, self._connection)
        _merge_contract_payment_facts(self._connection, case_no, facts)
        owners = {
            "orders": projection_fingerprint(
                {key: facts.get(key) for key in _ORDER_FACT_KEYS}
            ),
            "clients": projection_fingerprint(
                {key: facts.get(key) for key in _CLIENT_FACT_KEYS}
            ),
            "scheduling": projection_fingerprint(
                {key: selected.get(key) for key in _ASSIGNMENT_FACT_KEYS}
            ),
            "staff_payables": projection_fingerprint(
                {"assignment_id": selected.get("assignment_id"), "total_salary": facts.get("total_salary"), "salary_payment_date": facts.get("salary_payment_date")}
            ),
            "case_import": projection_fingerprint(
                {
                    **{key: facts.get(key) for key in _CASE_IMPORT_FACT_KEYS},
                    "issues": dict(sorted(field_issues.items())),
                }
            ),
        }
        _load_typed_payroll_facts(
            self._connection,
            case_no,
            int(selected["assignment_id"]),
            facts,
            owners,
        )
        return OrderInformationOwnerSnapshot(
            case_no=str(case["case_no"]),
            assignment_id=int(selected["assignment_id"]),
            facts=facts,
            owner_fingerprints=owners,
            field_issues=field_issues,
        )

    def load_customer_case_information(self, case_no: str) -> CustomerCaseInformation | None:
        """Read both customer sheets even before the case has an assignment."""
        with self._connection.cursor() as cursor:
            cursor.execute(_CASE_SQL, (case_no,))
            case = cursor.fetchone()
            if not isinstance(case, Mapping):
                return None
            case = _apply_explicit_rate_correction(cursor, case, case_no)
            cursor.execute(_ASSIGNMENTS_SQL, (case_no,))
            assignments = tuple(row for row in cursor.fetchall() or () if row.get("status") != "replaced")
            period = _select_assignment(assignments, None)
            if period is None:
                period = _case_preview_assignment(case, load_confirmed_service_dates(cursor, case_no))
            staff_rows = assignments
            if not staff_rows:
                cursor.execute(_ACTIVE_PLAN_STAFF_SQL, (case_no,))
                staff_rows = tuple(cursor.fetchall() or ())

        staff_name = "、".join(dict.fromkeys(
            str(row["staff_name"]).strip() for row in staff_rows if row.get("staff_name")
        )) or "待指派月嫂"
        facts, issues = _facts(case, period, self._connection)
        _merge_contract_payment_facts(self._connection, case_no, facts, use_current_order_payments=True)
        facts["staff_name"] = staff_name
        return CustomerCaseInformation(
            staff_name=staff_name,
            client_name=str(case.get("client_name") or "").strip() or None,
            information_one=build_formal_information_sections(1, facts, issues),
            information_two=build_formal_information_sections(2, facts, issues),
            client_verification=_client_verification_profile(case),
            contract_signing_date=(
                _required_date(case["contract_signing_date"])
                if case.get("contract_signing_date") is not None else None
            ),
        )

    def preview_case_information(self, case_no: str, info_type: int, *, for_update: bool = False):
        double_pay_dates: tuple[date, ...] = ()
        with self._connection.cursor() as cursor:
            cursor.execute(_CASE_SQL + (" FOR UPDATE" if for_update else ""), (case_no,))
            case = cursor.fetchone()
            if not isinstance(case, Mapping):
                raise ValueError("order_information_target_not_found")
            case = _apply_explicit_rate_correction(cursor, case, case_no)
            service_dates = load_confirmed_service_dates(cursor, case_no)
            if info_type == 1:
                double_pay_dates = _load_enabled_double_pay_dates(cursor, case, service_dates)
        facts, issues = _facts(
            case, _case_preview_assignment(case, service_dates),
            self._connection if info_type == 1 else None,
        )
        _merge_contract_payment_facts(self._connection, case_no, facts, use_current_order_payments=True)
        if info_type == 1:
            _merge_caregiver_estimate(case, facts, service_dates=service_dates,
                                      double_pay_dates=double_pay_dates)
        return build_case_information(case_no, info_type, facts, issues)

    def preview_candidate_information(
        self,
        case_no: str,
        candidate_id: int,
        info_type: int,
        *,
        for_update: bool = False,
        service_period: tuple[object, object] | None = None,
        require_saved_dates: bool = True,
    ):
        with self._connection.cursor() as cursor:
            cursor.execute(_CASE_SQL + (" FOR UPDATE" if for_update else ""), (case_no,))
            case = cursor.fetchone()
            if isinstance(case, Mapping):
                case = _apply_explicit_rate_correction(cursor, case, case_no)
            cursor.execute("""SELECT s.name AS staff_name, binding.line_user_id,
                e.service_start_date AS assigned_start_date, e.service_end_date AS assigned_end_date
                FROM caregiver_candidate_contact_entries e
                JOIN caregiver_candidate_contact_pools p ON p.id=e.pool_id
                JOIN staff s ON s.id=e.staff_id
                LEFT JOIN line_identity_role_bindings binding ON binding.subject_type='staff'
                AND binding.subject_reference=CAST(s.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci
                AND binding.binding_status='bound' AND binding.line_user_id=s.line_user_id
                WHERE p.case_no=%s AND e.id=%s AND e.active_marker=1""", (case_no, candidate_id))
            candidate = cursor.fetchone()
            service_dates = (
                load_confirmed_service_dates(cursor, case_no)
                if isinstance(case, Mapping) and isinstance(candidate, Mapping)
                and (info_type == 1 or service_period is None) else ()
            )
            double_pay_dates = (
                _load_enabled_double_pay_dates(cursor, case, service_dates)
                if info_type == 1 and isinstance(case, Mapping) else ()
            )
        if not isinstance(case, Mapping) or not isinstance(candidate, Mapping):
            raise ValueError("candidate_contact_not_found")
        if service_period is not None:
            start_date, end_date = service_period
        else:
            start_date, end_date = effective_preview_period(
                case.get("planned_start_date"), case.get("planned_end_date"), service_dates,
            )
        candidate = {
            **candidate,
            "assigned_start_date": start_date,
            "assigned_end_date": end_date,
        }
        facts, issues = _facts(case, candidate, self._connection if info_type == 1 else None)
        _merge_contract_payment_facts(self._connection, case_no, facts, use_current_order_payments=True)
        if info_type == 1:
            _merge_caregiver_estimate(case, facts, service_dates=service_dates,
                                      double_pay_dates=double_pay_dates)
        if info_type == 3:
            from infrastructure.mysql.matching_notification_repository import MySqlMatchingNotificationRepository
            from subsystems.orders.order_information import build_weekly_information
            weekly = MySqlMatchingNotificationRepository(self._connection).case_weekly_service_preview(case_no)
            common = build_weekly_information(case_no, start_date, weekly)
            return bind_weekly_information(common, candidate_id, str(candidate["staff_name"]),
                                           candidate.get("line_user_id"), require_saved_dates=require_saved_dates)
        return build_candidate_information(case_no, candidate_id, info_type, facts, issues, candidate.get("line_user_id"))

    def preview_matching_plan_information(
        self, case_no: str, plan_id: int, info_type: int, *, for_update: bool = False,
    ) -> tuple[dict[str, object], ...]:
        """Use the existing sheet formatter for every formal-plan segment.

        A formal plan has no candidate-pool identity, so it supplies its own
        authoritative period and staff facts without pretending to be a
        candidate contact record.
        """
        with self._connection.cursor() as cursor:
            cursor.execute(_CASE_SQL + (" FOR UPDATE" if for_update else ""), (case_no,))
            case = cursor.fetchone()
            if isinstance(case, Mapping):
                case = _apply_explicit_rate_correction(cursor, case, case_no)
            cursor.execute(_FORMAL_PLAN_SEGMENTS_SQL, (plan_id, case_no))
            segments = tuple(cursor.fetchall() or ())
        if not isinstance(case, Mapping) or not segments:
            raise ValueError("matching_plan_information_not_found")
        result: list[dict[str, object]] = []
        for segment in segments:
            facts, issues = _facts(case, segment, self._connection if info_type == 1 else None)
            _merge_contract_payment_facts(self._connection, case_no, facts)
            text, blockers = build_order_information_message(
                info_type, facts, issues,
                "正式推薦方案資訊；服務期間以目前正式媒合方案為準。",
            )
            if blockers:
                raise ValueError(blockers[0])
            result.append({
                "segment_id": int(segment["assignment_id"]),
                "staff_id": int(segment["staff_id"]),
                "staff_name": str(segment["staff_name"]),
                "text": text,
                "line_sections": tuple({"title": section.title, "rows": section.rows}
                    for section in build_formal_information_sections(info_type, facts, issues)),
            })
        return tuple(result)

    def preview_caregiver_segment_trial(
        self, case_no: str, plan_id: int, segment_id: int,
    ) -> dict[str, object]:
        """Read-only Step 3 trial for one saved recommendation segment.

        The segment's responsible dates are the current confirmed service
        dates inside its assigned range. Missing or inconsistent segment
        allocation is an explicit error; it never falls back to the whole
        case or fills a missing floor-fee share with zero.
        """
        with self._connection.cursor() as cursor:
            cursor.execute(_CASE_SQL, (case_no,))
            case = cursor.fetchone()
            if isinstance(case, Mapping):
                case = _apply_explicit_rate_correction(cursor, case, case_no)
            cursor.execute(_FORMAL_PLAN_SEGMENTS_SQL, (plan_id, case_no))
            segments = tuple(cursor.fetchall() or ())
            service_dates = load_confirmed_service_dates(cursor, case_no)
            double_pay_dates = (
                _load_enabled_double_pay_dates(cursor, case, service_dates)
                if isinstance(case, Mapping) else ()
            )
        if not isinstance(case, Mapping) or not segments:
            raise ValueError("caregiver_segment_trial_source_missing")
        allocations: list[tuple[str, tuple[date, ...]]] = []
        allocated: list[date] = []
        for segment in segments:
            start = _required_date(segment.get("assigned_start_date"))
            end = _required_date(segment.get("assigned_end_date"))
            if start > end:
                raise ValueError("caregiver_segment_trial_segment_invalid")
            dates = tuple(day for day in service_dates if start <= day <= end)
            if not dates:
                raise ValueError("caregiver_segment_trial_segment_missing")
            allocations.append((str(int(segment["assignment_id"])), dates))
            allocated.extend(dates)
        contracted_days = _positive_integer(case.get("service_days"))
        if (
            contracted_days is None
            or len(service_dates) != contracted_days
            or sorted(allocated) != sorted(service_dates)
            or len(allocated) != len(set(allocated))
        ):
            raise ValueError("caregiver_segment_trial_segment_mismatch")
        target_key = str(segment_id)
        if target_key not in {key for key, _dates in allocations}:
            raise ValueError("caregiver_segment_trial_segment_missing")
        trials = _caregiver_trial_allocations(case, tuple(allocations), double_pay_dates)
        trial = trials[target_key]
        facts: dict[str, object] = {}
        _merge_caregiver_estimate(case, facts, trial=trial,
                                  planned_end=max(service_dates))
        if "staff_salary_total" not in facts:
            raise ValueError("caregiver_segment_trial_source_missing")
        return {
            **facts,
            "responsible_day_count": trial["day_count"],
            "responsible_hours": trial["hours"],
            "double_pay_dates": trial["double_pay_dates"],
        }

    def contract_payment_preview(self, case_no: str) -> dict[str, int] | None:
        """Return the precontract client stage amounts without recalculating them."""
        facts: dict[str, object] = {}
        _merge_contract_payment_facts(self._connection, case_no, facts)
        keys = (
            "deposit_amount",
            "first_payment_amount",
            "second_payment_amount",
            "floor_fee",
            "total_employer_self_pay_payable",
        )
        if any(facts.get(key) is None for key in keys):
            return None
        try:
            values = {
                key: _whole_ntd(Decimal(str(facts[key])), "contract_payment_preview_not_whole_ntd")
                for key in keys
            }
        except (ArithmeticError, ValueError):
            return None
        if any(value < 0 for value in values.values()):
            return None
        if values["total_employer_self_pay_payable"] != (
            values["deposit_amount"]
            + values["first_payment_amount"]
            + values["second_payment_amount"]
        ):
            return None
        return {
            "deposit_amount_ntd": values["deposit_amount"],
            "first_payment_amount_ntd": values["first_payment_amount"],
            "second_payment_amount_ntd": values["second_payment_amount"],
            "floor_fee_ntd": values["floor_fee"],
            "total_amount_ntd": values["total_employer_self_pay_payable"],
        }


def _select_assignment(
    assignments: tuple[Mapping[str, object], ...], assignment_id: int | None
) -> Mapping[str, object] | None:
    if assignment_id is not None:
        return next(
            (
                row
                for row in assignments
                if row.get("assignment_id") == assignment_id
                and row.get("status") not in {"cancelled", "replaced"}
            ),
            None,
        )
    active = tuple(row for row in assignments if row.get("status") == "active")
    candidates = active or assignments
    return candidates[0] if len(candidates) == 1 else None


def _facts(
    case: Mapping[str, object], assignment: Mapping[str, object], connection: Any = None,
) -> tuple[dict[str, object], Mapping[str, str]]:
    # Case Import is the only boundary allowed to parse the source payload.
    # Consumers receive named facts, never the raw survey mapping.
    projection = project_order_information(case.get("_case_import_payload"), case.get("_case_import_corrections"))
    formal_service_time = _formal_service_time(case)
    facts = {
        "case_no": case.get("case_no"),
        "staff_name": assignment.get("staff_name"),
        "client_name": case.get("client_name"),
        "assigned_start_date": assignment.get("assigned_start_date"),
        "assigned_end_date": assignment.get("assigned_end_date"),
        "service_days": case.get("service_days"),
        "service_hours_per_day": case.get("service_hours_per_day"),
        "requires_cooking": (
            None
            if case.get("requires_cooking") is None
            else bool(case.get("requires_cooking"))
        ),
        "address": case.get("client_address"),
        "phone": case.get("client_phone"),
        "total_salary": assignment.get("estimated_total_salary"),
        "salary_payment_date": assignment.get("estimated_salary_payment_date"),
        "special_holidays": _merged_special_holidays_text(connection, case, assignment),
        "notes": case.get("client_notes"),
        "service_time": formal_service_time,
        "service_type": case.get("service_type"),
        "baby_info": case.get("baby_info"),
        **projection.values,
        **(
            {"multi_birth_count": case["_effective_multi_birth_count"]}
            if case.get("_effective_multi_birth_count") is not None
            else {}
        ),
    }
    if plans := case.get("_ordered_pricing_plans"):
        display = ordered_service_terms_display(plans)
        # Only shared service fields travel through the information packet.
        # Salary rates are rendered solely by the staff audience.
        facts.update(service_time=display["service_time"],
                     service_hours_per_day=display["service_hours_per_day"])
    issues = dict(projection.issues)
    if case.get("_effective_multi_birth_count") is not None:
        issues.pop("multi_birth_count", None)
    return facts, issues


def _apply_explicit_rate_correction(cursor, case, case_no):
    rate = load_explicit_case_service_rate(cursor, case_no)
    result = dict(case) if rate is None else {
        **dict(case),
        "client_hourly_rate_ntd": rate.hourly_rate_ntd,
        "payroll_hourly_rate_ntd": rate.hourly_rate_ntd,
        "_effective_multi_birth_count": rate.multi_birth_count,
    }
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing, load_case_ordered_service_plans
    pricing = load_case_pricing(cursor, case)
    if pricing is not None:
        result.update(_pricing=pricing, client_hourly_rate_ntd=pricing.client.covered,
            payroll_hourly_rate_ntd=pricing.payroll.covered)
    plans = load_case_ordered_service_plans(cursor, case)
    if plans:
        result["_ordered_pricing_plans"] = plans
    return result


def effective_preview_period(
    planned_start: object, planned_end: object, service_dates: tuple[date, ...],
) -> tuple[object, object]:
    if service_dates:
        return min(service_dates), max(service_dates)
    return planned_start, planned_end


def _case_preview_assignment(
    case: Mapping[str, object], service_dates: tuple[date, ...],
) -> dict[str, object]:
    start, end = effective_preview_period(
        case.get("planned_start_date"), case.get("planned_end_date"), service_dates,
    )
    return {"assigned_start_date": start, "assigned_end_date": end}


def load_confirmed_service_dates(cursor, case_no: str) -> tuple[date, ...]:
    cursor.execute(
        "SELECT d.service_date FROM confirmed_service_date_versions v "
        "JOIN confirmed_service_date_days d ON d.confirmed_version_id=v.id "
        "WHERE v.case_no=%s AND v.is_current=1 ORDER BY d.ordinal",
        (case_no,),
    )
    dates = tuple(_required_date(row["service_date"]) for row in cursor.fetchall() or ())
    if len(dates) != len(set(dates)):
        raise ValueError("caregiver_trial_service_dates_duplicate")
    return dates


def _load_enabled_double_pay_dates(cursor, case, service_dates: tuple[date, ...]) -> tuple[date, ...]:
    if not service_dates:
        return ()
    from infrastructure.mysql.order_terms_read_model import is_holiday_pricing_excluded

    if is_holiday_pricing_excluded(cursor, case, lock=False):
        return ()
    cursor.execute(
        "SELECT holiday_date FROM holidays "
        "WHERE holiday_date BETWEEN %s AND %s AND is_double_pay_default=1 "
        "ORDER BY holiday_date",
        (min(service_dates), max(service_dates)),
    )
    enabled = {_required_date(row["holiday_date"]) for row in cursor.fetchall() or ()}
    return tuple(day for day in service_dates if day in enabled)


def _ordered_caregiver_trial_allocations(case, allocations, double_pay_dates):
    from domains.payroll.calculation import (
        AssignmentRateSnapshot, OfficialAssignmentServiceFacts, PayrollPolicyKind,
        PayrollTerms, build_case_payroll_candidate,
    )
    from infrastructure.mysql.pricing_configuration_repository import payroll_tiers

    plans, pricing = case["_ordered_pricing_plans"], case["_pricing"]
    tier = payroll_tiers(pricing)
    doubles = set(double_pay_dates)
    # Synthetic assignment identities are local to this read-only estimate;
    # the whole calendar must be included for shared subsidy consumption.
    services = tuple(OfficialAssignmentServiceFacts(
        key, index + 1, dates, tuple(day for day in dates if day in doubles),
    ) for index, (key, dates) in enumerate(allocations))
    rates = tuple(AssignmentRateSnapshot(
        item.assignment_identity, "case-pricing", PayrollPolicyKind.SUBSIDIZED_CITIZEN,
        MoneyNTD(tier.covered_rate), tier,
    ) for item in services)
    candidate = build_case_payroll_candidate(services, rates, PayrollTerms(
        int(case["service_days"]), plans[0].daily_hours, MoneyNTD(int(case["floor_fee"])),
        ordered_pricing_plans=plans, pricing_entitlement=pricing,
    ))
    by_identity = {item.assignment_identity: item for item in candidate.assignments}
    return {
        key: dict(total=item.total_payable.amount, service_salary=item.service_salary.amount,
                  covered_salary=item.covered_salary, excess_salary=item.excess_salary,
                  covered_holiday_salary=item.covered_holiday_salary, directly_subsidized=item.directly_subsidized,
                  floor_fee=item.floor_fee_allocated.amount, day_count=item.official_service_day_count,
                  hours=item.actual_hours, double_pay_dates=service.double_pay_dates)
        for (key, _), service in zip(allocations, services, strict=True)
        for item in (by_identity[service.assignment_identity],)
    }


def _caregiver_trial_allocations(case, allocations, double_pay_dates):
    """One shared Step 3 trial for whole-case and saved-segment inquiries.

    Allocations carry explicit responsible dates. Tier consumption follows
    chronological case order across allocations, double-pay adds one times
    the applicable tier amount for responsible dates only, and the floor fee
    is allocated by responsible day counts without being doubled.
    """
    if case.get("_ordered_pricing_plans"):
        return _ordered_caregiver_trial_allocations(case, allocations, double_pay_dates)
    from domains.payroll.tiered_rates import TieredPayrollRate
    from infrastructure.mysql.pricing_configuration_repository import payroll_tiers

    pricing = case.get('_pricing')
    hourly = _positive_integer(case.get('payroll_hourly_rate_ntd'))
    hours = _positive_half_hour(case.get('service_hours_per_day'))
    floor = case.get('floor_fee')
    if hours is None or floor is None or (pricing is None and hourly is None):
        raise ValueError("caregiver_trial_source_missing")
    hours_per_day = Decimal(str(hours))
    rate = payroll_tiers(pricing) if pricing is not None else TieredPayrollRate(hourly, hourly, Decimal(0), False)
    floor_fee = MoneyNTD(_whole_ntd(Decimal(str(floor)), 'estimated_floor_fee_not_whole_ntd'))
    day_counts = {key: len(dates) for key, dates in allocations}
    if not day_counts or any(count <= 0 for count in day_counts.values()):
        raise ValueError("caregiver_trial_service_dates_missing")
    floor_allocations = allocate_largest_remainder(floor_fee, day_counts)
    owner_by_date: dict[date, str] = {}
    for key, dates in allocations:
        for day in dates:
            if day in owner_by_date:
                raise ValueError("caregiver_trial_service_dates_overlap")
            owner_by_date[day] = key
    double_dates = set(double_pay_dates)
    totals = {
        key: {
            "covered_salary": Decimal(0),
            "excess_salary": Decimal(0),
            "covered_holiday_salary": Decimal(0),
            "day_count": len(dates),
            "hours": Decimal(str(len(dates))) * hours_per_day,
            "double_pay_dates": tuple(day for day in dates if day in double_dates),
        }
        for key, dates in allocations
    }

    def priced_amounts(consumed_hours):
        covered_hours = min(hours_per_day, max(Decimal(0), rate.subsidy_hours - consumed_hours))
        return (
            covered_hours * rate.covered_rate,
            (hours_per_day - covered_hours) * rate.excess_rate,
        )

    consumed = Decimal(0)
    for day in sorted(owner_by_date):
        key = owner_by_date[day]
        covered, excess = priced_amounts(consumed)
        totals[key]["covered_salary"] += covered
        totals[key]["excess_salary"] += excess
        if day in double_dates:
            premium_covered, premium_excess = priced_amounts(consumed)
            totals[key]["covered_salary"] += premium_covered
            totals[key]["excess_salary"] += premium_excess
            totals[key]["covered_holiday_salary"] += premium_covered
        consumed += hours_per_day
    for key, trial in totals.items():
        amounts = (
            trial["covered_salary"],
            trial["excess_salary"],
            trial["covered_holiday_salary"],
        )
        if any(amount != amount.to_integral_value() for amount in amounts):
            raise ValueError("payroll_tiered_amount_must_be_whole_ntd")
        trial["covered_salary"] = int(trial["covered_salary"])
        trial["excess_salary"] = int(trial["excess_salary"])
        trial["covered_holiday_salary"] = int(trial["covered_holiday_salary"])
        trial["service_salary"] = trial["covered_salary"] + trial["excess_salary"]
        trial["floor_fee"] = floor_allocations[key].amount
        trial["total"] = trial["service_salary"] + trial["floor_fee"]
        trial["directly_subsidized"] = bool(rate.directly_subsidized)
    return totals


def _merge_caregiver_estimate(case, facts, *, service_dates=(), double_pay_dates=(), trial=None, planned_end=None):
    """Use the case's Payroll policy, never its customer price, for staff offers."""
    from domains.payroll.estimate import estimate_service_pay
    from domains.payroll.installments import PayrollInstallment
    from domains.payroll.tiered_rates import TieredPayrollRate, funding_due_date
    from infrastructure.mysql.payroll_installments import hourly_rate_projection, payment_date_projection
    from infrastructure.mysql.pricing_configuration_repository import payroll_tiers

    pricing = case.get('_pricing')
    hourly = _positive_integer(case.get('payroll_hourly_rate_ntd'))
    plans = case.get("_ordered_pricing_plans")
    facts['staff_salary_unit'] = (ordered_service_terms_display(plans)["service_unit_price"] if plans
                                 else hourly_rate_projection(pricing) if pricing is not None else hourly)
    days = _positive_integer(case.get('service_days'))
    hours = _positive_half_hour(case.get('service_hours_per_day'))
    floor = case.get('floor_fee')
    if days is None or hours is None or floor is None or (pricing is None and hourly is None):
        return
    end = planned_end if planned_end is not None else facts.get('assigned_end_date')
    end = _required_date(end) if end is not None else None
    rate = payroll_tiers(pricing) if pricing is not None else TieredPayrollRate(hourly, hourly, Decimal(0), False)
    if trial is None and service_dates and len(service_dates) == days:
        trial = _caregiver_trial_allocations(
            case, (("case", tuple(service_dates)),), tuple(double_pay_dates)
        )["case"]
        end = max(service_dates)
    if trial is not None:
        total = int(trial["total"])
        facts['staff_salary_total'] = f'預估 NT$ {total:,}'
        if pricing is not None:
            subsidy = (
                int(trial["covered_salary"]) - int(trial["covered_holiday_salary"])
                if trial["directly_subsidized"] else 0
            )
            portions = tuple(
                PayrollInstallment(kind, amount, funding_due_date(end, directly_subsidized=kind == 'subsidy') if end else None)
                for kind, amount in (('client', total - subsidy), ('subsidy', subsidy)) if amount > 0
            )
            due = payment_date_projection(tuple((item.funding_kind, item.amount, item.due_date) for item in portions))
        else:
            due = case.get('staff_payment_due_date')
            payable = facts.get('total_employer_self_pay_payable')
            full_subsidy = str(case.get('client_identity_status') or '').strip() in {'補助市民', '社福', '低收入戶', '中低收入戶'} and days * Decimal(str(hours)) <= 120
            if due is None and end is not None and payable is not None and (Decimal(str(payable)) > 0 or full_subsidy):
                due = calculate_staff_payment_due_date(end, payable, full_subsidy)
        if due is not None:
            facts['staff_salary_due'] = f"預估 {due.isoformat() if isinstance(due, date) else due}"
        return
    # Missing confirmed dates cannot become a uniform hours/day estimate.
    if plans:
        return
    estimate = estimate_service_pay(rate, days, Decimal(str(hours)),
        MoneyNTD(_whole_ntd(Decimal(str(floor)), 'estimated_floor_fee_not_whole_ntd')), end)
    facts['staff_salary_total'] = f'預估 NT$ {estimate.total.amount:,}'
    if pricing is not None:
        due = payment_date_projection(tuple((item.funding_kind, item.amount, item.due_date) for item in estimate.installments))
    else:
        due = case.get('staff_payment_due_date')
        payable = facts.get('total_employer_self_pay_payable')
        full_subsidy = str(case.get('client_identity_status') or '').strip() in {'補助市民', '社福', '低收入戶', '中低收入戶'} and days * Decimal(str(hours)) <= 120
        if due is None and end is not None and payable is not None and (Decimal(str(payable)) > 0 or full_subsidy):
            due = calculate_staff_payment_due_date(end, payable, full_subsidy)
    if due is not None:
        facts['staff_salary_due'] = f"預估 {due.isoformat() if isinstance(due, date) else due}"


def _matching_plan_payroll_estimates(
    case: Mapping[str, object],
    segments: tuple[Mapping[str, object], ...],
) -> dict[int, dict[str, str]]:
    """Project explicitly labelled estimates without creating Payroll facts."""
    hourly_rate = _positive_integer(case.get("payroll_hourly_rate_ntd"))
    hours_per_day = _positive_half_hour(case.get("service_hours_per_day"))
    contracted_days = _positive_integer(case.get("service_days"))
    if hourly_rate is None or hours_per_day is None or contracted_days is None:
        raise ValueError("matching_plan_payroll_estimate_source_missing")
    service_days = {
        str(int(item["assignment_id"])): _inclusive_day_count(
            item.get("assigned_start_date"), item.get("assigned_end_date")
        )
        for item in segments
    }
    total_planned_days = sum(service_days.values())
    if total_planned_days != contracted_days:
        raise ValueError("matching_plan_payroll_estimate_service_days_mismatch")
    if case.get('_pricing') is not None:
        from domains.payroll.calculation import AssignmentRateSnapshot, OfficialAssignmentServiceFacts, PayrollPolicyKind, PayrollTerms, build_case_payroll_candidate
        from domains.payroll.installments import payroll_installments
        from infrastructure.mysql.payroll_installments import payment_date_projection
        from infrastructure.mysql.pricing_configuration_repository import payroll_tiers
        tier = payroll_tiers(case['_pricing'])
        services = tuple(OfficialAssignmentServiceFacts(str(int(item['assignment_id'])), int(item['staff_id']),
            tuple(_required_date(item['assigned_start_date']) + timedelta(days=offset) for offset in range(service_days[str(int(item['assignment_id']))]))) for item in segments)
        rates = tuple(AssignmentRateSnapshot(item.assignment_identity, 'case-pricing', PayrollPolicyKind.SUBSIDIZED_CITIZEN, MoneyNTD(tier.covered_rate), tier) for item in services)
        candidate = build_case_payroll_candidate(services, rates, PayrollTerms(contracted_days, hours_per_day, MoneyNTD(int(case.get('floor_fee') or 0))))
        planned_end = max(day for item in services for day in item.service_dates)
        return {int(item.assignment_identity): {'estimated_total_salary': f'預估 {item.total_payable.amount} 元',
            'estimated_salary_payment_date': f"預估 {payment_date_projection(tuple((p.funding_kind,p.amount,p.due_date) for p in payroll_installments(item,planned_end)))}"} for item in candidate.assignments}
    floor_allocations = allocate_largest_remainder(
        MoneyNTD(int(case.get("floor_fee") or 0)), service_days
    )
    planned_end = max(_required_date(item.get("assigned_end_date")) for item in segments)
    client_hourly_rate = _positive_integer(
        case.get("client_hourly_rate_ntd"), allow_zero=True
    )
    if client_hourly_rate is None:
        raise ValueError("matching_plan_client_payment_estimate_source_missing")
    client_payable = _whole_ntd(
        Decimal(contracted_days) * Decimal(str(hours_per_day)) * Decimal(client_hourly_rate)
        + Decimal(int(case.get("floor_fee") or 0)),
        "matching_plan_client_payment_estimate_not_whole_ntd",
    )
    full_subsidy = (
        str(case.get("client_identity_status") or "").strip() in {"補助市民", "社福", "低收入戶", "中低收入戶"}
        and contracted_days * hours_per_day <= 120
        and client_payable == 0
    )
    due_date = calculate_staff_payment_due_date(
        planned_end, client_payable, full_subsidy
    )
    return {
        int(item["assignment_id"]): {
            "estimated_total_salary": (
                f"預估 {_whole_ntd(Decimal(service_days[str(int(item['assignment_id']))]) * Decimal(str(hours_per_day)) * Decimal(hourly_rate) + Decimal(floor_allocations[str(int(item['assignment_id']))].amount), 'matching_plan_payroll_estimate_not_whole_ntd')} 元"
            ),
            "estimated_salary_payment_date": f"預估 {due_date.isoformat()}",
        }
        for item in segments
    }


def _positive_integer(value: object, *, allow_zero: bool = False) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= (0 if allow_zero else 1) else None


def _positive_half_hour(value: object) -> float | int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except Exception:
        return None
    if not parsed.is_finite() or parsed <= 0 or parsed > 24 or parsed * 2 != (parsed * 2).to_integral_value():
        return None
    return int(parsed) if parsed == parsed.to_integral_value() else float(parsed)


def _whole_ntd(value: Decimal, error_code: str) -> int:
    if value != value.to_integral_value():
        raise ValueError(error_code)
    return int(value)


def _required_date(value: object) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError) as error:
        raise ValueError("matching_plan_payroll_estimate_date_invalid") from error


def _inclusive_day_count(start: object, end: object) -> int:
    start_date, end_date = _required_date(start), _required_date(end)
    if start_date > end_date:
        raise ValueError("matching_plan_payroll_estimate_date_invalid")
    return (end_date - start_date).days + 1


def _load_typed_payroll_facts(
    connection: Any,
    case_no: str,
    assignment_id: int,
    facts: dict[str, object],
    owners: dict[str, str],
) -> None:
    """Read existing Payroll/Staff Payables projections when available.

    This optional read is still typed: an unavailable owner leaves the field
    missing and therefore fail-closed according to template requiredness.
    """
    try:
        with connection.cursor() as cursor:
            typed = load_preview_facts(cursor, case_no)
        obligations = tuple(
            item
            for item in typed.payroll.existing_obligations
            if item.source_assignment_id == assignment_id
            and item.obligation_kind.value == "service_pay"
            and item.direction.value == "payable_to_staff"
        )
        if len(obligations) == 1:
            obligation = obligations[0]
            facts["total_salary"] = obligation.contracted_amount.amount
            facts["salary_payment_date"] = obligation.due_date
            with connection.cursor() as cursor:
                cursor.execute('SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments WHERE obligation_identity=%s ORDER BY due_date,funding_kind', (obligation.obligation_identity,))
                portions = tuple((row['funding_kind'],int(row['amount_ntd']),row['due_date']) for row in cursor.fetchall())
            if portions:
                from infrastructure.mysql.payroll_installments import payment_date_projection
                facts['salary_payment_date'] = payment_date_projection(portions)
            owners["staff_payables"] = projection_fingerprint(
                {
                    "obligation_identity": obligation.obligation_identity,
                    "assignment_id": assignment_id,
                    "total_salary": facts["total_salary"],
                    "salary_payment_date": facts["salary_payment_date"],
                }
            )
        owners["payroll"] = projection_fingerprint(
            {
                "payroll_version": typed.payroll.payroll_version,
                "assignment_id": assignment_id,
                "staff_payment_due_date": typed.payroll.staff_payment_due_date,
            }
        )
    except Exception:
        # A missing bootstrap is an owner-source blocker, never a raw fallback.
        return


def _merge_contract_payment_facts(
    connection: Any,
    case_no: str,
    facts: dict[str, object],
    *, use_current_order_payments: bool = False,
) -> None:
    """Reuse the client-contract projection for the information-1 payment block."""
    try:
        repository = MySqlFullContractProjectionRepository(connection)
        projection = (
            repository.load_client_projection(case_no, use_current_order_payments=True)
            if use_current_order_payments else repository.load_client_projection(case_no)
        )
        if projection is None:
            return
        if projection.facts.get("_ordered_service_display") is True:
            for key in ("service_time", "service_hours_per_day"):
                facts[key] = projection.facts.get(key)
        service_mode = projection.facts.get("service_type")
        if service_mode is not None:
            facts["service_type"] = service_mode
        for key in (
            "deposit_amount",
            "deposit_due_date",
            "first_payment_amount",
            "first_payment_due_date",
            "second_payment_amount",
            "second_payment_due_date",
            "floor_fee",
            "total_employer_self_pay_payable",
        ):
            facts[key] = projection.facts.get(key)
        facts["floor_fee_due_date"] = (
            projection.facts.get("deposit_due_date")
            if Decimal(str(projection.facts.get("floor_fee") or 0)) > 0
            else None
        )
    except Exception:
        # Missing contract/bootstrap data remains a field-local preview gap.
        return


_ORDER_FACT_KEYS = (
    "case_no",
    "service_days",
    "service_hours_per_day",
    "requires_cooking",
    "service_time",
    "special_holidays",
)
_CLIENT_FACT_KEYS = (
    "client_name",
    "phone",
    "address",
    "notes",
    "service_type",
    "baby_info",
)
_ASSIGNMENT_FACT_KEYS = (
    "assignment_id",
    "case_no",
    "staff_id",
    "assigned_start_date",
    "assigned_end_date",
    "hourly_rate",
    "status",
)
_CASE_IMPORT_FACT_KEYS = (
    "dietary_habits",
    "ingredient_purchase",
    "vegetarian_preference",
    "alcohol_ratio",
    "cooking_oil_type",
    "maternal_allergy",
    "special_care_notes",
    "meal_preferences",
    "cooking_tools",
    "bath_water_prep",
    "breastfeeding_method",
    "multi_birth_count",
    "stair_floor_fee_mode",
    "parking_space_provided",
    "other_babies_present",
)

_CASE_SQL = """
SELECT o.case_no, o.service_days, o.service_hours_per_day, o.requires_cooking,
       o.contract_signing_date,
       o.pricing_policy_id,o.pricing_override_event_id,o.pricing_revision,
       o.start_date AS planned_start_date,o.end_date AS planned_end_date,
       o.service_start_time, o.service_end_time, o.service_end_day_offset,
       o.floor_fee, o.custom_rest_dates, o.staff_payment_due_date,
       c.service_time, c.service_type, c.baby_info,
       c.identity_status AS client_identity_status,
       c.name AS client_name, c.phone AS client_phone, c.address AS client_address,
       c.notes AS client_notes, b.survey_details AS _case_import_payload,
       b.birth_date AS _case_import_birth_date,
       b.refund_bank_code AS _case_import_refund_bank_code,
       b.refund_account_no AS _case_import_refund_account_no,
       correction.effective_values_json AS _case_import_corrections,
       payment_terms.client_hourly_rate_ntd,
       payroll_policy.hourly_rate_ntd AS payroll_hourly_rate_ntd
  FROM orders o
  JOIN clients c ON c.id=o.client_id
  LEFT JOIN beclass_records b ON b.bound_case_no=o.case_no
  LEFT JOIN beclass_record_correction_states correction ON correction.beclass_record_id=b.id
  LEFT JOIN client_payment_terms payment_terms ON payment_terms.case_no=o.case_no
  LEFT JOIN case_payroll_rate_policy_snapshots payroll_policy ON payroll_policy.case_no=o.case_no
 WHERE o.case_no=%s
"""


def _formal_service_time(case: Mapping[str, object]) -> str | None:
    start = case.get("service_start_time")
    end = case.get("service_end_time")
    offset = case.get("service_end_day_offset")
    if start is None or end is None or offset is None:
        return None
    start_text = _clock_text(start)
    end_text = _clock_text(end)
    if start_text is None or end_text is None:
        return None
    suffix = "（翌日）" if int(offset) == 1 else ""
    return f"{start_text}–{end_text}{suffix}"


def _clock_text(value: object) -> str | None:
    if isinstance(value, timedelta):
        seconds = int(value.total_seconds())
        if seconds < 0 or seconds >= 24 * 60 * 60:
            return None
        hours, remainder = divmod(seconds, 60 * 60)
        minutes = remainder // 60
        return f"{hours:02d}:{minutes:02d}"
    if isinstance(value, time):
        return value.strftime("%H:%M")
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) >= 2 and all(part.isdigit() for part in parts[:2]):
        hours, minutes = int(parts[0]), int(parts[1])
        if 0 <= hours <= 23 and 0 <= minutes <= 59:
            return f"{hours:02d}:{minutes:02d}"
    return None


def _special_holidays_text(value: object) -> str | None:
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    dates = tuple(str(item).strip() for item in parsed if str(item).strip())
    return "、".join(dates) or None


def _merged_special_holidays_text(
    connection, case: Mapping[str, object], assignment: Mapping[str, object],
) -> str | None:
    custom = case.get("custom_rest_dates")
    start, end = assignment.get("assigned_start_date"), assignment.get("assigned_end_date")
    if start is None or end is None:
        start, end = case.get("planned_start_date"), case.get("planned_end_date")
    if connection is None or start is None or end is None:
        return _special_holidays_text(custom)

    first, last = _required_date(start), _required_date(end)
    try:
        parsed = json.loads(custom) if isinstance(custom, str) else custom
    except json.JSONDecodeError:
        parsed = ()
    custom_dates = []
    for item in parsed if isinstance(parsed, list) else ():
        try:
            custom_dates.append(date.fromisoformat(str(item).strip()))
        except ValueError:
            # Only dates are schedule facts when an interval is known.
            continue
    reminders = load_special_leave_reminders(connection, first, last, custom_dates)
    return "；".join(text for _, text in reminders) or None


_ASSIGNMENTS_SQL = """
SELECT a.id AS assignment_id, a.case_no, a.staff_id,
       a.assigned_start_date, a.assigned_end_date, a.hourly_rate, a.status,
       s.name AS staff_name
  FROM case_staff_assignments a
  JOIN staff s ON s.id=a.staff_id
 WHERE a.case_no=%s AND a.status<>'cancelled'
 ORDER BY a.assignment_sequence, a.id
"""

_FORMAL_PLAN_SEGMENTS_SQL = """
SELECT segment.id AS assignment_id,segment.staff_id,segment.assigned_start_date,
       segment.assigned_end_date,staff.name AS staff_name
  FROM caregiver_matching_plans plan
  JOIN caregiver_matching_plan_segments segment ON segment.plan_id=plan.id
  JOIN staff ON staff.id=segment.staff_id
 WHERE plan.id=%s AND plan.case_no=%s
 ORDER BY segment.segment_order,segment.id
"""

_ACTIVE_PLAN_STAFF_SQL = """
SELECT staff.name AS staff_name
  FROM caregiver_matching_plans plan
  JOIN caregiver_matching_plan_segments segment ON segment.plan_id=plan.id
  JOIN staff ON staff.id=segment.staff_id
 WHERE plan.case_no=%s AND plan.is_active=1
 ORDER BY segment.segment_order,segment.id
"""



def _decode_json_mapping(raw: object) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except (TypeError, ValueError):
            return {}
    return {}


def _clean_verification_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _client_verification_profile(case: Mapping[str, object]) -> ClientVerificationProfile:
    survey = _decode_json_mapping(case.get("_case_import_payload"))
    corrections = _decode_json_mapping(case.get("_case_import_corrections"))
    registration = project_registration_details(survey)
    survey_refund = refund_fields_from_survey(survey)

    client_name = _clean_verification_text(case.get("client_name"))
    if "birth_date" in corrections:
        birth_date = _clean_verification_text(corrections.get("birth_date"))
    else:
        birth_date = _clean_verification_text(case.get("_case_import_birth_date"))

    if "id_number" in corrections:
        id_number = _clean_verification_text(corrections.get("id_number"))
    else:
        id_number = _clean_verification_text(
            registration.get("id_number") or survey.get("身分證字號")
        )

    if "refund_bank_code" in corrections:
        refund_bank_code = _clean_verification_text(corrections.get("refund_bank_code"))
    else:
        refund_bank_code = _clean_verification_text(
            case.get("_case_import_refund_bank_code") or survey_refund.get("refund_bank_code")
        )

    if "refund_account_no" in corrections:
        refund_account_no = _clean_verification_text(corrections.get("refund_account_no"))
    else:
        refund_account_no = _clean_verification_text(
            case.get("_case_import_refund_account_no") or survey_refund.get("refund_account_no")
        )

    return ClientVerificationProfile(
        client_name=client_name,
        birth_date=birth_date,
        id_number=id_number,
        refund_bank_code=refund_bank_code,
        refund_account_no=refund_account_no,
    )

__all__ = ["MySqlOrderInformationRepository", "effective_preview_period", "load_confirmed_service_dates"]
