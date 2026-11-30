"""Cover bounded Payroll backfill enqueue and owner transaction composition."""

from __future__ import annotations

from uuid import UUID

import pytest
from pymysql.err import OperationalError

from api.dependencies.durable_job_handlers import default_job_handlers
from infrastructure.mysql import mysql_adapter
from shared_kernel.durable_job_queue import DurableJobCommand, RetryableDurableJobError
from subsystems.jobs.command_application import DurableJobAcceptance
from subsystems.payroll import historical_baseline_obligation_sync
from subsystems.payroll.completed_backfill_jobs import (
    COMPLETED_PAYROLL_BACKFILL_COMMAND,
    build_completed_backfill_command,
    dispatch_completed_backfill_page,
)
from subsystems.payroll.rebuild_workflow import CompletedPayrollBackfillResult


class _Reader:
    def find_cases(
        self, after_case_no: str | None, through_case_no: str | None, limit: int,
    ) -> tuple[str, ...]:
        cases = ("CASE-001", "CASE-002", "CASE-003", "CASE-004")
        return tuple(case for case in cases if case > (after_case_no or "") and (
            through_case_no is None or case <= through_case_no
        ))[:limit]


class _Queue:
    def __init__(self) -> None:
        self.accepted: dict[str, DurableJobCommand] = {}
        self.fail_next_second_case = True

    def enqueue(self, command: DurableJobCommand) -> DurableJobAcceptance:
        if command.payload["case_no"] == "CASE-002" and self.fail_next_second_case:
            self.fail_next_second_case = False
            raise ConnectionError("synthetic queue interruption")
        previous = self.accepted.setdefault(command.command_identity, command)
        assert previous.payload == command.payload
        return DurableJobAcceptance(previous.job_id, replayed=previous.job_id != command.job_id)


def test_resuming_interrupted_sweep_reuses_accepted_jobs_and_advances_only_one_page() -> None:
    sweep_id = UUID(int=467)
    queue = _Queue()
    with pytest.raises(ConnectionError, match="synthetic queue interruption"):
        dispatch_completed_backfill_page(
            _Reader(), queue, sweep_id, after_case_no=None, through_case_no="CASE-003", page_size=2,
        )
    accepted = tuple(queue.accepted.values())
    assert len(accepted) == 1
    assert accepted[0].payload["case_no"] == "CASE-001"

    page = dispatch_completed_backfill_page(
        _Reader(), queue, sweep_id, after_case_no=None, through_case_no="CASE-003", page_size=2,
    )
    assert page.sweep_id == sweep_id
    assert [(job.case_no, job.replayed) for job in page.jobs] == [("CASE-001", True), ("CASE-002", False)]
    assert page.jobs[0].job_id == accepted[0].job_id
    assert page.next_after_case_no == "CASE-002"

    last_page = dispatch_completed_backfill_page(
        _Reader(), queue, sweep_id, after_case_no=page.next_after_case_no, through_case_no="CASE-003", page_size=2,
    )
    assert [job.case_no for job in last_page.jobs] == ["CASE-003"]
    assert last_page.next_after_case_no is None
    assert len(queue.accepted) == 3
    assert build_completed_backfill_command(UUID(int=468), "CASE-001").command_identity != accepted[0].command_identity


class _Connection:
    def __init__(self) -> None:
        self.events: list[str] = []

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *args: object) -> None:
        self.events.append("close")

    def begin(self) -> None:
        self.events.append("begin")

    def commit(self) -> None:
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")


def test_registered_backfill_handler_commits_owner_readback_and_records_missing_reason(monkeypatch) -> None:
    connection = _Connection()
    command = build_completed_backfill_command(UUID(int=467), "CASE-001")
    monkeypatch.setattr(mysql_adapter, "get_connection", lambda: connection)

    def synchronize(active_connection, case_no, *, actor, key, correlation_id, record_durable_result):
        assert active_connection is connection
        assert connection.events == ["begin"]
        assert case_no == "CASE-001"
        assert actor.actor_id == command.submitted_by
        assert key.value == correlation_id.value == command.command_identity
        assert record_durable_result is True
        connection.events.append("owner")
        return CompletedPayrollBackfillResult("skipped", reason="payroll_backfill_source_unavailable")

    monkeypatch.setattr(historical_baseline_obligation_sync, "synchronize_missing_completed_payroll", synchronize)
    receipt, reference = default_job_handlers()[COMPLETED_PAYROLL_BACKFILL_COMMAND](command.payload)
    assert connection.events == ["begin", "owner", "commit", "close"]
    assert receipt["action"] == "skipped"
    assert reference == "payroll_completed_backfill:CASE-001:skipped:payroll_backfill_source_unavailable"


def test_backfill_handler_rolls_back_retryable_conflict(monkeypatch) -> None:
    connection = _Connection()
    monkeypatch.setattr(mysql_adapter, "get_connection", lambda: connection)

    def deadlock(*args, **kwargs):
        raise OperationalError(1213, "synthetic deadlock")

    monkeypatch.setattr(historical_baseline_obligation_sync, "synchronize_missing_completed_payroll", deadlock)
    command = build_completed_backfill_command(UUID(int=467), "CASE-001")
    with pytest.raises(RetryableDurableJobError) as error:
        default_job_handlers()[COMPLETED_PAYROLL_BACKFILL_COMMAND](command.payload)
    assert error.value.code == "completed_payroll_backfill_transaction_temporarily_unavailable"
    assert connection.events == ["begin", "rollback", "close"]
