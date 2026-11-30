"""Dispatch bounded sweeps of completed cases to the canonical job queue."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol
from uuid import UUID, uuid4

from shared_kernel.durable_job_queue import DurableJobCommand
from subsystems.jobs.command_application import DurableJobAcceptance


COMPLETED_PAYROLL_BACKFILL_COMMAND = "payroll_completed_backfill"
_SYSTEM_ACTOR = "system:payroll-completed-backfill"


@dataclass(frozen=True, slots=True)
class CompletedBackfillJob:
    case_no: str
    job_id: str
    replayed: bool


@dataclass(frozen=True, slots=True)
class CompletedBackfillPage:
    sweep_id: UUID
    jobs: tuple[CompletedBackfillJob, ...]
    next_after_case_no: str | None


class CompletedBackfillCandidateReader(Protocol):
    def find_cases(
        self, after_case_no: str | None, through_case_no: str | None, limit: int,
    ) -> tuple[str, ...]: ...


class CompletedBackfillEnqueuer(Protocol):
    def enqueue(self, command: DurableJobCommand) -> DurableJobAcceptance: ...


def dispatch_completed_backfill_page(
    reader: CompletedBackfillCandidateReader,
    enqueuer: CompletedBackfillEnqueuer,
    sweep_id: UUID,
    *,
    after_case_no: str | None,
    through_case_no: str | None,
    page_size: int,
) -> CompletedBackfillPage:
    if not 1 <= page_size <= 100:
        raise ValueError("page_size must be between 1 and 100")
    cases = reader.find_cases(after_case_no, through_case_no, page_size + 1)
    if len(cases) > page_size + 1 or len(cases) != len(set(cases)):
        raise ValueError("completed payroll candidate reader returned an invalid page")
    jobs = []
    for case_no in cases[:page_size]:
        accepted = enqueuer.enqueue(build_completed_backfill_command(sweep_id, case_no))
        jobs.append(CompletedBackfillJob(case_no, accepted.job_id, accepted.replayed))
    next_after_case_no = cases[page_size - 1] if len(cases) > page_size else None
    return CompletedBackfillPage(sweep_id, tuple(jobs), next_after_case_no)


def build_completed_backfill_command(sweep_id: UUID, case_no: str) -> DurableJobCommand:
    digest = sha256(f"{sweep_id}\0{case_no}".encode("utf-8")).hexdigest()
    identity = f"payroll-completed-backfill:{digest}"
    return DurableJobCommand(
        job_id=str(uuid4()),
        command_identity=identity,
        command_type=COMPLETED_PAYROLL_BACKFILL_COMMAND,
        command_version=1,
        payload={
            "actor": _SYSTEM_ACTOR,
            "case_no": case_no,
            "correlation_id": identity,
            "idempotency_key": identity,
        },
        submitted_by=_SYSTEM_ACTOR,
        correlation_id=identity,
    )
