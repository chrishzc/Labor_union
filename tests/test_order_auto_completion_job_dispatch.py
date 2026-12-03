"""
File: test_order_auto_completion_job_dispatch.py
Description: 驗證 Orders Auto Completion 以 canonical Bridge 分頁enqueue、replay與key契約。
"""

from datetime import datetime
import hashlib
from unittest.mock import MagicMock, Mock

import pytest

from infrastructure.mysql.background_job_repository import BackgroundJob, BackgroundJobRepository
from infrastructure.mysql.order_auto_completion_job_repository import MySqlAutoCompletionPayrollRecovery, MySqlDueOrderAutoCompletionRepository
from shared_kernel.clock import TAIPEI_TIME_ZONE
from subsystems.jobs.command_application import DurableJobAcceptance
from subsystems.orders.auto_completion_job_dispatch import (
    AutoCompletionJobDispatcher,
    DueOrderAutoCompletion,
)
from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow


class DueOrderReader:
    def __init__(self, pages):
        self._pages = pages
        self.calls = []

    def find_due_orders(self, evaluation_at, after_case_no, limit):
        self.calls.append((evaluation_at, after_case_no, limit))
        return self._pages.get(after_case_no, ())


class CommandEnqueuer:
    def __init__(self, duplicate_case_numbers=()):
        self._duplicate_case_numbers = set(duplicate_case_numbers)
        self.commands = []

    def enqueue(self, command):
        case_no = command.payload["case_no"]
        if case_no in self._duplicate_case_numbers:
            return DurableJobAcceptance("existing-" + case_no, replayed=True)
        self.commands.append(command)
        return DurableJobAcceptance(command.job_id, replayed=False)


def _due(case_no, version=0):
    return DueOrderAutoCompletion(
        case_no,
        version,
        datetime(2026, 8, 4, 17, tzinfo=TAIPEI_TIME_ZONE),
    )


def test_due_order_repository_only_discovers_normal_in_service_orders():
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    completion = datetime(2026, 8, 4, 17)
    cursor.fetchall.return_value = [{
        "case_no": "CASE-NORMAL", "lifecycle_version": 2,
        "completion_instant": completion, "completion_kind": "normal",
    }]
    reader = MySqlDueOrderAutoCompletionRepository(connection)
    assert reader.find_due_orders(completion.replace(tzinfo=TAIPEI_TIME_ZONE), "CASE-0", 20) == (
        _due("CASE-NORMAL", 2),
    )
    sql, params = cursor.execute.call_args.args
    assert "orders.status = '服務中'" in sql
    assert "'歷史訂單－服務中'" not in sql
    assert params == (completion, "CASE-0", 20)


def test_dispatcher_pages_due_orders_and_uses_the_due_instant_as_command_time():
    reader = DueOrderReader({None: (_due("CASE-A", 2), _due("CASE-B", 3)), "CASE-B": ()})
    enqueuer = CommandEnqueuer()

    receipt = AutoCompletionJobDispatcher(reader, enqueuer).dispatch_due_orders(
        datetime(2026, 8, 4, 21, tzinfo=TAIPEI_TIME_ZONE),
        page_size=2,
    )

    assert receipt.scanned_count == 2
    assert receipt.enqueued_count == 2
    assert receipt.duplicate_count == 0
    assert [command.payload["evaluation_at"] for command in enqueuer.commands] == [
        "2026-08-04T17:00:00+08:00",
        "2026-08-04T17:00:00+08:00",
    ]
    expected_sources = (
        "CASE-A\0" + "2\0" + "20260804T170000+0800",
        "CASE-B\0" + "3\0" + "20260804T170000+0800",
    )
    assert [command.command_identity for command in enqueuer.commands] == [
        "orders-auto-completion:" + hashlib.sha256(source.encode("utf-8")).hexdigest()
        for source in expected_sources
    ]
    assert {command.submitted_by for command in enqueuer.commands} == {
        "system:orders-auto-completion"
    }
    assert reader.calls[1][1] == "CASE-B"


def test_dispatcher_records_an_existing_durable_command_as_a_duplicate_not_success():
    reader = DueOrderReader({None: (_due("CASE-A"),), "CASE-A": ()})
    enqueuer = CommandEnqueuer(("CASE-A",))

    receipt = AutoCompletionJobDispatcher(reader, enqueuer).dispatch_due_orders(
        datetime(2026, 8, 4, 17, tzinfo=TAIPEI_TIME_ZONE),
    )

    assert receipt.scanned_count == 1
    assert receipt.enqueued_count == 0
    assert receipt.duplicate_count == 1
    assert enqueuer.commands == []


def test_dispatcher_does_not_recover_a_terminal_non_payroll_blocker():
    reader = DueOrderReader({None: (_due("CASE-A"),), "CASE-A": ()})
    enqueuer = CommandEnqueuer(("CASE-A",))
    jobs = Mock(spec=BackgroundJobRepository)
    jobs.get_job.return_value = BackgroundJob(
        "existing-CASE-A", "original-completion", "failed", None,
        {
            "kind": "failure",
            "schema_version": 1,
            "error": {
                "category": "domain_blocked",
                "code": "auto_completion_blocked",
                "retryable": False,
            },
        },
        "orders_auto_completion_apply",
    )
    payroll = Mock(spec=PayrollRebuildWorkflow)
    recovery = MySqlAutoCompletionPayrollRecovery(jobs, payroll)

    receipt = AutoCompletionJobDispatcher(reader, enqueuer, recovery).dispatch_due_orders(
        datetime(2026, 8, 4, 17, tzinfo=TAIPEI_TIME_ZONE),
    )

    assert receipt.duplicate_count == 1
    assert enqueuer.commands == []
    payroll.completion_sources_are_ready.assert_not_called()


def test_dispatcher_rejects_a_non_advancing_or_unsorted_reader_page():
    reader = DueOrderReader({None: (_due("CASE-B"), _due("CASE-A"))})

    with pytest.raises(ValueError, match="sorted unique"):
        AutoCompletionJobDispatcher(reader, CommandEnqueuer()).dispatch_due_orders(
            datetime(2026, 8, 4, 17, tzinfo=TAIPEI_TIME_ZONE),
        )


@pytest.mark.parametrize("page_size", [0, 201])
def test_dispatcher_bounds_discovery_pages(page_size):
    with pytest.raises(ValueError, match="page_size"):
        AutoCompletionJobDispatcher(DueOrderReader({}), CommandEnqueuer()).dispatch_due_orders(
            datetime(2026, 8, 4, 17, tzinfo=TAIPEI_TIME_ZONE),
            page_size=page_size,
        )
