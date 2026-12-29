"""MySQL persistence adapter for the canonical Orders auto-completion command."""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from collections.abc import Mapping
from typing import Any

from pymysql.err import IntegrityError

from domains.orders.auto_completion import AutoCompletionCandidate
from infrastructure.mysql.background_job_repository import BackgroundJobRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.durable_job_queue import DurableJobCommand
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.identities import IdempotencyKey
from subsystems.orders.auto_completion_workflow import (
    AutoCompletionApplyRequest,
    AutoCompletionClaimState,
    AutoCompletionPreviewRequest,
    AutoCompletionReceipt,
    AutoCompletionRepositoryConflictError,
    AutoCompletionRepositoryIntegrityError,
    AutoCompletionRepositoryNotFoundError,
    AutoCompletionWorkflowError,
    StoredAutoCompletionReceipt,
)
from subsystems.orders.lifecycle_authoritative_facts_loader import (
    OrderedCompletionVolume, load_order_lifecycle_authoritative_facts,
)
from subsystems.orders.order_lifecycle_command_envelope import (
    lock_order_lifecycle_command_envelope,
)

_COMMAND_FAMILY = "orders_auto_completion"
_PAYROLL_COMPLETION_BLOCKERS = {
    "payroll_case_account_missing": "案件缺少 Payroll 帳務資料，請核對案件薪資帳務。",
    "payroll_scheduling_aggregate_missing": "案件缺少正式排班資料，請核對正式排班。",
    "payroll_effective_generation_missing": "案件缺少有效排班版本，請核對正式排班。",
    "effective_assignment_service_days_required": "指派缺少正式服務日，請核對排班與服務歸屬。",
    "official_service_ownership_conflict": "正式服務歸屬有衝突，請核對排班與指派。",
    "payroll_rate_policy_not_found": "指派缺少可用的薪資費率快照，請核對指派費率。",
    "payroll_handover_settlement_required": "交班差額需先核對原應付與核銷。",
}


_logger = logging.getLogger(__name__)


def load_ordered_completion_volume(cursor, order, generation_id, *, lock):
    """Read the bound pricing quota and exact Scheduling receipt-owned daily hours."""
    from domains.orders.service_day_quota import quota_daily_hours
    from infrastructure.mysql.pricing_configuration_repository import (
        find_service_shortening_pricing_basis, load_case_ordered_service_plans,
    )
    from infrastructure.mysql.service_date_adjustment_repository import load_ordered_effective_service_hours

    plans = load_case_ordered_service_plans(cursor, order, lock=lock)
    if not plans:
        return None
    quotas = tuple(plan.quota for plan in plans)
    planned_hours = quota_daily_hours(quotas)
    service_days = int(order["service_days"])
    shortened = (
        service_days < len(planned_hours)
        and find_service_shortening_pricing_basis(cursor, order, lock=lock) is not None
    )
    if service_days != len(planned_hours) and not shortened:
        raise ValueError("pricing_service_plan_days_mismatch")
    effective = load_ordered_effective_service_hours(
        cursor, order["case_no"], generation_id, service_days,
        Decimal(str(order["service_hours_per_day"])), quotas,
        lock=lock, confirmed_plan_shortening=shortened,
    )
    return OrderedCompletionVolume(
        sum(planned_hours[:service_days], Decimal(0)), effective, len(set(planned_hours)) > 1,
    )


class MySqlOrderAutoCompletionRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def claim_command(self, request, fingerprint):
        with self._connection.cursor() as cursor:
            if _insert_claim(cursor, request, fingerprint):
                return AutoCompletionClaimState.CREATED
            row = _lock_claim(cursor, request.idempotency_key)
        expected = (_COMMAND_FAMILY, request.case_no, fingerprint.value)
        actual = (str(row["command_family"]), str(row["aggregate_identity"]), str(row["command_fingerprint"]))
        return AutoCompletionClaimState.MATCHED if actual == expected else AutoCompletionClaimState.MISMATCH

    def find_receipt(self, key: IdempotencyKey):
        # claim_command already serializes this identity. Locking a missing
        # immutable receipt would hold an index gap before the Orders root lock,
        # deadlocking different commands when the winner inserts its receipt.
        with self._connection.cursor() as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL, (key.value,))
            row = cursor.fetchone()
        return None if row is None else _stored_receipt(row)

    def load_locked_facts(self, request):
        try:
            with self._connection.cursor() as cursor:
                envelope = lock_order_lifecycle_command_envelope(cursor, request.case_no, request.expected_order_version.value, request.idempotency_key.value)
                return load_order_lifecycle_authoritative_facts(cursor, envelope, "evaluation_time_reached", request.evaluation_at,
                    ordered_volume_reader=load_ordered_completion_volume)
        except (TypeError, ValueError) as error:
            _raise_typed_root_read_error(error)

    def load_preview_facts(self, request: AutoCompletionPreviewRequest):
        try:
            with self._connection.cursor() as cursor:
                cursor.execute(
                    "SELECT lifecycle_version FROM orders WHERE case_no=%s",
                    (request.case_no,),
                )
                row = cursor.fetchone()
                if not isinstance(row, Mapping):
                    raise ValueError("order does not exist")
                envelope = lock_order_lifecycle_command_envelope(
                    cursor,
                    request.case_no,
                    int(row["lifecycle_version"]),
                    f"preview:orders-auto-completion:{request.case_no}",
                )
                return load_order_lifecycle_authoritative_facts(
                    cursor,
                    envelope,
                    "evaluation_time_reached",
                    request.evaluation_at,
                    ordered_volume_reader=load_ordered_completion_volume,
                )
        except (TypeError, ValueError) as error:
            _raise_typed_root_read_error(error)

    def append_lifecycle_event(self, request, candidate, facts):
        snapshot = _lifecycle_snapshot(request, candidate, facts)
        with self._connection.cursor() as cursor:
            snapshot.update(_terminal_closure_fields(request, candidate, cursor, None))
            cursor.execute(_LIFECYCLE_EVENT_INSERT_SQL, (request.case_no, "evaluation_time_reached", "服務中", "訂單完成", request.actor.actor_id, candidate.evaluation_at.date(), candidate.expected_order_version, request.idempotency_key.value, _json(snapshot)))
            lifecycle_event_id = int(cursor.lastrowid)
            cursor.execute(
                "INSERT INTO order_service_data_locks "
                "(case_no,lifecycle_event_id,client_settlement_fingerprint,created_by) "
                "VALUES (%s,%s,%s,%s)",
                (
                    request.case_no,
                    lifecycle_event_id,
                    fingerprint_payload(
                        {
                            "case_no": request.case_no,
                            "completion_instant": candidate.completion_instant.isoformat(),
                            "resulting_order_version": candidate.resulting_order_version,
                        }
                    ).value,
                    request.actor.actor_id,
                ),
            )
            return lifecycle_event_id

    def update_order(self, candidate: AutoCompletionCandidate) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(_ORDER_UPDATE_SQL, ("訂單完成", candidate.resulting_order_version, candidate.case_no, candidate.expected_order_version))
            if cursor.rowcount != 1:
                raise AutoCompletionRepositoryConflictError(
                    "order_version_conflict"
                )

    def update_actual_end_date(self, case_no: str, expected_order_version: int, actual_end_date: str) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET actual_end_date=%s,lifecycle_version=lifecycle_version+1 "
                "WHERE case_no=%s AND lifecycle_version=%s AND status='服務中'",
                (actual_end_date, case_no, expected_order_version),
            )
            if cursor.rowcount != 1:
                raise AutoCompletionRepositoryConflictError("order_version_conflict")

    def enqueue_auto_completion(self, command: DurableJobCommand) -> None:
        BackgroundJobRepository(self._connection).enqueue_canonical_command(command)

    def has_failed_auto_completion_job(self, case_no: str, lifecycle_version: int, completion_instant: Any, completion_kind: str) -> bool:
        from subsystems.orders.auto_completion_job_dispatch import DueOrderAutoCompletion, build_auto_completion_job_command

        kind = "historical" if completion_kind == "historical" else "normal"
        identity = build_auto_completion_job_command(
            DueOrderAutoCompletion(case_no, lifecycle_version, completion_instant, kind)
        ).command_identity
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM background_jobs WHERE command_identity=%s AND status='failed' LIMIT 1",
                (identity,),
            )
            return cursor.fetchone() is not None

    def append_outbox(self, request, candidate, lifecycle_event_id):
        self.synchronize_completion_accounting(request, lifecycle_event_id)
        payload = {"after_status": "訂單完成", "completion_instant": candidate.completion_instant.isoformat(), "correlation_id": request.correlation_id.value, "resulting_order_version": candidate.resulting_order_version,
                   "line_service_completion_notification": True}
        with self._connection.cursor() as cursor:
            payload.update(_terminal_closure_fields(request, candidate, cursor, lifecycle_event_id))
            cursor.execute(_OUTBOX_INSERT_SQL, (request.case_no, lifecycle_event_id, _child_identity(request, "orders-outbox"), "lifecycle_projection_changed", _json(payload)))

    def synchronize_completion_accounting(self, request, lifecycle_event_id):
        from infrastructure.mysql.accounting_freeze import has_root_accounting_marker
        from infrastructure.mysql.automatic_client_accounting import (
            completed_service_shortening,
            synchronize_client_refund_at_completion,
            synchronize_terminal_subsidy_outcomes,
        )
        from infrastructure.mysql.payroll_rebuild_repository import (
            MySqlPayrollRebuildRepository, fill_completed_payroll_gaps, sync_unpaid_completed_order_due_date,
        )
        from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow
        with self._connection.cursor() as cursor:
            if has_root_accounting_marker(cursor, request.case_no, lock=True):
                # The service lifecycle can complete without mutating a closed accounting root.
                return
            intervened = _is_accounting_intervened(cursor, request.case_no)
            shortened = completed_service_shortening(cursor, request.case_no)
            if shortened:
                # The unpaid-detail writer classifies every obligation under
                # lock and preserves settled, manually controlled and posted
                # funding components; never run a broad frozen-payroll rebuild
                # on an early termination.
                from infrastructure.mysql.open_staff_payable_refresh import SettlementReviewRequired
                from infrastructure.mysql.unsettled_accounting_adjustment import MySqlUnsettledAccountingAdjustment

                review_reasons: list[str] = []
                try:
                    MySqlUnsettledAccountingAdjustment(self._connection).refresh_in_transaction(
                        cursor, request.case_no, actor=request.actor.actor_id,
                        refresh_client=False, payroll_only=True, staff_review_reasons=review_reasons,
                    )
                except SettlementReviewRequired as error:
                    review_reasons.append(str(error))
                if review_reasons:
                    _logger.info("Completion payroll review for %s: %s", request.case_no, review_reasons)
            if not intervened and not shortened:
                payroll = PayrollRebuildWorkflow(
                    MySqlPayrollRebuildRepository(self._connection, finalize_projected_due_date=True),
                    lambda: MySqlUnitOfWork(self._connection),
                )
                try:
                    due_date = payroll.synchronize_in_unit_of_work(
                        request.case_no,
                        actor=request.actor,
                        key=request.idempotency_key,
                        correlation_id=request.correlation_id,
                    )
                except ValueError as error:
                    code = str(error)
                    message = _PAYROLL_COMPLETION_BLOCKERS.get(code)
                    if message is None:
                        raise
                    raise AutoCompletionWorkflowError(TypedError(
                        ErrorCategory.DOMAIN_BLOCKED,
                        code,
                        message,
                        request.correlation_id,
                        domain_blockers=(code,),
                    )) from error
                if due_date is not None:
                    sync_unpaid_completed_order_due_date(cursor, request.case_no, due_date)
            else:
                result = fill_completed_payroll_gaps(
                    self._connection, request.case_no, actor=request.actor,
                    key=request.idempotency_key, correlation_id=request.correlation_id,
                )
                if result.reason is not None:
                    _logger.info("Completion payroll outcome %s for %s: %s",
                                 result.action, request.case_no, result.reason)
            synchronize_client_refund_at_completion(
                cursor, request.case_no, key=request.idempotency_key.value,
                actor=request.actor.actor_id, reason=request.reason, accounting_intervened=intervened or shortened,
            )
            synchronize_terminal_subsidy_outcomes(
                cursor, request.case_no, actor=request.actor, key=request.idempotency_key,
                correlation_id=request.correlation_id, source_family="service-completion",
                source_id=lifecycle_event_id, defer_unestablished_full_subsidy_split=shortened,
            )

    def save_receipt(self, receipt: AutoCompletionReceipt) -> None:
        payload = _receipt_payload(receipt)
        with self._connection.cursor() as cursor:
            cursor.execute(_RECEIPT_INSERT_SQL, (receipt.idempotency_key.value, receipt.command_fingerprint.value, receipt.case_no, receipt.lifecycle_event_id, receipt.order_version, receipt.completion_instant, receipt.evaluation_at, _json(payload)))


def _is_accounting_intervened(cursor, case_no: str) -> bool:
    from infrastructure.mysql.accounting_freeze import is_case_accounting_intervened

    return is_case_accounting_intervened(cursor, case_no, lock=True)


def _terminal_closure_fields(request, candidate, cursor, event_id):
    cursor.execute(
        "SELECT binding.line_user_id FROM orders o JOIN clients c ON c.id=o.client_id "
        "LEFT JOIN line_identity_role_bindings binding ON binding.subject_type='customer' "
        "AND binding.subject_reference=CAST(c.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
        "AND binding.binding_status='bound' AND binding.line_user_id=c.line_user_id "
        "WHERE o.case_no=%s",
        (request.case_no,),
    )
    row = cursor.fetchone() or {}
    source_subject = row.get("line_user_id") or None
    identity = f"case-terminal:{request.case_no}:completion:{candidate.resulting_order_version}"
    return {
        "event_type": "case_terminal_closure",
        "source_event_identity": identity,
        "terminal_kind": "completion",
        "source_subject": source_subject,
        "producer_reference": (
            f"orders.lifecycle_event:{request.case_no}:{candidate.resulting_order_version}"
        ),
        "occurred_at": candidate.evaluation_at.isoformat(),
        "idempotency_identity": identity,
    }


def _insert_claim(cursor, request, fingerprint):
    try:
        cursor.execute(_CLAIM_INSERT_SQL, (request.idempotency_key.value, _COMMAND_FAMILY, request.case_no, fingerprint.value, request.correlation_id.value))
    except IntegrityError as error:
        if _mysql_error_code(error) != 1062:
            raise
        return False
    return True


def _lock_claim(cursor, key):
    cursor.execute(_CLAIM_SELECT_SQL, (key.value,))
    row = cursor.fetchone()
    if not isinstance(row, Mapping):
        raise RuntimeError("idempotency_claim_missing")
    return row


def _stored_receipt(row):
    payload = _json_object(row["result_snapshot"])
    receipt = AutoCompletionReceipt(str(payload["case_no"]), IdempotencyKey(str(row["idempotency_key"])), int(payload["order_version"]), int(payload["lifecycle_event_id"]), _as_datetime(payload["completion_instant"]), _as_datetime(payload["evaluation_at"]), PreviewFingerprint(str(row["command_fingerprint"])))
    if str(row["case_no"]) != receipt.case_no or int(row["order_version"]) != receipt.order_version or int(row["lifecycle_event_id"]) != receipt.lifecycle_event_id:
        raise ValueError("order_auto_completion_receipt_integrity_violation")
    return StoredAutoCompletionReceipt(PreviewFingerprint(str(row["command_fingerprint"])), receipt)


def _lifecycle_snapshot(request, candidate, facts):
    return {"authoritative_facts": facts["authoritative_facts"], "completion_instant": candidate.completion_instant.isoformat(), "correlation_id": request.correlation_id.value, "reason": request.reason, "resulting_order_version": candidate.resulting_order_version}


def _receipt_payload(receipt):
    return {"case_no": receipt.case_no, "completion_instant": receipt.completion_instant.isoformat(), "evaluation_at": receipt.evaluation_at.isoformat(), "lifecycle_event_id": receipt.lifecycle_event_id, "order_version": receipt.order_version}


def _child_identity(request, purpose):
    return "child:" + fingerprint_payload({"domain": "orders", "outer_key": request.idempotency_key.value, "purpose": purpose}).value


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _json_object(value):
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, Mapping):
        raise ValueError("order_auto_completion_receipt_integrity_violation")
    return parsed


def _as_datetime(value):
    if not isinstance(value, str):
        raise ValueError("order_auto_completion_receipt_integrity_violation")
    from datetime import datetime
    return datetime.fromisoformat(value)


def _mysql_error_code(error):
    return error.args[0] if error.args and isinstance(error.args[0], int) else None


def _raise_typed_root_read_error(error: Exception) -> None:
    message = str(error)
    if message == "order does not exist":
        raise AutoCompletionRepositoryNotFoundError(message) from error
    if message in {
        "expected_version differs from locked lifecycle_version",
        "lifecycle replay aggregate identity differs",
    }:
        raise AutoCompletionRepositoryConflictError(message) from error
    raise AutoCompletionRepositoryIntegrityError(message) from error


_CLAIM_INSERT_SQL = "INSERT INTO application_command_claims (idempotency_key,command_family,aggregate_identity,command_fingerprint,correlation_id) VALUES (%s,%s,%s,%s,%s)"
_CLAIM_SELECT_SQL = "SELECT command_family,aggregate_identity,command_fingerprint FROM application_command_claims WHERE idempotency_key=%s FOR UPDATE"
_LIFECYCLE_EVENT_INSERT_SQL = "INSERT INTO order_lifecycle_state_events (case_no,trigger_event,before_status,after_status,actor,business_date,expected_version,idempotency_key,facts_snapshot) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"
_ORDER_UPDATE_SQL = "UPDATE orders SET status=%s,lifecycle_version=%s WHERE case_no=%s AND lifecycle_version=%s"
_OUTBOX_INSERT_SQL = "INSERT INTO orders_domain_outbox (case_no,lifecycle_event_id,intent_key,intent_type,payload_snapshot) VALUES (%s,%s,%s,%s,%s)"
_RECEIPT_SELECT_SQL = "SELECT idempotency_key,command_fingerprint,case_no,lifecycle_event_id,order_version,result_snapshot FROM order_auto_completion_apply_receipts WHERE idempotency_key=%s"
_RECEIPT_INSERT_SQL = "INSERT INTO order_auto_completion_apply_receipts (idempotency_key,command_fingerprint,case_no,lifecycle_event_id,order_version,completion_instant,evaluation_at,result_snapshot) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"


__all__ = ["MySqlOrderAutoCompletionRepository"]
