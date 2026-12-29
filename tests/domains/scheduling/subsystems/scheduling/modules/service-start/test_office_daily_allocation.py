from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from domains.scheduling.assignment_plan import (
    AssignmentPlanDomainError, AssignmentPlanFacts, AssignmentPlanIntent, build_assignment_plan_candidate,
)
from infrastructure.mysql.service_start_arrangement import _office_assignment_intent, _office_schedule_dates


def test_office_first_schedule_allows_interleaving_without_releasing_other_entry_points():
    start = date(2027, 1, 5)
    days = tuple(start + timedelta(days=i) for i in range(4))
    segments = (
        SimpleNamespace(staff_id=7, service_dates=days[::2]),
        SimpleNamespace(staff_id=8, service_dates=days[1::2]),
    )
    assert _office_schedule_dates(segments, start) == days
    intent = _office_assignment_intent(segments, days, start)
    facts = AssignmentPlanFacts("OFFICE-1", 1, 1, 1, 1, 1, 4, 8, False, office_schedule=True)
    candidate = build_assignment_plan_candidate(facts, intent)
    assert [item.service_dates for item in candidate.scheduling.assignments] == [days[::2], days[1::2]]
    with pytest.raises(AssignmentPlanDomainError, match="intervals overlap"):
        AssignmentPlanIntent(intent.segments)
    with pytest.raises(AssignmentPlanDomainError, match="requires office first scheduling"):
        build_assignment_plan_candidate(replace(facts, office_schedule=False), intent)
    duplicate = (segments[0], SimpleNamespace(staff_id=8, service_dates=(days[0], days[3])))
    with pytest.raises(ValueError, match="office_schedule_dates_invalid"):
        _office_schedule_dates(duplicate, start)


@pytest.mark.parametrize("reverse", [False, True])
def test_office_preview_uses_whole_case_ordered_hours_for_shift_conflicts(monkeypatch, reverse):
    from datetime import time
    from decimal import Decimal
    from contextlib import nullcontext
    from domains.orders.service_day_quota import ServiceDayQuota
    from domains.orders.terms import ServiceTimeTerms
    from domains.scheduling.assignment_plan import StaffOccupancyFact
    from domains.scheduling.service_start import ServiceStartConflict
    from infrastructure.mysql import service_start_arrangement as module

    start = date(2027, 1, 5)
    days = tuple(start + timedelta(days=i) for i in range(4))
    quotas = (ServiceDayQuota(2, Decimal(13)), ServiceDayQuota(2, Decimal(8)))
    if reverse:
        quotas = tuple(reversed(quotas))
    first = quotas[0].daily_hours
    terms = SimpleNamespace(service_days=4, service_hours_per_day=first, service_day_quotas=quotas)
    facts = SimpleNamespace(
        lifecycle=SimpleNamespace(current_status=SimpleNamespace(value="訂單成立")),
        order=SimpleNamespace(terms=terms, service_data_locked=False, version=1),
        scheduling=SimpleNamespace(segments=(), generation_number=0, aggregate_version=0),
        payroll=SimpleNamespace(payroll_version=0),
    )
    segments = (SimpleNamespace(staff_id=7, service_dates=days[::2]),
                SimpleNamespace(staff_id=8, service_dates=days[1::2]))
    # The last day belongs to staff 8. 17:00 overlaps the 13h day, not the 8h day.
    occupied = (StaffOccupancyFact(8, days[-1], "OTHER",
                                   ServiceTimeTerms(time(17), time(18), 0)),)
    monkeypatch.setattr(module, "load_preview_facts", lambda *a, **kw: facts)
    monkeypatch.setattr(module, "_require_office_assignment_ownership", lambda *a, **kw: None)
    monkeypatch.setattr(module, "load_first_schedule_dates", lambda *a, **kw: ((), ()))
    monkeypatch.setattr(module, "_require_retired_staff_assignment_preservation", lambda *a, **kw: None)
    monkeypatch.setattr(module, "preflight_staff_ids", lambda *a: ())
    monkeypatch.setattr(module, "load_occupancy_snapshot", lambda *a, **kw: (occupied, ()))
    monkeypatch.setattr(module, "_require_exact_commitment_days", lambda *a, **kw: None)
    monkeypatch.setattr(module, "load_case_service_time", lambda *a, **kw:
                        ServiceTimeTerms(time(8), time(21 if first == 13 else 16), 0))
    observed = []
    def payroll(_facts, candidate, _terms):
        observed.extend(candidate.assignments)
        return SimpleNamespace(assignments=(), fingerprint=SimpleNamespace(value="fixture"))
    monkeypatch.setattr(module, "calculate_assignment_payroll", payroll)
    connection = SimpleNamespace(cursor=lambda: nullcontext(object()))
    if reverse:
        with pytest.raises(ServiceStartConflict, match="檔期衝突"):
            module.preview_office_schedule(connection, "CASE-1", segments,
                                           actual_start_date=start, reason="")
    else:
        module.preview_office_schedule(connection, "CASE-1", segments, actual_start_date=start, reason="")
        assert [item.actual_hours for item in observed] == [21, 21]
        assert dict(observed[-1].nominal_service_hours_by_date) == {days[1]: Decimal(13), days[3]: Decimal(8)}
