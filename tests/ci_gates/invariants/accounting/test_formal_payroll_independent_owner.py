"""Payroll: a posted payout belongs only to its owner, not to another caregiver's work."""
from datetime import date, timedelta
from unittest.mock import Mock

from domains.orders.lifecycle import OrderLifecycleStatus
from domains.payroll.calculation import (
    OfficialAssignmentServiceFacts,
    PayrollPolicyKind,
    PayrollTerms,
    rate_snapshot,
)
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.payroll.rebuild_workflow import (
    CompletedPayrollBackfillResult,
    ExistingServicePayOwner,
    ExistingStaffObligation,
    PayrollRebuildFacts,
    PayrollRebuildWorkflow,
    StaffObligationActionKind,
)


def test_formal_historical_backfill_creates_only_the_other_caregivers_payable():
    """§3.2: preserve A's original record even if its amount equals all eight days."""
    start = date(2026, 8, 1)
    due = date(2026, 9, 15)
    a_days = tuple(start + timedelta(days=i) for i in range(6))
    b_days = tuple(start + timedelta(days=i) for i in range(6, 8))
    original = ExistingStaffObligation("assignment:8", "original-A", MoneyNTD(19200), True, due)
    facts = PayrollRebuildFacts(
        "TEST-592", 1,
        (OfficialAssignmentServiceFacts("assignment:8", 17, a_days),
         OfficialAssignmentServiceFacts("assignment:9", 18, b_days)),
        tuple(rate_snapshot(identity, "policy-1", PayrollPolicyKind.CITIZEN)
              for identity in ("assignment:8", "assignment:9")),
        PayrollTerms(8, 8, MoneyNTD(0)), (), (original,), due,
        order_status=OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
    )
    repository = Mock()
    repository.find_receipt.return_value = None
    workflow = PayrollRebuildWorkflow(repository, Mock())
    command = {
        "actor": ActorContext("system:backfill"), "key": IdempotencyKey("test-592"),
        "correlation_id": CorrelationId("test-592"), "assignment_id": None, "staff_id": None,
        "formal_historical": True,
    }
    recorded = (ExistingServicePayOwner(8, 17, False),)
    result = workflow.backfill_completed_in_unit_of_work(facts, recorded, **command)
    assert result == CompletedPayrollBackfillResult("created", created_assignment_ids=(9,))
    persistence, = repository.persist_rebuild.call_args.args
    action, = persistence.preview.actions
    assert (action.assignment_identity, action.action, action.after_amount) == (
        "assignment:9", StaffObligationActionKind.CREATE, MoneyNTD(4800),
    )
    assert persistence.created_assignments_only
    assert not persistence.synchronize_funding and not persistence.synchronize_due_date
    assert workflow.backfill_completed_in_unit_of_work(
        facts, (*recorded, ExistingServicePayOwner(9, 18, False)), **command,
    ) == CompletedPayrollBackfillResult("unchanged")
    assert repository.persist_rebuild.call_count == 1
