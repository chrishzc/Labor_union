"""
File: private_operations.py
Description: 組合 private runtime operations，將 runtime persistence 交給 typed applications。
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Mapping
from uuid import UUID

from fastapi import Request

from api.dependencies.knowledge_retrieval import published_index_source_versions
from api.dependencies.runtime_heartbeat import (
    get_runtime_heartbeat_application,
    record_runtime_heartbeat,
)
from api.dependencies.durable_job_handlers import default_job_handlers
from api.schemas.private_operations import MonitorCycleRequest, WorkerRuntimeIdentity
from infrastructure.knowledge.chroma_gateway import ChromaKnowledgeGateway
from infrastructure.knowledge.gemini_selector import GeminiCandidateSelector
from infrastructure.mysql.background_job_repository import BackgroundJobRepository
from infrastructure.mysql.completed_payroll_backfill_repository import MySqlCompletedPayrollBackfillRepository
from infrastructure.mysql.knowledge_retrieval_unit_of_work import (
    open_knowledge_retrieval_unit_of_work,
)
from infrastructure.mysql.line_runtime_repository import MySqlLineRuntimeRepository
from infrastructure.mysql.line_unit_of_work import open_line_unit_of_work
from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.runtime.failure_log import RuntimeFailureSource, record_runtime_failure
from infrastructure.runtime.monitor_state import runtime_monitor_state
from subsystems.jobs.durable_job_worker import DurableJobWorker
from subsystems.jobs.command_application import DurableJobCommandApplication
from subsystems.payroll.completed_backfill_jobs import CompletedBackfillPage, dispatch_completed_backfill_page
from subsystems.orders.auto_completion_job_dispatch import AutoCompletionJobDispatcher
from infrastructure.mysql.order_auto_completion_job_repository import (
    MySqlAutoCompletionPayrollRecovery,
    MySqlDueOrderAutoCompletionRepository,
)
from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
from api.dependencies.service_arrangement_automation import build_service_arrangement_automation
from shared_kernel.clock import TAIPEI_TIME_ZONE
from datetime import datetime
from subsystems.knowledge_retrieval.application import KnowledgeWorker
from subsystems.line.runtime_monitoring import RuntimeHealthObservation
from subsystems.line.runtime_alert_application import RuntimeMonitoringApplication
from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow


def inspect_react_admin_artifact_health(request: Request) -> Mapping[str, object]:
    """Read the startup-validated artifact attestation without touching DB/runtime state."""
    provider = getattr(request.app.state, "react_admin_artifact_health", None)
    if not callable(provider):
        raise RuntimeError("react admin artifact hosting is not configured")
    result = provider()
    if not isinstance(result, Mapping):
        raise RuntimeError("react admin artifact health provider returned an invalid value")
    return result


def run_durable_job_cycle(
    worker_id: str,
    lease_seconds: int,
    retry_delay_seconds: int,
    runtime_identity: WorkerRuntimeIdentity,
    *,
    check_only: bool,
) -> int:
    connection = get_connection()
    try:
        repository = BackgroundJobRepository(connection)
        repository.assert_durable_queue_schema()
        if check_only:
            _write_durable_job_heartbeat(connection, runtime_identity, 0)
            return 0
        build_service_arrangement_automation(connection).dispatch_pending()
        from infrastructure.mysql.service_start_lifecycle_repository import MySqlServiceStartLifecycleRepository
        from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
        from subsystems.orders.service_start_lifecycle import ServiceStartLifecycleWorkflow
        ServiceStartLifecycleWorkflow(MySqlServiceStartLifecycleRepository(connection),lambda:MySqlUnitOfWork(connection)).advance_due(datetime.now(TAIPEI_TIME_ZONE))
        AutoCompletionJobDispatcher(
            MySqlDueOrderAutoCompletionRepository(connection),
            DurableJobCommandApplication(repository, connection),
            MySqlAutoCompletionPayrollRecovery(
                repository,
                PayrollRebuildWorkflow(
                    MySqlPayrollRebuildRepository(connection), lambda: MySqlUnitOfWork(connection),
                ),
            ),
        ).dispatch_due_orders(datetime.now(TAIPEI_TIME_ZONE))
        worker = DurableJobWorker(
            repository,
            connection,
            default_job_handlers(),
            worker_id,
            lease_seconds,
            retry_delay_seconds,
            failure_log=lambda code, job_id: record_runtime_failure(RuntimeFailureSource.DURABLE_JOB, code, job_id),
        )
        processed = int(worker.recover_and_run_once())
        processed += _finalize_new_nas_files(worker_id)
        _write_durable_job_heartbeat(connection, runtime_identity, processed)
        return processed
    finally:
        connection.close()


def enqueue_completed_payroll_backfill_page(
    sweep_id: UUID,
    *,
    after_case_no: str | None,
    through_case_no: str | None,
    page_size: int,
) -> CompletedBackfillPage:
    with get_connection() as connection:
        queue = BackgroundJobRepository(connection)
        queue.assert_durable_queue_schema()
        return dispatch_completed_backfill_page(
            MySqlCompletedPayrollBackfillRepository(connection),
            DurableJobCommandApplication(queue, connection),
            sweep_id,
            after_case_no=after_case_no,
            through_case_no=through_case_no,
            page_size=page_size,
        )


def _finalize_new_nas_files(worker_id: str) -> int:
    from infrastructure.file.storage_layout import (
        absolute_storage_root, configured_storage_root, unified_storage_enabled,
    )
    unified_layout = unified_storage_enabled()
    if not unified_layout and absolute_storage_root() is None:
        return 0
    from infrastructure.file.controlled_file_storage import FileSystemControlledFileStorage
    from infrastructure.mysql.controlled_file_finalize_worker import MySqlControlledFileFinalizeRunner
    from infrastructure.runtime.file_transfer_settings import file_read_capacity

    capacity = file_read_capacity()
    return MySqlControlledFileFinalizeRunner(
        get_connection,
        FileSystemControlledFileStorage(configured_storage_root(), max_staging_bytes=capacity, max_read_bytes=capacity),
        worker_id, lambda: datetime.now(TAIPEI_TIME_ZONE), layout_only=True,
        local_documents_only=not unified_layout,
    ).run_once()


def _write_durable_job_heartbeat(
    connection,
    runtime_identity: WorkerRuntimeIdentity,
    processed: int,
) -> None:
    """Delegate the post-worker heartbeat to the runtime application."""
    get_runtime_heartbeat_application().record(runtime_identity, processed)


def run_knowledge_cycle(worker_id: str, runtime_identity: WorkerRuntimeIdentity) -> int:
    gateway = ChromaKnowledgeGateway(
        os.getenv("KNOWLEDGE_CHROMA_PATH", "db/chroma_knowledge"),
        llm=GeminiCandidateSelector(),
        published_source_versions=published_index_source_versions,
    )
    worker = KnowledgeWorker(open_knowledge_retrieval_unit_of_work, gateway, worker_id)
    processed = int(worker.run_once())
    record_runtime_heartbeat(runtime_identity, processed)
    return processed


def record_monitor_cycle(request: MonitorCycleRequest) -> tuple[int, int]:
    return _runtime_monitoring_application().record_cycle(
        request.runtime_identity,
        request.observations,
    )


def inspect_runtime_readiness() -> tuple[RuntimeHealthObservation, ...]:
    return _runtime_monitoring_application().inspect_readiness()


@lru_cache(maxsize=1)
def _runtime_monitoring_application() -> RuntimeMonitoringApplication:
    return RuntimeMonitoringApplication(
        open_line_unit_of_work,
        lambda unit_of_work: MySqlLineRuntimeRepository(unit_of_work._connection),
        lambda unit_of_work: unit_of_work._connection,
        runtime_monitor_state,
    )
