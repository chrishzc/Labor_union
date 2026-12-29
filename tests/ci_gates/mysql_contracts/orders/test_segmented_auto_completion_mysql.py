"""Order §3.2: native due discovery, canonical command and receipt-owned segmented hours."""

from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from api.dependencies.durable_job_handlers import default_job_handlers
from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.scheduling.service_date_adjustment import AdjustmentTarget
from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.background_job_repository import BackgroundJobRepository
from infrastructure.mysql.order_auto_completion_job_repository import MySqlDueOrderAutoCompletionRepository
from infrastructure.mysql.order_auto_completion_repository import MySqlOrderAutoCompletionRepository
from infrastructure.mysql.pricing_configuration_repository import _append_case_pricing_event, ordered_plans_payload
from infrastructure.mysql.service_date_adjustment_repository import MySqlServiceDateAdjustmentRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.clock import TAIPEI_TIME_ZONE
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.jobs.command_application import DurableJobCommandApplication
from subsystems.jobs.durable_job_worker import DurableJobWorker
from subsystems.orders.auto_completion_job_dispatch import AutoCompletionJobDispatcher, build_auto_completion_job_command
from subsystems.orders.auto_completion_workflow import (
    AutoCompleteOrderService, AutoCompletionApplyRequest, AutoCompletionPreviewRequest, AutoCompletionWorkflowError,
)
from subsystems.scheduling.service_date_adjustment import ServiceDateAdjustmentIntent, ServiceDateAdjustmentWorkflow

_DISPOSABLE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"))
disposable_database = _DISPOSABLE["disposable_database"]


@pytest.mark.parametrize("reverse,operation,start_time", [
    (False, "normal", time(8)), (True, "normal", time(8)),
    (False, "split", time(8)), (True, "split", time(8)),
    (False, "revert", time(8)), (True, "normal", time(20)),
])
def test_segmented_due_discovery_and_real_job_completion(disposable_database, monkeypatch, reverse, operation, start_time):
    """AB/BA without averaging, split/revert and cross-midnight completion."""
    case = "SYNTH-COMP-" + uuid4().hex[:12]
    start = date(2027, 5, 3)
    # A gap after each original day permits an interior split without
    # disturbing a different nominal quota day.
    dates = tuple(start + timedelta(days=2 * i) for i in range(44))
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                                HourlyRates(0, 350), HourlyRates(0, 320))
    subsidy = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                               HourlyRates(300, 350), HourlyRates(300, 320),
                               daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay), ServicePricingPlan(20, Decimal(8), subsidy))
    if reverse:
        plans = plans[::-1]
    expected = tuple(plan.daily_hours for plan in plans for _ in range(plan.service_days))
    first_end = datetime.combine(start, start_time) + timedelta(hours=float(expected[0]))
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type) "
                           "VALUES(%s,'Synthetic completion','補助市民','連續服務')", (case,))
            client = cursor.lastrowid
            cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic completion caregiver','active')")
            staff = cursor.lastrowid
            cursor.execute(
                "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
                "service_days,service_hours_per_day,requires_cooking,floor_fee,service_start_time,"
                "service_end_time,service_end_day_offset,actual_start_date,actual_end_date) "
                "VALUES(%s,%s,'服務中',0,%s,%s,44,%s,0,0,%s,%s,%s,%s,%s)",
                (case, client, start, dates[-1], expected[0], start_time.isoformat(),
                 first_end.time().isoformat(), (first_end.date() - start).days, start, dates[-1]),
            )
            _append_case_pricing_event(cursor, case, 0, ordered_plans_payload(subsidy, plans),
                                       "synthetic", "bound quota fixture", terms_order_version=0)
            cursor.execute(
                "INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                "status,effective_marker,created_by,change_reason) "
                "VALUES(%s,1,1,'effective',1,'synthetic','fixture')", (case,),
            )
            generation = cursor.lastrowid
            cursor.execute(
                "INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id)"
                " VALUES(%s,1,1,%s)", (case, generation),
            )
            cursor.execute(
                "INSERT INTO case_staff_assignments(case_no,generation_id,candidate_key,staff_id,"
                "assignment_sequence,assigned_start_date,assigned_end_date,floor_fee_allocated,status) "
                "VALUES(%s,%s,%s,%s,1,%s,%s,0,'active')",
                (case, generation, f"{case}:a1", staff, start, dates[-1]),
            )
            assignment = cursor.lastrowid
            cursor.executemany(
                "INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,"
                "is_work_day,is_double_pay,effective_marker) VALUES(%s,%s,%s,%s,%s,1,0,1)",
                [(case, staff, assignment, generation, day) for day in dates],
            )
        connection.commit()
        version = 0
        if operation != "normal":
            adjustment = ServiceDateAdjustmentWorkflow(MySqlServiceDateAdjustmentRepository(connection),
                                                        lambda: MySqlUnitOfWork(connection))
            # AB's final 8h day is split across the next date; BA retains
            # its normal final 13h day while its first quota contains 4+4.
            source = dates[-1] if not reverse else dates[1]
            target = source + timedelta(days=1)
            intent = ServiceDateAdjustmentIntent((source,), (AdjustmentTarget(source, staff), AdjustmentTarget(target, staff)))
            facts = adjustment.query(case)
            preview = adjustment.preview(case, intent)
            receipt = adjustment.apply(case, intent, versions=facts.versions,
                                       preview_fingerprint=preview.fingerprint, key=f"{case}:split", actor="synthetic")
            version += 1
            assert len(adjustment.query(case).days) == 45
            if operation == "revert":
                intent = ServiceDateAdjustmentIntent((target,), (), reverse_receipt_id=receipt.receipt_id)
                facts = adjustment.query(case)
                preview = adjustment.preview(case, intent)
                adjustment.apply(case, intent, versions=facts.versions,
                                 preview_fingerprint=preview.fingerprint, key=f"{case}:revert", actor="synthetic")
                version += 1
                assert len(adjustment.query(case).days) == 44

        # Isolate the genuine lifecycle command and its protected-accounting
        # branch: no payment or real transfer is created. Existing completion
        # accounting has its own native contract tests.
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers "
                "(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
                "VALUES(%s,'synthetic close','synthetic','{}','{\"amounts\":[]}',%s)",
                (case, f"{case}:frozen"),
            )
        connection.commit()
        completion = (
            datetime.combine(dates[-1] + timedelta(days=1), time.max, TAIPEI_TIME_ZONE)
            if operation == "split" and not reverse else
            datetime.combine(dates[-1], start_time, TAIPEI_TIME_ZONE) + timedelta(hours=float(expected[-1]))
        )
        early = completion - timedelta(microseconds=1)
        reader = MySqlDueOrderAutoCompletionRepository(connection)
        service = AutoCompleteOrderService(MySqlOrderAutoCompletionRepository(connection),
                                           lambda: MySqlUnitOfWork(connection))
        status = service.query(AutoCompletionPreviewRequest(case, early, CorrelationId(f"{case}:preview")))
        assert status.state == "waiting"
        assert status.completion_instant == completion
        # Release query locks before exercising the worker with another
        # connection and keep the precompletion probe completely read-only.
        connection.rollback()
        with pytest.raises(AutoCompletionWorkflowError) as blocked:
            service.apply(AutoCompletionApplyRequest(
                case, ExpectedVersion(version), early, IdempotencyKey(f"{case}:early"),
                ActorContext("synthetic"), "early cutoff", CorrelationId(f"{case}:early"),
            ))
        assert blocked.value.error.code == "auto_completion_time_not_reached"
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS count FROM order_service_data_locks WHERE case_no=%s", (case,))
            assert cursor.fetchone()["count"] == 0
        connection.rollback()
        assert case not in {row.case_no for row in reader.find_due_orders(early, None, 200)}
        rows = reader.find_due_orders(completion, None, 200)
        due = next(row for row in rows if row.case_no == case)
        assert due.completion_instant == completion and due.lifecycle_version == version
        connection.rollback()
        repository = BackgroundJobRepository(connection)
        enqueuer = DurableJobCommandApplication(repository, connection)
        dispatch = AutoCompletionJobDispatcher(reader, enqueuer).dispatch_due_orders(completion, page_size=1)
        command = build_auto_completion_job_command(due)
        stored = repository.read_canonical_command_by_identity(command.command_identity)
        assert stored is not None and stored.payload["evaluation_at"] == completion.isoformat()
        assert dispatch.enqueued_count >= 1
        connection.commit()
        monkeypatch.setattr(mysql_adapter, "get_connection", lambda: pymysql.connect(**disposable_database))
        worker = DurableJobWorker(repository, connection, default_job_handlers(), "synthetic-segmented-completion")
        assert worker.recover_and_run_once() is True
        job = repository.get_job(stored.job_id)
        assert job is not None and job.status == "succeeded"
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,lifecycle_version FROM orders WHERE case_no=%s", (case,))
            assert cursor.fetchone() == {"status": "訂單完成", "lifecycle_version": version + 1}
            cursor.execute("SELECT COUNT(*) AS count FROM order_service_data_locks WHERE case_no=%s", (case,))
            assert cursor.fetchone()["count"] == 1
        assert case not in {row.case_no for row in reader.find_due_orders(completion, None, 200)}
