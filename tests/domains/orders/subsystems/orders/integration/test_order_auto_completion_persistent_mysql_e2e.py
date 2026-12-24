"""Real MySQL proof for the isolated Orders auto-completion transition."""

from __future__ import annotations

from datetime import date, datetime
import os
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

if TYPE_CHECKING:
    from shared_kernel.durable_job_queue import DurableJobCommand
    from subsystems.orders.auto_completion_workflow import AutoCompleteOrderService, CompletionDateSyncRequest


DATABASE = os.getenv("LABOR_UNION_TEST_MYSQL_DATABASE")
pytestmark = pytest.mark.skipif(
    not DATABASE or os.getenv("DB_DATABASE") != DATABASE,
    reason="requires an explicitly configured disposable lu_test_* MySQL database",
)


def test_auto_completion_enforces_time_and_version_then_replays_the_receipt():
    case_no = f"OAC-{uuid4().hex[:16]}"
    _seed_in_service_completion_roots(case_no)
    service, connection = _service()
    try:
        before = _snapshot(connection, case_no)
        _assert_early_completion_has_no_writes(service, case_no)
        assert _snapshot(connection, case_no) == before

        request = _request(case_no, 0, "complete", "2026-08-04T17:00:00+08:00")
        receipt = service.apply(request)
        assert service.apply(request) == receipt
        _assert_completed(connection, case_no)

        after = _snapshot(connection, case_no)
        _assert_stale_version_has_no_writes(service, case_no)
        assert _snapshot(connection, case_no) == after
    finally:
        connection.close()


def test_sync_completion_date_persists_the_scheduler_job_and_worker_completes_it() -> None:
    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.order_auto_completion_job_repository import MySqlDueOrderAutoCompletionRepository
    from subsystems.jobs.command_application import DurableJobCommandApplication
    from subsystems.jobs.durable_job_worker import DurableJobWorker
    from subsystems.orders.auto_completion_job_dispatch import build_auto_completion_job_command

    case_no = f"OAC-{uuid4().hex[:16]}"
    _seed_in_service_completion_roots(case_no, actual_end_date=date(2026, 8, 5))
    service, connection = _service()
    try:
        request = _sync_request(service, case_no)
        receipt = service.sync_completion_date(request)
        assert receipt.changed is True
        assert receipt.order_version == 1
        assert receipt.actual_end_date == "2026-08-04"
        retry = service.sync_completion_date(request)
        assert retry.changed is False
        assert retry.order_version == receipt.order_version
    finally:
        connection.close()

    worker_connection = get_connection()
    try:
        with worker_connection.cursor() as cursor:
            cursor.execute(
                "SELECT status, lifecycle_version, actual_end_date FROM orders WHERE case_no=%s", (case_no,),
            )
            assert cursor.fetchone() == {
                "status": "服務中", "lifecycle_version": 1, "actual_end_date": date(2026, 8, 4),
            }
        assert _snapshot(worker_connection, case_no) == (0, 0, 0, 0)

        due_at = "2026-08-04T17:00:00+08:00"
        reader = MySqlDueOrderAutoCompletionRepository(worker_connection)
        due = _discovered_case(reader, case_no, due_at)
        assert due is not None
        scheduler_command = build_auto_completion_job_command(due)
        repository = BackgroundJobRepository(worker_connection)
        stored = repository.read_canonical_command_by_identity(scheduler_command.command_identity)
        assert stored is not None
        assert stored.command_type == "orders_auto_completion_apply"
        assert stored.payload["case_no"] == case_no
        assert stored.payload["expected_order_version"] == 1
        assert stored.payload["evaluation_at"] == due_at
        enqueuer = DurableJobCommandApplication(repository, worker_connection)
        replay = enqueuer.enqueue(scheduler_command)
        assert replay.replayed and replay.job_id == stored.job_id

        worker = DurableJobWorker(repository, worker_connection, default_job_handlers(), "sync-completion-date")
        assert worker.recover_and_run_once() is True
        job = repository.get_job(stored.job_id)
        assert job is not None and job.status == "succeeded"
        _assert_completed(worker_connection, case_no, expected_order_version=2)
    finally:
        worker_connection.close()


def test_sync_completion_date_rolls_back_date_and_job_when_enqueue_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.mysql_adapter import get_connection

    case_no = f"OAC-{uuid4().hex[:16]}"
    unsynced_end_date = date(2026, 8, 5)
    _seed_in_service_completion_roots(case_no, actual_end_date=unsynced_end_date)
    enqueue = BackgroundJobRepository.enqueue_canonical_command
    command_identities: list[str] = []

    def enqueue_then_fail(repository: BackgroundJobRepository, command: DurableJobCommand) -> str:
        enqueue(repository, command)
        command_identities.append(command.command_identity)
        raise RuntimeError("injected queue failure after insert")

    monkeypatch.setattr(BackgroundJobRepository, "enqueue_canonical_command", enqueue_then_fail)
    service, connection = _service()
    try:
        request = _sync_request(service, case_no)
        with pytest.raises(RuntimeError, match="injected queue failure after insert"):
            service.sync_completion_date(request)
    finally:
        connection.close()

    observation = get_connection()
    try:
        with observation.cursor() as cursor:
            cursor.execute("SELECT lifecycle_version, actual_end_date FROM orders WHERE case_no=%s", (case_no,))
            assert cursor.fetchone() == {"lifecycle_version": 0, "actual_end_date": unsynced_end_date}
        identity, = command_identities
        assert BackgroundJobRepository(observation).read_canonical_command_by_identity(identity) is None
    finally:
        observation.close()


@pytest.mark.parametrize(("floor_fee", "expected_ntd", "projected_due_date"), [
    (0, 2400, None), (300, 2700, None), (0, 2400, date(2026, 8, 15)),
])
def test_auto_completion_worker_creates_one_formal_payable_without_bank_rematch(
    floor_fee, expected_ntd, projected_due_date,
):
    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.order_auto_completion_job_repository import MySqlDueOrderAutoCompletionRepository
    from subsystems.jobs.command_application import DurableJobCommandApplication
    from subsystems.jobs.durable_job_worker import DurableJobWorker
    from subsystems.orders.auto_completion_job_dispatch import build_auto_completion_job_command

    case_no = f"OAC-{uuid4().hex[:16]}"
    _seed_in_service_completion_roots(case_no, staff_due_date=projected_due_date, floor_fee=floor_fee)
    connection = get_connection()
    try:
        before, _ = query_case_staff_accounting(connection, case_no)
        assert before == ()
        with connection.cursor() as cursor:
            cursor.execute("SELECT id,staff_id FROM case_staff_assignments WHERE case_no=%s", (case_no,))
            selected = cursor.fetchone()
            expected_assignment = selected["id"]
            expected_staff = selected["staff_id"]
        due = _discovered_case(
            MySqlDueOrderAutoCompletionRepository(connection), case_no, "2026-08-04T17:00:00+08:00",
        )
        assert due is not None
        repository = BackgroundJobRepository(connection)
        enqueuer = DurableJobCommandApplication(repository, connection)
        command = build_auto_completion_job_command(due)
        assert not enqueuer.enqueue(command).replayed
        worker = DurableJobWorker(repository, connection, default_job_handlers(), "synthetic-payroll-completion")
        assert worker.recover_and_run_once() is True
        replay = enqueuer.enqueue(build_auto_completion_job_command(due))
        assert replay.replayed and replay.job_id == command.job_id
    finally:
        connection.close()

    observation = get_connection()
    try:
        _assert_completed(observation, case_no)
        items, transactions = query_case_staff_accounting(observation, case_no)
        payable, = (item for item in items if item.direction == "payable" and item.summary_included)
        assert payable.expected_ntd == expected_ntd
        assert payable.actual_ntd == 0
        assert payable.remaining_ntd == expected_ntd
        assert not transactions
        with observation.cursor() as cursor:
            cursor.execute("SELECT status FROM background_jobs WHERE job_id=%s", (command.job_id,))
            assert cursor.fetchone() == {"status": "succeeded"}
            if projected_due_date is not None:
                cursor.execute(
                    "SELECT o.staff_payment_due_date, p.due_date FROM orders o "
                    "JOIN staff_obligations p ON p.case_no=o.case_no "
                    "WHERE o.case_no=%s AND p.obligation_kind='service_pay' AND p.status='open'", (case_no,),
                )
                assert cursor.fetchone() == {
                    "staff_payment_due_date": date(2026, 9, 15), "due_date": date(2026, 9, 15),
                }
            cursor.execute(
                "SELECT assignment_id,staff_id FROM staff_obligations "
                "WHERE case_no=%s AND obligation_kind='service_pay' "
                "AND direction='payable_to_staff' AND status<>'cancelled'",
                (case_no,),
            )
            assert list(cursor.fetchall()) == [
                {"assignment_id": expected_assignment, "staff_id": expected_staff},
            ]
    finally:
        observation.close()


@pytest.mark.parametrize("scenario", [
    "first", "missing-date", "client-portion", "prefilled-portion", "dated", "paid", "manual", "root", "missing-rate", "unknown-funding",
    "shortened",
])
def test_completion_after_client_receipt_only_fills_payroll_gaps(scenario):
    from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import IdempotencyKey
    from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow

    case_no = f"115{int(uuid4().hex[:10], 16) % 1_000_000:06d}"
    original_date = (
        date(2026, 8, 15) if scenario in {"prefilled-portion", "paid"}
        else date(2026, 9, 15) if scenario == "dated" else None
    )
    _seed_in_service_completion_roots(case_no, staff_due_date=original_date)
    service, connection = _service()
    request = _request(case_no, 0, "complete-after-receipt", "2026-08-04T17:00:00+08:00")
    deposit = f"{case_no}:deposit"
    try:
        with connection.cursor() as cursor:
            if scenario not in {"missing-date", "client-portion", "manual"}:
                identity = "一般市民" if scenario == "unknown-funding" else "非市民"
                cursor.execute("UPDATE clients SET identity_status=%s WHERE case_no=%s", (identity, case_no))
            if scenario == "shortened":
                # Establish a two-day payable first through the formal payroll writer.
                cursor.execute(
                    "UPDATE orders SET service_days=2,end_date='2026-08-05' WHERE case_no=%s", (case_no,),
                )
                cursor.execute(
                    "UPDATE case_staff_assignments SET assigned_start_date='2026-08-03' WHERE case_no=%s", (case_no,),
                )
                cursor.execute(
                    "INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,is_work_day,"
                    "is_double_pay,effective_marker) SELECT case_no,staff_id,assignment_id,generation_id,"
                    "'2026-08-03',1,0,1 FROM staff_schedule WHERE case_no=%s AND work_date='2026-08-04'",
                    (case_no,),
                )
            cursor.execute(
                "INSERT INTO client_obligation_events"
                "(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,"
                "after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason) "
                "VALUES(%s,%s,'deposit','receivable_from_client','established',0,600,'2026-08-01',%s,0,%s,"
                "'synthetic','original deposit fixture')", (deposit, case_no, deposit, deposit),
            )
            cursor.execute(
                "INSERT INTO client_obligations"
                "(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,status,"
                "current_event_id,projection_version) "
                "VALUES(%s,%s,'deposit','receivable_from_client',600,'2026-08-01','open',%s,0)",
                (deposit, case_no, cursor.lastrowid),
            )
        if scenario in {"missing-date", "client-portion", "prefilled-portion", "dated", "paid", "manual", "shortened"}:
            payroll = PayrollRebuildWorkflow(
                MySqlPayrollRebuildRepository(connection), lambda: MySqlUnitOfWork(connection),
            )
            payroll.synchronize_in_unit_of_work(
                case_no, actor=request.actor, key=IdempotencyKey(f"payroll-before:{case_no}"),
                correlation_id=request.correlation_id,
            )
        with connection.cursor() as cursor:
            if scenario == "shortened":
                # Reproduce a persisted legacy shortening with stale unpaid payroll.
                cursor.execute(
                    "SELECT amount_due_ntd FROM staff_obligations WHERE case_no=%s", (case_no,),
                )
                assert cursor.fetchone()["amount_due_ntd"] == 4800
                cursor.execute("DELETE FROM staff_schedule WHERE case_no=%s AND work_date='2026-08-03'", (case_no,))
                cursor.execute(
                    "UPDATE case_staff_assignments SET assigned_start_date='2026-08-04' WHERE case_no=%s", (case_no,),
                )
                cursor.execute("UPDATE orders SET service_days=1 WHERE case_no=%s", (case_no,))
            if scenario in {"missing-date", "client-portion", "manual"}:
                # Reproduce a persisted legacy gap: today's rebuild already projects these dates.
                cursor.execute("UPDATE orders SET staff_payment_due_date=NULL WHERE case_no=%s", (case_no,))
                cursor.execute(
                    "UPDATE staff_obligations SET due_date=NULL WHERE case_no=%s AND obligation_kind='service_pay'",
                    (case_no,),
                )
            cursor.execute("SELECT obligation_identity,due_date FROM staff_obligations WHERE case_no=%s", (case_no,))
            old = cursor.fetchone()
            if scenario in {"missing-date", "client-portion", "manual"}:
                assert old is not None and old["due_date"] is None
                cursor.execute("UPDATE clients SET identity_status='非市民' WHERE case_no=%s", (case_no,))
            if scenario in {"client-portion", "prefilled-portion"}:
                assert old is not None and old["due_date"] == original_date
                cursor.execute(
                    "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
                    "VALUES(%s,'client',2400,%s)", (old["obligation_identity"], original_date),
                )
        connection.commit()
        supplement = CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection))
        supplement.execute(
            case_no=case_no, bank="sinopac", direction="client_receipt", target_item=deposit,
            amount_ntd=600, transaction_date="2026-08-01", reason=None, settlement_mode="exact",
            idempotency_key=f"deposit-before:{case_no}", actor="synthetic",
        )
        if scenario == "paid":
            assert old is not None
            supplement.execute(
                case_no=case_no, bank="sinopac", direction="staff_salary", target_item=old["obligation_identity"],
                amount_ntd=2400, transaction_date="2026-08-02", reason=None,
                idempotency_key=f"paid-before:{case_no}", actor="synthetic",
            )
        connection.commit()
        with connection.cursor() as cursor:
            if scenario == "manual":
                assert old is not None
                cursor.execute(
                    "INSERT INTO payroll_amount_controls "
                    "(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
                    "VALUES(%s,%s,'manual',2400,2400)", (old["obligation_identity"], case_no),
                )
            elif scenario == "root":
                cursor.execute(
                    "INSERT INTO finance_case_accounting_markers "
                    "(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
                    "VALUES(%s,'原始結案','synthetic','{}','{}',%s)", (case_no, f"closed:{case_no}"),
                )
            elif scenario == "missing-rate":
                cursor.execute(
                    "DELETE FROM assignment_payroll_rate_snapshots WHERE assignment_id IN "
                    "(SELECT id FROM case_staff_assignments WHERE case_no=%s)", (case_no,),
                )
            cursor.execute("SELECT * FROM client_ledger_entries WHERE case_no=%s ORDER BY id", (case_no,))
            ledger = cursor.fetchall()
            assert len(ledger) == 1
            cursor.execute(
                "SELECT DISTINCT e.id,e.event_type FROM staff_payout_events e "
                "JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
                "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
                "WHERE o.case_no=%s ORDER BY e.id", (case_no,),
            )
            payout_events = cursor.fetchall()
            assert bool(payout_events) == (scenario == "paid")
            if scenario == "shortened":
                cursor.execute("SELECT amount_due_ntd FROM staff_obligations WHERE case_no=%s", (case_no,))
                assert cursor.fetchone()["amount_due_ntd"] == 4800
            cursor.execute("SELECT status,payout_history_exists FROM staff_obligations WHERE case_no=%s", (case_no,))
            original_state = cursor.fetchone()
        connection.commit()
        connection.rollback()
        if scenario == "first":
            from concurrent.futures import ThreadPoolExecutor
            from threading import Barrier
            from subsystems.payroll.historical_baseline_obligation_sync import synchronize_missing_completed_payroll

            start = Barrier(2, timeout=10)

            def competing_backfill():
                competing = get_connection()
                try:
                    start.wait()
                    result = None
                    with MySqlUnitOfWork(competing) as uow:
                        result = synchronize_missing_completed_payroll(
                            competing, case_no, actor=request.actor,
                            key=IdempotencyKey(f"competing-gap:{case_no}"), correlation_id=request.correlation_id,
                        )
                        uow.commit()
                    assert result is not None
                    return result
                finally:
                    competing.close()

            with ThreadPoolExecutor(max_workers=1) as executor:
                job = executor.submit(competing_backfill)
                start.wait()
                receipt = service.apply(request)
                # The backfill either sees the active case or the committed payable.
                assert job.result(timeout=15).action in {"skipped", "unchanged"}
        else:
            receipt = service.apply(request)
        assert service.apply(request) == receipt
    finally:
        connection.close()

    with get_connection() as observation, observation.cursor() as cursor:
        _assert_completed(observation, case_no)
        cursor.execute(
            "SELECT obligation_identity,amount_due_ntd,due_date,status,payout_history_exists FROM staff_obligations "
            "WHERE case_no=%s AND obligation_kind='service_pay'", (case_no,),
        )
        payables = cursor.fetchall()
        # Ordinary completion fills blanks; verified early shortening also
        # corrects an unpaid principal to the final service facts.
        expected_due = (
            None if scenario in {"manual", "root", "missing-rate"}
            else original_date if scenario in {"paid", "prefilled-portion"} else date(2026, 9, 15)
        )
        if scenario in {"root", "missing-rate"}:
            assert not payables
        else:
            payable, = payables
            assert payable["amount_due_ntd"] == 2400
            assert payable["due_date"] == expected_due
            if old is not None:
                assert payable["obligation_identity"] == old["obligation_identity"]
                assert original_state is not None
                assert {name: payable[name] for name in original_state} == original_state
            else:
                assert payable["status"] == "open" and not payable["payout_history_exists"]
        cursor.execute(
            "SELECT DISTINCT e.id,e.event_type FROM staff_payout_events e "
            "JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
            "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
            "WHERE o.case_no=%s ORDER BY e.id", (case_no,),
        )
        assert cursor.fetchall() == payout_events
        cursor.execute("SELECT staff_payment_due_date FROM orders WHERE case_no=%s", (case_no,))
        order = cursor.fetchone()
        assert order is not None and order["staff_payment_due_date"] == expected_due
        cursor.execute("SELECT * FROM client_ledger_entries WHERE case_no=%s ORDER BY id", (case_no,))
        assert cursor.fetchall() == ledger
        cursor.execute(
            "SELECT i.funding_kind,i.amount_ntd,i.due_date FROM staff_obligation_installments i "
            "JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s", (case_no,),
        )
        portions = cursor.fetchall()
        if scenario in {"client-portion", "prefilled-portion"}:
            assert list(portions) == [{"funding_kind": "client", "amount_ntd": 2400, "due_date": expected_due}]
        else:
            assert not any(row["funding_kind"] == "subsidy" for row in portions)


@pytest.mark.parametrize("intervened", [False, True], ids=["untouched", "client-receipt"])
def test_auto_completion_establishes_confirmed_split_installments(intervened: bool) -> None:
    import json

    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
    from infrastructure.mysql.order_auto_completion_repository import _is_accounting_intervened
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import IdempotencyKey
    from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow

    case_no = f"115{int(uuid4().hex[:10], 16) % 1_000_000:06d}"
    _seed_in_service_completion_roots(case_no)
    service, connection = _service()
    request = _request(case_no, 0, "split", "2026-08-04T17:00:00+08:00")
    pricing = {
        'identity_name': '一般市民', 'rule': 'citizen', 'subsidy_hours': 2,
        'client': {'covered': 300, 'excess': 300},
        'payroll': {'covered': 300, 'excess': 300},
    }
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE clients SET identity_status='一般市民' WHERE case_no=%s", (case_no,),
            )
            cursor.execute(
                "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                "VALUES(%s,1,%s,'synthetic','subsidy pricing fixture',UTC_TIMESTAMP(6))",
                (case_no, json.dumps(pricing)),
            )
            cursor.execute(
                "UPDATE orders SET pricing_revision=1,pricing_override_event_id=%s WHERE case_no=%s",
                (cursor.lastrowid, case_no),
            )
            cursor.execute(
                "INSERT INTO government_subsidy_amount_controls"
                "(case_no,period_year,amount_mode,computed_ntd,effective_ntd) VALUES(%s,2026,'manual',600,600)",
                (case_no,),
            )
            for stage in ('deposit', 'first', 'second'):
                identity = f'{case_no}:{stage}'
                cursor.execute(
                    "INSERT INTO client_obligation_events"
                    "(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,"
                    "after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason) "
                    "VALUES(%s,%s,%s,'receivable_from_client','established',0,600,'2026-08-01',%s,0,%s,"
                    "'synthetic','original customer receivable fixture')",
                    (identity, case_no, stage, identity, identity),
                )
                cursor.execute(
                    "INSERT INTO client_obligations"
                    "(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,status,"
                    "current_event_id,projection_version) "
                    "VALUES(%s,%s,%s,'receivable_from_client',600,'2026-08-01','open',%s,0)",
                    (identity, case_no, stage, cursor.lastrowid),
                )
        connection.commit()
        if intervened:
            payroll = PayrollRebuildWorkflow(
                MySqlPayrollRebuildRepository(connection), lambda: MySqlUnitOfWork(connection),
            )
            payroll.synchronize_in_unit_of_work(
                case_no, actor=request.actor, key=IdempotencyKey(f'payroll-before:{case_no}'),
                correlation_id=request.correlation_id,
            )
            connection.commit()
            CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection)).execute(
                case_no=case_no, bank='sinopac', direction='client_receipt', target_item=f'{case_no}:deposit',
                amount_ntd=600, transaction_date='2026-08-01', reason=None,
                idempotency_key=f'deposit-before:{case_no}', actor='synthetic', settlement_mode='exact',
            )
            connection.commit()

        workspace = build_accounting_workspace(connection)
        preview = workspace.preview_subsidy_plan(case_no, 'split', 0)
        assert preview.confirmation_only and not preview.payables
        workspace.save_subsidy_plan(
            case_no, 'split', 0, f'split-before:{case_no}', 'synthetic', preview.fingerprint.value,
        )
        with connection.cursor() as cursor:
            assert _is_accounting_intervened(cursor, case_no) is intervened
            cursor.execute(
                "SELECT EXISTS(SELECT 1 FROM staff_obligation_installments i JOIN staff_obligations o "
                "ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s "
                "AND i.funding_kind='subsidy' AND i.amount_ntd>0) AS paid_by_subsidy", (case_no,),
            )
            split_installments = cursor.fetchone()
            assert split_installments is not None and not split_installments['paid_by_subsidy']
        connection.rollback()

        receipt = service.apply(request)
        assert service.apply(request) == receipt
        _assert_completed(connection, case_no)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT i.funding_kind, i.amount_ntd FROM staff_obligation_installments i "
                "JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity "
                "WHERE o.case_no=%s ORDER BY i.funding_kind", (case_no,),
            )
            assert list(cursor.fetchall()) == [
                {'funding_kind': 'client', 'amount_ntd': 1800},
                {'funding_kind': 'subsidy', 'amount_ntd': 600},
            ]
        assert workspace.subsidy_plan_history(case_no).version == 1
    finally:
        connection.close()


def test_competing_payroll_backfills_create_one_payable_without_replaying_completion():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.payroll.historical_baseline_obligation_sync import synchronize_missing_completed_payroll

    case_no = f"OAC-{uuid4().hex[:16]}"
    _seed_in_service_completion_roots(case_no, staff_due_date=None, floor_fee=300)
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET status='訂單完成',lifecycle_version=1 WHERE case_no=%s",
                (case_no,),
            )
            cursor.execute("SELECT id,staff_id FROM case_staff_assignments WHERE case_no=%s", (case_no,))
            assignment = cursor.fetchone()
        connection.commit()
        assert query_case_staff_accounting(connection, case_no) == ((), ())
        before = _snapshot(connection, case_no)
    finally:
        connection.close()

    contenders = Barrier(2, timeout=10)

    def backfill(source: str, *, exact_owner: bool):
        contender = get_connection()
        try:
            contenders.wait()
            with MySqlUnitOfWork(contender) as uow:
                result = synchronize_missing_completed_payroll(
                    contender, case_no,
                    actor=ActorContext(source),
                    key=IdempotencyKey(f"{source}:{case_no}"),
                    correlation_id=CorrelationId(f"{source}:{case_no}"),
                    assignment_id=int(assignment["id"]) if exact_owner else None,
                    staff_id=int(assignment["staff_id"]) if exact_owner else None,
                )
                uow.commit()
            return result
        finally:
            contender.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        background = executor.submit(backfill, "test:background", exact_owner=False)
        rematch = executor.submit(backfill, "test:rematch", exact_owner=True)
        results = (background.result(timeout=30), rematch.result(timeout=30))
    assert sorted(result.action for result in results) == ["created", "unchanged"]
    assert [result.created_assignment_ids for result in results if result.action == "created"] == [
        (int(assignment["id"]),),
    ]

    observation = get_connection()
    try:
        assert _snapshot(observation, case_no) == before
        items, transactions = query_case_staff_accounting(observation, case_no)
        payable, = (item for item in items if item.direction == "payable" and item.summary_included)
        assert (payable.expected_ntd, payable.actual_ntd, payable.remaining_ntd) == (2700, 0, 2700)
        assert not transactions
        with observation.cursor() as cursor:
            cursor.execute("SELECT status,lifecycle_version,staff_payment_due_date FROM orders WHERE case_no=%s", (case_no,))
            assert cursor.fetchone() == {"status": "訂單完成", "lifecycle_version": 1, "staff_payment_due_date": None}
            cursor.execute(
                "SELECT assignment_id,staff_id FROM staff_obligations "
                "WHERE case_no=%s AND obligation_kind='service_pay' AND direction='payable_to_staff'",
                (case_no,),
            )
            assert list(cursor.fetchall()) == [
                {"assignment_id": assignment["id"], "staff_id": assignment["staff_id"]},
            ]
    finally:
        observation.close()


@pytest.mark.parametrize(("source_to_remove", "reason"), [
    ("payroll_account", "payroll_case_account_missing"),
    ("rate_snapshot", "payroll_rate_policy_not_found"),
])
def test_auto_completion_rolls_back_with_specific_payroll_reason(source_to_remove, reason):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.order_auto_completion_job_repository import (
        MySqlAutoCompletionPayrollRecovery,
        MySqlDueOrderAutoCompletionRepository,
    )
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from subsystems.jobs.command_application import DurableJobCommandApplication
    from subsystems.jobs.durable_job_worker import DurableJobWorker
    from subsystems.orders.auto_completion_job_dispatch import AutoCompletionJobDispatcher, build_auto_completion_job_command
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow

    case_no = f"OAC-{uuid4().hex[:16]}"
    _seed_in_service_completion_roots(case_no, staff_due_date=None)
    evaluation = "2026-08-04T17:00:00+08:00"

    class CaseDueOrders:
        def __init__(self, connection):
            self.repository = MySqlDueOrderAutoCompletionRepository(connection)

        def find_due_orders(self, evaluation_at, after_case_no, limit):
            if after_case_no is not None:
                return ()
            due = _discovered_case(self.repository, case_no, evaluation_at.isoformat())
            return (due,) if due is not None else ()

    def dispatch(connection):
        repository = BackgroundJobRepository(connection)
        return AutoCompletionJobDispatcher(
            CaseDueOrders(connection),
            DurableJobCommandApplication(repository, connection),
            MySqlAutoCompletionPayrollRecovery(
                repository, PayrollRebuildWorkflow(MySqlPayrollRebuildRepository(connection), None),
            ),
        ).dispatch_due_orders(datetime.fromisoformat(evaluation))

    with get_connection() as connection:
        with connection.cursor() as cursor:
            if source_to_remove == "payroll_account":
                cursor.execute("DELETE FROM payroll_case_accounts WHERE case_no=%s", (case_no,))
            else:
                cursor.execute(
                    "DELETE rate FROM assignment_payroll_rate_snapshots rate "
                    "JOIN case_staff_assignments assignment ON assignment.id=rate.assignment_id "
                    "WHERE assignment.case_no=%s", (case_no,),
                )
            assert cursor.rowcount == 1
        connection.commit()
        before = _snapshot(connection, case_no)
        due = _discovered_case(MySqlDueOrderAutoCompletionRepository(connection), case_no, evaluation)
        assert due is not None
        command = build_auto_completion_job_command(due)
        repository = BackgroundJobRepository(connection)
        assert dispatch(connection).enqueued_count == 1
        command_row = repository.get_job_by_identity_value(command.command_identity)
        assert command_row is not None and command_row.status == "queued"
        assert dispatch(connection).duplicate_count == 1
        assert DurableJobWorker(repository, connection, default_job_handlers(), "test-completion").recover_and_run_once()

    with get_connection() as observation, observation.cursor() as cursor:
        cursor.execute("SELECT status FROM orders WHERE case_no=%s", (case_no,))
        assert cursor.fetchone()["status"] == "服務中"
        cursor.execute(
            "SELECT COUNT(*) AS count FROM staff_obligations WHERE case_no=%s AND obligation_kind='service_pay'",
            (case_no,),
        )
        assert int(cursor.fetchone()["count"]) == 0
        assert _snapshot(observation, case_no) == before
        job = BackgroundJobRepository(observation).get_job(command_row.job_id)
        assert job is not None and job.status == "failed" and job.error_payload is not None
        assert job.error_payload["error"]["code"] == reason
        assert job.error_payload["error"]["domain_blockers"] == [reason]
        assert dispatch(observation).duplicate_count == 1

        if source_to_remove == "payroll_account":
            cursor.execute("INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES (%s,0)", (case_no,))
        else:
            cursor.execute(
                "INSERT INTO assignment_payroll_rate_snapshots("
                "assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) "
                "SELECT id,%s,'citizen',300,'fixture' FROM case_staff_assignments WHERE case_no=%s",
                (f"auto-completion:{case_no}", case_no),
            )
        assert cursor.rowcount == 1
        observation.commit()

    contenders = Barrier(2, timeout=10)

    def dispatch_recovery():
        with get_connection() as connection:
            contenders.wait()
            return dispatch(connection)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_scan = executor.submit(dispatch_recovery)
        second_scan = executor.submit(dispatch_recovery)
        scans = (first_scan.result(timeout=30), second_scan.result(timeout=30))
    assert sorted((scan.enqueued_count, scan.duplicate_count) for scan in scans) == [(0, 1), (1, 0)]

    with get_connection() as recovery:
        assert dispatch(recovery).duplicate_count == 1
        repository = BackgroundJobRepository(recovery)
        with recovery.cursor() as cursor:
            cursor.execute(
                "SELECT job_id FROM background_jobs WHERE command_identity LIKE %s AND status='queued'",
                (f"{command.command_identity}%",),
            )
            successor, = cursor.fetchall()
        worker = DurableJobWorker(repository, recovery, default_job_handlers(), "test-completion-recovery")
        assert worker.recover_and_run_once()
        assert dispatch(recovery).scanned_count == 0

    with get_connection() as observation, observation.cursor() as cursor:
        _assert_completed(observation, case_no)
        original = BackgroundJobRepository(observation).get_job(command_row.job_id)
        assert original == job
        cursor.execute(
            "SELECT job_id,status FROM background_jobs WHERE command_identity LIKE %s",
            (f"{command.command_identity}%",),
        )
        assert {row["job_id"]: row["status"] for row in cursor.fetchall()} == {
            command_row.job_id: "failed",
            successor["job_id"]: "succeeded",
        }
        cursor.execute(
            "SELECT obligation.assignment_id,obligation.staff_id,obligation.amount_due_ntd "
            "FROM staff_obligations obligation JOIN case_staff_assignments assignment "
            "ON assignment.id=obligation.assignment_id AND assignment.staff_id=obligation.staff_id "
            "WHERE obligation.case_no=%s AND obligation.obligation_kind='service_pay' "
            "AND obligation.direction='payable_to_staff'",
            (case_no,),
        )
        payable, = cursor.fetchall()
        assert payable["amount_due_ntd"] == 2400


def test_completed_payroll_retry_reports_original_creation_after_queue_failure(monkeypatch):
    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting
    from infrastructure.mysql.mysql_adapter import get_connection
    from subsystems.jobs.command_application import DurableJobCommandApplication
    from subsystems.jobs.durable_job_worker import DurableJobWorker
    from subsystems.payroll.completed_backfill_jobs import build_completed_backfill_command

    case_no = f"OAC-{uuid4().hex[:16]}"
    _seed_in_service_completion_roots(case_no, staff_due_date=None)
    command = build_completed_backfill_command(uuid4(), case_no)

    def fail_terminal_update(lease, outcome):
        assert lease.job_id == command.job_id
        assert outcome.result_reference.endswith(":created")
        raise RuntimeError("synthetic queue write failure")

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET status='訂單完成',lifecycle_version=1 WHERE case_no=%s", (case_no,),
            )
        connection.commit()
        repository = BackgroundJobRepository(connection)
        DurableJobCommandApplication(repository, connection).enqueue(command)
        monkeypatch.setattr(repository, "complete_canonical_claim", fail_terminal_update)
        worker = DurableJobWorker(repository, connection, default_job_handlers(), "first", retry_delay_seconds=0)
        with pytest.raises(RuntimeError, match="synthetic queue write failure"):
            worker.recover_and_run_once()

    with get_connection() as retry, retry.cursor() as cursor:
        repository = BackgroundJobRepository(retry)
        job = repository.get_job(command.job_id)
        payables, transactions = query_case_staff_accounting(retry, case_no)
        assert job is not None and job.status == "running" and job.result_reference is None
        assert len(payables) == 1 and not transactions
        cursor.execute(
            "UPDATE background_jobs SET lease_expires_at=DATE_SUB(CURRENT_TIMESTAMP(6), INTERVAL 1 SECOND) "
            "WHERE job_id=%s AND status='running'", (command.job_id,),
        )
        assert cursor.rowcount == 1
        retry.commit()
        worker = DurableJobWorker(repository, retry, default_job_handlers(), "retry", retry_delay_seconds=0)
        assert worker.recover_and_run_once()
        new_sweep = build_completed_backfill_command(uuid4(), case_no)
        DurableJobCommandApplication(repository, retry).enqueue(new_sweep)
        assert worker.recover_and_run_once()

    with get_connection() as observation:
        repository = BackgroundJobRepository(observation)
        for job_id, action in ((command.job_id, "created"), (new_sweep.job_id, "unchanged")):
            completed = repository.get_job(job_id)
            assert completed is not None and completed.status == "succeeded"
            assert completed.result_reference is not None and completed.result_reference.endswith(f":{action}")
        assert query_case_staff_accounting(observation, case_no) == (payables, transactions)


def test_completed_payroll_retry_reads_legacy_receipt_and_its_creation_events():
    from api.dependencies.durable_job_handlers import completed_payroll_backfill_handler
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.payroll.completed_backfill_jobs import build_completed_backfill_command
    from subsystems.payroll.historical_baseline_obligation_sync import synchronize_missing_completed_payroll

    case_no = f"OAC-{uuid4().hex[:16]}"
    _seed_in_service_completion_roots(case_no, staff_due_date=None)
    command = build_completed_backfill_command(uuid4(), case_no)
    key = IdempotencyKey(command.payload["idempotency_key"])
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET status='訂單完成',lifecycle_version=1 WHERE case_no=%s", (case_no,),
            )
        connection.commit()
        with MySqlUnitOfWork(connection) as unit:
            created = synchronize_missing_completed_payroll(
                connection, case_no, actor=ActorContext(command.payload["actor"]), key=key,
                correlation_id=CorrelationId(command.payload["correlation_id"]),
            )
            unit.commit()
        legacy = MySqlPayrollRebuildRepository(connection).find_receipt(key)
        assert created.action == "created"
        assert legacy is not None and legacy.receipt.backfill_result is None

    replay, reference = completed_payroll_backfill_handler(command.payload)
    assert replay["action"] == "created" and reference.endswith(":created")
    assert replay["created_assignment_ids"] == created.created_assignment_ids


@pytest.mark.parametrize("operation", ["merge", "split"])
def test_adjusted_hours_are_discovered_and_completed_only_at_day_end(operation):
    from infrastructure.mysql.order_auto_completion_job_repository import MySqlDueOrderAutoCompletionRepository
    from subsystems.orders.auto_completion_workflow import AutoCompletionWorkflowError

    case_no = f"OAC-{uuid4().hex[:16]}"
    _seed_in_service_completion_roots(case_no)
    service, connection = _service()
    last_day = "2026-08-04" if operation == "merge" else "2026-08-05"
    try:
        _adjust_service_dates(connection, case_no, operation)

        early_at = f"{last_day}T23:59:59.999998+08:00"
        due_at = f"{last_day}T23:59:59.999999+08:00"
        reader = MySqlDueOrderAutoCompletionRepository(connection)
        assert _discovered_case(reader, case_no, early_at) is None
        before = _snapshot(connection, case_no)
        with pytest.raises(AutoCompletionWorkflowError) as error:
            service.apply(_request(case_no, 1, "early-adjusted", early_at))
        assert error.value.error.code == "auto_completion_time_not_reached"
        assert _snapshot(connection, case_no) == before

        due = _discovered_case(reader, case_no, due_at)
        assert due is not None
        assert due.lifecycle_version == 1
        assert due.completion_instant == datetime.fromisoformat(due_at)
        request = _request(case_no, 1, "complete-adjusted", due_at)
        receipt = service.apply(request)
        assert receipt.completion_instant == datetime.fromisoformat(due_at)
        assert service.apply(request) == receipt
        _assert_completed(connection, case_no, expected_order_version=2)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT SUM(event.after_amount_ntd) AS salary FROM staff_obligations obligation "
                "JOIN staff_obligation_events event ON event.id=obligation.current_event_id "
                "WHERE obligation.case_no=%s AND obligation.obligation_kind='service_pay' "
                "AND obligation.status<>'cancelled'",
                (case_no,),
            )
            assert cursor.fetchone()["salary"] == 2400
        assert _discovered_case(reader, case_no, due_at) is None
    finally:
        connection.close()


def _adjust_service_dates(connection, case_no: str, operation: str) -> None:
    from domains.scheduling.service_date_adjustment import AdjustmentTarget
    from infrastructure.mysql.service_date_adjustment_repository import MySqlServiceDateAdjustmentRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.service_date_adjustment import ServiceDateAdjustmentIntent, ServiceDateAdjustmentWorkflow

    if operation == "merge":
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET service_days=2,service_hours_per_day=4,service_start_time='13:00:00',"
                "actual_end_date='2026-08-05' "
                "WHERE case_no=%s", (case_no,),
            )
            cursor.execute(
                "UPDATE case_staff_assignments SET assigned_end_date='2026-08-05' WHERE case_no=%s",
                (case_no,),
            )
            cursor.execute(
                "INSERT INTO staff_schedule "
                "(case_no,staff_id,assignment_id,generation_id,work_date,is_work_day,is_double_pay,effective_marker) "
                "SELECT case_no,staff_id,assignment_id,generation_id,'2026-08-05',1,0,1 "
                "FROM staff_schedule WHERE case_no=%s", (case_no,),
            )
        connection.commit()
    workflow = ServiceDateAdjustmentWorkflow(
        MySqlServiceDateAdjustmentRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    facts = workflow.query(case_no)
    staff_id = facts.days[0].staff_id
    assert staff_id is not None
    targets = (date(2026, 8, 4),) if operation == "merge" else (date(2026, 8, 4), date(2026, 8, 5))
    intent = ServiceDateAdjustmentIntent(
        tuple(day.service_date for day in facts.days),
        tuple(AdjustmentTarget(day, staff_id) for day in targets),
    )
    preview = workflow.preview(case_no, intent)
    workflow.apply(
        case_no, intent, versions=facts.versions, preview_fingerprint=preview.fingerprint,
        key=f"adjust-service-dates:{case_no}", actor="lu-test-order-auto-completion",
    )


def _discovered_case(reader, case_no: str, evaluation_at: str):
    after_case_no = None
    while page := reader.find_due_orders(datetime.fromisoformat(evaluation_at), after_case_no, 200):
        for due in page:
            if due.case_no == case_no:
                return due
        if page[-1].case_no > case_no:
            return None
        after_case_no = page[-1].case_no
    return None


def _service():
    from infrastructure.mysql.mysql_adapter import get_connection
    from infrastructure.mysql.order_auto_completion_repository import (
        MySqlOrderAutoCompletionRepository,
    )
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.orders.auto_completion_workflow import AutoCompleteOrderService

    connection = get_connection()
    return (
        AutoCompleteOrderService(
            MySqlOrderAutoCompletionRepository(connection),
            lambda: MySqlUnitOfWork(connection),
        ),
        connection,
    )


def _request(case_no: str, expected_version: int, suffix: str, evaluation_at: str):
    from shared_kernel.identities import (
        ActorContext,
        CorrelationId,
        ExpectedVersion,
        IdempotencyKey,
    )
    from subsystems.orders.auto_completion_workflow import AutoCompletionApplyRequest

    identity = f"order-auto-completion:{suffix}:{case_no}"
    return AutoCompletionApplyRequest(
        case_no,
        ExpectedVersion(expected_version),
        datetime.fromisoformat(evaluation_at),
        IdempotencyKey(identity),
        ActorContext("lu-test-order-auto-completion"),
        "service completion clock reached",
        CorrelationId(identity),
    )


def _sync_request(service: AutoCompleteOrderService, case_no: str) -> CompletionDateSyncRequest:
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion
    from subsystems.orders.auto_completion_workflow import AutoCompletionPreviewRequest, CompletionDateSyncRequest

    correlation_id = CorrelationId(f"sync-completion-date:{case_no}")
    status = service.query(AutoCompletionPreviewRequest(
        case_no, datetime.fromisoformat("2026-08-06T17:00:00+08:00"), correlation_id,
    ))
    assert status.completion_date_sync_available
    assert status.completion_date_sync_fingerprint is not None
    return CompletionDateSyncRequest(
        case_no, ExpectedVersion(status.expected_order_version),
        PreviewFingerprint(status.completion_date_sync_fingerprint), ActorContext("lu-test-order-auto-completion"),
        correlation_id,
    )


def _assert_early_completion_has_no_writes(service, case_no: str) -> None:
    from subsystems.orders.auto_completion_workflow import AutoCompletionWorkflowError

    with pytest.raises(AutoCompletionWorkflowError) as error:
        service.apply(_request(case_no, 0, "early", "2026-08-04T16:59:00+08:00"))
    assert error.value.error.code == "auto_completion_time_not_reached"


def _assert_stale_version_has_no_writes(service, case_no: str) -> None:
    from subsystems.orders.auto_completion_workflow import AutoCompletionWorkflowError

    with pytest.raises(AutoCompletionWorkflowError) as error:
        service.apply(_request(case_no, 0, "stale", "2026-08-04T17:00:00+08:00"))
    assert error.value.error.code == "order_version_conflict"


def _seed_in_service_completion_roots(
    case_no: str, *, staff_due_date: date | None = date(2026, 8, 15), floor_fee: int = 0,
    actual_end_date: date = date(2026, 8, 4),
) -> None:
    from infrastructure.mysql.mysql_adapter import get_connection

    policy_version = f"auto-completion:{case_no}"
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name) VALUES (%s,%s)", (case_no, "Synthetic Completion Client"))
            client_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff(name,status) VALUES (%s,'active')", (f"Synthetic Completion Staff {case_no}",))
            staff_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO orders("
                "case_no,client_id,status,lifecycle_version,start_date,service_days,"
                "service_hours_per_day,floor_fee,service_start_time,service_end_time,"
                "service_end_day_offset,actual_start_date,actual_end_date,staff_payment_due_date) "
                "VALUES (%s,%s,'服務中',0,'2026-08-01',1,8,%s,'09:00:00','17:00:00',"
                "0,'2026-08-01',%s,%s)",
                (case_no, client_id, floor_fee, actual_end_date, staff_due_date),
            )
            generation_id = _insert_scheduling_roots(cursor, case_no, staff_id)
            assignment_id = _insert_assignment_root(cursor, case_no, generation_id, staff_id)
            _insert_client_finance_roots(cursor, case_no, policy_version)
            _insert_payroll_roots(cursor, case_no, assignment_id, policy_version)
        connection.commit()
    finally:
        connection.close()


def _insert_scheduling_roots(cursor, case_no: str, staff_id: int) -> int:
    cursor.execute(
        "INSERT INTO scheduling_generations("
        "case_no,generation_number,resulting_aggregate_version,status,effective_marker,"
        "created_by,change_reason) VALUES (%s,1,1,'effective',1,'lu-test','fixture')",
        (case_no,),
    )
    generation_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO scheduling_aggregates("
        "case_no,aggregate_version,generation_counter,effective_generation_id) "
        "VALUES (%s,1,1,%s)",
        (case_no, generation_id),
    )
    return int(generation_id)


def _insert_assignment_root(cursor, case_no: str, generation_id: int, staff_id: int) -> int:
    cursor.execute(
        "INSERT INTO case_staff_assignments("
        "case_no,generation_id,candidate_key,staff_id,assignment_sequence,"
        "assigned_start_date,assigned_end_date,floor_fee_allocated,status) "
        "VALUES (%s,%s,%s,%s,1,'2026-08-04','2026-08-04',0,'planned')",
        (case_no, generation_id, f"{case_no}:g1:a1", staff_id),
    )
    assignment_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO staff_schedule("
        "case_no,staff_id,assignment_id,generation_id,work_date,is_work_day,"
        "is_double_pay,effective_marker) VALUES (%s,%s,%s,%s,'2026-08-04',1,0,1)",
        (case_no, staff_id, assignment_id, generation_id),
    )
    return int(assignment_id)


def _insert_client_finance_roots(cursor, case_no: str, policy_version: str) -> None:
    cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES (%s,0)", (case_no,))
    cursor.execute(
        "INSERT INTO client_payment_terms_events("
        "case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,second_payment_due_date,"
        "expected_account_version,source_event_identity,idempotency_key,actor,reason) "
        "VALUES (%s,%s,100,0,'2026-08-15','2026-08-20',NULL,0,%s,%s,'lu-test','fixture')",
        (case_no, policy_version, f"terms:{case_no}", f"terms:{case_no}"),
    )
    event_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_payment_terms("
        "case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,second_payment_due_date,current_event_id) "
        "VALUES (%s,%s,100,0,'2026-08-15','2026-08-20',NULL,%s)",
        (case_no, policy_version, event_id),
    )


def _insert_payroll_roots(cursor, case_no: str, assignment_id: int, policy_version: str) -> None:
    cursor.execute("INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES (%s,0)", (case_no,))
    cursor.execute(
        "INSERT INTO payroll_rate_policies(policy_version,policy_kind,hourly_rate_ntd,effective_from) "
        "VALUES (%s,'citizen',300,'2026-01-01')",
        (policy_version,),
    )
    cursor.execute(
        "INSERT INTO assignment_payroll_rate_snapshots("
        "assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) "
        "VALUES (%s,%s,'citizen',300,'fixture')",
        (assignment_id, policy_version),
    )


def _snapshot(connection, case_no: str) -> tuple[int, int, int, int]:
    with connection.cursor() as cursor:
        counts = []
        for table in (
            "application_command_claims",
            "order_auto_completion_apply_receipts",
            "order_lifecycle_state_events",
            "orders_domain_outbox",
        ):
            column = "aggregate_identity" if table == "application_command_claims" else "case_no"
            cursor.execute(f"SELECT COUNT(*) AS count FROM {table} WHERE {column}=%s", (case_no,))
            counts.append(int(cursor.fetchone()["count"]))
    return tuple(counts)


def _assert_completed(connection, case_no: str, *, expected_order_version: int = 1) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT status,lifecycle_version FROM orders WHERE case_no=%s", (case_no,))
        assert cursor.fetchone() == {"status": "訂單完成", "lifecycle_version": expected_order_version}
    assert _snapshot(connection, case_no) == (1, 1, 1, 1)
