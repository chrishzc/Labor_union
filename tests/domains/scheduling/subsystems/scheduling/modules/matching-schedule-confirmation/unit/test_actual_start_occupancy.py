"""Effective shift evidence determines cross-case occupancy in the current UoW."""

from dataclasses import replace
from datetime import date, time
from types import SimpleNamespace

import pytest

from domains.orders.terms import ServiceTimeTerms
from domains.scheduling.assignment_plan import ShiftOccupancyConflict, first_shift_conflict, shift_occupancy_conflict
from domains.scheduling.generation import AssignmentCandidate
from infrastructure.mysql.scheduling_occupancy_facts import historical_reservation_occupancy, load_occupancy_snapshot


DAY = date(2026, 11, 23)
TERMS = ServiceTimeTerms(time(8), time(12), 0)
ASSIGNMENTS = (AssignmentCandidate(
    candidate_key="assignment:1", source_assignment_id=None, staff_id=7, sequence=1,
    assigned_start_date=DAY, assigned_end_date=DAY, service_dates=(DAY,), actual_hours=4,
),)


class _Cursor:
    def __init__(self, current_actual, other_actual, source="schedule"):
        self.current_actual, self.other_actual, self.source = current_actual, other_actual, source
        self.sql = ""

    def execute(self, sql, params):
        self.sql = sql

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def fetchone(self):
        if "SELECT service_start_time" in self.sql:
            return {"service_start_time": time(8), "service_end_time": time(12), "service_end_day_offset": 0}
        return {"actual_start_date": self.current_actual}

    def fetchall(self):
        if "FROM staff s LEFT JOIN staff_lifecycle_states" in self.sql:
            return [{"id": 7, "status": "active", "lifecycle_state": "active"}]
        row = {"staff_id": 7, "occupancy_date": DAY, "case_no": "OTHER", "owner_case_no": "OTHER",
               "actual_start_date": self.other_actual, "service_start_time": time(8),
               "service_end_time": time(12), "service_end_day_offset": 0}
        if self.sql.startswith("SELECT s.id AS source_id") and self.source in {"schedule", "unknown"}:
            assert "sa.effective_generation_id=g.id" in self.sql
            assert "a.staff_id=s.staff_id" in self.sql
            return [{**row, "source_confirmed": self.source == "schedule"}]
        if "FROM caregiver_availability_lock_days" in self.sql and self.source == "lock":
            return [{**row, "lock_id": 3}]
        if "FROM scheduling_staff_unavailability_blocks" in self.sql and self.source == "unavailable":
            return [{"staff_id": 7, "start_date": DAY, "end_date": DAY}]
        return []


@pytest.mark.parametrize("current_actual,other_actual", [(None, None), (DAY, None), (None, DAY), (DAY, DAY)])
def test_canonical_assignment_uses_current_shift_without_actual_start_gate(current_actual, other_actual):
    facts, _ = load_occupancy_snapshot(_Cursor(current_actual, other_actual), (7,), "CURRENT", lock=True)
    assert first_shift_conflict("CURRENT", TERMS, ASSIGNMENTS, facts) is facts[0]
    assert shift_occupancy_conflict(DAY, TERMS, facts[0]) is ShiftOccupancyConflict.BLOCKING
    assert facts[0].actual_start_date == other_actual


@pytest.mark.parametrize(("source", "outcome"), [
    ("unavailable", ShiftOccupancyConflict.BLOCKING),
    ("unknown", ShiftOccupancyConflict.REQUIRES_REVIEW),
])
def test_non_case_unavailability_and_unknown_ownership_have_distinct_outcomes(source, outcome):
    facts, _ = load_occupancy_snapshot(_Cursor(None, None, source), (7,), "CURRENT", lock=True)
    assert first_shift_conflict("CURRENT", TERMS, ASSIGNMENTS, facts) is not None
    assert shift_occupancy_conflict(DAY, TERMS, facts[0]) is outcome


@pytest.mark.parametrize("current_actual,other_actual", [(None, None), (DAY, None), (None, DAY), (DAY, DAY)])
def test_waiting_deposit_never_blocks_canonical_assignment(current_actual, other_actual):
    facts, _ = load_occupancy_snapshot(_Cursor(current_actual, other_actual, "lock"), (7,), "CURRENT", lock=True)
    assert first_shift_conflict("CURRENT", TERMS, ASSIGNMENTS, facts) is None


@pytest.mark.parametrize("wanted_hour", [8, 12, 13])
def test_historical_reservation_never_blocks_formal_assignment(wanted_hour):
    first, last = date(2026, 11, 20), date(2026, 11, 25)
    occupied = historical_reservation_occupancy({
        "staff_id": 7, "case_no": "HISTORY", "start_date": first, "end_date": last,
        "actual_start_date": first, "service_start_time": time(8),
        "service_end_time": time(12), "service_end_day_offset": 0,
    })
    wanted = ServiceTimeTerms(time(wanted_hour), time(wanted_hour + 4), 0)
    assert first_shift_conflict("CURRENT", wanted, ASSIGNMENTS, (occupied,)) is None


def test_effective_overnight_shift_blocks_a_next_day_overlap():
    facts, _ = load_occupancy_snapshot(_Cursor(None, None), (7,), "CURRENT", lock=True)
    occupied = replace(facts[0], service_time=ServiceTimeTerms(time(21), time(9), 1))
    next_day = date(2026, 11, 24)
    assignments = (replace(
        ASSIGNMENTS[0], assigned_start_date=next_day, assigned_end_date=next_day, service_dates=(next_day,),
    ),)
    assert first_shift_conflict("CURRENT", TERMS, assignments, (occupied,)) is occupied


@pytest.mark.parametrize("other_actual", [None, DAY])
def test_actual_start_repository_rechecks_effective_shift_before_order_write(other_actual):
    from infrastructure.mysql.order_actual_start_repository import MySqlOrderActualStartRepository
    cursor = _Cursor(None, other_actual)
    repository = MySqlOrderActualStartRepository(SimpleNamespace(cursor=lambda: cursor))
    candidate = SimpleNamespace(case_no="CURRENT", assignments=ASSIGNMENTS)
    with pytest.raises(ValueError, match="actual_start_staff_schedule_conflict"):
        repository.validate_replacement_availability(candidate, actual_start_date=DAY, lock=True)
