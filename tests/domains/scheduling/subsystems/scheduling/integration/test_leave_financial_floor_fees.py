"""Retain the original integral floor allocation across split-owner changes."""
from datetime import date, timedelta
from decimal import Decimal

import pytest

from domains.orders.financial_service_slices import FinancialServiceSlice
from domains.payroll.calculation import (
    allocate_financial_slice_floor_fee,
    original_assignment_floor_fee_allocations_from_volume,
)
from infrastructure.mysql.leave_financial_floor_fees import (
    _original_facts, floor_fee_snapshot, parse_original_assignment_floor_fees,
)
from shared_kernel.money import MoneyNTD


def _basis():
    days = tuple(date(2027, 5, 1) + timedelta(days=i) for i in range(5))
    financial = tuple({"assignment_id": 1 if i < 2 else 2,
                       "financial_assignment_identity": f"assignment:{1 if i < 2 else 2}",
                       "work_date": day, "service_hours_override": None}
                      for i, day in enumerate(days[:4]))
    slices = tuple(FinancialServiceSlice(
        f"assignment:{1 if i < 2 else 2}", days[min(i, 3)], Decimal(13 if i < 2 else 8),
        Decimal(4 if i == 4 else 0), Decimal(13 if i < 2 else 8 if i == 2 else 4),
        day, 7 if i < 2 else 9 if i < 4 else 10,
        f"assignment:{11 if i < 2 else 12 if i < 4 else 13}",
        7 if i < 2 else 9 if i < 4 else 10, False, 7 if i < 2 else 9,
    ) for i, day in enumerate(days))
    return financial, slices


def test_original_floor_basis_uses_original_dates_not_physical_split_count_and_keeps_other_staff():
    financial, slices = _basis()
    facts, actual = _original_facts(financial, slices)
    fees = original_assignment_floor_fee_allocations_from_volume(
        facts, contracted_service_days=4, contracted_service_hours=Decimal(42),
        floor_fee=MoneyNTD(405), actual_hours_by_date=actual,
    )
    assert fees == (("assignment:1", MoneyNTD(203)), ("assignment:2", MoneyNTD(202)))
    assert len(actual) == 4
    assert all(not row.service_hours_overrides for row in facts)
    after = allocate_financial_slice_floor_fee(MoneyNTD(405), slices,
                                               original_assignment_floor_fees=dict(fees))
    assert after == {
        "assignment:11": MoneyNTD(203),  # unaffected 13h source owner stays exactly 203
        "assignment:12": MoneyNTD(152),
        "assignment:13": MoneyNTD(50),
    }
    payload = {"version": 2, "slices": [row.canonical_payload() for row in slices],
               "original_assignment_floor_fees": floor_fee_snapshot(slices, fees)}
    assert parse_original_assignment_floor_fees(payload, source_slices=slices) == fees


@pytest.mark.parametrize("bad", ([], [["assignment:1", 405]], [["assignment:1", -1], ["assignment:2", 406]],
                                  [["assignment:1", 203], ["assignment:1", 202]], [["assignment:2", 202], ["assignment:1", 203]]))
def test_floor_snapshot_rejects_missing_negative_duplicate_or_noncanonical_source_map(bad):
    _, slices = _basis()
    payload = {"version": 2, "slices": [row.canonical_payload() for row in slices],
               "original_assignment_floor_fees": bad}
    with pytest.raises(ValueError, match="leave_financial_floor_fee_lineage_invalid"):
        parse_original_assignment_floor_fees(payload, source_slices=slices)


def test_legacy_slice_receipt_cannot_claim_nonzero_original_assignment_map():
    _, slices = _basis()
    assert parse_original_assignment_floor_fees(
        {"version": 1, "slices": [row.canonical_payload() for row in slices]}, source_slices=slices,
    ) == ()


@pytest.mark.parametrize("frozen", (False, True))
def test_leave_writer_binds_original_floor_allocation_to_immutable_outcome_and_retains_frozen_payee(frozen):
    from dataclasses import replace
    from types import SimpleNamespace
    import json
    from domains.scheduling.generation import AssignmentIdentityResolution
    from domains.scheduling.leave_substitution import LeaveOutcomeCandidate, LeaveResolutionType
    from infrastructure.mysql.leave_substitution_repository import _insert_outcome
    from shared_kernel.fingerprints import fingerprint_payload
    from shared_kernel.identities import IdempotencyKey

    _, slices = _basis()
    if frozen:
        slices = tuple(replace(row, payee_assignment_identity=row.source_assignment_identity,
                               payee_staff_id=row.source_staff_id) for row in slices)
    fees = (("assignment:1", MoneyNTD(203)), ("assignment:2", MoneyNTD(202)))
    last = slices[-1]
    result = SimpleNamespace(assignment_resolution=AssignmentIdentityResolution({"replacement": 13}))
    outcome = LeaveOutcomeCandidate(0, 99, 2, 9, last.effective_date, LeaveResolutionType.SUBSTITUTE,
                                    last.effective_date, last.effective_date, 10, "replacement", False)
    class Cursor:
        lastrowid = 100
        def execute(self, sql, values):
            self.values = values
    cursor = Cursor()
    request = SimpleNamespace(idempotency_key=IdempotencyKey("synthetic-leave"))
    assert _insert_outcome(cursor, request, outcome, result, financial_service_slices=slices,
                           original_assignment_floor_fees=fees) == 100
    snapshot = json.loads(cursor.values[-1])
    assert cursor.values[-2] == fingerprint_payload(snapshot).value
    payload = snapshot["financial_service_slices"]
    assert payload["version"] == 2
    assert parse_original_assignment_floor_fees(payload, source_slices=slices) == fees
    assert payload["slices"][-1]["payee_staff_id"] == (9 if frozen else 10)
    if frozen:
        allocation = allocate_financial_slice_floor_fee(MoneyNTD(405), slices,
                                                        original_assignment_floor_fees=dict(fees))
        assert allocation == dict(fees)
