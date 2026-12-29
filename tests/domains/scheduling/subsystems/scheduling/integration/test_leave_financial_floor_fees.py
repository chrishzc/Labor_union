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


def test_new_leave_basis_reuses_verified_shortened_terms_prefix_and_original_allowance(monkeypatch):
    """A current Terms receipt wins before the older original-day allocator."""
    from dataclasses import replace
    from types import SimpleNamespace
    from domains.orders.service_day_quota import ServiceDayQuota
    from domains.scheduling.assignment_plan import AssignmentPlanFacts, EffectiveAssignmentFact
    from domains.scheduling.leave_substitution import (
        LeaveResolutionType, LeaveSubstitutionBatchIntent, LeaveSubstitutionFacts,
        LeaveSubstitutionItem, OfficialScheduleFact, build_leave_substitution_candidate,
    )
    from infrastructure.mysql import leave_financial_slices, terms_financial_slices
    from infrastructure.mysql.leave_financial_floor_fees import load_initial_ordered_leave_financial_basis

    _, all_slices = _basis()
    # Current lowered quota retains the original first three service days,
    # including only one 8h subsidy day. Its authorized map differs from
    # the old four-day fee (203/202), and must not be recomputed from dates.
    kept = tuple(row for row in all_slices if row.source_date < all_slices[-1].source_date)
    kept = tuple(replace(row, payee_assignment_identity=f"assignment:{11 if row.source_staff_id == 7 else 12}",
                         payee_staff_id=row.source_staff_id) for row in kept)
    fees = (("assignment:1", MoneyNTD(270)), ("assignment:2", MoneyNTD(135)))
    payload = {"version": 2, "slices": [row.canonical_payload() for row in kept],
               "original_assignment_floor_fees": floor_fee_snapshot(kept, fees)}
    map_from_receipt = parse_original_assignment_floor_fees(payload, source_slices=kept)
    seen = []
    def current_slices(*_args, **_kwargs):
        seen.append("current slices")
        return kept
    def current_fees(*_args, **_kwargs):
        seen.append("current fees")
        return map_from_receipt
    def wrong_source(*_args, **_kwargs):
        raise AssertionError("retained Terms receipt must not replay the earlier original ledger")
    monkeypatch.setattr(terms_financial_slices, "load_current_financial_slices", current_slices)
    monkeypatch.setattr(terms_financial_slices, "load_current_financial_floor_fees", current_fees)
    monkeypatch.setattr(leave_financial_slices, "load_initial_ordered_leave_slices", wrong_source)
    quotas = (ServiceDayQuota(2, Decimal(13)), ServiceDayQuota(1, Decimal(8)))
    order = SimpleNamespace(case_no="SYNTH-RETAINED-LEAVE", terms=SimpleNamespace(
        floor_fee=MoneyNTD(405), service_day_quotas=quotas,
    ))
    rows = tuple(OfficialScheduleFact(i + 1, 11 if i < 2 else 12, row.effective_staff_id,
                                     row.effective_date) for i, row in enumerate(kept))
    slices, allocation = load_initial_ordered_leave_financial_basis(None, order, 2, rows, lock=True)
    assert seen == ["current slices", "current fees"] and slices == kept and allocation == fees
    dates = tuple(row.work_date for row in rows)
    plan = AssignmentPlanFacts(order.case_no, 2, 2, 2, 1, 1, 3, 13, True, (
        EffectiveAssignmentFact(11, 7, 1, dates[0], dates[1], dates[:2]),
        EffectiveAssignmentFact(12, 9, 2, dates[-1], dates[-1], dates[-1:]),
    ), service_day_quotas=quotas)
    candidate = build_leave_substitution_candidate(
        LeaveSubstitutionFacts(plan, rows, False, financial_service_slices=slices),
        LeaveSubstitutionBatchIntent(12, (LeaveSubstitutionItem(rows[-1].schedule_id, dates[-1],
                                   LeaveResolutionType.SUBSTITUTE, 10),)),
    )
    owner_fees = allocate_financial_slice_floor_fee(MoneyNTD(405), candidate.financial_service_slices,
                                                 original_assignment_floor_fees=dict(allocation))
    by_staff = {row.staff_id: owner_fees[row.candidate_key] for row in candidate.scheduling.assignments}
    assert by_staff == {7: MoneyNTD(270), 10: MoneyNTD(135)}
