"""
File: durable_job_handlers.py
Description: API composition for concrete durable-job handlers.

The durable worker remains a generic subsystem. This module owns the concrete
application, repository, and connection composition required by each command.
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any

from shared_kernel.durable_job_queue import (
    RetryableDurableJobError,
    TerminalDurableJobError,
)
from subsystems.jobs.durable_job_worker import JobHandler
from subsystems.payroll.completed_backfill_jobs import COMPLETED_PAYROLL_BACKFILL_COMMAND


def finance_import_batch_apply_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Reconstruct the existing Finance Import command with a fresh outer UoW."""
    from api.dependencies.finance_import import build_finance_import_application
    from infrastructure.mysql.finance_import_owning_domain_composite import (
        MySqlFinanceImportOwningDomainComposite,
    )
    from infrastructure.mysql.mysql_adapter import get_connection
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest, FinanceImportWorkflowError

    connection = get_connection()
    try:
        application = build_finance_import_application(
            connection,
            MySqlFinanceImportOwningDomainComposite(connection),
        )
        request = FinanceImportApplyRequest(
            payload["batch_identity"],
            ExpectedVersion(payload["expected_batch_version"]),
            PreviewFingerprint(payload["preview_fingerprint"]),
            IdempotencyKey(payload["idempotency_key"]),
            ActorContext(payload["actor"]),
            payload["reason"],
            CorrelationId(payload["correlation_id"]),
            tuple(sorted(payload.get("staff_subsidy_selections", {}).items())),
            payload.get("automatic", False),
            payload.get("review_row_identity"),
        )
        receipt = _materialize(application.apply_batch(request))
        reference = "finance_import_batch:" + receipt["batch_identity"]
        return receipt, reference
    except FinanceImportWorkflowError as error:
        if error.error.code in {"dispatch_rejected", "classification_conflict"}:
            raise TerminalDurableJobError(error.error) from error
        raise
    finally:
        connection.close()


def default_job_handlers() -> dict[str, JobHandler]:
    return {
        "anomaly.recheck": anomaly_recheck_handler,
        "assignment_plan_apply": assignment_plan_apply_handler,
        "automatic_first_assignment_plan_apply": automatic_first_assignment_plan_apply_handler,
        "finance_import_batch_apply": finance_import_batch_apply_handler,
        "finance_import_correction_apply": finance_import_correction_apply_handler,
        "finance_import_historical_reprocess_apply": historical_reprocess_apply_handler,
        "government_subsidy_apply": government_subsidy_apply_handler,
        "orders_auto_completion_apply": order_auto_completion_handler,
        "orders_historical_service_completion_apply": historical_service_completion_handler,
        "payroll_rebuild_apply": payroll_rebuild_apply_handler,
        COMPLETED_PAYROLL_BACKFILL_COMMAND: completed_payroll_backfill_handler,
        "staff_payout_apply": staff_payout_apply_handler,
    }


def anomaly_recheck_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Run one composed current-only anomaly recheck.

    Owner snapshot readers and detectors are deliberately supplied by the
    anomaly runtime composition.  An unconfigured process fails as retryable
    work instead of manufacturing an incomplete projection.
    """

    import os

    from infrastructure.mysql.anomaly_runtime import build_anomaly_runtime
    from infrastructure.mysql.mysql_adapter import get_connection

    connection = get_connection()
    try:
        try:
            result = build_anomaly_runtime(
                issue_identity_secret=os.getenv("ANOMALY_ISSUE_IDENTITY_KEY_V1", "")
            ).run_current_issue_recheck(connection, payload)
        except RuntimeError as error:
            raise RetryableDurableJobError(
                "anomaly_recheck_runtime_unavailable",
                "Anomaly recheck owner composition is unavailable.",
            ) from error
        identity = payload.get("intent_identity", "unknown")
        return _materialize(result), "anomaly-recheck:" + str(identity)
    finally:
        connection.close()


def historical_reprocess_apply_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Run one historical reprocess under a fresh typed Finance Import UoW."""
    from api.dependencies.finance_import import HistoricalReprocessApplication
    from infrastructure.mysql.finance_import_owning_domain_composite import (
        MySqlFinanceImportOwningDomainComposite,
    )
    from infrastructure.mysql.finance_import_repository import FinanceImportMySqlUnitOfWork
    from infrastructure.mysql.historical_reprocess_repository import MySqlHistoricalReprocessRepository
    from infrastructure.mysql.mysql_adapter import get_connection
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.finance_import.historical_reprocess_workflow import (
        HistoricalOwnerSelection,
        HistoricalReprocessApplyRequest,
        HistoricalReprocessWorkflow,
    )

    connection = get_connection()
    try:
        posting_port = MySqlFinanceImportOwningDomainComposite(connection)
        application = HistoricalReprocessApplication(
            HistoricalReprocessWorkflow(
                MySqlHistoricalReprocessRepository(connection),
                posting_port,
                lambda: FinanceImportMySqlUnitOfWork(connection),
            ),
            posting_port,
        )
        request = HistoricalReprocessApplyRequest(
            payload["batch_identity"],
            ExpectedVersion(payload["expected_batch_version"]),
            PreviewFingerprint(payload["preview_fingerprint"]),
            IdempotencyKey(payload["idempotency_key"]),
            ActorContext(payload["actor"]),
            payload["reason"],
            CorrelationId(payload["correlation_id"]),
            tuple(
                HistoricalOwnerSelection(
                    item["row_identity"],
                    item["case_no"],
                    item["obligation_identity"],
                    item["reason"],
                    tuple(item["evidence_references"]),
                )
                for item in payload.get("owner_selections", ())
            ),
        )
        receipt = _materialize(application.apply(request))
        return receipt, "finance_import_historical_reprocess:" + receipt["batch_identity"]
    finally:
        connection.close()


def government_subsidy_apply_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Run a Government Subsidy Apply action through its existing owning UoW."""
    from api.dependencies.government_subsidy import build_government_subsidy_application
    from infrastructure.mysql.mysql_adapter import get_connection
    from pymysql.err import OperationalError
    from shared_kernel.errors import ErrorCategory, TypedError
    from shared_kernel.identities import CorrelationId
    from subsystems.government_subsidy.claim_workflow import GovernmentSubsidyClaimWorkflowError
    from subsystems.government_subsidy.ledger_workflow import GovernmentSubsidyWorkflowError

    connection = get_connection()
    try:
        receipt = _apply_government_subsidy_action(
            build_government_subsidy_application(connection), payload
        )
        materialized = _materialize(receipt)
        return materialized, f"government_subsidy:{materialized['batch_id']}"
    except (GovernmentSubsidyWorkflowError, GovernmentSubsidyClaimWorkflowError) as error:
        if error.error.category is ErrorCategory.UNAVAILABLE and error.error.retryable:
            raise RetryableDurableJobError(error.error.code, error.error.message) from error
        raise TerminalDurableJobError(error.error) from error
    except OperationalError as error:
        if _is_retryable_mysql_error(error):
            raise RetryableDurableJobError(
                "government_subsidy_transaction_temporarily_unavailable",
                "Government Subsidy transaction is temporarily unavailable.",
            ) from error
        raise
    except ValueError as error:
        raise TerminalDurableJobError(
            TypedError(
                ErrorCategory.VALIDATION,
                "invalid_government_subsidy_intent",
                "Government Subsidy command is invalid.",
                CorrelationId(payload["correlation_id"]),
            )
        ) from error
    finally:
        connection.close()


def _apply_government_subsidy_action(application, payload):
    if payload.get('action') in {'claim_plan','claim_submission','claim_approval','receipt'}:
        raise ValueError('government_subsidy_period_entry_required')
    request = _government_subsidy_request(payload)
    action = payload["action"]
    if action == "claim_plan":
        return application.apply_claim_plan(request)
    if action == "claim_submission":
        return application.apply_claim_submission(request)
    if action == "claim_approval":
        return application.apply_claim_approval(request)
    if action == "receipt":
        return application.apply_receipt(request)
    if action == "reversal":
        return application.apply_reversal(request)
    raise ValueError("invalid_government_subsidy_action")


def _government_subsidy_request(payload):
    from domains.government_subsidy.claims import ClaimApprovalIntent, ClaimPlanningIntent
    from domains.government_subsidy.ledger import AllocationIntent, ClaimItemApproval, ClaimBatchIdentity, ReceiptIntent, ReversalIntent
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from shared_kernel.money import MoneyNTD
    from subsystems.government_subsidy.claim_workflow import ClaimApprovalApplyRequest, ClaimPlanningApplyRequest, ClaimSubmissionApplyRequest, ClaimSubmissionIntent
    from subsystems.government_subsidy.ledger_workflow import GovernmentSubsidyReceiptApplyRequest, GovernmentSubsidyReversalApplyRequest

    action = payload["action"]
    intent_data = payload["intent"]
    amount_type = ClaimItemApproval if action == "claim_approval" else AllocationIntent
    allocations = tuple(amount_type(item.get("target_identity", item.get("item_id")), MoneyNTD(item.get("amount_ntd", item.get("approved_amount_ntd")))) for item in intent_data.get("allocations", intent_data.get("item_approvals", [])))
    arguments = (ExpectedVersion(payload["expected_batch_version"]), PreviewFingerprint(payload["preview_fingerprint"]), IdempotencyKey(payload["idempotency_key"]), ActorContext(payload["actor"]), payload["reason"], CorrelationId(payload["correlation_id"]))
    if action == "claim_plan":
        intent = ClaimPlanningIntent(ClaimBatchIdentity(intent_data["application_year"], intent_data["quarter"], intent_data["revision"]))
        return ClaimPlanningApplyRequest(intent, *arguments)
    if action == "claim_submission":
        return ClaimSubmissionApplyRequest(ClaimSubmissionIntent(intent_data["batch_id"]), *arguments)
    if action == "claim_approval":
        return ClaimApprovalApplyRequest(ClaimApprovalIntent(intent_data["batch_id"], allocations), *arguments)
    if action == "receipt":
        return GovernmentSubsidyReceiptApplyRequest(ReceiptIntent(intent_data["finance_import_row_id"], intent_data["batch_id"], allocations), *arguments)
    if action == "reversal":
        return GovernmentSubsidyReversalApplyRequest(ReversalIntent(intent_data["finance_import_row_id"], intent_data["source_receipt_id"], allocations), *arguments)
    raise ValueError("invalid_government_subsidy_action")


def assignment_plan_apply_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    return _run_assignment_plan_apply(payload, automatic_first_schedule=False)


def automatic_first_assignment_plan_apply_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    return _run_assignment_plan_apply(payload, automatic_first_schedule=True)


def _run_assignment_plan_apply(payload: dict[str, Any], *, automatic_first_schedule: bool) -> tuple[dict[str, Any], str]:
    """Reconstruct Assignment Plan Apply through its existing owning UoW."""
    from api.dependencies.assignment_plan import build_assignment_plan_application
    from infrastructure.mysql.mysql_adapter import get_connection
    from pymysql.err import OperationalError, ProgrammingError
    from shared_kernel.errors import ErrorCategory
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanWorkflowError

    connection = get_connection()
    try:
        receipt = _materialize(build_assignment_plan_application(
            connection, automatic_first_schedule=automatic_first_schedule,
        ).apply(_assignment_plan_request(payload, automatic_first_schedule=automatic_first_schedule)))
        return receipt, "assignment_plan:" + receipt["case_no"]
    except AssignmentPlanWorkflowError as error:
        if error.error.category is ErrorCategory.UNAVAILABLE and error.error.retryable:
            raise RetryableDurableJobError(error.error.code, error.error.message) from error
        cause = error.__cause__
        if (
            automatic_first_schedule
            and error.error.category is ErrorCategory.INTERNAL
            and error.error.code == "transaction_failed"
            and isinstance(cause, (OperationalError, ProgrammingError))
            and _is_retryable_mysql_error(cause)
        ):
            # Apply rolled back and wrapped the driver error; keep the existing queue retry policy.
            raise RetryableDurableJobError(
                "assignment_plan_transaction_temporarily_unavailable",
                "Assignment Plan transaction is temporarily unavailable.",
            ) from error
        raise TerminalDurableJobError(error.error) from error
    except (OperationalError, ProgrammingError) as error:
        if _is_retryable_mysql_error(error):
            raise RetryableDurableJobError("assignment_plan_transaction_temporarily_unavailable", "Assignment Plan transaction is temporarily unavailable.") from error
        raise
    finally:
        connection.close()


def _assignment_plan_request(payload: dict[str, Any], *, automatic_first_schedule: bool = False):
    from domains.scheduling.assignment_plan import AssignmentPlanIntent, AssignmentPlanSegmentIntent
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanApplyRequest

    segments = tuple(
        AssignmentPlanSegmentIntent(
            item["staff_id"],
            date.fromisoformat(item["assigned_start_date"]),
            date.fromisoformat(item["assigned_end_date"]),
            tuple(date.fromisoformat(value) for value in item["official_service_dates"]),
        )
        for item in payload["segments"]
    )
    return AssignmentPlanApplyRequest(
        payload["case_no"], AssignmentPlanIntent(segments, office_day_allocation=automatic_first_schedule),
        ExpectedVersion(payload["expected_order_version"]),
        ExpectedVersion(payload["expected_scheduling_version"]),
        ExpectedVersion(payload["expected_client_finance_version"]),
        ExpectedVersion(payload["expected_payroll_version"]),
        PreviewFingerprint(payload["preview_fingerprint"]),
        IdempotencyKey(payload["idempotency_key"]), ActorContext(payload["actor"]),
        payload["reason"], CorrelationId(payload["correlation_id"]),
    )


def payroll_rebuild_apply_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Run Payroll Rebuild using a fresh connection and its existing owning UoW."""
    from api.dependencies.payroll_rebuild import build_payroll_rebuild_application
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.payroll_rebuild_repository import PayrollRebuildRepositoryUnavailable
    from pymysql.err import OperationalError
    from shared_kernel.errors import ErrorCategory, TypedError
    from shared_kernel.identities import CorrelationId
    from subsystems.payroll.rebuild_workflow import PayrollRebuildError

    connection = get_connection()
    try:
        receipt = build_payroll_rebuild_application(connection).apply(
            _payroll_rebuild_request(payload)
        )
        return _payroll_rebuild_receipt_payload(receipt), f"payroll_rebuild:{receipt.case_no}"
    except PayrollRebuildError as error:
        if error.error.category is ErrorCategory.UNAVAILABLE and error.error.retryable:
            raise RetryableDurableJobError(error.error.code, error.error.message) from error
        raise TerminalDurableJobError(error.error) from error
    except PayrollRebuildRepositoryUnavailable as error:
        typed_error = TypedError(
            ErrorCategory.UNAVAILABLE if error.retryable else ErrorCategory.INTERNAL,
            "payroll_rebuild_transaction_unavailable",
            "Payroll rebuild transaction is temporarily unavailable." if error.retryable else "Payroll rebuild transaction failed.",
            CorrelationId(payload["correlation_id"]),
            retryable=error.retryable,
        )
        if error.retryable:
            raise RetryableDurableJobError(typed_error.code, typed_error.message) from error
        raise TerminalDurableJobError(typed_error) from error
    except OperationalError as error:
        if _is_retryable_mysql_error(error):
            raise RetryableDurableJobError(
                "payroll_rebuild_transaction_temporarily_unavailable",
                "Payroll rebuild transaction is temporarily unavailable.",
            ) from error
        raise
    finally:
        connection.close()


def _payroll_rebuild_request(payload: dict[str, Any]):
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.payroll.rebuild_workflow import PayrollRebuildRequest

    return PayrollRebuildRequest(
        payload["case_no"],
        ExpectedVersion(payload["expected_payroll_version"]),
        PreviewFingerprint(payload["preview_fingerprint"]),
        IdempotencyKey(payload["idempotency_key"]),
        ActorContext(payload["actor"]),
        payload["reason"],
        CorrelationId(payload["correlation_id"]),
    )


def _payroll_rebuild_receipt_payload(receipt) -> dict[str, Any]:
    return {
        "case_no": receipt.case_no,
        "payroll_version": receipt.payroll_version,
        "action_count": receipt.action_count,
        "total_payable_ntd": receipt.total_payable.amount,
        "preview_fingerprint": receipt.preview_fingerprint.value,
    }


def staff_payout_apply_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Run all Staff Payout event types through the existing owning UoW."""
    from api.dependencies.staff_payout import build_staff_payout_application
    from infrastructure.mysql.mysql_adapter import get_connection
    from pymysql.err import OperationalError
    from shared_kernel.errors import ErrorCategory, TypedError
    from shared_kernel.identities import CorrelationId
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutReconciliationError

    connection = get_connection()
    try:
        receipt = build_staff_payout_application(connection).apply(
            _staff_payout_request(payload)
        )
        return _staff_payout_receipt_payload(receipt), f"staff_payout:{receipt.staff_id}"
    except StaffPayoutReconciliationError as error:
        if error.error.category is ErrorCategory.UNAVAILABLE and error.error.retryable:
            raise RetryableDurableJobError(error.error.code, error.error.message) from error
        raise TerminalDurableJobError(error.error) from error
    except OperationalError as error:
        if _is_retryable_mysql_error(error):
            raise RetryableDurableJobError(
                "staff_payout_transaction_temporarily_unavailable",
                "Staff payout transaction is temporarily unavailable.",
            ) from error
        raise
    except ValueError as error:
        raise TerminalDurableJobError(
            TypedError(
                ErrorCategory.VALIDATION,
                "invalid_staff_payout_intent",
                "Staff payout command is invalid.",
                CorrelationId(payload["correlation_id"]),
            )
        ) from error
    finally:
        connection.close()


def _staff_payout_request(payload: dict[str, Any]):
    from domains.staff_payables.reconciliation import StaffPayoutDifferenceMode, StaffPayoutEventType
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutApplyRequest, StaffPayoutSelection

    selection = payload["selection"]
    return StaffPayoutApplyRequest(
        StaffPayoutSelection(
            StaffPayoutEventType(selection["event_type"]),
            tuple(selection["bank_fact_identities"]),
            tuple(selection["obligation_identities"]),
            selection["reopen_fact_identity"],
            None if selection.get("difference_mode") is None else StaffPayoutDifferenceMode(selection["difference_mode"]),
            confirm_subsidy_split=selection.get('confirm_subsidy_split', False),
            confirm_subsidy_scheme=selection.get('confirm_subsidy_scheme'),
            confirm_taishin_combined=selection.get('confirm_taishin_combined', False),
        ),
        ExpectedVersion(payload["expected_staff_payables_version"]),
        ExpectedVersion(payload["expected_bank_facts_version"]),
        PreviewFingerprint(payload["preview_fingerprint"]),
        IdempotencyKey(payload["idempotency_key"]),
        ActorContext(payload["actor"]),
        payload["reason"],
        CorrelationId(payload["correlation_id"]),
    )


def _staff_payout_receipt_payload(receipt) -> dict[str, Any]:
    status = receipt.resulting_status
    return {
        "event_type": receipt.event_type.value,
        "staff_id": receipt.staff_id,
        "staff_payables_version": receipt.staff_payables_version,
        "bank_facts_version": receipt.bank_facts_version,
        "resulting_status": status.value if isinstance(status, Enum) else status,
        "event_count": receipt.event_count,
        "obligation_link_count": receipt.obligation_link_count,
        "preview_fingerprint": receipt.preview_fingerprint.value,
    }


def order_auto_completion_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Run a discovered Orders completion through its sole canonical command."""
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.order_auto_completion_repository import MySqlOrderAutoCompletionRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from pymysql.err import OperationalError
    from shared_kernel.errors import ErrorCategory
    from subsystems.orders.auto_completion_workflow import (
        AutoCompleteOrderService,
        AutoCompletionWorkflowError,
    )

    request = _auto_completion_request(payload)
    connection = get_connection()
    try:
        workflow = AutoCompleteOrderService(
            MySqlOrderAutoCompletionRepository(connection),
            lambda: MySqlUnitOfWork(connection),
        )
        receipt = _materialize(workflow.apply(request))
        return receipt, "orders_auto_completion:" + receipt["case_no"]
    except AutoCompletionWorkflowError as error:
        if error.error.category is ErrorCategory.UNAVAILABLE and error.error.retryable:
            raise RetryableDurableJobError(error.error.code, error.error.message) from error
        raise TerminalDurableJobError(error.error) from error
    except OperationalError as error:
        if _is_retryable_mysql_error(error):
            raise RetryableDurableJobError(
                "auto_completion_transaction_temporarily_unavailable",
                "Orders service completion transaction is temporarily unavailable.",
            ) from error
        raise
    finally:
        connection.close()


def _auto_completion_request(payload: dict[str, Any]):
    from datetime import datetime
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.orders.auto_completion_workflow import AutoCompletionApplyRequest

    return AutoCompletionApplyRequest(
        payload["case_no"],
        ExpectedVersion(payload["expected_order_version"]),
        datetime.fromisoformat(payload["evaluation_at"]),
        IdempotencyKey(payload["idempotency_key"]),
        ActorContext(payload["actor"]),
        payload["reason"],
        CorrelationId(payload["correlation_id"]),
    )


def historical_service_completion_handler(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """Advance a due historical service period without requiring Scheduling facts."""
    from infrastructure.mysql.historical_completion_writer import (
        MySqlHistoricalServiceCompletionWriter,
    )
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from pymysql.err import OperationalError
    from shared_kernel.errors import ErrorCategory
    from subsystems.orders.historical_completion_apply import (
        HistoricalServiceCompletionApplyError,
        HistoricalServiceCompletionApplyWorkflow,
    )

    request = _historical_service_completion_request(payload)
    connection = get_connection()
    try:
        workflow = HistoricalServiceCompletionApplyWorkflow(
            MySqlHistoricalServiceCompletionWriter(connection),
            lambda: MySqlUnitOfWork(connection),
        )
        receipt = _materialize(workflow.apply(request))
        return receipt, "historical_service_completion:" + receipt["case_no"]
    except HistoricalServiceCompletionApplyError as error:
        if error.error.category is ErrorCategory.UNAVAILABLE and error.error.retryable:
            raise RetryableDurableJobError(error.error.code, error.error.message) from error
        raise TerminalDurableJobError(error.error) from error
    except OperationalError as error:
        if _is_retryable_mysql_error(error):
            raise RetryableDurableJobError(
                "historical_service_completion_transaction_temporarily_unavailable",
                "Historical service completion transaction is temporarily unavailable.",
            ) from error
        raise
    finally:
        connection.close()


def _historical_service_completion_request(payload: dict[str, Any]):
    from datetime import datetime
    from shared_kernel.identities import (
        ActorContext,
        CorrelationId,
        IdempotencyKey,
    )
    from subsystems.orders.historical_completion_apply import (
        ApplyHistoricalServiceCompletion,
    )

    return ApplyHistoricalServiceCompletion(
        payload["case_no"],
        int(payload["expected_order_version"]),
        datetime.fromisoformat(payload["evaluation_at"]).date(),
        IdempotencyKey(payload["idempotency_key"]),
        ActorContext(payload["actor"]),
        payload["reason"],
        CorrelationId(payload["correlation_id"]),
    )


def completed_payroll_backfill_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Recheck and fill one completed case in its own Payroll transaction."""
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.payroll_rebuild_repository import PayrollRebuildRepositoryUnavailable
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from pymysql.err import OperationalError
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.payroll.historical_baseline_obligation_sync import synchronize_missing_completed_payroll
    from subsystems.payroll.rebuild_workflow import PayrollRebuildError

    case_no = payload["case_no"]
    with get_connection() as connection:
        try:
            with MySqlUnitOfWork(connection) as unit_of_work:
                result = synchronize_missing_completed_payroll(
                    connection,
                    case_no,
                    actor=ActorContext(payload["actor"]),
                    key=IdempotencyKey(payload["idempotency_key"]),
                    correlation_id=CorrelationId(payload["correlation_id"]),
                    record_durable_result=True,
                )
                reference = ":".join(filter(None, (
                    COMPLETED_PAYROLL_BACKFILL_COMMAND, case_no, result.action, result.reason,
                )))
                unit_of_work.commit()
        except PayrollRebuildError as error:
            raise TerminalDurableJobError(error.error) from error
        except (OperationalError, PayrollRebuildRepositoryUnavailable) as error:
            retryable = error.retryable if isinstance(error, PayrollRebuildRepositoryUnavailable) else _is_retryable_mysql_error(error)
            if retryable:
                raise RetryableDurableJobError(
                    "completed_payroll_backfill_transaction_temporarily_unavailable",
                    "Completed Payroll backfill transaction is temporarily unavailable.",
                ) from error
            raise
    return asdict(result), reference


def finance_import_correction_apply_handler(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Reconstruct one Finance Import correction with a fresh owning-domain UoW."""
    from api.dependencies.finance_import import build_finance_import_application
    from domains.finance_import.correction import FinanceImportCorrectionSelection
    from domains.finance_import.planning import FinanceClassificationType
    from infrastructure.mysql.finance_import_owning_domain_composite import (
        MySqlFinanceImportOwningDomainComposite,
    )
    from infrastructure.mysql.mysql_adapter import get_connection
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.errors import ErrorCategory
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.finance_import.correction_workflow import (
        FinanceImportCorrectionApplyRequest,
        FinanceImportCorrectionWorkflowError,
    )

    connection = get_connection()
    try:
        application = build_finance_import_application(
            connection,
            MySqlFinanceImportOwningDomainComposite(connection),
        )
        selection = FinanceImportCorrectionSelection(
            payload["row_identity"],
            FinanceClassificationType(payload["classification_type"]),
            tuple(payload["target_obligation_identities"]),
            payload["reason"],
            tuple(payload["evidence"]),
            payload.get("refund_ledger_entry_identity"),
            bool(payload.get("allow_partial_refund_recovery", False)),
            bool(payload.get("allow_refund_overage_recovery", False)),
            bool(payload.get("allow_client_receipt_overage", False)),
            payload.get("service_end_case_no"),
        )
        request = FinanceImportCorrectionApplyRequest(
            selection,
            ExpectedVersion(payload["expected_batch_version"]),
            ExpectedVersion(payload["expected_canonical_fact_version"]),
            ExpectedVersion(payload["expected_alert_version"]),
            PreviewFingerprint(payload["preview_fingerprint"]),
            IdempotencyKey(payload["idempotency_key"]),
            ActorContext(payload["actor"]),
            CorrelationId(payload["correlation_id"]),
        )
        receipt = _materialize(application.correct_and_post(request))
        reference = "finance_import_correction:" + receipt["row_identity"]
        return receipt, reference
    except FinanceImportCorrectionWorkflowError as error:
        if error.error.category is ErrorCategory.UNAVAILABLE and error.error.retryable:
            raise RetryableDurableJobError(error.error.code, error.error.message) from error
        raise TerminalDurableJobError(error.error) from error
    finally:
        connection.close()


def _is_retryable_mysql_error(error: Exception) -> bool:
    return bool(error.args) and error.args[0] in {1205, 1213}


def _materialize(value: Any) -> Any:
    if is_dataclass(value):
        return _materialize(asdict(value))
    if isinstance(value, dict):
        return {str(key): _materialize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_materialize(item) for item in value]
    if isinstance(value, (date, datetime, Enum)):
        return value.isoformat() if not isinstance(value, Enum) else value.value
    return value
