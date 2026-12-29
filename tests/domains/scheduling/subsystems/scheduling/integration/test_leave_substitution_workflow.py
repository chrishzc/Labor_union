"""
File: test_leave_substitution_workflow.py
Description: 驗證 Scheduling 請假代班規則與服務中代班文件例外。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from domains.scheduling.leave_substitution import (
    LeaveSubstitutionFacts,
    LeaveSubstitutionDomainError,
    LeaveResolutionType,
    LeaveSubstitutionBatchIntent,
    LeaveSubstitutionItem,
    OfficialScheduleFact,
    build_leave_substitution_candidate,
)
from domains.scheduling.assignment_plan import (
    AssignmentPlanFacts,
    EffectiveAssignmentFact,
)
from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
from infrastructure.mysql import leave_substitution_repository
from subsystems.scheduling.holiday_calendar_query import HolidayCalendarFacts
from subsystems.scheduling.leave_substitution_workflow import (
    _canonical_staff_ids,
    _query_holiday_facts,
    leave_request_fingerprint,
)


def _intent() -> LeaveSubstitutionBatchIntent:
    return LeaveSubstitutionBatchIntent(
        1,
        (LeaveSubstitutionItem(10, date(2026, 8, 3), LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS),),
    )


def test_leave_substitution_workflow_is_readable_source_without_bridge():
    source = Path("subsystems/scheduling/leave_substitution_workflow.py").read_text(encoding="utf-8")
    assert "load_preserved_module" not in source
    assert "_bytecode_bridge" not in source


def test_leave_request_fingerprint_is_deterministic_for_typed_batch():
    assert leave_request_fingerprint(_intent()) == leave_request_fingerprint(_intent())


def test_leave_request_fingerprint_includes_specified_replacement_date():
    first = LeaveSubstitutionBatchIntent(
        1,
        (
            LeaveSubstitutionItem(
                10,
                date(2026, 8, 3),
                LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS,
                replacement_work_date=date(2026, 8, 11),
            ),
        ),
    )
    second = LeaveSubstitutionBatchIntent(
        1,
        (
            LeaveSubstitutionItem(
                10,
                date(2026, 8, 3),
                LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS,
                replacement_work_date=date(2026, 8, 12),
            ),
        ),
    )

    assert leave_request_fingerprint(first) != leave_request_fingerprint(second)


def test_preflight_staff_ids_must_be_already_canonical():
    assert _canonical_staff_ids((1, 2)) == (1, 2)
    with pytest.raises(ValueError, match="canonical"):
        _canonical_staff_ids((2, 1))


def test_holiday_rest_day_defers_service_without_changing_contract_day_count():
    service_dates = (date(2026, 8, 1), date(2026, 8, 2), date(2026, 8, 3))
    assignment = EffectiveAssignmentFact(1, 1, 1, service_dates[0], service_dates[-1], service_dates)
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts("case-1", 1, 1, 1, 1, 1, 3, 8, True, (assignment,)),
        tuple(OfficialScheduleFact(index + 1, 1, 1, value) for index, value in enumerate(service_dates)),
        False,
    )
    intent = LeaveSubstitutionBatchIntent(
        1,
        (LeaveSubstitutionItem(1, service_dates[0], LeaveResolutionType.SUBSTITUTE, 2),),
    )

    candidate = build_leave_substitution_candidate(
        facts,
        intent,
        (date(2026, 8, 2),),
    )

    planned_dates = sorted(
        service_date
        for assignment in candidate.scheduling.assignments
        for service_date in assignment.service_dates
    )
    assert planned_dates == [date(2026, 8, 1), date(2026, 8, 3), date(2026, 8, 4)]
    assert len(planned_dates) == facts.assignment_plan.contracted_service_days


def test_automatic_defer_skips_case_fixed_rest_weekdays():
    service_dates = (date(2026, 9, 18), date(2026, 9, 21), date(2026, 9, 22))
    assignment = EffectiveAssignmentFact(1, 1, 1, service_dates[0], service_dates[-1], service_dates)
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts("case-weekend", 1, 1, 1, 1, 1, 3, 8, True, (assignment,)),
        tuple(OfficialScheduleFact(index + 1, 1, 1, value) for index, value in enumerate(service_dates)),
        False,
        (5, 6),
    )

    candidate = build_leave_substitution_candidate(
        facts,
        LeaveSubstitutionBatchIntent(
            1,
            (LeaveSubstitutionItem(1, service_dates[0], LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS),),
        ),
    )

    assert candidate.scheduling.assignments[0].service_dates == (
        date(2026, 9, 21),
        date(2026, 9, 22),
        date(2026, 9, 23),
    )


def test_substitution_preserves_existing_approved_holiday_work_date():
    service_dates = (date(2026, 10, 9), date(2026, 10, 10), date(2026, 10, 12))
    assignment = EffectiveAssignmentFact(1, 1, 1, service_dates[0], service_dates[-1], service_dates)
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts("case-holiday-work", 1, 1, 1, 1, 1, 3, 8, True, (assignment,)),
        tuple(OfficialScheduleFact(index + 1, 1, 1, value) for index, value in enumerate(service_dates)),
        False,
        (5, 6),
        (date(2026, 10, 10),),
    )

    candidate = build_leave_substitution_candidate(
        facts,
        LeaveSubstitutionBatchIntent(
            1,
            (LeaveSubstitutionItem(1, service_dates[0], LeaveResolutionType.SUBSTITUTE, 2),),
        ),
        (date(2026, 10, 10),),
    )

    planned_dates = sorted(
        service_date
        for segment in candidate.scheduling.assignments
        for service_date in segment.service_dates
    )
    assert planned_dates == list(service_dates)


def test_specified_replacement_moves_only_selected_service_and_conserves_days():
    service_dates = (date(2026, 9, 18), date(2026, 9, 21), date(2026, 9, 23))
    assignment = EffectiveAssignmentFact(1, 1, 1, service_dates[0], service_dates[-1], service_dates)
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts("case-specified", 1, 1, 1, 1, 1, 3, 8, True, (assignment,)),
        tuple(OfficialScheduleFact(index + 1, 1, 1, value) for index, value in enumerate(service_dates)),
        False,
        (5, 6),
    )

    candidate = build_leave_substitution_candidate(
        facts,
        LeaveSubstitutionBatchIntent(
            1,
            (
                LeaveSubstitutionItem(
                    1,
                    service_dates[0],
                    LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS,
                    replacement_work_date=date(2026, 9, 22),
                ),
            ),
        ),
    )

    assert candidate.scheduling.assignments[0].service_dates == (
        date(2026, 9, 21),
        date(2026, 9, 22),
        date(2026, 9, 23),
    )
    assert candidate.outcomes[0].original_work_date == date(2026, 9, 18)
    assert candidate.outcomes[0].resulting_service_date == date(2026, 9, 22)


@pytest.mark.parametrize("effective_end_matches", [True, False])
def test_leave_replacement_projects_formal_dates_once_or_rejects_mismatched_bounds(
    effective_end_matches, monkeypatch,
):
    from unittest.mock import MagicMock, Mock
    from domains.orders.lifecycle import LifecycleImpactCandidate, OrderLifecycleStatus
    from domains.scheduling.generation import AssignmentIdentityResolution
    from infrastructure.mysql.leave_substitution_impact_ports import MySqlOrdersLeaveImpactPort
    from shared_kernel.clock import SystemBusinessClock
    from shared_kernel.fingerprints import fingerprint_payload
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.orders.terms_workflow import SchedulingReplacementResult
    from subsystems.scheduling.assignment_plan_impacts import AssignmentPlanDomainImpact, OrdersAssignmentImpactPayload
    from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanPersistenceContext
    from subsystems.scheduling.leave_substitution_workflow import LeaveSubstitutionWorkflowError

    case_no = "CASE-LEAVE"
    first_day, old_end, deferred_end = date(2026, 8, 3), date(2026, 8, 4), date(2026, 8, 5)
    assignment = EffectiveAssignmentFact(1, 1, 1, first_day, old_end, (first_day, old_end))
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts(case_no, 7, 3, 3, 1, 1, 2, 8, True, (assignment,)),
        (OfficialScheduleFact(10, 1, 1, first_day), OfficialScheduleFact(11, 1, 1, old_end)), False,
    )
    intent = LeaveSubstitutionBatchIntent(1, (
        LeaveSubstitutionItem(11, old_end, LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS,
                              replacement_work_date=deferred_end),
    ))
    candidate = build_leave_substitution_candidate(facts, intent).scheduling
    assert candidate.assignments[0].service_dates == (first_day, deferred_end)
    resolution = AssignmentIdentityResolution({candidate.assignments[0].candidate_key: 93})
    replace_generation = Mock(return_value=SchedulingReplacementResult(12, 4, 31, 21, resolution))
    monkeypatch.setattr(leave_substitution_repository, "persist_scheduling_replacement", replace_generation)
    fingerprint = fingerprint_payload({"case": case_no})
    context = AssignmentPlanPersistenceContext(
        IdempotencyKey("leave"), ActorContext("admin"), "approved leave", CorrelationId("leave"),
        fingerprint, fingerprint, 7, (),
    )
    lifecycle = LifecycleImpactCandidate(
        case_no, OrderLifecycleStatus.IN_SERVICE, OrderLifecycleStatus.IN_SERVICE, deferred_end,
        None, first_day, False, False, False, (), fingerprint,
    )
    impact = AssignmentPlanDomainImpact(7, 8, fingerprint, (), OrdersAssignmentImpactPayload(
        lifecycle, fingerprint, actual_start_date=first_day,
    ))
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = {
        "first_day": first_day, "last_day": deferred_end if effective_end_matches else old_end,
    }
    cursor.rowcount = 1
    cursor.lastrowid = 40
    repository = leave_substitution_repository.MySqlLeaveSubstitutionRepository(connection)
    result = repository.replace_scheduling_generation(candidate, context)
    assert replace_generation.call_args.args[1].expected_order_version == 7
    orders = MySqlOrdersLeaveImpactPort(connection, SystemBusinessClock())
    if effective_end_matches:
        orders.persist_leave_substitution(impact, context, result)
    else:
        with pytest.raises(LeaveSubstitutionWorkflowError) as caught:
            orders.persist_leave_substitution(impact, context, result)
        assert caught.value.error.code == "leave_substitution_schedule_projection_conflict"

    sql, arguments = cursor.execute.call_args_list[0].args
    assert "MIN(s.work_date)" in sql and "MAX(s.work_date)" in sql
    assert arguments == (case_no, 12)
    order_updates = [call.args[1] for call in cursor.execute.call_args_list
                     if call.args[0].startswith("UPDATE orders ")]
    assert order_updates == ([("服務中", deferred_end, first_day, None, 8, case_no, 7)]
                             if effective_end_matches else [])
    connection.commit.assert_not_called()


def test_specified_replacement_rejects_rest_or_existing_service_date():
    service_dates = (date(2026, 9, 18), date(2026, 9, 21))
    assignment = EffectiveAssignmentFact(1, 1, 1, service_dates[0], service_dates[-1], service_dates)
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts("case-specified-conflict", 1, 1, 1, 1, 1, 2, 8, True, (assignment,)),
        tuple(OfficialScheduleFact(index + 1, 1, 1, value) for index, value in enumerate(service_dates)),
        False,
        (5, 6),
    )

    for replacement_date, message in (
        (date(2026, 9, 19), "rest date"),
        (date(2026, 9, 21), "duplicate service ownership"),
    ):
        with pytest.raises(LeaveSubstitutionDomainError, match=message):
            build_leave_substitution_candidate(
                facts,
                LeaveSubstitutionBatchIntent(
                    1,
                    (
                        LeaveSubstitutionItem(
                            1,
                            service_dates[0],
                            LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS,
                            replacement_work_date=replacement_date,
                        ),
                    ),
                ),
            )


def test_specified_replacement_extends_holiday_query_to_exact_target():
    service_dates = (date(2026, 9, 18), date(2026, 9, 21))
    assignment = EffectiveAssignmentFact(1, 1, 1, service_dates[0], service_dates[-1], service_dates)
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts("case-horizon", 1, 1, 1, 1, 1, 2, 8, True, (assignment,)),
        tuple(OfficialScheduleFact(index + 1, 1, 1, value) for index, value in enumerate(service_dates)),
        False,
    )
    intent = LeaveSubstitutionBatchIntent(
        1,
        (
            LeaveSubstitutionItem(
                1,
                service_dates[0],
                LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS,
                replacement_work_date=date(2026, 12, 1),
            ),
        ),
    )

    class HolidayQuery:
        call = None

        def query(self, from_date, to_date, *, lock):
            self.call = (from_date, to_date, lock)
            return HolidayCalendarFacts("fake:holidays/v1", "version-1", ())

    holiday_query = HolidayQuery()

    _query_holiday_facts(facts, intent, holiday_query, True)

    assert holiday_query.call == (date(2026, 9, 18), date(2026, 12, 1), True)


def test_mysql_calendar_policy_treats_confirmed_schedule_dates_as_operator_verified():
    target_date = date(2026, 12, 1)
    intent = LeaveSubstitutionBatchIntent(
        1,
        (
            LeaveSubstitutionItem(
                1,
                date(2026, 9, 18),
                LeaveResolutionType.DEFER_FOLLOWING_ASSIGNMENTS,
                replacement_work_date=target_date,
            ),
        ),
    )
    schedules = (OfficialScheduleFact(1, 1, 1, date(2026, 9, 18)),)

    class Cursor:
        def __init__(self):
            self.executions = []

        def execute(self, statement, params):
            self.executions.append((statement, params))

        def fetchone(self):
            return {"service_mode": "週休2日"}

        def fetchall(self):
            return ()

    database_connection = object()
    cursor = Cursor()

    result = leave_substitution_repository._calendar_policy(
        cursor,
        database_connection,
        "case-policy",
        intent,
        schedules,
        lock=True,
    )

    assert result == ((5, 6), (date(2026, 9, 18),))
    assert any("FOR UPDATE" in statement for statement, _ in cursor.executions)


def test_in_progress_substitution_needs_no_new_contract_or_customer_signature():
    """服務中代班只依 Scheduling 根事實，不引入新的契約／簽回 gate。"""
    service_date = date(2026, 8, 5)
    assignment = EffectiveAssignmentFact(
        1,
        1,
        1,
        service_date,
        service_date,
        (service_date,),
    )
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts(
            "case-substitution-contract-exception",
            1,
            1,
            1,
            1,
            1,
            1,
            8,
            True,
            (assignment,),
        ),
        (OfficialScheduleFact(10, 1, 1, service_date),),
        False,
    )

    candidate = build_leave_substitution_candidate(
        facts,
        LeaveSubstitutionBatchIntent(
            1,
            (
                LeaveSubstitutionItem(
                    10,
                    service_date,
                    LeaveResolutionType.SUBSTITUTE,
                    2,
                ),
            ),
        ),
    )

    assert candidate.outcomes[0].resulting_staff_id == 2
    assert candidate.scheduling.assignments[0].staff_id == 2


def test_holiday_only_preview_requires_no_manual_leave_item():
    service_dates = (date(2026, 8, 1), date(2026, 8, 2), date(2026, 8, 3))
    assignment = EffectiveAssignmentFact(1, 1, 1, service_dates[0], service_dates[-1], service_dates)
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts("case-2", 1, 1, 1, 1, 1, 3, 8, True, (assignment,)),
        tuple(OfficialScheduleFact(index + 1, 1, 1, value) for index, value in enumerate(service_dates)),
        False,
    )

    candidate = build_leave_substitution_candidate(
        facts,
        LeaveSubstitutionBatchIntent(1, ()),
        (date(2026, 8, 2),),
    )

    assert candidate.outcomes == ()
    assert candidate.scheduling.assignments[0].service_dates == (
        date(2026, 8, 1), date(2026, 8, 3), date(2026, 8, 4)
    )


def test_holiday_query_version_is_deterministic_for_sorted_facts():
    query = MySqlSchedulingHolidayQuery(_HolidayConnection())

    first = query.query(date(2026, 8, 1), date(2026, 8, 31), lock=False)
    second = query.query(date(2026, 8, 1), date(2026, 8, 31), lock=False)

    assert first.holiday_version == second.holiday_version
    assert tuple(item.holiday_date for item in first.holidays) == (date(2026, 8, 8), date(2026, 8, 15))


class _HolidayConnection:
    def cursor(self):
        return _HolidayCursor()


class _HolidayCursor:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, *_args):
        return None

    def fetchall(self):
        return [
            {"holiday_date": date(2026, 8, 8), "holiday_name": "父親節", "is_double_pay_default": False},
            {"holiday_date": date(2026, 8, 15), "holiday_name": "地方紀念日", "is_double_pay_default": False},
        ]


@pytest.mark.parametrize("reverse", (False, True))
def test_segmented_leave_candidate_uses_global_daily_plan_and_conflict(reverse):
    from datetime import time, timedelta
    from decimal import Decimal
    from domains.orders.service_day_quota import ServiceDayQuota
    from domains.orders.terms import ServiceTimeTerms
    from domains.scheduling.assignment_plan import StaffOccupancyFact

    days = tuple(date(2027, 5, 1) + timedelta(days=i) for i in range(4))
    quotas = (ServiceDayQuota(2, Decimal(13)), ServiceDayQuota(2, Decimal(8)))
    if reverse:
        quotas = tuple(reversed(quotas))
    first = quotas[0].daily_hours
    assignment = EffectiveAssignmentFact(1, 7, 1, days[0], days[-1], days)
    plan = AssignmentPlanFacts(
        "CASE-1", 1, 1, 1, 1, 1, 4, first, True, (assignment,),
        external_occupancy=(StaffOccupancyFact(8, days[-1], "OTHER",
            ServiceTimeTerms(time(17), time(18), 0)),),
        service_time=ServiceTimeTerms(time(8), time(21 if first == 13 else 16), 0),
        service_day_quotas=quotas,
    )
    facts = LeaveSubstitutionFacts(plan,
        tuple(OfficialScheduleFact(i + 1, 1, 7, day) for i, day in enumerate(days)), False)
    intent = LeaveSubstitutionBatchIntent(1, (LeaveSubstitutionItem(4, days[-1], LeaveResolutionType.SUBSTITUTE, 8),))
    if reverse:
        with pytest.raises(LeaveSubstitutionDomainError, match="occupancy|staff 8"):
            build_leave_substitution_candidate(facts, intent)
    else:
        candidate = build_leave_substitution_candidate(facts, intent)
        assert tuple(item.actual_hours for item in candidate.scheduling.assignments) == (34, 8)
        assert dict(candidate.scheduling.assignments[-1].nominal_service_hours_by_date) == {days[-1]: Decimal(8)}


def test_segmented_split_leave_explains_restore_instead_of_reallocating_financial_ownership():
    from datetime import timedelta
    from decimal import Decimal
    from domains.orders.service_day_quota import ServiceDayQuota

    days = tuple(date(2027, 5, 1) + timedelta(days=i) for i in range(5))
    assignment = EffectiveAssignmentFact(1, 7, 1, days[0], days[-1], days)
    facts = LeaveSubstitutionFacts(
        AssignmentPlanFacts("CASE-1", 1, 1, 1, 1, 1, 4, 13, True, (assignment,),
            service_day_quotas=(ServiceDayQuota(2, Decimal(13)), ServiceDayQuota(2, Decimal(8)))),
        tuple(OfficialScheduleFact(i + 1, 1, 7, day, service_hours_override=4 if i in (3, 4) else None)
              for i, day in enumerate(days)), False, ordered_adjustments_require_restore=True)
    command = LeaveSubstitutionBatchIntent(1, (LeaveSubstitutionItem(2, days[1], LeaveResolutionType.SUBSTITUTE, 8),))
    with pytest.raises(LeaveSubstitutionDomainError, match="leave_ordered_date_adjustment_requires_restore"):
        build_leave_substitution_candidate(facts, command)

@pytest.mark.parametrize("handover", [False, True])
def test_segmented_split_substitution_preserves_actual_4h_day_and_total(handover):
    from datetime import timedelta
    from decimal import Decimal
    from domains.orders.service_day_quota import ServiceDayQuota

    days = tuple(date(2027, 5, 1) + timedelta(days=i) for i in range(5))
    assignment = EffectiveAssignmentFact(1, 7, 1, days[0], days[-1], days)
    rows = tuple(OfficialScheduleFact(i + 1, 1, 7, day,
                                     service_hours_override=4 if i in (3, 4) else None)
                 for i, day in enumerate(days))
    plan = AssignmentPlanFacts("CASE-1", 1, 1, 1, 1, 1, 4, 13, True, (assignment,),
        service_day_quotas=(ServiceDayQuota(2, Decimal(13)), ServiceDayQuota(2, Decimal(8))))
    facts = LeaveSubstitutionFacts(plan, rows, False, business_date=days[-1])
    command = LeaveSubstitutionBatchIntent(1, (
        LeaveSubstitutionItem(5, days[-1], LeaveResolutionType.SUBSTITUTE, 8),
    ), handover_date=days[-1] if handover else None)
    candidate = build_leave_substitution_candidate(facts, command)
    assert sum(item.actual_hours for item in candidate.scheduling.assignments) == 42
    substitute = next(item for item in candidate.scheduling.assignments if item.staff_id == 8)
    assert substitute.actual_hours == 4
    assert substitute.service_hours_overrides == ((days[-1], 4),)
    assert substitute.nominal_service_hours_by_date == ((days[-1], Decimal(4)),)

@pytest.mark.parametrize("frozen", (False, True))
def test_split_slice_substitution_distinguishes_physical_and_financial_owner(frozen):
    from datetime import timedelta
    from decimal import Decimal
    from domains.orders.financial_service_slices import FinancialServiceSlice, validate_financial_service_slices
    from domains.orders.service_day_quota import ServiceDayQuota
    from infrastructure.mysql.leave_financial_slices import _parse_slices, resolve_slice_payees, slice_snapshot
    from domains.scheduling.generation import AssignmentIdentityResolution

    days = tuple(date(2027, 5, 1) + timedelta(days=i) for i in range(5))
    rows = tuple(OfficialScheduleFact(i + 1, 1, 7, day,
                                     service_hours_override=4 if i in (3, 4) else None)
                 for i, day in enumerate(days))
    assignment = EffectiveAssignmentFact(1, 7, 1, days[0], days[-1], days)
    plan = AssignmentPlanFacts("CASE-1", 1, 1, 1, 1, 1, 4, 13, True, (assignment,),
        service_day_quotas=(ServiceDayQuota(2, Decimal(13)), ServiceDayQuota(2, Decimal(8))))
    slices = tuple(FinancialServiceSlice(
        "assignment:1", days[min(i, 3)], Decimal(13 if i < 2 else 8),
        Decimal(4 if i == 4 else 0), Decimal(13 if i < 2 else 8 if i == 2 else 4),
        day, 7, "assignment:1", 7, False, 7,
    ) for i, day in enumerate(days))
    facts = LeaveSubstitutionFacts(plan, rows, False, financial_service_slices=slices,
                                    preserve_financial_payee=frozen)
    command = LeaveSubstitutionBatchIntent(1, (
        LeaveSubstitutionItem(5, days[-1], LeaveResolutionType.SUBSTITUTE, 8),
    ))
    candidate = build_leave_substitution_candidate(facts, command)
    new = candidate.financial_service_slices
    mapped = [row for row in new if row.source_date == days[3]]
    assert [(row.offset, row.hours, row.effective_staff_id, row.payee_staff_id) for row in mapped] == [
        (Decimal(0), Decimal(4), 7, 7),
        (Decimal(4), Decimal(4), 8, 7 if frozen else 8),
    ]
    resolution = AssignmentIdentityResolution({
        assignment.candidate_key: 10 + index for index, assignment in enumerate(candidate.scheduling.assignments)
    })
    persisted = resolve_slice_payees(new, resolution)
    assert _parse_slices(slice_snapshot(persisted)) == persisted
    assert len(validate_financial_service_slices(persisted)) == 4
    assert sum(row.hours for row in persisted) == 42
    if frozen:
        assert {row.payee_assignment_identity for row in persisted} == {"assignment:1"}
    else:
        assert all(row.payee_assignment_identity != "assignment:1" for row in persisted)
    damaged = slice_snapshot(persisted)
    damaged["slices"][-1]["offset"] = "0"
    with pytest.raises(ValueError, match="financial_service_slice_source_coverage"):
        _parse_slices(damaged)
