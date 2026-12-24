import pytest
from datetime import date

from domains.orders.terms import OrderTerms, ServiceTimeTerms
from domains.payroll.calculation import PayrollPolicyKind
from domains.scheduling.generation import (
    AssignmentCandidate,
    SchedulingGenerationCandidate,
)
from shared_kernel.money import MoneyNTD
from subsystems.payroll.terms_impact import (
    ExistingStaffObligationTermsFact,
    PayrollTermsActionKind,
    PayrollTermsSourceFacts,
    SourceAssignmentPayrollTerms,
    StaffObligationDirection,
    StaffObligationKind,
    build_payroll_cancellation_impact,
)


def test_cancellation_establishes_a_service_obligation_from_canonical_facts():
    candidate = build_payroll_cancellation_impact(
        _source_facts(), _scheduling(), _terms(), "cancel-1"
    )

    action = candidate.actions[0]
    assert candidate.expected_payroll_version == 3
    assert candidate.resulting_payroll_version == 4
    assert action.action is PayrollTermsActionKind.ESTABLISH
    assert action.obligation_kind is StaffObligationKind.SERVICE_PAY
    assert action.direction is StaffObligationDirection.PAYABLE_TO_STAFF
    assert action.amount == MoneyNTD(5800)
    assert action.due_date == date(2026, 1, 31)


def test_cancellation_closes_removed_unpaid_service_obligation():
    source = _source_facts(
        obligations=(
            ExistingStaffObligationTermsFact(
                "old-service", 1, 7, StaffObligationKind.SERVICE_PAY,
                StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(2400),
                MoneyNTD(2400), MoneyNTD(0), False, date(2026, 1, 31),
            ),
        )
    )
    scheduling = SchedulingGenerationCandidate("CASE-1", 2, 1, 2, (1,), (), ())

    candidate = build_payroll_cancellation_impact(source, scheduling, _terms(), "cancel-2")

    assert candidate.actions[0].action is PayrollTermsActionKind.CLOSE_UNPAID
    assert candidate.actions[0].obligation_identity == "old-service"
    assert candidate.actions[0].amount == MoneyNTD(2400)


def test_cancellation_reverses_paid_removed_service_obligation():
    source = _source_facts(
        obligations=(
            ExistingStaffObligationTermsFact(
                "paid-service", 1, 7, StaffObligationKind.SERVICE_PAY,
                StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(2400),
                MoneyNTD(0), MoneyNTD(2400), True, date(2026, 1, 31),
            ),
        )
    )
    scheduling = SchedulingGenerationCandidate("CASE-1", 2, 1, 2, (1,), (), ())

    candidate = build_payroll_cancellation_impact(source, scheduling, _terms(), "cancel-3")

    action = candidate.actions[0]
    assert action.action is PayrollTermsActionKind.APPEND_FROZEN_DIFFERENCE
    assert action.obligation_kind is StaffObligationKind.REVERSAL
    assert action.direction is StaffObligationDirection.RECEIVABLE_FROM_STAFF
    assert action.amount == MoneyNTD(2400)


def _source_facts(obligations=()):
    return PayrollTermsSourceFacts(
        "CASE-1", 3,
        (SourceAssignmentPayrollTerms(1, 7, "policy-v1", PayrollPolicyKind.CITIZEN),),
        obligations, date(2026, 1, 31),
    )


def _scheduling():
    assignment = AssignmentCandidate(
        "CASE-1:g2:a1", 1, 7, 1, date(2026, 1, 1), date(2026, 1, 2),
        (date(2026, 1, 1), date(2026, 1, 2)), 16,
    )
    return SchedulingGenerationCandidate("CASE-1", 2, 1, 2, (1,), (assignment,), ())


def _terms():
    return OrderTerms(
        date(2026, 1, 1), 2, 8, MoneyNTD(1000),
        ServiceTimeTerms(None, None, None),
    )


@pytest.mark.parametrize("rebuilt", [False, True])
def test_cancellation_floor_fee_follows_source_assignment_instead_of_candidate_order(rebuilt):
    from dataclasses import replace
    from types import SimpleNamespace
    from subsystems.payroll.terms_impact import _service_facts
    from domains.payroll.calculation import build_case_payroll_candidate, PayrollTerms, rate_snapshot

    assignments = tuple(AssignmentCandidate(
        f"CASE-1:g2:a{sequence}", source_id, staff_id, sequence,
        date(2026, 1, staff_id), date(2026, 1, staff_id),
        (date(2026, 1, staff_id),), 8,
    ) for sequence, source_id, staff_id in ((1, 20 if rebuilt else 10, 1), (2, 30 if rebuilt else 2, 2)))
    scheduling = SchedulingGenerationCandidate("CASE-1", 2, 1, 2, (20, 30) if rebuilt else (2, 10), assignments, ())
    source = replace(_source_facts(), source_terms=tuple(
        SourceAssignmentPayrollTerms(
            source_id, staff_id, "policy-v1", PayrollPolicyKind.CITIZEN,
            financial_assignment_identity=f"assignment:{10 if staff_id == 1 else 2}" if rebuilt else None,
        )
        for source_id, staff_id in ((20 if rebuilt else 10, 1), (30 if rebuilt else 2, 2))
    ))
    impact = build_payroll_cancellation_impact(source, scheduling, replace(_terms(), floor_fee=MoneyNTD(1)), "tie")
    preview = {item.staff_id: item.floor_fee_allocated.amount for item in impact.payroll.assignments}
    assert preview == {1: 0, 2: 1}
    formal_facts = tuple(replace(item, assignment_identity=f"assignment:{40 + item.staff_id}")
                         for item in _service_facts(SimpleNamespace(scheduling=scheduling, source_terms=source.source_terms)))
    formal = build_case_payroll_candidate(formal_facts, tuple(
        rate_snapshot(item.assignment_identity, "policy-v1", PayrollPolicyKind.CITIZEN) for item in formal_facts
    ), PayrollTerms(2, 8, MoneyNTD(1)))
    assert {item.staff_id: item.floor_fee_allocated.amount for item in formal.assignments} == preview


@pytest.mark.parametrize("kind,expected", [(PayrollPolicyKind.CITIZEN, 8200), (PayrollPolicyKind.NON_CITIZEN, 8680)])
def test_first_formal_candidate_includes_enabled_holiday_without_extra_writer(kind, expected):
    from dataclasses import replace
    from subsystems.payroll.terms_impact import build_payroll_handover_impact
    source = replace(_source_facts(), double_pay_dates=(date(2026, 1, 1),),
        source_terms=(replace(_source_facts().source_terms[0], policy_kind=kind),))
    candidate = build_payroll_handover_impact(source, _scheduling(), _terms(), "holiday-first-formal")
    assert candidate.expected_payroll_version == 3
    assert candidate.resulting_payroll_version == 4
    assert sum(action.amount.amount for action in candidate.actions) == expected


@pytest.mark.parametrize("bound_policy", [False, True])
def test_full_subsidy_initial_holiday_recomputes_entitlement_without_assigning_funding(bound_policy):
    from dataclasses import replace
    from decimal import Decimal
    from domains.payroll.tiered_rates import TieredPayrollRate
    from subsystems.payroll.terms_impact import build_payroll_handover_impact
    item = replace(_source_facts().source_terms[0], policy_kind=PayrollPolicyKind.SUBSIDIZED_CITIZEN)
    if bound_policy:
        item = replace(item, hourly_rate=MoneyNTD(350),
            tiered=TieredPayrollRate(350, 350, Decimal(120), True))
    source = replace(_source_facts(), source_terms=(item,), double_pay_dates=(date(2026, 1, 1),))
    candidate = build_payroll_handover_impact(source, _scheduling(), _terms(), "full-holiday-pending")
    assert sum(action.amount.amount for action in candidate.actions) == 9400
    assert candidate.resulting_payroll_version == candidate.expected_payroll_version + 1


@pytest.mark.parametrize("identity", ["補助市民", "原住民"])
def test_legacy_initial_holiday_recomputes_entitlement_even_when_funding_limit_is_missing(identity):
    from dataclasses import replace
    from subsystems.payroll.terms_impact import build_payroll_handover_impact
    source = replace(_source_facts(), identity_status=identity, double_pay_dates=(date(2026, 1, 1),))
    candidate = build_payroll_handover_impact(source, _scheduling(), replace(_terms(), floor_fee=MoneyNTD(500)), "unknown-limit")
    assert sum(action.amount.amount for action in candidate.actions) == 7700
    assert candidate.resulting_payroll_version == candidate.expected_payroll_version + 1


@pytest.mark.parametrize(("principal", "paid", "delta", "recovery"), [
    (5400, 2000, 400, 0),
    (6200, 2000, -400, 0),
    (8200, 6800, -2400, 1000),
])
def test_rate_correction_uses_frozen_entitlement_after_partial_payout(principal, paid, delta, recovery):
    from subsystems.payroll.terms_impact import build_payroll_rate_correction_impact

    root = ExistingStaffObligationTermsFact(
        "root", 1, 7, StaffObligationKind.SERVICE_PAY, StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(principal), MoneyNTD(principal - paid), MoneyNTD(paid), True, date(2026, 1, 31),
    )
    result = build_payroll_rate_correction_impact(_source_facts((root,)), _scheduling(), _terms(), "rated")
    (action,) = result.actions
    (settlement,) = result.frozen_settlements
    assert action.action is PayrollTermsActionKind.APPEND_FROZEN_DIFFERENCE
    assert action.source_obligation_identity == "root"
    assert action.amount == MoneyNTD(abs(delta))
    assert action.direction is (StaffObligationDirection.PAYABLE_TO_STAFF if delta > 0
                                else StaffObligationDirection.RECEIVABLE_FROM_STAFF)
    assert (settlement.previous_entitlement, settlement.revised_entitlement, settlement.recovery_increase) == (
        MoneyNTD(principal), MoneyNTD(5800), MoneyNTD(recovery),
    )


def test_rate_correction_counts_previous_frozen_difference_once():
    from subsystems.payroll.terms_impact import build_payroll_rate_correction_impact

    due = date(2026, 1, 31)
    root = ExistingStaffObligationTermsFact(
        "root", 1, 7, StaffObligationKind.SERVICE_PAY, StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(5400), MoneyNTD(3400), MoneyNTD(2000), True, due,
    )
    earlier = ExistingStaffObligationTermsFact(
        "staff-handover:earlier", 1, 7, StaffObligationKind.ADJUSTMENT, StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(200), MoneyNTD(200), MoneyNTD(0), False, due, source_obligation_identity="root",
    )
    result = build_payroll_rate_correction_impact(_source_facts((root, earlier)), _scheduling(), _terms(), "rated")
    (action,) = result.actions
    assert action.amount == MoneyNTD(200)
    assert result.frozen_settlements[0].previous_entitlement == MoneyNTD(5600)


def test_rate_correction_still_rebuilds_unpaid_root():
    from subsystems.payroll.terms_impact import build_payroll_rate_correction_impact

    root = ExistingStaffObligationTermsFact(
        "root", 1, 7, StaffObligationKind.SERVICE_PAY, StaffObligationDirection.PAYABLE_TO_STAFF,
        MoneyNTD(5400), MoneyNTD(5400), MoneyNTD(0), False, date(2026, 1, 31),
    )
    ret = build_payroll_rate_correction_impact(_source_facts((root,)), _scheduling(), _terms(), "rated")
    assert not ret.frozen_settlements
    assert [a.action for a in ret.actions] == [PayrollTermsActionKind.CLOSE_UNPAID, PayrollTermsActionKind.ESTABLISH]
    assert ret.actions[-1].amount == MoneyNTD(5800)


@pytest.mark.parametrize("protected_share,expected_delta", [(3000, -1000), (1000, 1000)])
def test_early_end_protected_split_difference_requires_review(protected_share, expected_delta):
    from subsystems.payroll.terms_impact import build_payroll_early_end_impact

    source = _source_facts((ExistingStaffObligationTermsFact(
        "paid-root", 1, 7, StaffObligationKind.SERVICE_PAY,
        StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(6000),
        MoneyNTD(0), MoneyNTD(6000), True, date(2026, 1, 31),
        confirmed_subsidy_installment_ntd=protected_share,
    ),))
    candidate = build_payroll_early_end_impact(
        source, _scheduling(), _terms(), "protected-subsidy",
        protected_obligation_ids=frozenset({"paid-root"}), split_subsidy_ntd=2000,
    )
    assert not candidate.actions
    assert candidate.early_end_protected_assignment_keys
    assert candidate.early_end_split_amounts == ()
    assert candidate.early_end_funding_review_required
    assert candidate.early_end_unallocated_subsidy_ntd == expected_delta


@pytest.mark.parametrize("established_subsidy,split_subsidy,deferred", [
    (0, 4800, True), (3000, 4800, False), (0, None, False),
])
@pytest.mark.parametrize("target_full,prior_deferred", [(True, False), (False, True)])
def test_early_end_full_subsidy_preserves_only_established_funding(established_subsidy, split_subsidy, deferred, target_full, prior_deferred):
    from subsystems.payroll.terms_impact import build_payroll_early_end_impact

    source = _source_facts((ExistingStaffObligationTermsFact(
        "unpaid-root", 1, 7, StaffObligationKind.SERVICE_PAY,
        StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(6000),
        MoneyNTD(6000), MoneyNTD(0), False, date(2026, 1, 31),
        confirmed_subsidy_installment_ntd=established_subsidy,
    ),))
    candidate = build_payroll_early_end_impact(
        source, _scheduling(), _terms(), "full-subsidy-owner",
        split_subsidy_ntd=split_subsidy, full_subsidy=target_full, prior_unestablished_funding_deferred=prior_deferred,
    )
    assert [action.action for action in candidate.actions] == [
        PayrollTermsActionKind.CLOSE_UNPAID, PayrollTermsActionKind.ESTABLISH,
    ]
    assert candidate.actions[1].amount.amount == 5800
    assert candidate.early_end_funding_deferred is deferred
    assert candidate.early_end_split_amounts == (() if deferred or split_subsidy is None else (("CASE-1:g2:a1", split_subsidy),))


@pytest.mark.parametrize("verified_subsidy,expected_split", [(20_000, 20_000), (18_000, 18_000), (24_000, 20_000)])
def test_early_end_recalculates_unpaid_established_split(verified_subsidy, expected_split):
    from dataclasses import replace
    from datetime import timedelta
    from decimal import Decimal
    from domains.payroll.tiered_rates import TieredPayrollRate
    from subsystems.payroll.terms_impact import build_payroll_early_end_impact
    from domains.payroll.installments import confirmed_subsidy_installments

    root = ExistingStaffObligationTermsFact(
        "split-root", 1, 7, StaffObligationKind.SERVICE_PAY,
        StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(30_000),
        MoneyNTD(30_000), MoneyNTD(0), False, date(2026, 1, 31),
        confirmed_subsidy_installment_ntd=24_000,
    )
    source = _source_facts((root,))
    source = replace(source, source_terms=tuple(replace(item, hourly_rate=MoneyNTD(250),
                                                        tiered=TieredPayrollRate(250, 250, Decimal(96), True))
                                                for item in source.source_terms))
    dates = tuple(date(2026, 1, 1) + timedelta(days=i) for i in range(10))
    scheduling = _scheduling()
    scheduling = replace(scheduling, assignments=(replace(
        scheduling.assignments[0], service_dates=dates, assigned_start_date=dates[0], assigned_end_date=dates[-1],
        actual_hours=80,
    ),))
    terms = replace(_terms(), service_days=10, floor_fee=MoneyNTD(0))
    candidate = build_payroll_early_end_impact(
        source, scheduling, terms, "verified-shortening", split_subsidy_ntd=verified_subsidy,
    )
    assert [action.action for action in candidate.actions] == [
        PayrollTermsActionKind.CLOSE_UNPAID, PayrollTermsActionKind.ESTABLISH,
    ]
    assert candidate.actions[-1].amount.amount == 20_000
    assert candidate.early_end_split_amounts == ((candidate.actions[-1].candidate_assignment_key, expected_split),)
    portions = confirmed_subsidy_installments(20_000, expected_split, None, dates[-1])
    assert {part.funding_kind: part.amount for part in portions} == {
        "client": 20_000 - expected_split, "subsidy": expected_split,
    }
    assert sum(part.amount for part in portions) == 20_000
    assert candidate.early_end_funding_review_required is (verified_subsidy > 20_000)
    assert candidate.early_end_unallocated_subsidy_ntd == verified_subsidy - expected_split


def test_early_end_missing_split_basis_preserves_existing_unpaid_root_for_review():
    from subsystems.payroll.terms_impact import build_payroll_early_end_impact

    root = ExistingStaffObligationTermsFact(
        "split-root", 1, 7, StaffObligationKind.SERVICE_PAY,
        StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(30_000),
        MoneyNTD(30_000), MoneyNTD(0), False, date(2026, 1, 31),
        confirmed_subsidy_installment_ntd=24_000,
    )
    candidate = build_payroll_early_end_impact(
        _source_facts((root,)), _scheduling(), _terms(), "unverified-shortening",
    )
    assert candidate.payroll.total_payable.amount == 5800
    assert not candidate.actions
    assert candidate.early_end_protected_assignment_keys == frozenset({"CASE-1:g2:a1"})
    assert candidate.early_end_split_amounts == ()
    assert candidate.early_end_funding_review_required
    assert candidate.early_end_unallocated_subsidy_ntd == 5800 - 24_000
    assert candidate.blockers == ("staff_funding_review_required",)
