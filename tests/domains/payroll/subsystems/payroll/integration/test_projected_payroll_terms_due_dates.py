"""Projected dates follow actual workdays without mutating protected payouts."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from unittest import TestCase

from domains.orders.terms import OrderTerms, ServiceTimeTerms
from domains.payroll.calculation import PayrollPolicyKind
from domains.scheduling.generation import AssignmentCandidate, SchedulingGenerationCandidate
from shared_kernel.money import MoneyNTD
from subsystems.orders.official_service_date_correction_workflow import (
    _payroll_facts_with_recalculated_due_date,
)
from subsystems.payroll.terms_impact import (
    ExistingStaffObligationTermsFact,
    PayrollTermsActionKind,
    PayrollTermsSourceFacts,
    SourceAssignmentPayrollTerms,
    StaffObligationDirection,
    StaffObligationKind,
    _impact_facts,
    build_payroll_terms_impact,
)


class PayrollTermsDueDateTests(TestCase):
    def setUp(self):
        self.old_end = date(2026, 8, 30)
        self.new_end = date(2026, 9, 2)
        self.schedule = SchedulingGenerationCandidate(
            "CASE", 2, 1, 2, (),
            (AssignmentCandidate("case:g2:a1", 1, 1, 1, self.old_end, self.new_end,
                                 (self.old_end, self.new_end), 8),),
            (),
        )
        self.order_terms = OrderTerms(self.old_end, 2, 4, MoneyNTD(0), ServiceTimeTerms(None, None, None))
        self.source = PayrollTermsSourceFacts(
            "CASE", 1, (SourceAssignmentPayrollTerms(1, 1, "rate-v1", PayrollPolicyKind.CITIZEN),),
            (), date(2026, 9, 15), project_due_dates=True,
        )

    def test_unknown_subsidy_falls_back_and_establish_action_uses_new_month(self):
        candidate = build_payroll_terms_impact(self.source, self.schedule, self.order_terms, "cross-month")
        assert candidate.projected_order_due_date == date(2026, 10, 15)
        assert [item.due_date for item in candidate.actions if item.action == PayrollTermsActionKind.ESTABLISH] == [
            date(2026, 10, 15)
        ]

    def test_proven_coverage_uses_two_months_but_unpaid_off_cycle_date_stays(self):
        source = replace(self.source, identity_status="補助市民", subsidy_hour_cap=Decimal("80"))
        assert _impact_facts(source, self.schedule, self.order_terms).staff_payment_due_date == date(2026, 11, 15)
        specified = replace(source, staff_payment_due_date=date(2026, 9, 20))
        assert _impact_facts(specified, self.schedule, self.order_terms).staff_payment_due_date == date(2026, 9, 20)

    def test_actual_end_has_priority_but_official_correction_projects_its_new_result(self):
        source = replace(self.source, actual_service_end=self.old_end, staff_payment_due_date=None)
        assert _impact_facts(source, self.schedule, self.order_terms).staff_payment_due_date == date(2026, 9, 15)
        corrected = _payroll_facts_with_recalculated_due_date(source, self.old_end, self.new_end)
        assert corrected.staff_payment_due_date == date(2026, 10, 15)
        assert _impact_facts(corrected, self.schedule, self.order_terms).staff_payment_due_date == date(2026, 10, 15)

    def test_official_correction_retains_proven_offset(self):
        source = replace(self.source, staff_payment_due_date=date(2026, 10, 15))
        result = _payroll_facts_with_recalculated_due_date(source, self.old_end, self.new_end)
        assert result.staff_payment_due_date == date(2026, 11, 15)

    def test_prior_part_payment_preserves_both_projected_and_official_root_dates(self):
        previous_due = date(2026, 9, 15)
        paid = ExistingStaffObligationTermsFact(
            "original-root", 1, 1, StaffObligationKind.SERVICE_PAY,
            StaffObligationDirection.PAYABLE_TO_STAFF,
            MoneyNTD(2400), MoneyNTD(1900), MoneyNTD(500), True, previous_due,
        )
        source = replace(self.source, existing_obligations=(paid,))
        impact = _impact_facts(source, self.schedule, self.order_terms)
        assert impact.staff_payment_due_date == previous_due
        assert impact.projected_order_due_date is None
        corrected = _payroll_facts_with_recalculated_due_date(source, self.old_end, self.new_end)
        assert corrected.staff_payment_due_date == previous_due
