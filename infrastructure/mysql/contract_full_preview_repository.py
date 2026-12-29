"""MySQL adapter for the bounded Full Contract owner projection query."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date, datetime
from itertools import groupby
from decimal import Decimal, ROUND_CEILING
import re
from typing import Any

from domains.case_import.order_information import project_order_information
from domains.orders.actual_start import calculate_service_dates
from domains.orders.terms import canonical_service_mode
from domains.client_finance.subsidy_coverage import (
    AgreedVolume,
    DailyScheduleVolume,
    allocate_subsidy_hours,
    derive_subsidy_coverage,
)
from domains.payroll.calculation import (
    AssignmentRateSnapshot,
    OfficialAssignmentServiceFacts,
    PayrollPolicyKind,
    PayrollTerms,
    build_case_payroll_candidate,
)
from domains.payroll.payment_due_date import calculate_staff_payment_due_date
from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
from infrastructure.mysql.effective_case_service_rate import (
    load_explicit_case_service_rate,
)
from infrastructure.mysql.order_terms_read_model import (
    load_calculable_client_finance_facts,
    load_contract_client_finance_facts,
    load_preview_facts,
    select_order,
    _select_confirmed_service_dates,
)
from domains.client_finance.obligation_planning import build_client_finance_terms_candidate, ClientChargeDay
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.virtual_account_resolution import (
    build_effective_formula_account,
    resolve_case_virtual_account,
)
from subsystems.contract_signing.full_contract_preview import (
    ContractPreviewScope,
    FullContractOwnerProjection,
    FullContractPreviewError,
    projection_fingerprint,
)

_UNSET_VIRTUAL_ACCOUNT = object()


class MySqlFullContractProjectionRepository:
    """Read-only adapter; it never owns a transaction or business formula."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self._context = MySqlContractContextRepository(connection)

    def load_client_projection(
        self, case_no: str, *, use_current_order_payments: bool = False,
    ) -> FullContractOwnerProjection | None:
        case = self._context.load_case_facts(case_no)
        if case is None:
            return None
        assignments = self._context.load_assignments(case_no)
        facts = _common_facts(case, _client_virtual_account(self._connection, case_no))
        facts["service_type"] = _canonical_service_mode(facts.get("service_type"))
        # A client contract may project the staff selected by Scheduling when
        # there is one unambiguous current assignment (planned or active).
        # Cancelled/replaced assignments are not current; ambiguity remains a
        # closed blocker.
        current = tuple(
            row for row in assignments
            if row.get("status") not in {"cancelled", "replaced"}
        )
        if current:
            facts["staff_name"] = _assignment_staff_summary(
                current, facts.get("service_hours_per_day")
            )
            planned_hours = tuple(
                _decimal_or_none(row.get("planned_hours")) for row in current
            )
            if all(value is not None for value in planned_hours):
                facts["total_hours"] = sum(
                    (value for value in planned_hours if value is not None),
                    Decimal("0"),
                )
        if len(current) == 1:
            facts["assignment_hourly_rate"] = current[0].get("hourly_rate")
            # Scheduling owns the assignment's planned hours.  This is a
            # read-through of the exact assignment value, never an
            # order-days × hours formula in Contract Signing.
            active_assignment_id = int(current[0]["assignment_id"])
        else:
            active_assignment_id = None
        owners = {
            "orders": projection_fingerprint(_owner_values(facts, "order")),
            "client": projection_fingerprint(_owner_values(facts, "client")),
            "scheduling": projection_fingerprint(
                {"assignments": tuple(_assignment_values(row) for row in assignments)}
            ),
            "case_import": projection_fingerprint(
                {"multi_birth_count": facts.get("multi_birth_count")}
            ),
        }
        expected_dates = ()
        if not current:
            with self._connection.cursor() as cursor:
                expected_dates = resolve_authoritative_precontract_service_dates(
                    cursor, case, lock=False,
                )
        _extend_owner_facts(
            self._connection,
            case_no,
            facts,
            owners,
            active_assignment_id,
            current[0].get("staff_id") if active_assignment_id is not None else None,
            expected_service_dates=expected_dates,
            use_expected_service_dates=use_current_order_payments and not current,
            use_case_service_hours=True,
            use_calculable_client_finance=bool(use_current_order_payments and current),
        )
        if not current and not use_current_order_payments:
            plan = _load_precontract_plan(self._connection, case_no, case)
            if plan is not None:
                _extend_precontract_facts(self._connection, case_no, facts, owners, plan)
        return FullContractOwnerProjection(
            case_no=case_no,
            scope=ContractPreviewScope.CLIENT,
            assignment_id=None,
            facts=facts,
            owner_fingerprints=owners,
        )

    def load_staff_projection(
        self, case_no: str, assignment_id: int
    ) -> FullContractOwnerProjection | None:
        case = self._context.load_case_facts(case_no)
        if case is None:
            return None
        assignment = next(
            (
                row
                for row in self._context.load_assignments(case_no)
                if row.get("assignment_id") == assignment_id
            ),
            None,
        )
        if assignment is None:
            return None
        facts = _common_facts(case, _client_virtual_account(self._connection, case_no))
        facts.update(
            {
                "staff_name": assignment.get("staff_name"),
                "staff_phone": assignment.get("staff_phone"),
                "start_date": assignment.get("assigned_start_date"),
                "end_date": assignment.get("assigned_end_date"),
                "assignment_start_date": assignment.get("assigned_start_date"),
                "assignment_end_date": assignment.get("assigned_end_date"),
                "assignment_service_days": _assignment_service_day_count(
                    assignment, facts.get("service_hours_per_day")
                ),
                "service_unit_price": assignment.get("hourly_rate"),
                "total_hours": assignment.get("planned_hours"),
            }
        )
        # Client.service_type is the typed HCM root used by the existing
        # Scheduling/Staff contract workflow to select rest weekdays.  Only
        # canonical service-mode values may populate the staff template's
        # leave-method cell; values such as legacy "care" remain missing and
        # therefore fail closed.
        facts["service_type"] = _canonical_service_mode(facts.get("service_type"))
        owners = {
            "orders": projection_fingerprint(_owner_values(facts, "order")),
            "client": projection_fingerprint(_owner_values(facts, "client")),
            "scheduling": projection_fingerprint(_assignment_values(assignment)),
            "staff": projection_fingerprint(_owner_values(facts, "staff")),
            "case_import": projection_fingerprint(
                {"multi_birth_count": facts.get("multi_birth_count")}
            ),
        }
        _extend_owner_facts(
            self._connection,
            case_no,
            facts,
            owners,
            assignment_id,
            assignment.get("staff_id"),
        )
        return FullContractOwnerProjection(
            case_no=case_no,
            scope=ContractPreviewScope.STAFF,
            assignment_id=assignment_id,
            facts=facts,
            owner_fingerprints=owners,
        )

    def load_staff_projection_for_segment(
        self, case_no: str, matching_segment_id: int
    ) -> FullContractOwnerProjection | None:
        """Resolve the exact converted assignment for one matching segment."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT assignment.id AS assignment_id "
                "FROM caregiver_matching_plan_segments segment "
                "JOIN caregiver_matching_plans plan ON plan.id=segment.plan_id "
                "JOIN case_staff_assignments assignment "
                "ON assignment.case_no=plan.case_no "
                "AND assignment.staff_id=segment.staff_id "
                "AND assignment.assigned_start_date=segment.assigned_start_date "
                "AND assignment.assigned_end_date=segment.assigned_end_date "
                "AND assignment.status<>'cancelled' "
                "WHERE plan.case_no=%s AND segment.id=%s "
                "ORDER BY assignment.id LIMIT 2",
                (case_no, matching_segment_id),
            )
            rows = tuple(cursor.fetchall() or ())
        if len(rows) > 1:
            return None
        if not rows:
            case = self._context.load_case_facts(case_no)
            if case is None:
                return None
            plan = _load_precontract_plan(self._connection, case_no, case)
            if plan is None:
                return None
            segment = next((row for row in plan["segments"] if int(row["id"]) == matching_segment_id), None)
            if segment is None:
                return None
            dates = tuple(day for owner, day in plan["allocations"] if int(owner["id"]) == matching_segment_id)
            facts = _common_facts(case, _client_virtual_account(self._connection, case_no))
            facts.update({"matching_segment_id": matching_segment_id, "staff_name": segment["staff_name"],
                          "staff_phone": segment["staff_phone"], "service_type": _canonical_service_mode(case.get("service_type")),
                          "assignment_start_date": dates[0] if dates else segment.get("assigned_start_date"),
                          "assignment_end_date": dates[-1] if dates else segment.get("assigned_end_date"),
                          "assignment_service_days": len(dates) if dates else None})
            owners = {"orders": projection_fingerprint(_owner_values(facts, "order")),
                      "client": projection_fingerprint(_owner_values(facts, "client")),
                      "staff": projection_fingerprint(_owner_values(facts, "staff")),
                      "scheduling": projection_fingerprint({"plan": plan["id"], "segment": matching_segment_id, "dates": dates})}
            _extend_precontract_facts(self._connection, case_no, facts, owners, plan)
            _extend_precontract_staff_payroll(
                self._connection,
                case_no,
                facts,
                owners,
                plan,
                matching_segment_id,
            )
            return FullContractOwnerProjection(case_no, ContractPreviewScope.STAFF, None, facts, owners)
        return self.load_staff_projection(case_no, int(rows[0]["assignment_id"]))


def _load_precontract_plan(connection, case_no, case):
    """Read the current plan and project expected dates from current Orders facts."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT plan.id,plan.status FROM caregiver_matching_plans plan "
            "WHERE plan.case_no=%s AND plan.is_active=1 "
            "AND plan.status IN ('proposed','accepted') ORDER BY plan.version DESC LIMIT 2",
            (case_no,),
        )
        plans = tuple(cursor.fetchall() or ())
        if len(plans) != 1:
            return None
        cursor.execute("SELECT segment.id,segment.staff_id,segment.assigned_start_date,segment.assigned_end_date,"
                       "staff.name AS staff_name,staff.phone AS staff_phone FROM caregiver_matching_plan_segments segment "
                       "JOIN staff ON staff.id=segment.staff_id WHERE segment.plan_id=%s ORDER BY segment.segment_order,segment.id", (plans[0]["id"],))
        segments = tuple(cursor.fetchall() or ())
        if not segments:
            return None
        from infrastructure.mysql.precontract_date_reconfirmation import requires_precontract_date_reconfirmation
        order = {**case, "case_no": case_no}
        if requires_precontract_date_reconfirmation(cursor, order):
            raise FullContractPreviewError(
                "contract_preview_service_dates_stale",
                "排休方式已變更，原確認日期與新建議日期不同，請重新確認服務日期。",
            )
        expected_service_dates = resolve_authoritative_precontract_service_dates(cursor, order)
        from subsystems.scheduling.precontract_matching_plan_sync_contracts import (
            MatchingPlanDatesStale, allocate_expected_service_dates,
        )
        try:
            allocations = allocate_expected_service_dates(expected_service_dates, segments)
            if expected_service_dates and plans[0]["status"] == "accepted":
                from infrastructure.mysql.precontract_matching_plan_sync import accepted_alignment
                covered, reason = accepted_alignment(
                    cursor, case_no, plans[0]["id"], expected_service_dates,
                    covered=True, lock=False,
                )
                if not covered:
                    raise MatchingPlanDatesStale(reason or "預期服務日期與目前月嫂檔期鎖不一致。")
        except MatchingPlanDatesStale as error:
            raise FullContractPreviewError("contract_preview_service_dates_stale", str(error)) from error
    return {"id": plans[0]["id"], "segments": segments, "allocations": allocations}


def ordered_service_terms_display(plans, *, allocations=None, dates=None):
    """Display bound service quantities/rates, never a fabricated average or clock."""
    from infrastructure.mysql.payroll_installments import hourly_rate_projection
    from domains.client_finance.pricing_policy import IdentityRule

    groups = (
        tuple((index, plan.terms, plan.daily_hours, plan.service_days) for index, plan in enumerate(plans))
        if allocations is None else
        tuple((index, rows[0].terms, hours, len(rows))
              for (index, hours), members in groupby(
                  (row for row in allocations if dates is None or row.occurred_on in dates),
                  key=lambda row: (row.plan_index, row.hours))
              if (rows := tuple(members)))
    )
    result = {"service_time": [], "service_hours_per_day": [], "client_hourly_rate": [], "service_unit_price": []}
    for index, terms, hours, count in groups:
        label = f"第{index + 1}段"
        result["service_time"].append(f"{label} {count}天×{hours:g}小時")
        result["service_hours_per_day"].append(f"{label} {hours:g}小時")
        client = terms.client
        if terms.rule is IdentityRule.SOCIAL:
            client_rate = f"補助內免自付；超額 {client.excess} 元／時"
        elif terms.rule is IdentityRule.CITIZEN and client.covered != client.excess:
            client_rate = f"補助內 {client.covered} 元／時；超額 {client.excess} 元／時"
        else:
            client_rate = f"{client.excess} 元／時"
        payroll_rate = hourly_rate_projection(terms)
        if isinstance(payroll_rate, int):
            payroll_rate = f"{payroll_rate} 元／時"
        result["client_hourly_rate"].append(f"{label} {client_rate}")
        result["service_unit_price"].append(f"{label} {payroll_rate}")
    return {key: "；".join(values) or None for key, values in result.items()}


def _project_ordered_contract_facts(facts, owners, finance, *, staff_dates=None):
    _project_ordered_contract_allocation(facts, owners, finance.ordered_pricing_plans, finance.ordered_allocations, staff_dates=staff_dates)


def _project_ordered_contract_allocation(facts, owners, plans, allocations, *, staff_dates=None):
    from domains.government_subsidy.ordered_service_projection import project_ordered_subsidy

    displayed = tuple(row for row in allocations if staff_dates is None or row.occurred_on in staff_dates)
    subsidy = project_ordered_subsidy(displayed)
    facts.update(ordered_service_terms_display(plans, allocations=allocations, dates=staff_dates))
    facts["_ordered_service_display"] = True
    facts["total_hours"] = sum((row.hours for row in displayed), Decimal(0))
    if staff_dates is not None:
        facts["assignment_service_days"] = len(displayed)
        facts["_ordered_staff_scope"] = True
    facts["subsidy_hours"] = subsidy.covered_hours
    facts["projected_subsidy_amount"] = subsidy.amount_ntd
    facts["client_finance_self_pay_days"] = sum((row.excess_hours / row.hours for row in displayed), Decimal(0))
    owners["client_finance"] = projection_fingerprint({
        "client_finance": owners.get("client_finance"),
        "display": {key: facts[key] for key in ("service_time", "client_hourly_rate", "subsidy_hours",
                                                "projected_subsidy_amount", "client_finance_self_pay_days")},
        "total_hours": facts["total_hours"],
    })


def _extend_precontract_facts(connection, case_no, facts, owners, plan):
    dates = tuple(day for _, day in plan["allocations"])
    if not facts.get("staff_name"):
        facts["staff_name"] = _segment_staff_summary(plan)
    owners["scheduling"] = projection_fingerprint({"plan_id": plan["id"], "allocations": plan["allocations"]})
    if not dates:
        return
    facts.update({"committed_service_start_date": dates[0], "committed_service_end_date": dates[-1]})
    with connection.cursor() as cursor:
        order = select_order(cursor, case_no, lock=False)
        finance = load_contract_client_finance_facts(cursor, order, lock=False)
        total_hours = Decimal(len(dates)) * Decimal(
            str(finance.service_hours_per_day)
        )
        coverage = _derive_contract_subsidy_coverage(
            facts, total_hours,
            volume=AgreedVolume(len(dates), Decimal(str(finance.service_hours_per_day))),
        ) if finance.pricing is None else None
        finance = replace(
            finance,
            charge_days=tuple(ClientChargeDay(day, False) for day in dates),
            client_service_charge_waived=(
                coverage.is_full_subsidy_order if coverage is not None else False
            ),
        )
    candidate = build_client_finance_terms_candidate(finance, f"contract-preview:{case_no}")
    facts["total_hours"] = finance.total_charge_hours if finance.ordered_pricing_plans else total_hours
    facts["total_employer_self_pay_payable"] = sum(stage.amount.amount for stage in candidate.stage_plans)
    for stage in candidate.stage_plans:
        facts[_stage_fact_key(stage.payment_stage.value, "amount")] = stage.amount.amount
        facts[_stage_fact_key(stage.payment_stage.value, "due_date")] = stage.due_date
    facts["first_payment_amount"] = facts.get("first_amount")
    facts["first_payment_due_date"] = facts.get("first_due_date")
    facts["second_payment_amount"] = facts.get("second_amount")
    facts["second_payment_due_date"] = facts.get("second_due_date")
    owners["client_finance"] = projection_fingerprint(
        {
            "candidate": candidate.fingerprint.value,
            "client_virtual_account": facts.get("client_virtual_account"),
        }
    )
    if finance.ordered_pricing_plans:
        _project_ordered_contract_facts(facts, owners, finance)
    else:
        _project_subsidy_coverage(facts, owners, finance.pricing, volume=finance.charge_volume)


def _extend_precontract_staff_payroll(
    connection,
    case_no,
    facts,
    owners,
    plan,
    matching_segment_id,
):
    """Project, but never persist, the accepted-plan whole staff payable."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT policy.policy_version,policy.policy_kind,policy.hourly_rate_ntd,"
            "o.case_no,o.pricing_policy_id,o.pricing_override_event_id,o.pricing_revision,"
            "c.identity_status AS client_identity_status "
            "FROM case_payroll_rate_policy_snapshots policy JOIN orders o ON o.case_no=policy.case_no "
            "JOIN clients c ON c.id=o.client_id WHERE policy.case_no=%s",
            (case_no,),
        )
        policy = cursor.fetchone()
        from infrastructure.mysql.pricing_configuration_repository import load_case_pricing, payroll_tiers
        pricing = load_case_pricing(cursor, policy) if policy else None
        from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans
        ordered = load_case_ordered_service_plans(cursor, policy) if policy else ()
    if policy is None:
        return
    service_dates = {
        int(segment["id"]): tuple(
            day
            for owner, day in plan["allocations"]
            if int(owner["id"]) == int(segment["id"])
        )
        for segment in plan["segments"]
    }
    try:
        service_facts = tuple(
            OfficialAssignmentServiceFacts(
                f"matching-segment:{segment_id}",
                int(next(
                    segment["staff_id"]
                    for segment in plan["segments"]
                    if int(segment["id"]) == segment_id
                )),
                dates,
            )
            for segment_id, dates in sorted(service_dates.items())
        )
        policy_kind = PayrollPolicyKind(str(policy["policy_kind"]))
        rates = tuple(
            AssignmentRateSnapshot(
                item.assignment_identity,
                str(policy["policy_version"]),
                policy_kind,
                MoneyNTD(pricing.payroll.covered if pricing else int(policy["hourly_rate_ntd"])),
                payroll_tiers(pricing) if pricing else None,
            )
            for item in service_facts
        )
        payroll = build_case_payroll_candidate(
            service_facts,
            rates,
            PayrollTerms(
                int(facts["service_days"]),
                ordered[0].daily_hours if ordered else Decimal(str(facts["service_hours_per_day"])),
                MoneyNTD(int(facts.get("floor_fee") or 0)),
                ordered_pricing_plans=ordered, pricing_entitlement=pricing if ordered else None,
            ),
        )
        selected = next(
            item
            for item in payroll.assignments
            if item.assignment_identity == f"matching-segment:{matching_segment_id}"
        )
        coverage = None if pricing else derive_subsidy_coverage(
            str(facts["identity_status"]),
            Decimal(str(facts["total_hours"])),
            Decimal(str(facts.get("floor_fee") or 0)),
        )
        due_date = None if pricing else calculate_staff_payment_due_date(
            max(day for dates in service_dates.values() for day in dates),
            int(facts["total_employer_self_pay_payable"]),
            coverage.is_full_subsidy_order,
        )
    except (KeyError, StopIteration, TypeError, ValueError, ArithmeticError):
        return
    if pricing:
        from domains.payroll.installments import payroll_installments
        from infrastructure.mysql.payroll_installments import payment_date_projection, hourly_rate_projection
        due_date = payment_date_projection(tuple((p.funding_kind,p.amount,p.due_date) for p in payroll_installments(selected, max(day for dates in service_dates.values() for day in dates))))
        facts['service_unit_price'] = (ordered_service_terms_display(ordered)['service_unit_price']
                                       if ordered else hourly_rate_projection(pricing))
        if ordered:
            from domains.client_finance.ordered_service_pricing import EffectivePricingDay, allocate_ordered_pricing_days, ordered_daily_hours
            all_dates = tuple(sorted(day for dates in service_dates.values() for day in dates))
            allocation = allocate_ordered_pricing_days(ordered, tuple(EffectivePricingDay(day, hours)
                for day, hours in zip(all_dates, ordered_daily_hours(ordered), strict=True)), pricing)
            _project_ordered_contract_allocation(facts, owners, ordered, allocation, staff_dates=service_dates[matching_segment_id])
    else:
        facts["service_unit_price"] = selected.hourly_rate.amount
    facts["staff_payable_total"] = selected.total_payable.amount
    facts["staff_payable_due_date"] = due_date
    facts["payroll_payment_date"] = due_date
    owners["payroll"] = payroll.fingerprint.value


def _client_virtual_account(connection: Any, case_no: str) -> str | None:
    cursor = connection.cursor()
    try:
        resolution = resolve_case_virtual_account(cursor, case_no)
    finally:
        cursor.close()
    return (
        str(resolution["virtual_account"])
        if resolution["result"] == "resolved"
        else None
    )


def _common_facts(
    case: dict[str, object],
    client_virtual_account: str | None | object = _UNSET_VIRTUAL_ACCOUNT,
) -> dict[str, object]:
    """Map typed scalar context fields; raw survey is normalized and excluded."""
    # Case Import owns normalization of the legacy payload.  Contract Signing
    # receives only this named projection, never the raw survey mapping.
    case_import = project_order_information(case.get("survey_details"))
    virtual_account = (
        build_effective_formula_account(case.get("case_no"))
        if client_virtual_account is _UNSET_VIRTUAL_ACCOUNT
        else client_virtual_account
    )
    bank_code = os.getenv("CLIENT_DEPOSIT_BANK_CODE", "").strip()
    return {
        "case_no": case.get("case_no"),
        "client_virtual_account": (
            f"({bank_code}) {virtual_account}"
            if bank_code and virtual_account
            else virtual_account
        ),
        "client_name": case.get("client_name"),
        "client_birth_date": case.get("client_birth_date"),
        "client_identity_card": case.get("client_identity_card"),
        "phone": case.get("client_phone"),
        "address": case.get("client_address"),
        "city": case.get("client_city"),
        "service_time": case.get("service_time"),
        "service_type": case.get("service_type"),
        "baby_info": case.get("baby_info"),
        "delivery_type": case.get("delivery_type"),
        "residence_type": case.get("residence_type"),
        "notes": case.get("client_notes"),
        "start_date": case.get("start_date"),
        "end_date": case.get("end_date"),
        "contract_signed_date": case.get("contract_signing_date"),
        "service_days": case.get("service_days"),
        "service_hours_per_day": case.get("service_hours_per_day"),
        "floor_fee": case.get("floor_fee"),
        "identity_status": case.get("client_identity_status"),
        # ``due_month`` is legacy-named and may contain only a month.  It is
        # accepted as the contract due-date fact only when the stored value is
        # an explicit YYYY/MM/DD or normalized YYYY-MM-DD date; month-only
        # values remain absent.
        "due_date": _due_date_from_due_month(case.get("due_month")),
        "multi_birth_count": case_import.values.get("multi_birth_count"),
        # Orders owns the typed custom rest-date projection.  It is already
        # normalized JSON, never the legacy survey payload.
        "special_holidays": _special_holidays_text(case.get("custom_rest_dates")),
    }


def _assignment_service_day_count(
    row: dict[str, object], service_hours_per_day: object
) -> int | None:
    planned_hours = _decimal_or_none(row.get("planned_hours"))
    hours_per_day = _decimal_or_none(service_hours_per_day)
    if planned_hours is None or planned_hours < 0 or hours_per_day is None or hours_per_day <= 0:
        return None
    return int((planned_hours / hours_per_day).to_integral_value(rounding=ROUND_CEILING))


def _decimal_or_none(value: object) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _assignment_staff_summary(
    assignments: tuple[dict[str, object], ...], service_hours_per_day: object
) -> str | None:
    if len(assignments) == 1:
        value = assignments[0].get("staff_name")
        return str(value).strip() if value is not None else None
    labels = []
    for row in assignments:
        name = str(row.get("staff_name") or "").strip()
        if not name:
            continue
        details = []
        start, end = row.get("assigned_start_date"), row.get("assigned_end_date")
        days = _assignment_service_day_count(row, service_hours_per_day)
        if start is not None and end is not None:
            details.append(f"{start}～{end}")
        if days is not None:
            details.append(f"{days}天")
        labels.append(f"{name}（{'，'.join(details)}）" if details else name)
    return "\n".join(labels) or None


def resolve_authoritative_precontract_service_dates(
    cursor, order, *, lock: bool = False, prefer_confirmed_dates: bool = True,
) -> tuple[date, ...]:
    """Read valid Orders-owned confirmed dates before deriving a calendar.

    An old stored end date does not invalidate the confirmed daily list.
    A changed first day or day count does invalidate it. Explicit rest-policy
    changes may opt out for a candidate calculation, not rewrite confirmation.
    """
    try:
        service_days = int(order.get("service_days") or 0)
    except (TypeError, ValueError):
        return ()
    if prefer_confirmed_dates and type(order.get("start_date")) is date and service_days > 0:
        _, confirmed_dates = _select_confirmed_service_dates(cursor, order["case_no"], lock)
        if (confirmed_dates and len(confirmed_dates) == service_days
                and confirmed_dates[0] == order["start_date"]
                and all(type(day) is date for day in confirmed_dates)
                and all(a < b for a, b in zip(confirmed_dates, confirmed_dates[1:]))):
            return confirmed_dates
    return _expected_service_dates(order)


def _expected_service_dates(case: dict[str, object]) -> tuple[date, ...]:
    start = case.get("start_date")
    mode = _canonical_service_mode(case.get("service_type"))
    try:
        service_days = int(case.get("service_days") or 0)
    except (TypeError, ValueError):
        return ()
    holidays = _special_holiday_dates(case.get("custom_rest_dates"))
    if type(start) is not date or mode is None or service_days <= 0 or holidays is None:
        return ()
    try:
        return calculate_service_dates(start, service_days, mode, holidays)
    except (TypeError, ValueError):
        return ()


def _segment_staff_summary(plan: dict[str, object]) -> str | None:
    segments = tuple(plan.get("segments") or ())
    allocations = tuple(plan.get("allocations") or ())
    if len(segments) == 1:
        value = segments[0].get("staff_name")
        return str(value).strip() if value is not None else None
    labels = []
    for segment in segments:
        name = str(segment.get("staff_name") or "").strip()
        if not name:
            continue
        dates = tuple(
            day for owner, day in allocations if int(owner["id"]) == int(segment["id"])
        )
        details = []
        if dates:
            details.extend((f"{dates[0]}～{dates[-1]}", f"{len(dates)}天"))
        labels.append(f"{name}（{'，'.join(details)}）" if details else name)
    return "\n".join(labels) or None


def _owner_values(facts: dict[str, object], owner: str) -> dict[str, object]:
    prefixes = {
        "order": {"case_no", "start_date", "end_date", "service_days", "service_hours_per_day", "floor_fee", "special_holidays", "contract_signed_date"},
        "client": {
            "client_name", "client_birth_date", "client_identity_card", "phone", "address", "city", "service_time",
            "service_type", "baby_info", "delivery_type", "residence_type", "notes", "email", "identity_status",
        },
        "staff": {"staff_name", "staff_phone", "city", "address"},
    }[owner]
    return {key: facts.get(key) for key in sorted(prefixes)}


def _assignment_values(row: dict[str, object]) -> dict[str, object]:
    return {
        key: row.get(key)
        for key in (
            "assignment_id",
            "case_no",
            "staff_id",
            "assigned_start_date",
            "assigned_end_date",
            "planned_hours",
            "hourly_rate",
            "status",
        )
    }


def _extend_owner_facts(
    connection: Any,
    case_no: str,
    facts: dict[str, object],
    owners: dict[str, str],
    assignment_id: int | None,
    staff_id: int | None,
    *,
    expected_service_dates: tuple[date, ...] = (),
    use_expected_service_dates: bool = False,
    use_case_service_hours: bool = False,
    use_calculable_client_finance: bool = False,
) -> None:
    """Borrow existing typed Finance/Payroll/Scheduling readers when bootstrapped."""
    # Client/Case Import is an independent owner.  Its normalized email read
    # must remain available even when an unrelated optional Finance/Payroll
    # bootstrap is absent.
    client_email: str | None = None
    subsidy_claim: dict[str, object] | None = None
    try:
        with connection.cursor() as cursor:
            client_email = _load_client_email(cursor, case_no)
            subsidy_claim = _load_approved_subsidy_claim(cursor, case_no, assignment_id)
    except Exception:
        client_email = None
    finance = None
    try:
        with connection.cursor() as cursor:
            order_row = select_order(cursor, case_no, lock=False)
            if use_calculable_client_finance:
                try:
                    finance, _ = load_calculable_client_finance_facts(
                        cursor, order_row, lock=False, allow_planned=False,
                    )
                except ValueError:
                    finance = None
            if finance is None:
                finance = load_contract_client_finance_facts(
                    cursor, order_row, lock=False
                )
        # Candidate information uses current Orders dates; signed commitment
        # days remain authoritative for the full contract projection.
        if expected_service_dates and (use_expected_service_dates or not finance.charge_days):
            total_hours = Decimal(len(expected_service_dates)) * Decimal(
                str(finance.service_hours_per_day)
            )
            coverage = _derive_contract_subsidy_coverage(
                facts, total_hours,
                volume=AgreedVolume(len(expected_service_dates), Decimal(str(finance.service_hours_per_day))),
            ) if finance.pricing is None else None
            finance = replace(
                finance,
                charge_days=tuple(ClientChargeDay(day, False) for day in expected_service_dates),
                client_service_charge_waived=(
                    coverage.is_full_subsidy_order if coverage is not None else False
                ),
            )
            facts["total_hours"] = finance.total_charge_hours if finance.ordered_pricing_plans else total_hours
        if use_case_service_hours and facts.get("total_hours") is None and finance.charge_days:
            facts["total_hours"] = finance.total_charge_hours
        payment = finance.payment_terms
        facts.update(
            {
                "client_finance_account_version": finance.account_version,
                "deposit_service_days": payment.deposit_service_days,
                "client_hourly_rate": payment.client_hourly_rate.amount,
                "deposit_due_date": payment.deposit_due_date,
                "first_payment_due_date": payment.first_payment_due_date,
                "second_payment_due_date": payment.second_payment_due_date,
            }
        )
        finance_candidate = build_client_finance_terms_candidate(
            finance, f"contract-preview:{case_no}"
        )
        for stage in finance_candidate.stage_plans:
            facts[_stage_fact_key(stage.payment_stage.value, "amount")] = stage.amount.amount
            facts[_stage_fact_key(stage.payment_stage.value, "due_date")] = stage.due_date
        # Client Finance already owns the typed stage plan.  Expose its
        # aggregate as a named projection so the XLSX renderer does not
        # recalculate or combine money fields.
        facts["total_employer_self_pay_payable"] = sum(
            stage.amount.amount for stage in finance_candidate.stage_plans
        )
        facts["first_payment_amount"] = facts.get("first_amount")
        facts["second_payment_amount"] = facts.get("second_amount")
        facts["second_payment_due_date"] = facts.get("second_due_date")
        owners["client_finance"] = projection_fingerprint(
            {
                "account_version": finance.account_version,
                "payment_terms": {
                    "deposit_service_days": payment.deposit_service_days,
                    "client_hourly_rate": payment.client_hourly_rate.amount,
                    "deposit_due_date": payment.deposit_due_date,
                    "first_payment_due_date": payment.first_payment_due_date,
                    "second_payment_due_date": payment.second_payment_due_date,
                },
                "candidate": finance_candidate.fingerprint.value,
                "client_virtual_account": facts.get("client_virtual_account"),
            }
        )
        if finance.ordered_pricing_plans:
            _project_ordered_contract_facts(facts, owners, finance)
        else:
            _project_subsidy_coverage(facts, owners, finance.pricing, volume=finance.charge_volume)
        if subsidy_claim is not None:
            facts["subsidy_hours"] = subsidy_claim["claimed_hours"]
            facts["subsidy_salary"] = subsidy_claim["approved_amount"]
            owners["government_subsidy"] = projection_fingerprint(subsidy_claim)
        # Client payment fields do not depend on a Payroll bootstrap.
        with connection.cursor() as cursor:
            typed = load_preview_facts(cursor, case_no)
            commitment = _load_commitment(cursor, case_no)
            rate = _load_assignment_payroll_rate(cursor, assignment_id)
            rate_override = load_explicit_case_service_rate(cursor, case_no)
            refund_destination = _load_client_refund_destination(cursor, case_no)
        if rate_override is not None:
            facts["multi_birth_count"] = rate_override.multi_birth_count
            rate = {
                "hourly_rate_ntd": rate_override.hourly_rate_ntd,
                "policy_version": rate_override.policy_version,
                "policy_kind": rate_override.policy_kind,
            }
        owners["payroll"] = projection_fingerprint(
            {
                "payroll_version": typed.payroll.payroll_version,
                "staff_payment_due_date": typed.payroll.staff_payment_due_date,
                "source_terms": tuple(
                    {
                        "assignment_id": item.source_assignment_id,
                        "staff_id": item.staff_id,
                        "policy_version": item.policy_version,
                        "policy_kind": item.policy_kind.value,
                    }
                    for item in typed.payroll.source_terms
                ),
            }
        )
        service_obligations = tuple(
            item
            for item in typed.payroll.existing_obligations
            if item.obligation_kind.value == "service_pay"
            and item.direction.value == "payable_to_staff"
        )
        exact_obligations = (
            tuple(
                item
                for item in service_obligations
                if item.source_assignment_id == assignment_id
            )
            if assignment_id is not None
            else service_obligations
        )
        if len(exact_obligations) == 1:
            obligation = exact_obligations[0]
            facts["staff_payable_total"] = obligation.contractual_amount.amount
            facts["staff_payable_due_date"] = obligation.due_date
            owners["staff_payables"] = projection_fingerprint(
                {
                    "obligation_identity": obligation.obligation_identity,
                    "assignment_id": obligation.source_assignment_id,
                    "staff_id": obligation.staff_id,
                    "contracted_amount": obligation.contractual_amount.amount,
                    "due_date": obligation.due_date,
                }
            )
        if commitment is not None:
            facts.update(
                {
                    "committed_service_start_date": commitment["start_date"],
                    "committed_service_end_date": commitment["end_date"],
                }
            )
            owners["scheduling"] = projection_fingerprint(
                {
                    "assignment": owners["scheduling"],
                    "commitment_id": commitment["id"],
                    "matching_plan_id": commitment["matching_plan_id"],
                    "plan_snapshot_sha256": commitment["plan_snapshot_sha256"],
                    "start_date": commitment["start_date"],
                    "end_date": commitment["end_date"],
                    "service_day_count": commitment["service_day_count"],
                }
            )
        if assignment_id is not None:
            source = next(
                (item for item in typed.payroll.source_terms if item.source_assignment_id == assignment_id),
                None,
            )
            if source is not None:
                facts["payroll_payment_date"] = typed.payroll.staff_payment_due_date
            if rate is not None:
                facts["service_unit_price"] = rate["hourly_rate_ntd"]
                facts["assignment_hourly_rate"] = rate["hourly_rate_ntd"]
                owners["payroll"] = projection_fingerprint(
                    {
                        "payroll": owners["payroll"],
                        "assignment_id": assignment_id,
                        "hourly_rate_ntd": rate["hourly_rate_ntd"],
                        "policy_version": rate["policy_version"],
                        "policy_kind": rate["policy_kind"],
                    }
                )
        if refund_destination is not None:
            facts["bank_code"] = refund_destination["bank_code"]
            facts["bank_account"] = refund_destination["bank_account"]
            owners["client_finance"] = projection_fingerprint(
                {
                    "client_finance": owners["client_finance"],
                    "refund_obligation_identity": refund_destination["refund_obligation_identity"],
                    "bank_code": refund_destination["bank_code"],
                    "bank_account": refund_destination["bank_account"],
                }
            )
        if client_email is not None:
            facts["email"] = client_email
            owners["client"] = projection_fingerprint(
                {"client": owners.get("client"), "email": client_email}
            )
        if finance.pricing is not None:
            from infrastructure.mysql.payroll_installments import payment_date_projection, hourly_rate_projection
            if finance.ordered_pricing_plans:
                # Scope staff facts to the assignment's actual dates rather than
                # dividing its mixed planned hours by a scalar daily hours.
                if assignment_id is not None and not use_case_service_hours:
                    segment = next((item for item in typed.scheduling.segments
                                    if item.assignment_id == assignment_id), None)
                    if segment is None or not segment.official_service_dates:
                        raise ValueError("contract_preview_service_dates_stale")
                    _project_ordered_contract_facts(facts, owners, finance, staff_dates=segment.official_service_dates)
                    if subsidy_claim is not None:
                        facts["subsidy_hours"] = subsidy_claim["claimed_hours"]
                else:
                    facts['service_unit_price'] = ordered_service_terms_display(finance.ordered_pricing_plans,
                        allocations=finance.ordered_allocations)['service_unit_price']
            else:
                facts['service_unit_price'] = hourly_rate_projection(finance.pricing)
            if len(exact_obligations) == 1:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments WHERE obligation_identity=%s ORDER BY due_date,funding_kind', (exact_obligations[0].obligation_identity,))
                    portions = tuple((row['funding_kind'],int(row['amount_ntd']),row['due_date']) for row in cursor.fetchall())
                facts['staff_payable_due_date'] = payment_date_projection(portions)
                facts['payroll_payment_date'] = facts['staff_payable_due_date']
            owners['payroll'] = projection_fingerprint({'payroll':owners.get('payroll'),'rate':facts['service_unit_price'],'due':facts.get('staff_payable_due_date')})
    except Exception:
        if (finance is not None and finance.ordered_pricing_plans
                and not facts.get("_ordered_service_display")):
            for key in ("service_time", "service_hours_per_day", "client_hourly_rate",
                        "service_unit_price", "total_hours", "subsidy_hours", "projected_subsidy_amount"):
                facts.pop(key, None)
        if (finance is not None and finance.ordered_pricing_plans
                and assignment_id is not None and not use_case_service_hours
                and not facts.get("_ordered_staff_scope")):
            for key in ("service_time", "service_unit_price", "assignment_service_days",
                        "total_hours", "subsidy_hours", "projected_subsidy_amount"):
                facts.pop(key, None)
        # Missing owner bootstrap is represented by missing typed facts and is
        # surfaced by the Preview mapping blockers; no fallback formula exists.
        owners.setdefault(
            "client_finance",
            projection_fingerprint({"status": "unavailable", "case_no": case_no}),
        )
        owners.setdefault(
            "payroll",
            projection_fingerprint({"status": "unavailable", "case_no": case_no}),
        )


def _load_commitment(cursor: Any, case_no: str) -> dict[str, object] | None:
    cursor.execute(
        "SELECT commitment.id,commitment.matching_plan_id,commitment.plan_snapshot_sha256,"
        "MIN(days.service_date) AS start_date,MAX(days.service_date) AS end_date,"
        "COUNT(*) AS service_day_count "
        "FROM precontract_service_commitments commitment "
        "JOIN precontract_service_commitment_days days "
        "ON days.commitment_id=commitment.id "
        "WHERE commitment.case_no=%s GROUP BY commitment.id,commitment.matching_plan_id,"
        "commitment.plan_snapshot_sha256 ORDER BY commitment.id DESC LIMIT 1",
        (case_no,),
    )
    return cursor.fetchone()


def _load_assignment_payroll_rate(cursor: Any, assignment_id: int | None) -> dict[str, object] | None:
    if assignment_id is None:
        return None
    cursor.execute(
        "SELECT hourly_rate_ntd,policy_version,policy_kind "
        "FROM assignment_payroll_rate_snapshots WHERE assignment_id=%s",
        (assignment_id,),
    )
    return cursor.fetchone()


def _load_client_refund_destination(cursor: Any, case_no: str) -> dict[str, object] | None:
    """Read the immutable Client Finance refund recipient, if one is unique."""
    cursor.execute(
        "SELECT snapshot.refund_obligation_identity,snapshot.bank_code,snapshot.bank_account "
        "FROM client_refund_recipient_snapshots snapshot "
        "JOIN client_obligations obligation "
        "ON obligation.obligation_identity=snapshot.refund_obligation_identity "
        "WHERE snapshot.case_no=%s AND obligation.obligation_type='refund' "
        "ORDER BY snapshot.refund_obligation_identity",
        (case_no,),
    )
    rows = tuple(cursor.fetchall() or ())
    return rows[0] if len(rows) == 1 else None


def _load_client_email(cursor: Any, case_no: str) -> str | None:
    """Read the current effective Case Import email, including saved corrections."""
    cursor.execute(
        "SELECT record.email,state.effective_values_json FROM beclass_records record "
        "LEFT JOIN beclass_record_correction_states state "
        "ON state.beclass_record_id=record.id WHERE record.bound_case_no=%s ORDER BY record.id",
        (case_no,),
    )
    rows = tuple(cursor.fetchall() or ())
    if len(rows) != 1:
        return None
    row = rows[0]
    if not isinstance(row, dict):
        return None
    corrections = row.get("effective_values_json")
    if isinstance(corrections, str):
        try:
            corrections = json.loads(corrections)
        except (TypeError, ValueError):
            corrections = {}
    if not isinstance(corrections, dict):
        corrections = {}
    value = corrections["email"] if "email" in corrections else row.get("email")
    value = str(value).strip() if value is not None else ""
    return value or None


def _load_approved_subsidy_claim(
    cursor: Any, case_no: str, assignment_id: int | None
) -> dict[str, object] | None:
    """Read one exact approved Government Subsidy claim item, if present."""
    if assignment_id is None:
        return None
    cursor.execute(
        "SELECT item.id,item.batch_id,item.assignment_id,item.staff_id,"
        "item.claimed_hours,item.unit_price,item.requested_amount,"
        "item.approved_amount,b.status,account.aggregate_version "
        "FROM subsidy_claim_batch_items item "
        "JOIN subsidy_claim_batches b ON b.id=item.batch_id "
        "JOIN government_subsidy_batch_accounts account ON account.batch_id=item.batch_id "
        "WHERE item.case_no=%s AND item.assignment_id=%s AND b.status='approved' "
        "ORDER BY item.batch_id DESC,item.id DESC LIMIT 2",
        (case_no, assignment_id),
    )
    rows = tuple(cursor.fetchall() or ())
    if len(rows) != 1:
        return None
    row = rows[0]
    try:
        approved_amount = row["approved_amount"]
        if approved_amount is None or approved_amount <= 0:
            return None
        return {
            "claim_item_id": int(row["id"]),
            "batch_id": int(row["batch_id"]),
            "assignment_id": int(row["assignment_id"]),
            "staff_id": int(row["staff_id"]),
            "claimed_hours": row["claimed_hours"],
            "unit_price": row["unit_price"],
            "requested_amount": row["requested_amount"],
            "approved_amount": approved_amount,
            "batch_version": int(row["aggregate_version"]),
        }
    except (KeyError, TypeError, ValueError):
        return None


def _stage_fact_key(stage: str, suffix: str) -> str:
    return f"{stage}_{suffix}"


def _canonical_service_mode(value: object) -> str | None:
    return canonical_service_mode(value)


def _special_holidays_text(value: object) -> str | None:
    """Project Orders' normalized rest-date JSON to the template's text cell."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        return None
    return "、".join(item.strip() for item in value)


def _special_holiday_dates(value: object) -> tuple[date, ...] | None:
    if value is None:
        return ()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, list):
        return None
    try:
        dates = tuple(date.fromisoformat(str(item).strip()) for item in value)
    except (TypeError, ValueError):
        return None
    return tuple(sorted(set(dates)))


def _contract_subsidy_volume(
    facts: dict[str, object], volume: DailyScheduleVolume | AgreedVolume | None = None,
) -> DailyScheduleVolume | AgreedVolume | None:
    if isinstance(volume, AgreedVolume) or (isinstance(volume, DailyScheduleVolume) and volume.days):
        return volume
    if facts.get("service_days") is None or facts.get("service_hours_per_day") is None:
        return None
    days = Decimal(str(facts["service_days"]))
    hours = Decimal(str(facts["service_hours_per_day"]))
    if not days.is_finite() or days < 0 or days != days.to_integral_value():
        raise ValueError("pricing_service_days_invalid")
    if not hours.is_finite() or hours < 0:
        raise ValueError("pricing_service_hours_invalid")
    return AgreedVolume(int(days), hours)


def _project_subsidy_coverage(
    facts: dict[str, object], owners: dict[str, str], pricing=None, *,
    volume: DailyScheduleVolume | AgreedVolume | None = None,
) -> None:
    """Expose the existing Client Finance typed coverage result by name."""
    identity = facts.get("identity_status")
    total_hours = facts.get("total_hours")
    if not isinstance(identity, str) or total_hours is None:
        return
    if pricing is not None:
        from domains.government_subsidy.pricing import subsidy_claim_amount

        coverage_volume = _contract_subsidy_volume(facts, volume)
        if coverage_volume is None:
            covered, excess = pricing.split_hours(Decimal(str(total_hours)))
        else:
            allocation = allocate_subsidy_hours(
                coverage_volume,
                subsidy_limit=pricing.subsidy_hours,
                daily_subsidy_limit=pricing.daily_subsidy_hours,
            )
            covered, excess = allocation.covered_hours, allocation.excess_hours
        facts["subsidy_hours"] = covered
        facts["projected_subsidy_amount"] = subsidy_claim_amount(
            covered, pricing.subsidy_hours, pricing.payroll.covered,
        )
        hours = Decimal(str(facts.get("service_hours_per_day") or 0))
        if hours > 0:
            facts["client_finance_self_pay_days"] = excess / hours
        owners["client_finance"] = projection_fingerprint(
            {"client_finance": owners.get("client_finance"), "subsidy_hours": covered, "rate": pricing.payroll.covered}
        )
        return
    coverage = _derive_contract_subsidy_coverage(
        facts, Decimal(str(total_hours)), volume=volume,
    )
    if coverage is None:
        return
    service_hours_per_day = facts.get("service_hours_per_day")
    try:
        hours_per_day = Decimal(str(service_hours_per_day))
        if hours_per_day <= 0:
            return
        facts["client_finance_self_pay_days"] = (
            coverage.self_pay_service_hours / hours_per_day
        )
    except (TypeError, ValueError, ArithmeticError):
        return
    if coverage.subsidy_hours <= 0:
        return
    facts["subsidy_hours"] = coverage.subsidy_hours
    facts["projected_subsidy_amount"] = (
        coverage.subsidy_hours * coverage.subsidy_claim_hourly_rate
    )
    owners["client_finance"] = projection_fingerprint(
        {
            "client_finance": owners.get("client_finance"),
            "coverage": {
                "identity_status": coverage.identity_status,
                "total_service_hours": coverage.total_service_hours,
                "subsidy_hours": coverage.subsidy_hours,
                "subsidy_claim_hourly_rate": coverage.subsidy_claim_hourly_rate,
            },
        }
    )


def _derive_contract_subsidy_coverage(
    facts: dict[str, object], total_hours: Decimal, *,
    volume: DailyScheduleVolume | AgreedVolume | None = None,
):
    identity = facts.get("identity_status")
    if not isinstance(identity, str):
        return None
    try:
        coverage_volume = _contract_subsidy_volume(facts, volume)
        coverage_args = {}
        if isinstance(coverage_volume, DailyScheduleVolume):
            hours_sequence = tuple(hours for hours, _ in coverage_volume.days)
            total_hours = sum(hours_sequence, Decimal(0))
            coverage_args["daily_hours_sequence"] = hours_sequence
        elif isinstance(coverage_volume, AgreedVolume):
            total_hours = coverage_volume.service_days * coverage_volume.daily_hours
            coverage_args.update(
                service_days=coverage_volume.service_days, daily_service_hours=coverage_volume.daily_hours,
            )
        return derive_subsidy_coverage(
            identity,
            total_hours,
            Decimal(str(facts.get("floor_fee") or 0)),
            **coverage_args,
        )
    except (TypeError, ValueError, ArithmeticError):
        return None


_FULL_DUE_DATE = re.compile(r"^\d{4}([/-])\d{2}\1\d{2}$")


def _due_date_from_due_month(value: object) -> date | None:
    """Accept only a fully specified legacy date, never infer a day."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _FULL_DUE_DATE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text.replace("/", "-"))
    except ValueError:
        return None


__all__ = ["MySqlFullContractProjectionRepository"]
