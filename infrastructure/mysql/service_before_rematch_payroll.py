"""Retire unpaid projected payroll for the assignments replaced by a rematch."""

from __future__ import annotations

from typing import Any

from domains.payroll.calculation import CasePayrollCandidate
from infrastructure.mysql.payroll_terms_writer import persist_payroll_terms_impact
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.orders.terms_workflow import PayrollImpactPersistenceCommand
from subsystems.payroll.terms_impact import (
    PayrollTermsAction,
    PayrollTermsActionKind,
    PayrollTermsImpactCandidate,
    StaffObligationDirection,
    StaffObligationKind,
)


class ServiceBeforeRematchPayrollConflict(ValueError):
    """Payroll owner facts changed or cannot be matched to the rematch."""


def load_pending_rematch_assignment_ids(cursor: Any, case_no: str) -> tuple[int, ...]:
    """Read the still-planned assignments under the caller's Orders lock before retirement."""
    cursor.execute(
        "SELECT assignment.id FROM case_staff_assignments assignment "
        "LEFT JOIN scheduling_aggregates aggregate ON aggregate.case_no=assignment.case_no "
        "WHERE assignment.case_no=%s AND assignment.status='planned' "
        "AND (assignment.generation_id IS NULL OR assignment.generation_id=aggregate.effective_generation_id) "
        "ORDER BY assignment.id FOR UPDATE", (case_no,),
    )
    return tuple(int(row["id"]) for row in cursor.fetchall())


def close_service_before_rematch_payroll(
    cursor: Any,
    *,
    case_no: str,
    retired_assignment_ids: tuple[int, ...],
    actor: ActorContext,
    idempotency_key: IdempotencyKey,
    correlation_id: CorrelationId,
    source_event_id: int,
) -> tuple[str, ...]:
    """Borrow the caller's transaction after Scheduling has retired its planned assignments."""
    if not retired_assignment_ids:
        return ()
    if retired_assignment_ids != tuple(sorted(set(retired_assignment_ids))):
        raise ServiceBeforeRematchPayrollConflict("service_before_rematch_payroll_assignments_invalid")
    cursor.execute(
        "SELECT id FROM order_lifecycle_state_events WHERE id=%s AND case_no=%s AND idempotency_key=%s "
        "AND trigger_event='service_before_rematch_started' AND before_status IN ('待補件','洽談中','訂單成立') "
        "FOR UPDATE", (source_event_id, case_no, idempotency_key.value),
    )
    if cursor.fetchone() is None:
        raise ServiceBeforeRematchPayrollConflict("service_before_rematch_payroll_event_missing")
    cursor.execute(
        "SELECT id FROM order_lifecycle_state_events WHERE case_no=%s "
        "AND (before_status IN ('服務中','訂單完成') OR after_status IN ('服務中','訂單完成')) "
        "LIMIT 1 FOR UPDATE", (case_no,),
    )
    if cursor.fetchone() is not None:
        return ()
    placeholders = ",".join("%s" for _ in retired_assignment_ids)
    cursor.execute(
        "SELECT id FROM case_staff_assignments WHERE case_no=%s AND status='cancelled' "
        f"AND id IN ({placeholders}) ORDER BY id FOR UPDATE", (case_no, *retired_assignment_ids),
    )
    if tuple(int(row["id"]) for row in cursor.fetchall()) != retired_assignment_ids:
        raise ServiceBeforeRematchPayrollConflict("service_before_rematch_payroll_assignments_changed")
    cursor.execute("SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
    account = cursor.fetchone()
    actions = _unpaid_service_pay_actions(cursor, case_no, retired_assignment_ids)
    if not actions:
        return ()
    if account is None:
        raise ServiceBeforeRematchPayrollConflict("service_before_rematch_payroll_account_missing")
    version = int(account["aggregate_version"])
    identities = tuple(action.obligation_identity for action in actions)
    fingerprint = fingerprint_payload({
        "case_no": case_no,
        "source_event_id": source_event_id,
        "payroll_version": version,
        "closed_obligations": tuple((action.obligation_identity, action.amount.amount) for action in actions),
    })
    candidate = PayrollTermsImpactCandidate(
        case_no=case_no,
        expected_payroll_version=version,
        resulting_payroll_version=version + 1,
        payroll=CasePayrollCandidate((), MoneyNTD(0), MoneyNTD(0), fingerprint),
        carried_rate_snapshots=(),
        actions=actions,
        blockers=(),
        fingerprint=fingerprint,
    )
    persist_payroll_terms_impact(cursor, PayrollImpactPersistenceCommand(
        candidate=candidate,
        assignment_resolution=None,
        idempotency_key=idempotency_key,
        actor=actor,
        reason="服務前重新媒合，關閉原指派尚未支付的預計服務薪資",
        correlation_id=correlation_id,
        source_event_id=source_event_id,
        reuse_existing_assignments=True,
    ))
    return identities


def _unpaid_service_pay_actions(
    cursor: Any, case_no: str, assignment_ids: tuple[int, ...],
) -> tuple[PayrollTermsAction, ...]:
    placeholders = ",".join("%s" for _ in assignment_ids)
    cursor.execute(
        "SELECT obligation.obligation_identity,obligation.assignment_id,obligation.staff_id,"
        "obligation.amount_due_ntd,obligation.due_date FROM staff_obligations obligation "
        "JOIN assignment_payroll_rate_snapshots rate ON rate.assignment_id=obligation.assignment_id "
        "LEFT JOIN payroll_amount_controls amount_control "
        "ON amount_control.obligation_identity=obligation.obligation_identity "
        "LEFT JOIN staff_payable_projections payout "
        "ON payout.obligation_identity=obligation.obligation_identity "
        "LEFT JOIN historical_staff_payout_projections historical "
        "ON historical.obligation_identity=obligation.obligation_identity "
        "WHERE obligation.case_no=%s AND obligation.status='open' AND obligation.amount_due_ntd>0 "
        "AND obligation.obligation_kind='service_pay' AND obligation.direction='payable_to_staff' "
        "AND obligation.payout_history_exists=0 AND obligation.source_obligation_identity IS NULL "
        "AND amount_control.obligation_identity IS NULL AND payout.obligation_identity IS NULL "
        "AND historical.obligation_identity IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM staff_payout_obligation_links payment "
        "WHERE payment.obligation_identity=obligation.obligation_identity LIMIT 1 FOR UPDATE) "
        "AND NOT EXISTS (SELECT 1 FROM historical_staff_payout_obligation_links payment "
        "WHERE payment.obligation_identity=obligation.obligation_identity LIMIT 1 FOR UPDATE) "
        "AND NOT EXISTS (SELECT 1 FROM staff_obligations correction "
        "WHERE correction.source_obligation_identity=obligation.obligation_identity "
        "AND correction.status<>'cancelled' LIMIT 1 FOR UPDATE) "
        f"AND obligation.assignment_id IN ({placeholders}) ORDER BY obligation.obligation_identity FOR UPDATE",
        (case_no, *assignment_ids),
    )
    return tuple(
        PayrollTermsAction(
            action=PayrollTermsActionKind.CLOSE_UNPAID,
            obligation_identity=str(row["obligation_identity"]),
            source_obligation_identity=None,
            source_assignment_id=int(row["assignment_id"]),
            candidate_assignment_key=None,
            staff_id=int(row["staff_id"]),
            obligation_kind=StaffObligationKind.SERVICE_PAY,
            direction=StaffObligationDirection.PAYABLE_TO_STAFF,
            amount=MoneyNTD(int(row["amount_due_ntd"])),
            due_date=row["due_date"],
        )
        for row in cursor.fetchall()
    )
