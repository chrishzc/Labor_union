"""Real owner writes: corrected terms -> current bank candidates -> original-source receipt."""
from argparse import Namespace
from dataclasses import replace
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import runpy
from typing import Mapping, Protocol, TypedDict, cast
from uuid import uuid4

import pymysql
import pytest

_fixture = runpy.run_path(str(Path(__file__).with_name('test_order_terms_empty_service_time_disposable_mysql.py')))
# The shared Terms fixture accepts arbitrary IDs. This bank acceptance must use
# a canonical imported case number so the real virtual-account resolver can bind it.
_CASE_NO = '115000337'
_seed, _seed_effective_assignment = (_fixture[name] for name in ('_seed', '_seed_effective_assignment'))
from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from infrastructure.mysql.client_receipt_reconciliation_repository import MySqlClientReceiptReconciliationRepository
from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting
from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService
from api.dependencies.client_receipt_reconciliation import ClientReceiptReconciliationApplication
from subsystems.client_finance.reconciliation_workflow import (
    ClientReconciliationWorkflow, ClientReconciliationApplyRequest, ReconciliationSelection,
)
from subsystems.finance_import.query import FinanceImportQueryService
from subsystems.orders.terms_workflow import OrderTermsWorkflow, OrderTermsApplyRequest, TermsWorkflowError
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from scripts.check_runtime_database import ReadOnlyRuntimeConfig
from scripts.migrate_preserved_database_additive_schema import ROOT, local_additive_target_state
from shared_kernel.migration_release import load_migration_release_manifest

pytestmark = pytest.mark.skipif(os.getenv('ACCOUNTING_SYNC_MYSQL') != '1', reason='opt-in localhost acceptance')


class _ServiceReplacement(TypedDict):
    replacement_service_dates: tuple[date, ...]
    replacement_allocations: tuple[tuple[int, int], ...]
    replacement_assignment_dates: tuple[tuple[int, tuple[date, ...]], ...]
    allow_started_service_change: bool


class _SchemaTargetReader(Protocol):
    def __call__(self, config: ReadOnlyRuntimeConfig, source: str, artifact: str,
                 descriptor: Mapping[str, object], /) -> Mapping[str, object]: ...


class _ReceiptObligation(TypedDict):
    obligation_identity: str
    payment_stage: str
    amount_due_ntd: int


class _ReceiptFacts(TypedDict):
    account_version: int
    obligations: tuple[_ReceiptObligation, ...]


@pytest.fixture
def connection(request):
    config = mysql_adapter._database_config_from_environment()
    assert config['host'] in {'127.0.0.1', 'localhost'}
    assert os.getenv('APP_ENV', 'development') == 'development'
    name = 'lu_test_accounting_sync_' + uuid4().hex[:12]
    bootstrap(Namespace(**{key: config[key] for key in ('host', 'port', 'user', 'password')},
                        database=name, confirm_database=name))
    connection = pymysql.connect(**{**config, 'database': name, 'charset':'utf8mb4',
                                    'cursorclass':pymysql.cursors.DictCursor, 'autocommit':False})
    try:
        artifact = '1081_order_established_unserved_status.sql'
        release = load_migration_release_manifest(
            ROOT / 'db/migration_releases/labor_union_2026_11_23_order_established_unserved_v1.json', ROOT,
        )
        read_target = cast(_SchemaTargetReader, local_additive_target_state)
        schema_state = read_target(
            ReadOnlyRuntimeConfig({**config, 'database': name}), name, artifact,
            release.owned_object_descriptors(ROOT)[artifact],
        )
        assert schema_state['state'] == 'exact', 'The real feature schema must match the strict 1081 descriptor.'
        from infrastructure.mysql.nas_mutations import ensure_nas_procedures
        ensure_nas_procedures(connection)
        service_days = getattr(request, 'param', 5)
        _seed(connection, service_days=service_days, case_no=_CASE_NO)
        _seed_effective_assignment(connection, service_days=service_days, case_no=_CASE_NO)
        yield connection
    finally:
        connection.rollback()
        connection.close()
        assert name.startswith('lu_test_accounting_sync_')
        server = pymysql.connect(**{key: value for key, value in config.items() if key != 'database'})
        try:
            with server.cursor() as cursor:
                cursor.execute(f'DROP DATABASE `{name}`')
        finally:
            server.close()


def terms_workflow(connection, *, now=None):
    return OrderTermsWorkflow(MySqlOrderTermsRepository(connection), lambda: MySqlUnitOfWork(connection),
        FixedBusinessClock(now or datetime(2026, 11, 9, 12, tzinfo=TAIPEI_TIME_ZONE)))


def change_fee(connection, amount, key, *, closed=False, apply=True, now=None):
    workflow = terms_workflow(connection, now=now)
    current = MySqlOrderTermsRepository(connection).load_for_query(_CASE_NO).registry.order.terms
    candidate = replace(current, floor_fee=MoneyNTD(amount))
    preview = workflow.preview(_CASE_NO, candidate, floor_fee_correction=closed)
    request = OrderTermsApplyRequest(_CASE_NO, candidate, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint, IdempotencyKey(key),
        ActorContext('synthetic-accounting'), '補正漏填樓層費', CorrelationId(key), floor_fee_correction=closed)
    return workflow.apply(request) if apply else request


def bank_source(connection, amount, targets):
    with connection.cursor() as cursor:
        cursor.execute("INSERT IGNORE INTO client_legacy_virtual_accounts(case_no,virtual_account,source_content_digest,source_row,created_by) VALUES (%s,'99781699115999',%s,2,'synthetic')", (_CASE_NO, 'b'*64))
        cursor.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) VALUES ('sinopac','synthetic sync',1,1)")
        batch = cursor.lastrowid
        cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,credit,direction,cancellation_code,bank_references,warnings,raw_payload,classification_type) VALUES (%s,%s,'sinopac','2026-10-02',%s,'incoming','99781699115999',%s,'[]','{}','client_receipt')",
                       (hashlib.sha256(uuid4().bytes).hexdigest(), batch, amount, json.dumps({'銷帳編號':'99781699115999'})))
        row = cursor.lastrowid
        cursor.execute("INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,evidence,available_actions,actor,reason) VALUES (%s,%s,1,1,'client_receipt','manual_review',%s,%s,'[]','[]','synthetic','confirmed original case source')",
                       (batch, row, 'a'*64, json.dumps(targets)))
    connection.commit()
    return row


def receipt_application(connection):
    repository = MySqlClientReceiptReconciliationRepository(connection)
    return ClientReceiptReconciliationApplication(repository, ClientReconciliationWorkflow(repository, lambda: MySqlUnitOfWork(connection)))


def receipt_facts(connection) -> _ReceiptFacts:
    result = receipt_application(connection).query(_CASE_NO)
    account_version, obligations = result['account_version'], result['obligations']
    assert isinstance(account_version, int)
    assert isinstance(obligations, tuple)
    stages: list[_ReceiptObligation] = []
    for row in obligations:
        assert isinstance(row, dict)
        identity, stage, due = row['obligation_identity'], row['payment_stage'], row['amount_due_ntd']
        assert isinstance(identity, str) and isinstance(stage, str) and isinstance(due, int)
        stages.append({'obligation_identity': identity, 'payment_stage': stage, 'amount_due_ntd': due})
    return {'account_version': account_version, 'obligations': tuple(stages)}


def receive(connection, row, targets, key, *, partial=False):
    app = receipt_application(connection)
    selection = ReconciliationSelection(_CASE_NO, None, (str(row),), tuple(targets), allow_partial_receipt=partial)
    preview = app.preview(selection)
    assert preview.candidate.status.value == ('partial' if partial else 'exact')
    request = ClientReconciliationApplyRequest(selection, ExpectedVersion(preview.account_version),
        preview.fingerprint, IdempotencyKey(key), ActorContext('synthetic-accounting'),
        '核銷原銀行流水', CorrelationId(key))
    receipt = app.apply(request)
    assert app.apply(request) == receipt
    return receipt


def bank_candidate(connection, row):
    connection.commit()
    page = FinanceImportQueryService(connection).bank_transactions(bank=None, direction=None, status='all',
        start=None, end=None, search='', limit=50, before_row_id=None, row_id=row)
    assert len(page['items']) == 1
    assert page['items'][0]['row_id'] == row
    return page['items'][0]


def cash_snapshot(connection):
    with connection.cursor() as cursor:
        result = {}
        for table in ('client_ledger_entries', 'client_ledger_obligation_allocations', 'staff_payout_events', 'staff_payout_obligation_links'):
            cursor.execute(f'SELECT * FROM {table} ORDER BY id')
            result[table] = cursor.fetchall()
        return result


def close_service(connection):
    with connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET status='訂單完成',actual_start_date='2026-10-01',actual_end_date='2026-10-05',staff_payment_due_date='2026-11-15' WHERE case_no=%s", (_CASE_NO,))
        cursor.execute("INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,actor,business_date,expected_version,idempotency_key,facts_snapshot) SELECT case_no,'synthetic_completion','服務中','訂單完成','synthetic','2026-10-06',lifecycle_version,'synthetic-completion','{}' FROM orders WHERE case_no=%s", (_CASE_NO,))
        cursor.execute("INSERT INTO order_service_data_locks(case_no,lifecycle_event_id,client_settlement_fingerprint,created_by) VALUES (%s,%s,%s,'synthetic')", (_CASE_NO, cursor.lastrowid, 'a'*64))
    connection.commit()


def test_closed_fee_preserves_receipt_and_reconciles_original_waiting_bank_source(connection):
    change_fee(connection, 1000, 'initial-terms')
    items = receipt_facts(connection)['obligations']
    targets = [item['obligation_identity'] for item in items]
    initial = bank_source(connection, sum(int(item['amount_due_ntd']) for item in items), targets)
    receive(connection, initial, targets, 'initial-receipt')
    waiting = bank_source(connection, 1500, targets)
    close_service(connection)
    staff_items, _ = query_case_staff_accounting(connection, _CASE_NO)
    assert staff_items
    with MySqlUnitOfWork(connection) as unit:
        staff_item = next(item for item in staff_items if item.direction == 'payable')
        CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection)).execute(
            case_no=_CASE_NO, bank='sinopac', direction='staff_salary', target_item=staff_item.identity,
            amount_ntd=staff_item.expected_ntd, transaction_date='2026-11-15', reason='合成原付款',
            idempotency_key='original-staff-payout', actor='synthetic-accounting')
        unit.commit()
    cash = cash_snapshot(connection)
    assert cash['staff_payout_events']
    before = MySqlOrderTermsRepository(connection).load_for_query(_CASE_NO)
    request = change_fee(connection, 2500, 'closed-fee', closed=True, apply=False)
    class FailingRepository(MySqlOrderTermsRepository):
        def persist_payroll_impact(self, command):
            super().persist_payroll_impact(command)
            raise RuntimeError('synthetic failure before outer commit')
    failure = OrderTermsWorkflow(FailingRepository(connection), lambda: MySqlUnitOfWork(connection),
        FixedBusinessClock(datetime(2026, 11, 9, 12, tzinfo=TAIPEI_TIME_ZONE)))
    with pytest.raises(RuntimeError, match='synthetic failure'):
        failure.apply(request)
    assert MySqlOrderTermsRepository(connection).load_for_query(_CASE_NO) == before
    assert cash_snapshot(connection) == cash
    workflow = terms_workflow(connection)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert cash_snapshot(connection) == cash
    after = MySqlOrderTermsRepository(connection).load_for_query(_CASE_NO)
    assert before.assignments == after.assignments
    assert before.registry.scheduling_version == after.registry.scheduling_version
    assert after.registry.order.service_data_locked
    assert after.registry.order.terms.floor_fee.amount == 2500
    with connection.cursor() as cursor:
        cursor.execute('SELECT status,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone() == {'status': '訂單完成', 'actual_end_date': date(2026, 10, 5)}
    candidate = bank_candidate(connection, waiting)
    assert candidate['reconciliation_target'] is not None, candidate
    new_targets = candidate['reconciliation_target']['obligation_identities']
    assert new_targets and set(new_targets) != set(targets)
    receive(connection, waiting, new_targets, 'corrected-receipt')
    assert bank_candidate(connection, waiting)['status'] == 'posted'
    assert bank_candidate(connection, initial)['status'] == 'posted'
    assert build_accounting_workspace(connection).query(_CASE_NO).received_ntd == sum(int(item['amount_due_ntd']) for item in items) + 1500
    change_fee(connection, 3000, 'closed-fee-second', closed=True)
    assert sum(item['amount_due_ntd'] for item in receipt_facts(connection)['obligations']) == 500
    with pytest.raises(TermsWorkflowError):
        workflow.apply(replace(request, proposed_terms=replace(request.proposed_terms, floor_fee=MoneyNTD(3000))))


def test_case_pricing_recalculates_terms_and_reconciles_waiting_original_source(connection):
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication
    change_fee(connection, 1000, 'terms-before-pricing')
    initial = receipt_facts(connection)['obligations']
    waiting = bank_source(connection, 19000, [item['obligation_identity'] for item in initial])
    application = PricingConfigurationApplication(MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection))
    facts, _ = application.query_case(_CASE_NO)
    terms = CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(0), HourlyRates(350,450), HourlyRates(350,450))
    revision = application.apply_case(_CASE_NO, terms, facts.revision, None, 'synthetic-accounting', '個案費率更正', 'pricing-change')
    assert application.apply_case(_CASE_NO, terms, facts.revision, None, 'synthetic-accounting', '個案費率更正', 'pricing-change') == revision
    current = receipt_facts(connection)['obligations']
    assert sum(item['amount_due_ntd'] for item in current) == 19000
    target = bank_candidate(connection, waiting)['reconciliation_target']
    assert target is not None
    receive(connection, waiting, target['obligation_identities'], 'pricing-receipt')
    assert bank_candidate(connection, waiting)['status'] == 'posted'


@pytest.mark.parametrize('paid', (0, 1000))
def test_early_service_end_replaces_bank_candidates_and_receives_original_source(connection, paid, monkeypatch):
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER

    change_fee(connection, 1000, 'terms-before-early-end')
    original = receipt_facts(connection)['obligations']
    if paid:
        staff_items, _ = query_case_staff_accounting(connection, _CASE_NO)
        staff_item = next(item for item in staff_items if item.direction == 'payable')
        service = CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection))
        for direction, target in (('client_receipt', original[0]['obligation_identity']), ('staff_salary', staff_item.identity)):
            with MySqlUnitOfWork(connection) as unit:
                service.execute(_CASE_NO, 'sinopac', direction, target, paid, '2026-10-01',
                    '合成原收付款', 'early-original-' + direction, 'synthetic-accounting', settlement_mode='partial')
                unit.commit()
    original_cash = cash_snapshot(connection)
    waiting = bank_source(connection, 7400-paid, [item['obligation_identity'] for item in original])
    client_before_early_end = receipt_facts(connection)
    assert sum(item['amount_due_ntd'] for item in client_before_early_end['obligations']) > 7400-paid
    with connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET status='服務中',actual_start_date='2026-10-01',"
                       "service_start_time='09:00:00',service_end_time='17:00:00',service_end_day_offset=0 "
                       "WHERE case_no=%s", (_CASE_NO,))
        cursor.execute('SELECT id FROM case_staff_assignments WHERE case_no=%s', (_CASE_NO,))
        assignment_id = cursor.fetchone()['id']
    connection.commit()
    workflow = OrderTermsWorkflow(MySqlOrderTermsRepository(connection), lambda: MySqlUnitOfWork(connection),
        FixedBusinessClock(datetime(2026,10,3,12,tzinfo=TAIPEI_TIME_ZONE)))
    before = MySqlOrderTermsRepository(connection).load_for_query(_CASE_NO)
    proposed = replace(before.registry.order.terms, service_days=2)
    days = (date(2026,10,1), date(2026,10,2))
    replacement = _ServiceReplacement(replacement_service_dates=days, replacement_allocations=((assignment_id, 2),),
                       replacement_assignment_dates=((assignment_id, days),), allow_started_service_change=True)
    preview = workflow.preview(_CASE_NO, proposed, **replacement)
    assert MySqlOrderTermsRepository(connection).load_for_query(_CASE_NO) == before
    request = OrderTermsApplyRequest(_CASE_NO, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version),preview.fingerprint,IdempotencyKey('early-end'),
        ActorContext('synthetic-accounting'),'確認實際提前結束',CorrelationId('early-end'), **replacement)
    if paid:
        assert preview.client_finance_impact is not None
        assert preview.payroll_impact is not None
        assert preview.early_end_accounting_reconciled
        assert preview.accounting_freeze_reminder
        assert not preview.payroll_impact.actions  # linked paid root is immutable

        class FailingRepository(MySqlOrderTermsRepository):
            def persist_lifecycle_impact(self, command):
                super().persist_lifecycle_impact(command)
                raise RuntimeError('synthetic early-end frozen lifecycle rollback')

        failure = OrderTermsWorkflow(FailingRepository(connection), lambda: MySqlUnitOfWork(connection),
            FixedBusinessClock(datetime(2026,10,3,12,tzinfo=TAIPEI_TIME_ZONE)))
        with pytest.raises(RuntimeError, match='synthetic early-end frozen lifecycle rollback'):
            failure.apply(request)
        assert cash_snapshot(connection) == original_cash
        assert MySqlOrderTermsRepository(connection).load_for_query(_CASE_NO) == before
        items, _ = query_case_staff_accounting(connection, _CASE_NO)
        assert sum(item.expected_ntd for item in items if item.direction=='payable' and item.summary_included) == 13000

    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert cash_snapshot(connection) == original_cash
    with connection.cursor() as cursor:
        cursor.execute('SELECT status,service_days,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone() == {'status':'服務中', 'service_days':2, 'actual_end_date':date(2026,10,2)}
        cursor.execute('SELECT COUNT(*) AS count FROM order_cancellation_events WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone()['count'] == 0
    if paid:
        assert receipt.accounting_freeze_reminder == preview.accounting_freeze_reminder
        assert receipt.client_finance_version > preview.client_finance_version
        terms_payroll, _ = query_case_staff_accounting(connection, _CASE_NO)
        assert sum(item.expected_ntd for item in terms_payroll
                   if item.direction == 'payable' and item.summary_included) == 13000
        _finish_yesterdays_service_via_durable_worker(connection, monkeypatch)
        items, _ = query_case_staff_accounting(connection, _CASE_NO)
        payables = [item for item in items if item.direction=='payable' and item.summary_included]
        assert sum(item.expected_ntd for item in payables) == 13000
        assert sum(item.actual_ntd for item in payables) == paid
        assert sum(item.remaining_ntd for item in payables) == 13000-paid
        current_client = receipt_facts(connection)
        assert current_client['account_version'] > client_before_early_end['account_version']
        assert sum(item['amount_due_ntd'] for item in current_client['obligations']) == 7400 - paid
        assert cash_snapshot(connection) == original_cash
        return

    assert receipt.accounting_freeze_reminder is None
    terms_payroll, _ = query_case_staff_accounting(connection, _CASE_NO)
    assert sum(item.expected_ntd for item in terms_payroll
               if item.direction == 'payable' and item.summary_included) == 5800, _early_end_diagnostic(connection)
    _finish_yesterdays_service_via_durable_worker(connection, monkeypatch)
    _assert_early_end_core_stages(connection, client_settled=False)
    items, _ = query_case_staff_accounting(connection, _CASE_NO)
    payables = [item for item in items if item.direction=='payable' and item.summary_included]
    assert sum(item.expected_ntd for item in payables) == 5800, _early_end_diagnostic(connection)
    assert sum(item.actual_ntd for item in payables) == paid
    assert sum(item.remaining_ntd for item in payables) == 5800-paid
    target = bank_candidate(connection, waiting)['reconciliation_target']
    assert target is not None
    current_client = receipt_facts(connection)
    assert receipt.client_finance_version is not None
    assert receipt.client_finance_version > client_before_early_end['account_version']
    assert current_client['account_version'] >= receipt.client_finance_version
    assert target['case_no'] == _CASE_NO
    assert set(target['obligation_identities']) == {
        item['obligation_identity'] for item in current_client['obligations']
    }
    assert sum(item['amount_due_ntd'] for item in current_client['obligations']) == 7400-paid
    # REPLACE_OPEN may retain the obligation identity. Its current balance and
    # owner version, rather than an ID change, establish a fresh bank candidate.
    selection = ReconciliationSelection(_CASE_NO, None, (str(waiting),), tuple(target['obligation_identities']))
    current_preview = receipt_application(connection).preview(selection)
    assert current_preview.account_version == current_client['account_version']
    assert current_preview.candidate.status.value == 'exact'
    assert current_preview.candidate.bank_total.amount == 7400-paid
    assert current_preview.candidate.obligation_total.amount == 7400-paid
    assert current_preview.candidate.overage_amount.amount == 0
    receive(connection, waiting, target['obligation_identities'], 'early-end-receipt')
    assert bank_candidate(connection, waiting)['status'] == 'posted'
    _assert_early_end_core_stages(connection, client_settled=True)
    _assert_early_end_monthly_payable(connection)
    after_cash = cash_snapshot(connection)
    assert all(row in after_cash[table] for table, rows in original_cash.items() for row in rows)
    assert after_cash['staff_payout_events'] == original_cash['staff_payout_events']
    assert after_cash['staff_payout_obligation_links'] == original_cash['staff_payout_obligation_links']


@pytest.mark.parametrize('connection', (10,), indirect=True)
def test_early_end_creates_refund_only_for_formally_received_surplus_blocks_before_last_shift(connection):
    """The same calendar day is insufficient before the last shift ends."""
    change_fee(connection, 1000, 'terms-before-future-shortening')
    original = {item['payment_stage']: item for item in receipt_facts(connection)['obligations']}
    deposit = original['deposit']['obligation_identity']
    first = original['first']['obligation_identity']
    receive(connection, bank_source(connection, 17000, (deposit,)), (deposit,), 'future-original-deposit')
    receive(connection, bank_source(connection, 3000, (first,)), (first,), 'future-original-first', partial=True)
    with connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET status='服務中',actual_start_date='2026-10-01',"
                       "service_start_time='09:00:00',service_end_time='17:00:00',service_end_day_offset=0 "
                       "WHERE case_no=%s", (_CASE_NO,))
        cursor.execute('SELECT a.id FROM case_staff_assignments a JOIN scheduling_aggregates s '
                       'ON s.case_no=a.case_no AND s.effective_generation_id=a.generation_id '
                       'WHERE a.case_no=%s', (_CASE_NO,))
        assignment_id = cursor.fetchone()['id']
    connection.commit()

    workspace = build_accounting_workspace(connection)
    cash_before = cash_snapshot(connection)
    repository = MySqlOrderTermsRepository(connection)
    facts = repository.load_for_query(_CASE_NO)
    proposed = replace(facts.registry.order.terms, service_days=5)
    days = tuple(date(2026, 10, 1) + timedelta(days=index) for index in range(5))
    replacement = _ServiceReplacement(replacement_service_dates=days, replacement_allocations=((assignment_id, 5),),
                       replacement_assignment_dates=((assignment_id, days),), allow_started_service_change=True)
    clock = FixedBusinessClock(datetime(2026, 10, 5, 16, 59, tzinfo=TAIPEI_TIME_ZONE))
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection), clock)
    preview = workflow.preview(_CASE_NO, proposed, **replacement)
    assert preview.lifecycle_impact.completion_instant == datetime(2026, 10, 5, 17, tzinfo=TAIPEI_TIME_ZONE)
    request = OrderTermsApplyRequest(_CASE_NO, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint, IdempotencyKey('shorten-before-final-shift'),
        ActorContext('synthetic-accounting'), '確認實際服務五天', CorrelationId('shorten-before-final-shift'), **replacement)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert cash_snapshot(connection) == cash_before
    assert repository.load_for_query(_CASE_NO).registry.order.terms.service_days == 5
    assert not any(item.obligation_type == 'refund' for item in workspace.query(_CASE_NO).client_items)


@pytest.mark.parametrize('connection', (11,), indirect=True)
@pytest.mark.parametrize(
    'deposit_reconciled,confirm_before_completion',
    [(True, False), (True, True), (False, False)],
    ids=('deposit-reconciled', 'split-before-completion', 'bank-import-only'),
)
def test_early_end_creates_refund_only_for_formally_received_surplus_split_scheme1(
        connection, monkeypatch, deposit_reconciled, confirm_before_completion):
    """Early completion x scheme-1 partial subsidy with deposit-only receipts.

    Standard untouched cases (bank-import-only) recalculate both Client Finance
    and Payroll (26,400 -> 14,400) while leaving subsidy scheme unset.
    Once the deposit (12,000) is reconciled, the same six-day service
    totals must be recalculated without changing the original deposit ledger.
    The unselected subsidy scheme remains a separate decision.
    """
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication

    pricing = PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection))
    facts, _ = pricing.query_case(_CASE_NO)
    terms = CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(40),
                             HourlyRates(300, 300), HourlyRates(300, 300))
    pricing.apply_case(_CASE_NO, terms, facts.revision, None,
                       'synthetic-accounting', '補助計價', 'pricing-split-deposit-only')

    original = {item['payment_stage']: item for item in receipt_facts(connection)['obligations']}
    assert int(original['deposit']['amount_due_ntd']) == 12000
    assert int(original['first']['amount_due_ntd']) == 14400
    deposit = original['deposit']['obligation_identity']
    bank_row = bank_source(connection, 12000, (deposit,))
    if deposit_reconciled:
        receive(connection, bank_row, (deposit,), 'split-deposit-only-receipt')
    cash_before = cash_snapshot(connection)
    initial = build_accounting_workspace(connection).query(_CASE_NO)
    assert initial.subsidy_plan.selected_scheme is None
    assert initial.scheme == 'unknown'
    assert initial.scheme_pending_reason is None
    initial_stages = [
        (item.identity, item.expected_ntd, item.actual_ntd, item.remaining_ntd, item.due_date)
        for item in initial.client_items if item.payment_stage in {'deposit', 'first', 'second'}
    ]
    initial_staff = [
        (item.identity, item.expected_ntd, item.actual_ntd, item.remaining_ntd, item.due_date)
        for item in initial.staff_items if item.direction == 'payable' and item.summary_included
    ]
    assert sum(item[1] for item in initial_stages) == 26400
    assert sum(item[1] for item in initial_staff) == 26400

    with connection.cursor() as cursor:
        cursor.execute('SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments '
                       'WHERE obligation_identity=%s ORDER BY funding_kind', (initial_staff[0][0],))
        initial_installments = tuple(
            (row['funding_kind'], int(row['amount_ntd']), row['due_date']) for row in cursor.fetchall()
        )
        assert {(kind, amount) for kind, amount, _ in initial_installments} == {('client', 26400), ('subsidy', 0)}
        cursor.execute("UPDATE orders SET status='服務中',actual_start_date='2026-10-01',"
                       "service_start_time='09:00:00',service_end_time='17:00:00',service_end_day_offset=0 "
                       "WHERE case_no=%s", (_CASE_NO,))
        cursor.execute('SELECT a.id FROM case_staff_assignments a JOIN scheduling_aggregates s '
                       'ON s.case_no=a.case_no AND s.effective_generation_id=a.generation_id '
                       'WHERE a.case_no=%s', (_CASE_NO,))
        assignment_id = cursor.fetchone()['id']
    connection.commit()

    workspace = build_accounting_workspace(connection)
    repository = MySqlOrderTermsRepository(connection)
    facts = repository.load_for_query(_CASE_NO)
    proposed = replace(facts.registry.order.terms, service_days=6)
    days = tuple(date(2026, 10, 1) + timedelta(days=index) for index in range(6))
    replacement = _ServiceReplacement(replacement_service_dates=days, replacement_allocations=((assignment_id, 6),),
                       replacement_assignment_dates=((assignment_id, days),), allow_started_service_change=True)
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection),
        FixedBusinessClock(datetime(2026, 10, 7, 12, tzinfo=TAIPEI_TIME_ZONE)))
    preview = workflow.preview(_CASE_NO, proposed, **replacement)
    assert preview.early_end_accounting_reconciled
    assert preview.client_finance_impact is not None
    assert preview.payroll_impact is not None
    request = OrderTermsApplyRequest(_CASE_NO, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint, IdempotencyKey('split-shorten-11-to-6'),
        ActorContext('synthetic-accounting'), '確認實際服務六天', CorrelationId('split-shorten-10-to-6'), **replacement)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert cash_snapshot(connection) == cash_before
    assert repository.load_for_query(_CASE_NO).registry.order.terms.service_days == 6

    after = workspace.query(_CASE_NO)
    stages = [item for item in after.client_items if item.payment_stage in {'deposit', 'first', 'second'}]
    staff_payables = [item for item in after.staff_items if item.direction == 'payable' and item.summary_included]
    assert after.subsidy_ntd == 7200
    assert not any(item.obligation_type in {'refund', 'subsidy_return'} for item in after.client_items)
    with connection.cursor() as cursor:
        cursor.execute('SELECT status,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone() == {'status': '服務中', 'actual_end_date': date(2026, 10, 6)}

    if not deposit_reconciled:
        assert receipt.accounting_freeze_reminder is None
        assert sum(item.expected_ntd for item in stages) == 14400
        salary_total = sum(item.expected_ntd for item in staff_payables)
        assert 0 < after.subsidy_ntd < salary_total == 14400
        _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 6))
        completed_unpaid = workspace.query(_CASE_NO)
        assert completed_unpaid.subsidy_plan.selected_scheme is None
        assert completed_unpaid.scheme == 'unknown'
        assert completed_unpaid.scheme_pending_reason is None
        assert completed_unpaid.reconciled_subsidy_evidence.customer_received == 0
        assert completed_unpaid.subsidy_ntd == 7200
        assert not completed_unpaid.subsidy_plan.events
        assert not any(item.obligation_type in {'refund', 'subsidy_return'} for item in completed_unpaid.client_items)
        assert cash_snapshot(connection) == cash_before
        return

    assert receipt.client_finance_version > preview.client_finance_version
    assert receipt.payroll_version > preview.payroll_version
    assert sum(item.expected_ntd for item in stages) == 14400
    assert sum(item.actual_ntd for item in stages) == 12000
    assert sum(item.remaining_ntd for item in stages) == 2400
    assert sum(item.expected_ntd for item in staff_payables) == 14400
    assert sum(item.actual_ntd for item in staff_payables) == 0

    if not confirm_before_completion:
        _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 6))

    before_plan = workspace.query(_CASE_NO)
    assert before_plan.subsidy_plan.selected_scheme is None
    assert before_plan.scheme == 'unknown'
    assert before_plan.scheme_pending_reason is None
    assert not any(item.obligation_type in {'refund', 'subsidy_return'} for item in before_plan.client_items)
    assert cash_snapshot(connection) == cash_before
    plan_version = before_plan.subsidy_plan.version
    plan = workspace.preview_subsidy_plan(_CASE_NO, 'split', plan_version)
    assert workspace.query(_CASE_NO).client_items == before_plan.client_items
    assert plan.blocker is None, f'scheme-1 confirmation blocked: {plan.blocker}'
    # Service completion and actual funding availability still govern whether
    # this separate scheme decision creates a payable; do not infer a plan
    # merely from the previously paid deposit.
    if confirm_before_completion:
        assert plan.confirmation_only is True
    applied = workspace.save_subsidy_plan(_CASE_NO, 'split', plan_version,
        'manual:split-deposit-only', 'synthetic-accounting', plan.fingerprint.value)
    assert applied.plan.selected_scheme == 'split'
    assert workspace.save_subsidy_plan(_CASE_NO, 'split', plan_version,
        'manual:split-deposit-only', 'synthetic-accounting', plan.fingerprint.value).plan == applied.plan
    assert cash_snapshot(connection) == cash_before
    if confirm_before_completion:
        assert not any(item.obligation_type in {'refund', 'subsidy_return'}
                       for item in workspace.query(_CASE_NO).client_items)
        _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 6))
        assert cash_snapshot(connection) == cash_before
    with connection.cursor() as cursor:
        cursor.execute('SELECT status,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone() == {'status': '訂單完成', 'actual_end_date': date(2026, 10, 6)}

    confirmed = workspace.query(_CASE_NO)
    assert confirmed.scheme == 'split'
    assert confirmed.subsidy_plan.selected_scheme == 'split'
    final_stages = [item for item in confirmed.client_items if item.payment_stage in {'deposit', 'first', 'second'}]
    assert sum(item.expected_ntd for item in final_stages) == 14400
    assert sum(item.actual_ntd for item in final_stages) == 12000
    assert not any(item.obligation_type == 'subsidy_return' for item in confirmed.client_items)
    staff_item = next(item for item in confirmed.staff_items
                      if item.direction == 'payable' and item.summary_included)
    assert (staff_item.expected_ntd, staff_item.actual_ntd, staff_item.remaining_ntd) == (14400, 0, 14400)
    with connection.cursor() as cursor:
        cursor.execute('SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments '
                       'WHERE obligation_identity=%s ORDER BY funding_kind', (staff_item.identity,))
        funding = tuple(cursor.fetchall())
        assert sum(int(row['amount_ntd']) for row in funding) == 14400
        cursor.execute("SELECT COALESCE(SUM(amount_ntd),0) total FROM client_ledger_entries "
                       "WHERE case_no=%s AND entry_type='receipt'", (_CASE_NO,))
        assert int(cursor.fetchone()['total']) == 12000
    assert cash_snapshot(connection) == cash_before


@pytest.mark.parametrize('connection', (15,), indirect=True)
@pytest.mark.parametrize('scenario', ('refund-first', 'staff-first', 'shorten-again', 'cancel-blocked'))
def test_early_end_creates_refund_only_for_formally_received_surplus_confirmed_split(
    connection, monkeypatch, scenario,
):
    """Use the existing workflow owners to settle 6000 receipt, 2400 refund, 3600 self-pay, 12000 subsidy."""
    from datetime import time
    from decimal import Decimal
    from api.dependencies.client_refund_reversal import ClientRefundReversalApplication
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType, ClientRefundPurpose
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.government_subsidy.period_reconciliation import SubsidyPeriod, SubsidyPeriodLine
    from domains.orders.terms import ServiceTimeTerms
    from domains.payroll.installments import confirmed_subsidy_installments
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    from infrastructure.mysql.client_payment_reminder_query_repository import MySqlClientPaymentReminderQueryRepository
    from infrastructure.mysql.client_refund_reversal_repository import ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts
    from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository
    from infrastructure.mysql.payroll_installments import establish_confirmed_subsidy_installments
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
    )
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication
    from subsystems.government_subsidy.period_reconciliation import SubsidyPeriodView

    repository = MySqlOrderTermsRepository(connection)
    workspace = build_accounting_workspace(connection)
    workflow = terms_workflow(connection, now=datetime(2026, 10, 16, 9, tzinfo=TAIPEI_TIME_ZONE))
    actor = ActorContext('synthetic-accounting')

    def save_terms(proposed, key, replacement=None):
        replacement = replacement or {}
        preview = workflow.preview(_CASE_NO, proposed, **replacement)
        command = OrderTermsApplyRequest(
            _CASE_NO, proposed, ExpectedVersion(preview.order_version),
            ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
            ExpectedVersion(preview.payroll_version), preview.fingerprint, IdempotencyKey(key), actor,
            '確認實際服務條件', CorrelationId(key), **replacement,
        )
        receipt = workflow.apply(command)
        assert workflow.apply(command) == receipt
        return preview

    original = repository.load_for_query(_CASE_NO).registry.order.terms
    save_terms(replace(original, service_hours_per_day=4, service_time=ServiceTimeTerms(time(9), time(13), 0)),
               'split-golden-original-clock')
    price = PricingConfigurationApplication(MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection))
    facts, _ = price.query_case(_CASE_NO)
    price.apply_case(_CASE_NO, CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(40),
        HourlyRates(300, 300), HourlyRates(300, 300)), facts.revision, None,
        'synthetic-accounting', '一般市民補助 40 小時', 'split-golden-policy')

    original = {item['payment_stage']: item for item in receipt_facts(connection)['obligations']}
    deposit = original['deposit']['obligation_identity']
    first = original['first']['obligation_identity']
    assert (original['deposit']['amount_due_ntd'], original['first']['amount_due_ntd']) == (6000, 12000)
    # Adopt an already-confirmed split with its original unpaid funding allocation,
    # not an inferred selection after the first receipt.
    old_salary = next(item for item in workspace.query(_CASE_NO).staff_items if item.summary_included)
    assert (old_salary.expected_ntd, old_salary.actual_ntd) == (18000, 0)
    MySqlAccountingWorkspaceState(connection).append_subsidy_plan(
        _CASE_NO, 1, 'split', actor.actor_id, 'split-golden-existing-selection',
    )
    with connection.cursor() as cursor:
        establish_confirmed_subsidy_installments(
            cursor, old_salary.identity, confirmed_subsidy_installments(18000, 12000, None, date(2026, 10, 15)),
            replace_unpaid_client_only=True,
        )
        cursor.execute("UPDATE orders SET status='服務中',actual_start_date='2026-10-01' WHERE case_no=%s", (_CASE_NO,))
        cursor.execute(
            "INSERT INTO beclass_records(bound_case_no,record_origin,refund_bank_code,refund_account_no) "
            "VALUES(%s,'admin_manual','0040000','000001')", (_CASE_NO,),
        )
        cursor.execute(
            "INSERT INTO staff_bank_accounts(staff_id,bank_code,account_no,is_primary) "
            "SELECT staff_id,'000','9876543210',1 FROM staff_obligations WHERE obligation_identity=%s", (old_salary.identity,),
        )
    connection.commit()
    receive(connection, bank_source(connection, 6000, (deposit,)), (deposit,), 'split-golden-original-deposit')
    before_cash = cash_snapshot(connection)

    def shorten(count):
        current = repository.load_for_query(_CASE_NO).registry.order.terms
        with connection.cursor() as cursor:
            cursor.execute('SELECT a.id FROM case_staff_assignments a JOIN scheduling_aggregates s '
                           'ON s.case_no=a.case_no AND s.effective_generation_id=a.generation_id WHERE a.case_no=%s', (_CASE_NO,))
            assignment_id = cursor.fetchone()['id']
        days = tuple(date(2026, 10, 1) + timedelta(days=index) for index in range(count))
        return save_terms(
            replace(current, service_days=count), f'split-golden-shorten-{count}',
            _ServiceReplacement(replacement_service_dates=days, replacement_allocations=((assignment_id, count),),
                                replacement_assignment_dates=((assignment_id, days),), allow_started_service_change=True),
        )

    if scenario == 'cancel-blocked':
        from domains.orders.cancellation import ConfirmedServiceDay
        from infrastructure.mysql.order_cancellation_repository import MySqlOrderCancellationRepository
        from subsystems.orders.cancellation_workflow import CancellationWorkflowError, OrderCancellationWorkflow

        with connection.cursor() as cursor:
            cursor.execute('SELECT staff_id FROM staff_obligations WHERE obligation_identity=%s', (old_salary.identity,))
            row = cursor.fetchone()
            assert row is not None
        served = tuple(ConfirmedServiceDay(date(2026, 10, 1) + timedelta(days=index), int(row['staff_id']))
                       for index in range(13))
        cancellation = OrderCancellationWorkflow(
            MySqlOrderCancellationRepository(connection), lambda: MySqlUnitOfWork(connection),
            FixedBusinessClock(datetime(2026, 10, 14, 9, tzinfo=TAIPEI_TIME_ZONE)),
        )
        # Formal active service must use the shortening command exercised
        # by the three positive scenarios. Direct cancellation must not rewrite it.
        with pytest.raises(CancellationWorkflowError) as caught:
            cancellation.preview(_CASE_NO, served)
        assert caught.value.error.code == 'order_cancellation_has_actual_service'
        assert cash_snapshot(connection) == before_cash
        return

    preview = shorten(13)
    assert preview.payroll_impact is not None
    assert preview.client_finance_impact.split_shortening_refund_ntd == 2400
    corrected = workspace.query(_CASE_NO)
    [refund] = [item for item in corrected.client_items if item.obligation_type == 'refund' and item.remaining_ntd]
    assert (refund.expected_ntd, refund.actual_ntd, refund.remaining_ntd) == (2400, 0, 2400)
    assert next(item for item in corrected.client_items if item.identity == first).remaining_ntd == 9600
    assert not any(facts.payment.obligation_identity == first for facts in
                   MySqlClientPaymentReminderQueryRepository(connection).for_case(_CASE_NO))
    [staff] = [item for item in corrected.staff_items if item.direction == 'payable' and item.summary_included]
    assert (staff.expected_ntd, staff.actual_ntd, staff.remaining_ntd) == (15600, 0, 15600)
    assert {part.funding_kind: part.amount_ntd for part in staff.funding_portions} == {'client': 3600, 'subsidy': 12000}
    assert cash_snapshot(connection) == before_cash

    if scenario == 'shorten-again':
        assert shorten(12).client_finance_impact.split_shortening_refund_ntd == 3600
        refunds = [item for item in workspace.query(_CASE_NO).client_items
                   if item.obligation_type == 'refund' and item.remaining_ntd]
        assert [(item.identity, item.remaining_ntd) for item in refunds] == [(refund.identity, 3600)]
        assert cash_snapshot(connection) == before_cash
        return

    _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 13))
    # Route the coverage with the same authoritative scheme lookup as the
    # production export; without it, the raw source intentionally flags the
    # subsidy installment as unknown instead of selecting Taishin.
    from infrastructure.mysql.accounts_payable_export_sources import MySqlStaffPayableExportSource
    from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff

    export = MySqlStaffPayableExportSource(connection, case_query=lambda case: query_subsidy_payable_handoff(connection, case))
    for due_date in {part.due_date for part in staff.funding_portions}:
        assert due_date is not None
        actual = sorted((row.outgoing_bank, row.amount.amount) for row in export.load(due_date) if row.case_no == _CASE_NO)
        expected = sorted(('31' if part.funding_kind == 'client' else '633', part.amount_ntd)
                          for part in staff.funding_portions if part.due_date == due_date)
        assert actual == expected
    refund_owner = MySqlClientRefundReversalRepository(connection)
    refund_workflow = ClientRefundReversalWorkflow(refund_owner, lambda: ClientRefundReversalMySqlUnitOfWork(connection))
    refund_app = ClientRefundReversalApplication(refund_owner, refund_workflow)

    def settle_customer_refund():
        source = _sinopac_refund_bank_fact(connection, 2400)
        selection = ClientRefundReversalSelection(
            _CASE_NO, ClientFinanceCorrectionType.REFUND, ClientRefundPurpose.CUSTOMER_REFUND,
            bank_fact_identities=(str(source),), obligation_identities=(refund.identity,),
        )
        plan = refund_app.preview(selection, CorrelationId('split-golden-refund'))
        command = ClientRefundReversalApplyRequest(
            selection, ExpectedVersion(plan.account_version), plan.fingerprint,
            IdempotencyKey('split-golden-refund'), actor, '確認一般溢繳退款', CorrelationId('split-golden-refund'),
        )
        result = refund_app.apply(command)
        assert refund_app.apply(command) == result

    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutApplyRequest, StaffPayoutSelection
    staff_fixture = runpy.run_path(str(Path(__file__).resolve().parents[4] /
        'staff-payables/subsystems/staff-payables/integration/test_staff_subsidy_split_mysql.py'))

    with connection.cursor() as cursor:
        cursor.execute("SELECT o.staff_id,s.name,b.account_no FROM staff_obligations o JOIN staff s ON s.id=o.staff_id "
                       "JOIN staff_bank_accounts b ON b.staff_id=s.id AND b.is_primary=1 WHERE o.obligation_identity=%s", (staff.identity,))
        person = cursor.fetchone()
        assert person is not None
    staff_app = build_staff_payout_application(connection)

    def settle_staff(bank, value):
        source = staff_fixture['source'](connection, {
            'name': person['name'], 'account': person['account_no'], 'staff': person['staff_id'],
        }, value, bank=bank, occurred_on='2026-11-15' if bank == 'sinopac' else '2026-12-15')
        selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (source,), (staff.identity,),
                                         confirm_subsidy_split=bank == 'sinopac')
        plan = staff_app.preview(selection, CorrelationId('split-golden-staff-' + bank))
        command = StaffPayoutApplyRequest(
            selection, ExpectedVersion(plan.staff_payables_version), ExpectedVersion(plan.bank_facts_version),
            plan.fingerprint, IdempotencyKey('split-golden-staff-' + bank), actor,
            '確認方案一分期', CorrelationId('split-golden-staff-' + bank),
        )
        result = staff_app.apply(command)
        assert staff_app.apply(command) == result

    if scenario == 'refund-first':
        settle_customer_refund()
        settle_staff('sinopac', 3600)
    else:
        settle_staff('sinopac', 3600)
        settle_customer_refund()

    period = SubsidyPeriod('month', 2026, 10)
    with connection.cursor() as cursor:
        cursor.execute("INSERT IGNORE INTO government_subsidy_period_years(period_year) VALUES(2026)")
        cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,"
                       "currency,bank_references,warnings,raw_payload,classification_type) "
                       "VALUES(%s,'legacy','2026-11-20','incoming',12000,0,'TWD','{}','[]','{}','government_subsidy')",
                       (uuid4().hex + uuid4().hex,))
        bank_id = int(cursor.lastrowid)
    connection.commit()
    view = SubsidyPeriodView(period, 0, (SubsidyPeriodLine(_CASE_NO, date(2026, 10, 13), 12000, None),), 12000,
                             (), (), (), (), True)
    with MySqlUnitOfWork(connection) as work:
        MySqlGovernmentSubsidyPeriodRepository(connection).save(view, bank_id, 'split-golden-government', actor.actor_id)
        work.commit()

    settle_staff('taishin', 12000)
    final = workspace.query(_CASE_NO)
    assert next(item for item in final.staff_items if item.identity == staff.identity).remaining_ntd == 0
    assert next(item for item in final.client_items if item.identity == refund.identity).remaining_ntd == 0
    settled_first = next(item for item in final.client_items if item.identity == first)
    assert (settled_first.actual_ntd, settled_first.subsidy_covered_ntd, settled_first.remaining_ntd) == (0, 9600, 0)
    assert all(row in cash_snapshot(connection)[table] for table, rows in before_cash.items() for row in rows)
    [coverage] = list(MySqlClientSubsidyCoverageReceipts(connection).iter_for_case(_CASE_NO))
    assert coverage.payload.lineage is not None
    assert coverage.payload.lineage.general_refund_ntd == 2400
    assert coverage.payload.targets[0].amount_ntd == 9600
    if scenario == 'refund-first':
        refund_entry_id = coverage.payload.lineage.general_refund_ledger_id
        assert refund_entry_id is not None
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,direction,"
                "currency,bank_references,warnings,raw_payload,classification_type) "
                "VALUES(%s,'legacy','2026-12-16',2400,'incoming','TWD','{}','[]','{}','client_refund_return')",
                (uuid4().hex + uuid4().hex,),
            )
            returned = str(cursor.lastrowid)
        connection.commit()
        selection = ClientRefundReversalSelection(
            _CASE_NO, ClientFinanceCorrectionType.REFUND_RETURN,
            bank_fact_identities=(returned,), reversal_target_identities=(str(refund_entry_id),),
        )
        plan = refund_app.preview(selection, CorrelationId('split-golden-refund-return'))
        command = ClientRefundReversalApplyRequest(
            selection, ExpectedVersion(plan.account_version), plan.fingerprint, IdempotencyKey('split-golden-refund-return'),
            actor, '確認原一般退款退匯', CorrelationId('split-golden-refund-return'),
        )
        refund_returned = refund_app.apply(command)
        assert refund_app.apply(command) == refund_returned
        reopened = workspace.query(_CASE_NO)
        assert next(item for item in reopened.client_items if item.identity == refund.identity).remaining_ntd == 2400
        assert next(item for item in reopened.client_items if item.identity == first).remaining_ntd == 9600
        assert next(item for item in reopened.staff_items if item.identity == staff.identity).remaining_ntd == 0


@pytest.mark.parametrize('connection', (10,), indirect=True)
@pytest.mark.parametrize('subsidy_paid_first', (False, True))
def test_early_end_creates_refund_only_for_formally_received_surplus_advance_correction(
        connection, monkeypatch, tmp_path, subsidy_paid_first):
    """Reconcile the original scheme-2 refund before or after a closed-case correction.

    Original service: 80h * 300 plus 2,400 floor fee = 26,400, all
    reconciled. Correcting only the floor fee to zero leaves service
    total 24,000 and subsidy 12,000; the separate general refund is 2,400.
    """
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest

    subsidy_fixture = runpy.run_path(str(Path(__file__).resolve().parents[4]
        / 'finance-import/subsystems/finance-import/integration/test_subsidy_confirmation_mysql.py'))
    subsidy_bank_source, application = subsidy_fixture['bank_source'], subsidy_fixture['application']

    pricing = PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection))
    change_fee(connection, 2400, 'advance-original-floor-fee')
    facts, _ = pricing.query_case(_CASE_NO)
    pricing.apply_case(_CASE_NO, CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(40),
        HourlyRates(300, 300), HourlyRates(300, 300)), facts.revision, None,
        'synthetic-accounting', '補助計價', 'pricing-advance-original')

    original = {item['payment_stage']: item for item in receipt_facts(connection)['obligations']}
    targets = tuple(item['obligation_identity'] for item in original.values()
                    if int(item['amount_due_ntd']) > 0)
    assert sum(int(x['amount_due_ntd']) for x in original.values()) == 26400
    receive(connection, bank_source(connection, 26400, targets), targets, 'advance-original-receipt')
    cash_before = cash_snapshot(connection)

    with connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET status='服務中',actual_start_date='2026-10-01',"
                       "service_start_time='09:00:00',service_end_time='17:00:00',service_end_day_offset=0 "
                       "WHERE case_no=%s", (_CASE_NO,))
    connection.commit()
    _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 10))

    workspace = build_accounting_workspace(connection)
    plan_version = workspace.query(_CASE_NO).subsidy_plan.version
    plan = workspace.preview_subsidy_plan(_CASE_NO, 'advance', plan_version)
    assert plan.blocker is None, f'scheme-2 confirmation blocked: {plan.blocker}'
    workspace.save_subsidy_plan(_CASE_NO, 'advance', plan_version,
        'manual:advance-original', 'synthetic-accounting', plan.fingerprint.value)
    confirmed = workspace.query(_CASE_NO)
    subsidy_returns = [item for item in confirmed.client_items if item.obligation_type == 'subsidy_return']
    assert [(item.expected_ntd, item.actual_ntd, item.remaining_ntd) for item in subsidy_returns] == [(12000, 0, 12000)]
    subsidy_identity = subsidy_returns[0].identity
    assert str(subsidy_returns[0].due_date) == '2026-12-15'

    app = application(connection)
    from api.dependencies import finance_import as finance_import_dependencies

    config = mysql_adapter._database_config_from_environment()
    database = connection.db.decode() if isinstance(connection.db, bytes) else connection.db
    assert config['host'] in {'127.0.0.1', 'localhost'} and database.startswith('lu_test_accounting_sync_')

    def isolated_bank_connection():
        return pymysql.connect(**{**config, 'database': database,
            'cursorclass': pymysql.cursors.DictCursor, 'charset': 'utf8mb4', 'autocommit': False})

    from subsystems.client_finance.virtual_account_resolution import resolve_case_virtual_account

    with connection.cursor() as cursor:
        case_account = resolve_case_virtual_account(cursor, _CASE_NO)
    assert case_account['result'] == 'resolved'
    assert case_account['virtual_account'] == '99781699115999'
    with monkeypatch.context() as patch:
        patch.setattr(finance_import_dependencies, 'get_connection', isolated_bank_connection)
        batch = subsidy_bank_source(connection, tmp_path, _CASE_NO, '', 'advance',
                                     cash=12000, transaction_date=date(2026, 12, 15),
                                     memo_override='HC' + case_account['virtual_account'][-6:])
    bank_plan = app.preview_batch(batch, CorrelationId('advance-original-evidence'))
    assert len(bank_plan.dispatchable_rows) == 1, (
        f'original lawful Taishin source must be dispatchable, rows: '
        f'{[(row.pending_reason, row.target_identities) for row in bank_plan.rows]}')
    assert bank_plan.rows[0].target_identities == (subsidy_identity,)

    def apply_bank_batch():
        receipt = app.apply_batch(FinanceImportApplyRequest(batch, ExpectedVersion(bank_plan.batch_version),
            bank_plan.fingerprint, IdempotencyKey('advance-taishin:' + uuid4().hex),
            ActorContext('synthetic-accounting'), '', CorrelationId('advance-original-evidence')))
        assert receipt.reconciled_count == 1

    if subsidy_paid_first:
        apply_bank_batch()
        paid = workspace.query(_CASE_NO)
        settled = next(item for item in paid.client_items if item.identity == subsidy_identity)
        assert (settled.actual_ntd, settled.remaining_ntd) == (12000, 0)

    change_fee(connection, 0, 'advance-remove-extra-floor-fee', closed=True)

    corrected = workspace.query(_CASE_NO)
    assert corrected.subsidy_ntd == 12000
    salary_total = sum(item.expected_ntd for item in corrected.staff_items
                       if item.direction == 'payable' and item.summary_included)
    assert salary_total == 24000
    subsidy_returns = [item for item in corrected.client_items if item.obligation_type == 'subsidy_return']
    assert [item.identity for item in subsidy_returns] == [subsidy_identity]
    assert subsidy_returns[0].expected_ntd == 12000
    assert str(subsidy_returns[0].due_date) == '2026-12-15'
    refunds = [item for item in corrected.client_items if item.obligation_type == 'refund']
    assert [(item.expected_ntd, item.actual_ntd, item.remaining_ntd) for item in refunds] == [(2400, 0, 2400)], (
        f'expected Sinopac general refund 2400 (C 26400 - corrected T 24000), actual '
        f'{[(item.expected_ntd, item.actual_ntd, item.remaining_ntd) for item in refunds]}')
    assert str(refunds[0].due_date) == '2026-11-15'
    with connection.cursor() as cursor:
        cursor.execute("SELECT COALESCE(SUM(amount_ntd),0) total FROM client_ledger_entries "
                       "WHERE case_no=%s AND entry_type='receipt'", (_CASE_NO,))
        assert int(cursor.fetchone()['total']) == 26400
    after_cash = cash_snapshot(connection)
    assert all(row in after_cash[table] for table, rows in cash_before.items() for row in rows)

    if subsidy_paid_first:
        settled = next(item for item in corrected.client_items if item.identity == subsidy_identity)
        assert (settled.actual_ntd, settled.remaining_ntd) == (12000, 0)
    else:
        reread = app.preview_batch(batch, CorrelationId('advance-after-correction'))
        dispatches_original = (len(reread.dispatchable_rows) == 1
                               and reread.rows[0].target_identities == (subsidy_identity,))
        diagnostics = {}
        if not dispatches_original:
            from infrastructure.mysql.accounting_workspace_repository import (
                _load_existing_advance_correction,
            )
            evidence = corrected.reconciled_subsidy_evidence
            diagnostics = {
                'scheme': corrected.scheme,
                'scheme_conflict': corrected.scheme_conflict,
                'saved_scheme': corrected.subsidy_plan.selected_scheme,
                'gross': corrected.scheme_case_total_ntd,
                'stage_nominal': corrected.customer_amount_ntd,
                'received': evidence.customer_received if evidence is not None else None,
                'receipt_ambiguous': evidence.ambiguous if evidence is not None else None,
                'refund_proof': _load_existing_advance_correction(connection, _CASE_NO),
            }
        assert dispatches_original, (
            f'after correction the original Taishin source must still target {subsidy_identity}, actual rows: '
            f'{[(row.pending_reason, row.target_identities) for row in reread.rows]}; '
            f'synthetic fixture proof: {diagnostics}')
        bank_plan = reread
        apply_bank_batch()
        settled = next(item for item in workspace.query(_CASE_NO).client_items
                       if item.identity == subsidy_identity)
        assert (settled.actual_ntd, settled.remaining_ntd) == (12000, 0)

    # Verify the final database projection after both operations, not just
    # before the Taishin payout in the correction-first case.
    final_case = workspace.query(_CASE_NO)
    final_general = [item for item in final_case.client_items if item.obligation_type == 'refund']
    assert [(item.identity, item.expected_ntd, item.actual_ntd, item.remaining_ntd, item.due_date)
            for item in final_general] == [(refunds[0].identity, 2400, 0, 2400, '2026-11-15')]
    final_subsidy = [item for item in final_case.client_items if item.obligation_type == 'subsidy_return']
    assert [(item.identity, item.expected_ntd, item.actual_ntd, item.remaining_ntd, item.due_date)
            for item in final_subsidy] == [(subsidy_identity, 12000, 12000, 0, '2026-12-15')]
    assert final_case.reconciled_subsidy_evidence.customer_received == 26400
    assert sum(item.expected_ntd for item in final_case.staff_items
               if item.direction == 'payable' and item.summary_included) == 24000


def _advance_corrected_case(connection, monkeypatch, tmp_path, *, correct_fee=True):
    """Build a confirmed scheme-2 case; only the corrected variant adds a general refund."""
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication

    subsidy_fixture = runpy.run_path(str(Path(__file__).resolve().parents[4]
        / 'finance-import/subsystems/finance-import/integration/test_subsidy_confirmation_mysql.py'))
    subsidy_bank_source, application = subsidy_fixture['bank_source'], subsidy_fixture['application']
    pricing = PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection))
    change_fee(connection, 2400, 'advance-refund-order-original-floor-fee')
    facts, _ = pricing.query_case(_CASE_NO)
    pricing.apply_case(_CASE_NO, CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(40),
        HourlyRates(300, 300), HourlyRates(300, 300)), facts.revision, None,
        'synthetic-accounting', '補助計價', 'pricing-advance-refund-order')
    original = {item['payment_stage']: item for item in receipt_facts(connection)['obligations']}
    targets = tuple(item['obligation_identity'] for item in original.values()
                    if int(item['amount_due_ntd']) > 0)
    assert sum(int(x['amount_due_ntd']) for x in original.values()) == 26400
    receive(connection, bank_source(connection, 26400, targets), targets, 'advance-refund-order-receipt')
    cash_before = cash_snapshot(connection)
    with connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET status='服務中',actual_start_date='2026-10-01',"
                       "service_start_time='09:00:00',service_end_time='17:00:00',service_end_day_offset=0 "
                       "WHERE case_no=%s", (_CASE_NO,))
    connection.commit()
    _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 10))
    workspace = build_accounting_workspace(connection)
    plan_version = workspace.query(_CASE_NO).subsidy_plan.version
    plan = workspace.preview_subsidy_plan(_CASE_NO, 'advance', plan_version)
    assert plan.blocker is None, f'scheme-2 confirmation blocked: {plan.blocker}'
    workspace.save_subsidy_plan(_CASE_NO, 'advance', plan_version,
        'manual:advance-refund-order', 'synthetic-accounting', plan.fingerprint.value)
    confirmed = workspace.query(_CASE_NO)
    subsidy_returns = [item for item in confirmed.client_items if item.obligation_type == 'subsidy_return']
    assert [(item.expected_ntd, item.actual_ntd, item.remaining_ntd) for item in subsidy_returns] == [(12000, 0, 12000)]
    subsidy_identity = subsidy_returns[0].identity
    assert str(subsidy_returns[0].due_date) == '2026-12-15'

    app = application(connection)
    from api.dependencies import finance_import as finance_import_dependencies
    config = mysql_adapter._database_config_from_environment()
    database = connection.db.decode() if isinstance(connection.db, bytes) else connection.db
    assert config['host'] in {'127.0.0.1', 'localhost'} and database.startswith('lu_test_accounting_sync_')

    def isolated_bank_connection():
        return pymysql.connect(**{**config, 'database': database,
            'cursorclass': pymysql.cursors.DictCursor, 'charset': 'utf8mb4', 'autocommit': False})

    from subsystems.client_finance.virtual_account_resolution import resolve_case_virtual_account
    with connection.cursor() as cursor:
        case_account = resolve_case_virtual_account(cursor, _CASE_NO)
    assert case_account['result'] == 'resolved'
    assert case_account['virtual_account'] == '99781699115999'
    with monkeypatch.context() as patch:
        patch.setattr(finance_import_dependencies, 'get_connection', isolated_bank_connection)
        batch = subsidy_bank_source(connection, tmp_path, _CASE_NO, '', 'advance',
                                     cash=12000, transaction_date=date(2026, 12, 15),
                                     memo_override='HC' + case_account['virtual_account'][-6:])
    bank_plan = app.preview_batch(batch, CorrelationId('advance-refund-order-taishin'))
    assert len(bank_plan.dispatchable_rows) == 1
    assert bank_plan.rows[0].target_identities == (subsidy_identity,)

    if not correct_fee:
        assert not any(item.obligation_type == 'refund' for item in workspace.query(_CASE_NO).client_items)
        return {'workspace': workspace, 'app': app, 'batch': batch,
                'subsidy_identity': subsidy_identity, 'cash_before': cash_before}

    change_fee(connection, 0, 'advance-refund-order-remove-floor-fee', closed=True)
    corrected = workspace.query(_CASE_NO)
    assert corrected.subsidy_ntd == 12000
    assert sum(item.expected_ntd for item in corrected.staff_items
               if item.direction == 'payable' and item.summary_included) == 24000
    subsidy_returns = [item for item in corrected.client_items if item.obligation_type == 'subsidy_return']
    assert [(item.identity, item.expected_ntd, item.actual_ntd, item.remaining_ntd, item.due_date)
            for item in subsidy_returns] == [(subsidy_identity, 12000, 0, 12000, '2026-12-15')]
    refunds = [item for item in corrected.client_items if item.obligation_type == 'refund']
    assert [(item.expected_ntd, item.actual_ntd, item.remaining_ntd, item.due_date)
            for item in refunds] == [(2400, 0, 2400, '2026-11-15')]
    with connection.cursor() as cursor:
        cursor.execute("SELECT COALESCE(SUM(amount_ntd),0) total FROM client_ledger_entries "
                       "WHERE case_no=%s AND entry_type='receipt'", (_CASE_NO,))
        assert int(cursor.fetchone()['total']) == 26400
        cursor.execute("SELECT source_obligation_identity FROM client_obligations "
                       "WHERE obligation_identity=%s", (refunds[0].identity,))
        refund_source = cursor.fetchone()['source_obligation_identity']
    after_cash = cash_snapshot(connection)
    assert all(row in after_cash[table] for table, rows in cash_before.items() for row in rows)
    return {
        'workspace': workspace, 'app': app, 'batch': batch,
        'subsidy_identity': subsidy_identity, 'refund_identity': refunds[0].identity,
        'refund_source': refund_source, 'cash_before': cash_before,
    }


@pytest.mark.parametrize('connection', (10,), indirect=True)
def test_early_end_creates_refund_only_for_formally_received_surplus_advance_without_general_refund(
        connection, monkeypatch, tmp_path):
    """Without a general refund, pay the full scheme-2 subsidy on its own due date."""
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest

    case = _advance_corrected_case(connection, monkeypatch, tmp_path, correct_fee=False)
    workspace, app, batch = case['workspace'], case['app'], case['batch']
    identity = case['subsidy_identity']
    correlation = CorrelationId('advance-no-general-refund')
    plan = app.preview_batch(batch, correlation)
    assert len(plan.dispatchable_rows) == 1
    assert plan.rows[0].target_identities == (identity,)
    bank_row = int(plan.rows[0].row_identity.rsplit(':', 1)[-1])
    with connection.cursor() as cursor:
        cursor.execute("SELECT transaction_date,debit FROM finance_import_rows WHERE id=%s", (bank_row,))
        source = cursor.fetchone()
    assert (source['transaction_date'], int(source['debit'])) == (date(2026, 12, 15), 12000)
    request = FinanceImportApplyRequest(
        batch, ExpectedVersion(plan.batch_version), plan.fingerprint,
        IdempotencyKey('advance-no-general-refund'), ActorContext('synthetic-accounting'), '', correlation)
    assert app.apply_batch(request).reconciled_count == 1
    final = workspace.query(_CASE_NO)
    assert not any(item.obligation_type == 'refund' for item in final.client_items)
    [subsidy] = [item for item in final.client_items if item.obligation_type == 'subsidy_return']
    assert (subsidy.identity, subsidy.expected_ntd, subsidy.actual_ntd, subsidy.remaining_ntd, subsidy.due_date) == (
        identity, 12000, 12000, 0, '2026-12-15')
    assert final.reconciled_subsidy_evidence.customer_received == 26400
    final_cash = cash_snapshot(connection)
    assert all(row in final_cash[table] for table, rows in case['cash_before'].items() for row in rows)


def _sinopac_refund_bank_fact(connection, amount):
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) "
                       "VALUES ('sinopac','synthetic refund',1,1)")
        batch = cursor.lastrowid
        cursor.execute(
            "INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,"
            "debit,credit,direction,currency,memo,bank_references,warnings,raw_payload,classification_type) "
            "VALUES (%s,%s,'sinopac','2026-11-15',%s,NULL,'outgoing','TWD','HC115999雇主退款',%s,'[]','{}','client_refund')",
            (hashlib.sha256(uuid4().bytes).hexdigest(), batch, amount,
             json.dumps({'銷帳編號': '99781699115999'})))
        row = cursor.lastrowid
    connection.commit()
    return row


@pytest.mark.parametrize('connection', (10,), indirect=True)
@pytest.mark.parametrize(('sinopac_first', 'staff_payout_at'), [
    (True, None), (False, None),
    (True, 'first'), (True, 'middle'), (True, 'last'),
    (False, 'first'), (False, 'middle'), (False, 'last'),
])
def test_early_end_creates_refund_only_for_formally_received_surplus_advance_refund_payout_orders(
        connection, monkeypatch, tmp_path, sinopac_first, staff_payout_at):
    """Settle the Sinopac general refund and Taishin subsidy refund in both orders."""
    from api.dependencies.client_refund_reversal import ClientRefundReversalApplication
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType, ClientRefundPurpose
    from infrastructure.mysql.client_refund_reversal_repository import (
        ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
    )
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalError, ClientRefundReversalSelection,
        ClientRefundReversalWorkflow,
    )
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest

    case = _advance_corrected_case(connection, monkeypatch, tmp_path)
    workspace, app, batch = case['workspace'], case['app'], case['batch']
    subsidy_identity, refund_identity = case['subsidy_identity'], case['refund_identity']
    repository = MySqlClientRefundReversalRepository(connection)
    refund_app = ClientRefundReversalApplication(
        repository, ClientRefundReversalWorkflow(
            repository, lambda: ClientRefundReversalMySqlUnitOfWork(connection)))

    def sinopac_selection(row, purpose=ClientRefundPurpose.CUSTOMER_REFUND):
        return ClientRefundReversalSelection(
            _CASE_NO, ClientFinanceCorrectionType.REFUND, purpose,
            bank_fact_identities=(str(row),), obligation_identities=(refund_identity,))

    def assert_state(general_actual, general_remaining, subsidy_actual, subsidy_remaining):
        current = workspace.query(_CASE_NO)
        general = next(item for item in current.client_items if item.identity == refund_identity)
        subsidy = next(item for item in current.client_items if item.identity == subsidy_identity)
        assert (general.expected_ntd, general.actual_ntd, general.remaining_ntd, general.due_date) == (
            2400, general_actual, general_remaining, '2026-11-15')
        assert (subsidy.expected_ntd, subsidy.actual_ntd, subsidy.remaining_ntd, subsidy.due_date) == (
            12000, subsidy_actual, subsidy_remaining, '2026-12-15')
        assert current.reconciled_subsidy_evidence.customer_received == 26400
        assert sum(item.expected_ntd for item in current.staff_items
                   if item.direction == 'payable' and item.summary_included) == 24000
        with connection.cursor() as cursor:
            cursor.execute("SELECT COALESCE(SUM(amount_ntd),0) total FROM client_ledger_entries "
                           "WHERE case_no=%s AND entry_type='receipt'", (_CASE_NO,))
            assert int(cursor.fetchone()['total']) == 26400

    wrong_amount_row = _sinopac_refund_bank_fact(connection, 2000)
    before = cash_snapshot(connection)
    with pytest.raises(ClientRefundReversalError) as error:
        refund_app.preview(sinopac_selection(wrong_amount_row), CorrelationId('advance-sinopac-wrong-amount'))
    assert error.value.error.code == 'refund_requires_exact_settlement'
    assert cash_snapshot(connection) == before
    assert_state(0, 2400, 0, 12000)

    sinopac_row = _sinopac_refund_bank_fact(connection, 2400)
    before = cash_snapshot(connection)
    with pytest.raises(ClientRefundReversalError) as error:
        refund_app.preview(sinopac_selection(sinopac_row, ClientRefundPurpose.SUBSIDY_RETURN),
                           CorrelationId('advance-sinopac-wrong-purpose'))
    assert error.value.error.code == 'client_refund_recipient_account_ambiguous'
    assert cash_snapshot(connection) == before
    assert_state(0, 2400, 0, 12000)

    def apply_sinopac():
        selection = sinopac_selection(sinopac_row)
        preview = refund_app.preview(selection, CorrelationId('advance-sinopac-refund'))
        request = ClientRefundReversalApplyRequest(
            selection, ExpectedVersion(preview.account_version), preview.fingerprint,
            IdempotencyKey('advance-sinopac-refund:' + uuid4().hex),
            ActorContext('synthetic-accounting'), '核銷永豐一般退款',
            CorrelationId('advance-sinopac-refund'))
        receipt = refund_app.apply(request)
        assert receipt.affected_obligations == (refund_identity,)
        settled_snapshot = cash_snapshot(connection)
        assert refund_app.apply(request) == receipt
        assert cash_snapshot(connection) == settled_snapshot

        if sinopac_first and staff_payout_at == 'last':
            from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository
            from subsystems.finance_import.open_accounting_refresh import refresh_open_accounting

            report = refresh_open_accounting(MySqlOpenAccountingRefreshRepository(connection), actor="test-admin")
            assert report.failed_cases == 0
            general = next(item for item in workspace.query(_CASE_NO).client_items if item.identity == refund_identity)
            assert (general.due_date, general.actual_ntd, general.remaining_ntd) == ('2026-11-15', 2400, 0)
            assert cash_snapshot(connection) == settled_snapshot

    def apply_taishin():
        plan = app.preview_batch(batch, CorrelationId('advance-taishin-payout'))
        assert len(plan.dispatchable_rows) == 1, (
            f'original Taishin source must stay dispatchable, rows: '
            f'{[(row.pending_reason, row.target_identities) for row in plan.rows]}')
        assert plan.rows[0].target_identities == (subsidy_identity,)
        receipt = app.apply_batch(FinanceImportApplyRequest(
            batch, ExpectedVersion(plan.batch_version), plan.fingerprint,
            IdempotencyKey('advance-taishin-payout:' + uuid4().hex),
            ActorContext('synthetic-accounting'), '', CorrelationId('advance-taishin-payout')))
        assert receipt.reconciled_count == 1
        return int(plan.rows[0].row_identity.rsplit(':', 1)[-1])

    staff_paid = _settle_advance_staff_sinopac(connection, workspace) if staff_payout_at == 'first' else None
    if sinopac_first:
        apply_sinopac()
        assert_state(2400, 0, 0, 12000)
        if staff_payout_at == 'middle':
            staff_paid = _settle_advance_staff_sinopac(connection, workspace)
            assert_state(2400, 0, 0, 12000)
        taishin_row = apply_taishin()
    else:
        taishin_row = apply_taishin()
        assert_state(0, 2400, 12000, 0)
        if staff_payout_at == 'middle':
            staff_paid = _settle_advance_staff_sinopac(connection, workspace)
            assert_state(0, 2400, 12000, 0)
        apply_sinopac()
    assert_state(2400, 0, 12000, 0)
    if staff_payout_at == 'last':
        staff_paid = _settle_advance_staff_sinopac(connection, workspace)
        assert_state(2400, 0, 12000, 0)
    if staff_paid is not None:
        staff_identity, bank_row = staff_paid
        salary = next(item for item in workspace.query(_CASE_NO).staff_items if item.identity == staff_identity)
        assert (salary.expected_ntd, salary.actual_ntd, salary.remaining_ntd) == (24000, 24000, 0)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) count FROM client_ledger_entries "
                "WHERE case_no=%s AND finance_import_row_id=%s", (_CASE_NO, bank_row))
            assert int(cursor.fetchone()['count']) == 0

    final_cash = cash_snapshot(connection)
    assert all(row in final_cash[table] for table, rows in case['cash_before'].items() for row in rows)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT obligation_identity,source_obligation_identity,status,amount_due_ntd "
            "FROM client_obligations WHERE obligation_identity IN (%s,%s)",
            (refund_identity, subsidy_identity))
        obligations = {row['obligation_identity']: row for row in cursor.fetchall()}
        assert obligations[refund_identity]['source_obligation_identity'] == case['refund_source']
        assert obligations[refund_identity]['status'] == 'settled'
        assert int(obligations[refund_identity]['amount_due_ntd']) == 0
        assert obligations[subsidy_identity]['status'] == 'settled'
        assert int(obligations[subsidy_identity]['amount_due_ntd']) == 0
        cursor.execute(
            "SELECT e.entry_type,e.amount_ntd,e.finance_import_row_id,a.obligation_identity "
            "FROM client_ledger_entries e JOIN client_ledger_obligation_allocations a "
            "ON a.ledger_entry_id=e.id WHERE e.case_no=%s AND e.finance_import_row_id IN (%s,%s) "
            "ORDER BY e.id", (_CASE_NO, sinopac_row, taishin_row))
        allocations = cursor.fetchall()
    assert [(row['entry_type'], int(row['amount_ntd']), int(row['finance_import_row_id']),
             row['obligation_identity']) for row in allocations if row['finance_import_row_id'] == sinopac_row] == [
        ('refund', 2400, sinopac_row, refund_identity)]
    assert [(int(row['amount_ntd']), int(row['finance_import_row_id']), row['obligation_identity'])
            for row in allocations if row['finance_import_row_id'] == taishin_row] == [
        (12000, taishin_row, subsidy_identity)]


def _settle_advance_staff_sinopac(connection, workspace):
    """Reconcile the actual formal staff obligation via the existing Sinopac owner."""
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutCandidate
    from subsystems.staff_payables.payout_reconciliation import (
        StaffPayoutApplyRequest, StaffPayoutEventType, StaffPayoutSelection,
    )

    [item] = [item for item in workspace.query(_CASE_NO).staff_items
              if item.direction == 'payable' and item.summary_included and item.remaining_ntd > 0]
    assert (item.expected_ntd, item.actual_ntd, item.remaining_ntd) == (24000, 0, 24000)
    assert item.due_date == '2026-11-15'
    bank = runpy.run_path(str(Path(__file__).resolve().parents[4]
        / 'staff-payables/subsystems/staff-payables/integration/test_historical_payroll_reconciliation_decoupling_mysql.py'))
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT s.id,s.name FROM staff_obligations o JOIN staff s ON s.id=o.staff_id "
            "WHERE o.case_no=%s AND o.obligation_identity=%s", (_CASE_NO, item.identity))
        staff = cursor.fetchone()
        staff_id = int(staff['id'])
        batch_id = bank['_seed_bank_batch'](cursor)
        bank_row = bank['_seed_bank_row'](
            cursor, batch_id=batch_id, format_id='sinopac', direction='outgoing',
            amount_ntd=24000, tx_date=date(2026, 11, 15), counterparty_name=staff['name'],
            memo='薪資 HC115999', classification_type='staff_payout', disposition='manual_review',
            reason='outgoing_staff_payout_missing_obligation', matched_staff_id=staff_id)
    connection.commit()
    app = build_staff_payout_application(connection)
    selection = StaffPayoutSelection(
        StaffPayoutEventType.PAYOUT, (str(bank_row),), (item.identity,))
    correlation = CorrelationId('advance-staff-sinopac')
    preview = app.preview(selection, correlation)
    assert isinstance(preview.candidate, StaffPayoutCandidate)
    assert preview.candidate.obligation_total.amount == 24000
    assert preview.candidate.bank_total.amount == 24000
    request = StaffPayoutApplyRequest(
        selection, ExpectedVersion(preview.staff_payables_version),
        ExpectedVersion(preview.bank_facts_version), preview.fingerprint,
        IdempotencyKey('advance-staff-sinopac'), ActorContext('synthetic-accounting'),
        '核銷本案月嫂薪資', correlation)
    receipt = app.apply(request)
    assert receipt.resulting_status.value == 'completed'
    assert app.apply(request) == receipt
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) count FROM staff_payout_events "
            "WHERE event_type='payout' AND finance_import_row_id=%s", (bank_row,))
        assert int(cursor.fetchone()['count']) == 1
    return item.identity, bank_row


@pytest.mark.parametrize('connection', [18], indirect=True)
@pytest.mark.parametrize(
    ('save_before_final_shift', 'has_waived_refund', 'has_receipt'),
    [(False, False, True), (True, False, True), (False, True, True), (True, False, False)],
    ids=('after-last-shift', 'before-last-shift', 'prior-manual-waiver', 'before-last-shift-unpaid'),
)
def test_early_end_settles_paid_deposit_on_full_subsidy(
        connection, monkeypatch, save_before_final_shift, has_waived_refund, has_receipt):
    from decimal import Decimal
    from domains.client_finance.obligation_planning import build_client_finance_terms_candidate
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule, PricingPolicy
    from infrastructure.mysql.accounts_payable_export_sources import MySqlClientRefundExportSource
    from infrastructure.mysql.client_finance_terms_writer import persist_client_finance_terms_impact
    from infrastructure.mysql.order_terms_read_model import load_calculable_client_finance_facts, select_order
    from subsystems.client_finance.pricing_configuration import pricing_payload
    from subsystems.orders.terms_workflow import ClientFinanceImpactPersistenceCommand
    from subsystems.staff_payables.accounts_payable_export import aggregate_accounts_payable_rows

    # Bind an original policy and materialize the initial client stages. This
    # fixture concerns an existing deposit before Payroll creates a payable.
    rates = HourlyRates(150, 150)
    policy = PricingPolicy(date(2026, 9, 1), (
        CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(40), rates, rates),
        CasePricingTerms('補助市民', IdentityRule.SOCIAL, Decimal(40), rates, rates, deposit_service_days=5),
        CasePricingTerms('非市民', IdentityRule.NON_CITIZEN, Decimal(0), rates, rates),
    ), rates, rates)
    with connection.cursor() as cursor:
        cursor.execute("UPDATE clients SET identity_status='補助市民' WHERE case_no=%s", (_CASE_NO,))
        cursor.execute(
            "INSERT INTO beclass_records(bound_case_no,record_origin,refund_bank_code,refund_account_no) "
            "VALUES(%s,'admin_manual','0040000','000001')", (_CASE_NO,),
        )
        cursor.execute("UPDATE orders SET status='服務中',actual_start_date='2026-10-01',"
                       "service_start_time='09:00:00',service_end_time='17:00:00',service_end_day_offset=0 "
                       "WHERE case_no=%s", (_CASE_NO,))
        cursor.execute("SELECT COALESCE(MAX(id),0)+1 AS id FROM accounting_pricing_policies")
        policy_id = cursor.fetchone()['id']
        cursor.execute(
            "INSERT INTO accounting_pricing_policies(id,effective_on,policy_json,actor,reason,created_at_utc) "
            "VALUES(%s,%s,%s,'synthetic','initial pricing',UTC_TIMESTAMP(6))",
            (policy_id, policy.effective_on, json.dumps(pricing_payload(policy))),
        )
        cursor.execute(
            "UPDATE orders SET pricing_policy_id=%s WHERE case_no=%s",
            (policy_id, _CASE_NO),
        )
        finance, _ = load_calculable_client_finance_facts(cursor, select_order(cursor, _CASE_NO, lock=True), lock=True)
        assert finance is not None
        candidate = build_client_finance_terms_candidate(finance, 'full-subsidy-original-terms')
        persist_client_finance_terms_impact(cursor, ClientFinanceImpactPersistenceCommand(
            candidate, IdempotencyKey('full-subsidy-original-terms'), ActorContext('synthetic'),
            'initial pricing', CorrelationId('full-subsidy-original-terms'), 'case-pricing', policy_id,
        ))
    connection.commit()

    workspace = build_accounting_workspace(connection)
    original = {item['payment_stage']: item for item in receipt_facts(connection)['obligations']}
    assert original['deposit']['amount_due_ntd'] == 6000
    assert original['first']['amount_due_ntd'] == 9600
    deposit = original['deposit']['obligation_identity']
    first = original['first']['obligation_identity']
    if has_receipt:
        bank_row = bank_source(connection, 6000, (deposit,))
        receive(connection, bank_row, (deposit,), 'full-subsidy-original-deposit')
    cash_before = cash_snapshot(connection)
    plan = workspace.preview_subsidy_plan(_CASE_NO, 'split', 0)
    assert plan.blocker is None
    workspace.save_subsidy_plan(_CASE_NO, 'split', 0,
        'initial-split', 'synthetic', plan.fingerprint.value)

    refund_id = 'client-correction:synthetic-waived'
    if has_waived_refund:
        from infrastructure.mysql.client_difference_repository import (
            MySqlClientDifferenceRepository,
            _obligation_event,
        )
        from subsystems.client_finance.difference_resolution import (
            ClientDifferenceCommand,
        )

        repo = MySqlClientDifferenceRepository(connection)
        with connection.cursor() as cursor:
            paid_stage = {'case_no': _CASE_NO, 'due_date': date(2026, 11, 15)}
            version = repo.query(_CASE_NO).version
            event = _obligation_event(cursor, paid_stage, refund_id, 'refund', 'payable_to_client', 0, 2000,
                                      'waiver-fixture', 'synthetic', 'original general refund', version + 1, deposit)
            cursor.execute("INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,projection_version) "
                "VALUES(%s,%s,'refund','payable_to_client',%s,2000,'2026-11-15','open',%s,%s)", (refund_id, _CASE_NO, deposit, event, version))
        connection.commit()
        with MySqlUnitOfWork(connection) as uow:
            repo.apply(ClientDifferenceCommand(_CASE_NO, refund_id, 'close_refund', 2000, '人工確認不用再退', version,
                                               'waiver-fixture-close', 'synthetic'))
            uow.commit()
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,amount_due_ntd FROM client_obligations WHERE obligation_identity=%s", (refund_id,))
            assert cursor.fetchone() == {'status':'settled','amount_due_ntd':0}

    workflow = terms_workflow(connection, now=datetime(2026, 10, 5,
        12 if save_before_final_shift else 18, tzinfo=TAIPEI_TIME_ZONE))
    repository = MySqlOrderTermsRepository(connection)
    original_assignment, = repository.load_for_query(_CASE_NO).assignments

    def change_days(count: int, key: str):
        facts = repository.load_for_query(_CASE_NO)
        assignment_id, = (segment.assignment_id for segment in facts.assignments)
        dates = tuple(date(2026, 10, 1) + timedelta(days=day) for day in range(count))
        proposed = replace(facts.registry.order.terms, service_days=count)
        replacement = _ServiceReplacement(replacement_service_dates=dates, replacement_allocations=((assignment_id, count),),
            replacement_assignment_dates=((assignment_id, dates),), allow_started_service_change=True)
        preview = workflow.preview(_CASE_NO, proposed, **replacement)
        request = OrderTermsApplyRequest(_CASE_NO, proposed, ExpectedVersion(preview.order_version),
            ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
            ExpectedVersion(preview.payroll_version), preview.fingerprint, IdempotencyKey(key),
            ActorContext('synthetic'), '確認服務天數', CorrelationId(key), **replacement)
        return preview, request

    preview, request = change_days(5, 'shorten-into-full-subsidy')
    if not has_receipt:
        assert workflow.apply(request).case_no == _CASE_NO
        assert not any(item.obligation_type == 'refund' for item in workspace.query(_CASE_NO).client_items)
        _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 5))
        confirmed = workspace.query(_CASE_NO)
        assert confirmed.full_subsidy and confirmed.customer_amount_ntd == 0
        assert not any(item.obligation_type == 'refund' for item in confirmed.client_items)
        assert cash_snapshot(connection) == cash_before
        return
    if has_waived_refund:
        assert preview.client_finance_impact is None
        assert preview.accounting_freeze_reminder is not None
        receipt = workflow.apply(request)
        assert workflow.apply(request) == receipt
        _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 5))
        confirmed = workspace.query(_CASE_NO)
        assert 'client_cash_requires_review' in confirmed.accounting_pending_reasons
        assert workspace.preview_subsidy_plan(_CASE_NO, 'split', confirmed.subsidy_plan.version).blocker == (
            'full_subsidy_scheme_source_conflict'
        )
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,amount_due_ntd FROM client_obligations WHERE obligation_identity=%s",
                           (refund_id,))
            assert cursor.fetchone() == {'status': 'settled', 'amount_due_ntd': 0}
            cursor.execute("SELECT amount_due_ntd FROM client_obligations WHERE obligation_identity=%s", (first,))
            assert cursor.fetchone()['amount_due_ntd'] == 9600
            cursor.execute("SELECT COUNT(*) n FROM client_obligations WHERE case_no=%s AND "
                           "obligation_type='refund' AND status='open'", (_CASE_NO,))
            assert cursor.fetchone()['n'] == 0
        assert cash_snapshot(connection) == cash_before
        return

    assert preview.client_finance_impact is not None
    assert preview.payroll_impact is not None
    assert preview.early_end_accounting_reconciled
    assert preview.payroll_impact.early_end_funding_deferred
    settlement = preview.client_finance_impact.full_subsidy_cash_settlement
    assert settlement is not None
    assert (settlement.before_unpaid_receivable_ntd, settlement.after_unpaid_receivable_ntd) == (9600, 0)
    assert (settlement.before_open_general_refund_ntd, settlement.after_open_general_refund_ntd) == (0, 6000)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    replacement_assignment, = repository.load_for_query(_CASE_NO).assignments
    assert replacement_assignment.assignment_id != original_assignment.assignment_id
    actual_staff, _ = query_case_staff_accounting(connection, _CASE_NO)
    assert sum(item.expected_ntd for item in actual_staff if item.direction == 'payable' and item.summary_included) == (
        preview.payroll_impact.payroll.total_payable.amount
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT amount_due_ntd FROM client_obligations WHERE obligation_identity=%s", (first,))
        assert cursor.fetchone()['amount_due_ntd'] == 0
        cursor.execute(
            "SELECT policy_version,policy_kind,hourly_rate_ntd "
            "FROM assignment_payroll_rate_snapshots WHERE assignment_id IN (%s,%s)",
            (original_assignment.assignment_id, replacement_assignment.assignment_id),
        )
        original_rate, replacement_rate = cursor.fetchall()
        assert replacement_rate == original_rate
    if save_before_final_shift:
        pending = workspace.query(_CASE_NO)
        assert 'client_cash_requires_review' in pending.accounting_pending_reasons
        assert not any(item.obligation_type == 'refund' for item in pending.client_items)
        assert workspace.preview_subsidy_plan(_CASE_NO, 'split', pending.subsidy_plan.version).blocker == (
            'full_subsidy_scheme_source_conflict'
        )
    else:
        immediate, = [item for item in workspace.query(_CASE_NO).client_items if item.obligation_type == 'refund']
        assert immediate.remaining_ntd == 6000
        restore_preview, restore = change_days(18, 'restore-service-days')
        assert restore_preview.started_service_accounting_reconciled
        # The selected scheme is still the old confirmation-only split. A
        # restored partial service may reprice payroll, but must not create
        # funding that was deliberately left unestablished at the prior save.
        assert restore_preview.payroll_impact.early_end_funding_deferred
        workflow.apply(restore)

        def assert_pending_funding_readback(expected_staff_total):
            actual_staff, _ = query_case_staff_accounting(connection, _CASE_NO)
            assert sum(item.expected_ntd for item in actual_staff
                       if item.direction == 'payable' and item.summary_included) == expected_staff_total
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) n FROM staff_obligation_installments i JOIN staff_obligations o "
                    "ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s AND o.status<>'cancelled' "
                    "AND i.funding_kind='subsidy' AND i.amount_ntd>0", (_CASE_NO,),
                )
                assert cursor.fetchone()['n'] == 0
                cursor.execute("SELECT result_snapshot FROM order_terms_apply_receipts WHERE case_no=%s "
                               "ORDER BY id DESC LIMIT 1", (_CASE_NO,))
                snapshot = json.loads(cursor.fetchone()['result_snapshot'])
                assert snapshot["unestablished_split_funding_deferred"] == {
                    "scheme_version": workspace.query(_CASE_NO).subsidy_plan.version,
                }

        assert_pending_funding_readback(18 * 8 * 150)
        repeat_preview, repeat = change_days(5, 'shorten-into-full-subsidy-again')
        assert repeat_preview.payroll_impact.early_end_funding_deferred
        repeat_receipt = workflow.apply(repeat)
        assert_pending_funding_readback(6000)
        assert workflow.apply(repeat) == repeat_receipt
        repeated, = [item for item in workspace.query(_CASE_NO).client_items if item.obligation_type == 'refund']
        assert repeated.identity == immediate.identity and repeated.remaining_ntd == 6000

    _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 5))
    confirmed = workspace.query(_CASE_NO)
    assert confirmed.full_subsidy and confirmed.customer_amount_ntd == 0
    assert 'client_cash_requires_review' not in confirmed.accounting_pending_reasons
    original_deposit, = [item for item in confirmed.client_items if item.identity == deposit]
    assert original_deposit.actual_ntd == 6000
    refund, = [item for item in confirmed.client_items if item.obligation_type == 'refund']
    assert refund.remaining_ntd == refund.expected_ntd == 6000
    assert cash_snapshot(connection) == cash_before
    # Service completion must keep the corrected principal while the full
    # subsidy route remains unassigned until a fresh explicit confirmation.
    assert sum(item.expected_ntd for item in confirmed.staff_items
               if item.direction == 'payable' and item.summary_included) == 6000
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) n FROM staff_obligation_installments i JOIN staff_obligations o "
            "ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s AND o.status<>'cancelled' "
            "AND i.funding_kind='subsidy' AND i.amount_ntd>0", (_CASE_NO,),
        )
        assert cursor.fetchone()['n'] == 0
    version = confirmed.subsidy_plan.version
    advance = workspace.preview_subsidy_plan(_CASE_NO, 'advance', version)
    assert advance.blocker == 'full_subsidy_advance_not_allowed'
    direct = workspace.preview_subsidy_plan(_CASE_NO, 'direct', version)
    assert direct.blocker is None
    split = workspace.preview_subsidy_plan(_CASE_NO, 'split', version)
    assert split.blocker is None
    assert workspace.save_subsidy_plan(_CASE_NO, 'split', version,
        'reconfirm-split', 'synthetic', split.fingerprint.value).plan.selected_scheme == 'split'
    exported, = [item for item in MySqlClientRefundExportSource(connection).load(date(2026, 11, 15))
                 if item.case_no == _CASE_NO]
    assert exported.refund_type == 'customer_refund' and exported.amount.amount == 6000
    export_row, = aggregate_accounts_payable_rows((), (exported,))
    assert export_row.payment_type == 'client_refund' and export_row.amount.amount == 6000


def _finish_service_via_durable_worker(connection, monkeypatch, expected_end):
    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.order_auto_completion_job_repository import MySqlDueOrderAutoCompletionRepository
    from subsystems.jobs.command_application import DurableJobCommandApplication
    from subsystems.jobs.durable_job_worker import DurableJobWorker
    from subsystems.orders.auto_completion_job_dispatch import AutoCompletionJobDispatcher

    config = mysql_adapter._database_config_from_environment()
    database = connection.db.decode() if isinstance(connection.db, bytes) else connection.db
    assert database.startswith('lu_test_accounting_sync_')

    def isolated_connection():
        return pymysql.connect(**{**config, 'database': database, 'cursorclass': pymysql.cursors.DictCursor,
                                  'charset': 'utf8mb4', 'autocommit': False})

    repository = BackgroundJobRepository(connection)
    dispatcher = AutoCompletionJobDispatcher(MySqlDueOrderAutoCompletionRepository(connection),
        DurableJobCommandApplication(repository, connection))
    today = datetime.combine(expected_end + timedelta(days=1), datetime.min.time(), tzinfo=TAIPEI_TIME_ZONE)
    dispatch = dispatcher.dispatch_due_orders(today)
    assert dispatch.scanned_count == dispatch.enqueued_count == 1
    with monkeypatch.context() as patch:
        patch.setattr(mysql_adapter, 'get_connection', isolated_connection)
        worker = DurableJobWorker(repository, connection, default_job_handlers(), 'split-deposit-only', retry_delay_seconds=0)
        assert worker.recover_and_run_once() is True
    with connection.cursor() as cursor:
        cursor.execute('SELECT status,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone() == {'status': '訂單完成', 'actual_end_date': expected_end}
    assert dispatcher.dispatch_due_orders(today).scanned_count == 0


def _finish_yesterdays_service_via_durable_worker(connection, monkeypatch):
    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from infrastructure.mysql.order_auto_completion_job_repository import MySqlDueOrderAutoCompletionRepository
    from subsystems.jobs.command_application import DurableJobCommandApplication
    from subsystems.jobs.durable_job_worker import DurableJobWorker
    from subsystems.orders.auto_completion_job_dispatch import AutoCompletionJobDispatcher

    config = mysql_adapter._database_config_from_environment()
    database = connection.db.decode() if isinstance(connection.db, bytes) else connection.db
    assert database.startswith('lu_test_accounting_sync_')

    def isolated_connection():
        return pymysql.connect(**{**config, 'database':database, 'cursorclass':pymysql.cursors.DictCursor,
                                  'charset':'utf8mb4', 'autocommit':False})

    repository = BackgroundJobRepository(connection)
    dispatcher = AutoCompletionJobDispatcher(MySqlDueOrderAutoCompletionRepository(connection),
        DurableJobCommandApplication(repository, connection))
    today = datetime(2026,10,3,12,tzinfo=TAIPEI_TIME_ZONE)
    before_completion = _early_end_diagnostic(connection)
    dispatch = dispatcher.dispatch_due_orders(today)
    assert dispatch.scanned_count == dispatch.enqueued_count == 1
    with monkeypatch.context() as patch:
        patch.setattr(mysql_adapter, 'get_connection', isolated_connection)
        worker = DurableJobWorker(repository, connection, default_job_handlers(), 'early-end-catchup', retry_delay_seconds=0)
        assert worker.recover_and_run_once() is True
    with connection.cursor() as cursor:
        cursor.execute('SELECT status,error_payload,receipt_payload FROM background_jobs')
        job_results = cursor.fetchall()
        diagnostic = {
            'before_completion': before_completion,
            'after_completion': _early_end_diagnostic(connection),
            'jobs': job_results,
        }
        cursor.execute('SELECT status,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone() == {'status':'訂單完成', 'actual_end_date':date(2026,10,2)}, diagnostic
        cursor.execute('SELECT status FROM background_jobs')
        assert [row['status'] for row in cursor.fetchall()] == ['succeeded'], diagnostic
        cursor.execute('SELECT COUNT(*) AS count FROM order_auto_completion_apply_receipts WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone()['count'] == 1
    assert dispatcher.dispatch_due_orders(today).scanned_count == 0


def _early_end_diagnostic(connection):
    """Read only synthetic owner facts so a failed durable command remains diagnosable."""
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository

    state = {}
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT status,lifecycle_version,service_days,actual_start_date,actual_end_date,staff_payment_due_date '
            'FROM orders WHERE case_no=%s', (_CASE_NO,),
        )
        state['order'] = cursor.fetchone()
        cursor.execute(
            'SELECT o.obligation_identity,o.assignment_id,o.payroll_version,o.direction,o.status,'
            'o.amount_due_ntd,o.source_obligation_identity,p.net_paid_ntd,p.status AS payout_status,'
            'c.effective_ntd,c.settlement_base_ntd '
            'FROM staff_obligations o '
            'LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity '
            'LEFT JOIN payroll_amount_controls c ON c.obligation_identity=o.obligation_identity '
            'WHERE o.case_no=%s ORDER BY o.obligation_identity', (_CASE_NO,),
        )
        state['staff_obligations'] = cursor.fetchall()
        cursor.execute(
            'SELECT id,staff_id,generation_id,status FROM case_staff_assignments '
            'WHERE case_no=%s ORDER BY id', (_CASE_NO,),
        )
        state['assignments'] = cursor.fetchall()
    try:
        state['rebuild_facts'] = repr(MySqlPayrollRebuildRepository(connection).load(_CASE_NO, for_update=False))
    except (ValueError, TypeError, RuntimeError) as error:
        state['rebuild_facts_error'] = f'{type(error).__name__}: {error}'
    return json.loads(json.dumps(state, default=str))


def _assert_early_end_core_stages(connection, *, client_settled):
    from infrastructure.mysql.orders_stage_projection_repository import MySqlOrdersStageProjectionRepository
    from subsystems.orders.core_stage_projection_query import project_core_stage_timeline
    from subsystems.orders.stage_projection_query import OrderStageProjectionQueryService, StageProjectionQuery

    page = OrderStageProjectionQueryService(MySqlOrdersStageProjectionRepository(connection),
        FixedBusinessClock(datetime(2026,10,3,12,tzinfo=TAIPEI_TIME_ZONE))).query(StageProjectionQuery(20))
    timeline = project_core_stage_timeline(next(item for item in page.items if item.case_no == _CASE_NO))
    stages = {stage.code: stage for stage in timeline.core_stages}
    assert timeline.lifecycle_status.value == '訂單完成'
    assert stages['service_completion'].status == 'completed'
    assert (stages['client_settlement'].status == 'completed') is client_settled
    assert stages['staff_payout'].status != 'completed'
    assert timeline.current_core_stage_code == ('staff_payout' if client_settled else 'client_settlement')


def _assert_early_end_monthly_payable(connection):
    """The completed case remains available in its official staff payment month."""
    from domains.payroll.monthly_aggregation import MonthlyPayrollDirection
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository

    with connection.cursor() as cursor:
        cursor.execute('SELECT staff_payment_due_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        due_date = cursor.fetchone()['staff_payment_due_date']
        cursor.execute(
            "SELECT DISTINCT staff_id FROM staff_obligations WHERE case_no=%s "
            "AND direction='payable_to_staff' AND status='open' ORDER BY staff_id",
            (_CASE_NO,),
        )
        staff_ids = tuple(row['staff_id'] for row in cursor.fetchall())
    assert isinstance(due_date, date), _early_end_diagnostic(connection)
    assert len(staff_ids) == 1, _early_end_diagnostic(connection)
    summary = MySqlPayrollRebuildRepository(connection).query_staff_month(
        staff_ids[0], due_date.year, due_date.month,
    )
    case_payables = tuple(
        item for item in summary.obligations
        if item.case_no == _CASE_NO and item.direction is MonthlyPayrollDirection.PAYABLE_TO_STAFF
    )
    assert sum(item.amount_due.amount for item in case_payables) == 5800, {
        'staff_payment_due_date': str(due_date),
        'monthly_summary': repr(summary),
        'owner_facts': _early_end_diagnostic(connection),
    }


@pytest.mark.parametrize('connection', (11,), indirect=True)
def test_unpaid_confirmed_split_survives_formal_terms_and_completion(connection, monkeypatch):
    from decimal import Decimal
    from subsystems.orders.terms_workflow import OrderTermsReceipt
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.accounting_freeze import is_case_accounting_intervened
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication

    pricing = PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    facts, _ = pricing.query_case(_CASE_NO)
    pricing.apply_case(
        _CASE_NO, CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(40), HourlyRates(300, 300), HourlyRates(300, 300)),
        facts.revision, None, 'synthetic-accounting', '初始計價', 'unpaid-confirmed-split-pricing',
    )
    workspace = build_accounting_workspace(connection)
    (original_payable,) = tuple(item for item in workspace.query(_CASE_NO).staff_items if item.summary_included)
    assert original_payable.expected_ntd == 26400
    MySqlAccountingWorkspaceState(connection).append_subsidy_plan(
        _CASE_NO, 1, 'split', 'synthetic-accounting', 'unpaid-confirmed-split-plan',
    )
    with connection.cursor() as cursor:
        cursor.executemany(
            'INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) '
            'VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE amount_ntd=VALUES(amount_ntd),due_date=VALUES(due_date)',
            (
                (original_payable.identity, 'client', 14400, date(2026, 11, 15)),
                (original_payable.identity, 'subsidy', 12000, date(2026, 12, 15)),
            ),
        )
        assert not is_case_accounting_intervened(cursor, _CASE_NO, lock=True)
    connection.commit()
    cash = cash_snapshot(connection)

    def assert_split(total):
        case = workspace.query(_CASE_NO)
        assert case.subsidy_plan is not None and case.subsidy_plan.selected_scheme == 'split'
        stages = tuple(item for item in case.client_items if item.payment_stage in {'deposit', 'first', 'second'})
        assert sum(item.expected_ntd for item in stages) == total
        assert case.unallocated_service_difference_ntd in (None, 0)
        (payable,) = tuple(item for item in case.staff_items if item.summary_included and item.direction == 'payable')
        assert payable.expected_ntd == total
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT o.amount_due_ntd,i.funding_kind,i.amount_ntd FROM staff_obligations o '
                'JOIN staff_obligation_installments i ON i.obligation_identity=o.obligation_identity '
                'WHERE o.obligation_identity=%s AND o.status=\'open\' ORDER BY i.funding_kind',
                (payable.identity,),
            )
            rows = cursor.fetchall()
        subsidy = int(case.subsidy_ntd)
        assert [(item['funding_kind'], item['amount_ntd']) for item in rows] == [('client', total - subsidy), ('subsidy', subsidy)]
        assert all(item['amount_due_ntd'] == total for item in rows)
        assert cash_snapshot(connection) == cash

    assert_split(26400)
    fee = change_fee(connection, 1500, 'unpaid-confirmed-split-floor')
    assert isinstance(fee, OrderTermsReceipt)
    assert fee.accounting_freeze_reminder is None
    assert_split(27900)
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE orders SET status='服務中',actual_start_date='2026-10-01',service_start_time='09:00:00',"
            "service_end_time='17:00:00',service_end_day_offset=0 WHERE case_no=%s",
            (_CASE_NO,),
        )
        cursor.execute(
            'SELECT a.id FROM case_staff_assignments a JOIN scheduling_aggregates s '
            'ON s.case_no=a.case_no AND s.effective_generation_id=a.generation_id WHERE a.case_no=%s',
            (_CASE_NO,),
        )
        assignment_id = int(cursor.fetchone()['id'])
    connection.commit()

    repository = MySqlOrderTermsRepository(connection)
    original = repository.load_for_query(_CASE_NO).registry.order.terms
    proposed = replace(original, service_days=6)
    days = tuple(date(2026, 10, 1) + timedelta(days=index) for index in range(6))
    allocations = ((assignment_id, 6),)
    assignment_dates = ((assignment_id, days),)
    workflow = terms_workflow(connection, now=datetime(2026, 10, 7, 12, tzinfo=TAIPEI_TIME_ZONE))
    preview = workflow.preview(
        _CASE_NO, proposed, replacement_service_dates=days, replacement_allocations=allocations,
        replacement_assignment_dates=assignment_dates, allow_started_service_change=True,
    )
    assert preview.accounting_freeze_reminder is None
    assert preview.client_finance_impact is not None and preview.payroll_impact is not None
    key = 'unpaid-confirmed-split-shortening'
    workflow.apply(OrderTermsApplyRequest(
        _CASE_NO, proposed, ExpectedVersion(preview.order_version), ExpectedVersion(preview.scheduling_version),
        ExpectedVersion(preview.client_finance_version), ExpectedVersion(preview.payroll_version),
        preview.fingerprint, IdempotencyKey(key), ActorContext('synthetic-accounting'), '確認六天後完工',
        CorrelationId(key), replacement_service_dates=days, replacement_allocations=allocations,
        replacement_assignment_dates=assignment_dates, allow_started_service_change=True,
    ))
    assert_split(15900)
    _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 6))
    assert_split(15900)


def test_unpaid_due_date_backfill_is_repeatable_and_never_changes_amounts(connection):
    from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates

    change_fee(connection, 1500, "initialize-payroll-for-date-backfill")
    cash = cash_snapshot(connection)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT obligation_identity,amount_due_ntd FROM staff_obligations WHERE case_no=%s "
            "AND obligation_kind='service_pay' AND status='open'",
            (_CASE_NO,),
        )
        payable = cursor.fetchone()
        assert payable is not None
        identity = payable["obligation_identity"]
        original = payable["amount_due_ntd"]
        cursor.execute("UPDATE orders SET staff_payment_due_date=NULL WHERE case_no=%s", (_CASE_NO,))
        cursor.execute("UPDATE staff_obligations SET due_date=NULL WHERE obligation_identity=%s", (identity,))
        projected = sync_unpaid_case_due_dates(cursor, _CASE_NO, only_missing=True, dry_run=True)
        assert projected.orders == 1 and projected.staff_obligations == 1
        cursor.execute("SELECT staff_payment_due_date FROM orders WHERE case_no=%s", (_CASE_NO,))
        assert cursor.fetchone()["staff_payment_due_date"] is None
        assert sync_unpaid_case_due_dates(cursor, _CASE_NO, only_missing=True) == projected
        cursor.execute(
            "SELECT p.due_date,p.amount_due_ntd,o.staff_payment_due_date FROM staff_obligations p "
            "JOIN orders o ON o.case_no=p.case_no WHERE p.obligation_identity=%s",
            (identity,),
        )
        assert cursor.fetchone() == {
            "due_date": date(2026, 11, 15), "amount_due_ntd": original,
            "staff_payment_due_date": date(2026, 11, 15),
        }
        assert not any(vars(sync_unpaid_case_due_dates(cursor, _CASE_NO, only_missing=True)).values())

        # Missing dates alone are repairable, but a staff owner's manual
        # override also protects dates from later automatic maintenance.
        cursor.execute(
            "INSERT INTO payroll_amount_controls "
            "(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
            "VALUES(%s,%s,'manual',%s,%s) ON DUPLICATE KEY UPDATE amount_mode='manual'",
            (identity, _CASE_NO, original, original),
        )
        cursor.execute("UPDATE orders SET staff_payment_due_date=NULL WHERE case_no=%s", (_CASE_NO,))
        cursor.execute("UPDATE staff_obligations SET due_date=NULL WHERE obligation_identity=%s", (identity,))
        guarded = sync_unpaid_case_due_dates(cursor, _CASE_NO, only_missing=True)
        assert guarded.orders == guarded.staff_obligations == guarded.installments == 0
        cursor.execute("SELECT due_date,amount_due_ntd FROM staff_obligations WHERE obligation_identity=%s", (identity,))
        assert cursor.fetchone() == {"due_date": None, "amount_due_ntd": original}
    assert cash_snapshot(connection) == cash


def test_refresh_open_http_repairs_dates_but_never_writes_root_closed_paid_or_inactive_rows(connection):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.dependencies.admin_auth import AdminPrincipal, require_admin
    from api.routes.open_accounting_refresh import get_open_accounting_refresh_repository, router
    from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository

    change_fee(connection, 1500, "initialize-payroll-for-open-refresh")
    cash = cash_snapshot(connection)
    with connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET staff_payment_due_date=NULL WHERE case_no=%s", (_CASE_NO,))
        cursor.execute(
            "UPDATE staff_obligations SET due_date=NULL WHERE case_no=%s AND status='open'", (_CASE_NO,),
        )
    connection.commit()
    repo = MySqlOpenAccountingRefreshRepository(connection)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(
        None, "acceptance", "Acceptance", "viewer", capabilities=frozenset({"system.administration"}),
    )
    app.dependency_overrides[get_open_accounting_refresh_repository] = lambda: repo

    def dates():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.staff_payment_due_date,s.due_date,s.amount_due_ntd,s.status FROM orders o "
                "JOIN staff_obligations s ON s.case_no=o.case_no WHERE o.case_no=%s ORDER BY s.obligation_identity",
                (_CASE_NO,),
            )
            return cursor.fetchall()

    with TestClient(app) as client:
        def refresh():
            response = client.post("/api/v1/finance/accounting/refresh-open")
            assert response.status_code == 200, response.text
            return response.json()["data"]

        assert refresh()["updated_cases"] == 1
        assert {row["staff_payment_due_date"] for row in dates()} == {date(2026, 11, 15)}
        assert any(row["due_date"] == date(2026, 11, 15) for row in dates() if row["status"] == "open")
        assert refresh()["updated_cases"] == 0

        with connection.cursor() as cursor:
            # Simulate the stored representation of historical payout evidence.
            # Leave the obligation open, as it would be after a partial payout.
            cursor.execute(
                "UPDATE staff_obligations SET payout_history_exists=1,due_date='2026-10-15' "
                "WHERE case_no=%s AND status='open'", (_CASE_NO,),
            )
            cursor.execute("UPDATE orders SET staff_payment_due_date='2026-10-15' WHERE case_no=%s", (_CASE_NO,))
        connection.commit()
        paid_before = dates()
        assert refresh()["updated_cases"] == 0
        assert dates() == paid_before

        with connection.cursor() as cursor:
            cursor.execute("UPDATE staff_obligations SET payout_history_exists=0 WHERE case_no=%s", (_CASE_NO,))
            # A valid legacy Root accounting close retains historic balances as evidence.
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers "
                "(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
                "VALUES(%s,'歷史核銷已確認','root','{}',%s,'test-refresh-root-close')",
                (_CASE_NO, json.dumps({"amounts": []})),
            )
        connection.commit()
        skipped = refresh()
        assert skipped["skipped_root_or_settled_cases"] == 1
        assert skipped["scanned_open_cases"] == 0
        assert dates() == paid_before
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM finance_case_accounting_markers WHERE case_no=%s", (_CASE_NO,))
            cursor.execute("UPDATE orders SET staff_payment_due_date=NULL WHERE case_no=%s", (_CASE_NO,))
            cursor.execute("UPDATE staff_obligations SET status='cancelled',amount_due_ntd=0 WHERE case_no=%s", (_CASE_NO,))
            cursor.execute("UPDATE client_obligations SET status='cancelled',amount_due_ntd=0 WHERE case_no=%s", (_CASE_NO,))
        connection.commit()
        closed_before = dates()
        assert refresh()["scanned_open_cases"] == 0
        assert dates() == closed_before
    assert cash_snapshot(connection) == cash


def test_refresh_rebalances_existing_unpaid_funding_without_rewriting_obligation(connection):
    from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository

    change_fee(connection, 1500, "initialize-unpaid-rebalance")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT obligation_identity,amount_due_ntd FROM staff_obligations "
            "WHERE case_no=%s AND obligation_kind='service_pay' AND status='open'", (_CASE_NO,),
        )
        root = cursor.fetchone()
        key, original = root["obligation_identity"], root["amount_due_ntd"]
        cursor.execute(
            "INSERT INTO staff_obligation_installments (obligation_identity,funding_kind,amount_ntd,due_date) "
            "VALUES (%s,'client',%s,'2026-11-15'),(%s,'subsidy',1000,'2026-12-15') "
            "ON DUPLICATE KEY UPDATE amount_ntd=VALUES(amount_ntd),due_date=VALUES(due_date)",
            (key, original - 1000, key),
        )
        cursor.execute(
            "INSERT INTO payroll_amount_controls (obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
            "VALUES(%s,%s,'manual',%s,%s) ON DUPLICATE KEY UPDATE effective_ntd=VALUES(effective_ntd)",
            (key, _CASE_NO, original, original + 500),
        )
    connection.commit()
    repository = MySqlOpenAccountingRefreshRepository(connection)
    result = repository.refresh_case(_CASE_NO, actor="test-refresh")
    assert result.rebalanced_installments == 1
    assert not repository.refresh_case(_CASE_NO, actor="test-refresh").changed

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity=%s", (key,),
        )
        assert cursor.fetchone()["amount_due_ntd"] == original
        cursor.execute(
            "SELECT funding_kind,amount_ntd FROM staff_obligation_installments "
            "WHERE obligation_identity=%s ORDER BY funding_kind", (key,),
        )
        assert [(row["funding_kind"], row["amount_ntd"]) for row in cursor.fetchall()] == [
            ("client", original - 500), ("subsidy", 1000),
        ]


@pytest.mark.parametrize("connection", (8,), indirect=True)
@pytest.mark.parametrize("partial_overpayment", (False, True), ids=("safe", "over-paid-after-correction"))
def test_refresh_open_recalculates_stale_principal_using_current_case_price(connection, partial_overpayment):
    """Simulate an older price correction that left the live receivable and salary stale."""
    from decimal import Decimal

    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication
    from subsystems.finance_import.open_accounting_refresh import refresh_open_accounting

    pricing = PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    facts, _ = pricing.query_case(_CASE_NO)
    rates = HourlyRates(300, 300)
    pricing.apply_case(
        _CASE_NO, CasePricingTerms("一般市民", IdentityRule.CITIZEN, Decimal(40), rates, rates),
        facts.revision, None, "synthetic-accounting", "合成測試價格", "bulk-refresh-rate",
    )
    change_fee(connection, 16_800, "bulk-refresh-original-fee")
    original = receipt_facts(connection)["obligations"]
    assert sum(item["amount_due_ntd"] for item in original) == 36_000
    received_ntd = 0
    if partial_overpayment:
        # The floor fee belongs to the deposit, not the first installment.
        deposit = next(item for item in original if item["payment_stage"] == "deposit")
        received_ntd = deposit["amount_due_ntd"] - 1
        assert deposit["amount_due_ntd"] - 16_800 < received_ntd < deposit["amount_due_ntd"]
        selection = (deposit["obligation_identity"],)
        receive(connection, bank_source(connection, received_ntd, selection), selection, "bulk-refresh-old-receipt",
                partial=True)
    cash = cash_snapshot(connection)

    def principal():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.obligation_identity,e.after_amount_ntd AS amount_due_ntd,"
                "o.amount_due_ntd AS outstanding_ntd FROM client_obligations o "
                "JOIN client_obligation_events e ON e.id=o.current_event_id "
                "WHERE o.case_no=%s AND o.obligation_type IN ('deposit','first','second') AND o.status<>'cancelled' "
                "ORDER BY o.obligation_identity", (_CASE_NO,),
            )
            client_rows = tuple(cursor.fetchall())
            cursor.execute(
                "SELECT obligation_identity,amount_due_ntd FROM staff_obligations "
                "WHERE case_no=%s AND obligation_kind='service_pay' AND status<>'cancelled' "
                "ORDER BY obligation_identity", (_CASE_NO,),
            )
            staff_rows = tuple(cursor.fetchall())
        return client_rows, staff_rows

    original_client, original_staff = principal()
    assert sum(item["amount_due_ntd"] for item in original_client) == 36_000
    assert sum(item["outstanding_ntd"] for item in original_client) == 36_000 - received_ntd
    assert sum(item["amount_due_ntd"] for item in original_staff) == 36_000
    with connection.cursor() as cursor:
        # Fixture boundary only: the current formal price owns the corrected floor
        # fee; leave both original payable projections untouched to model the bug.
        cursor.execute(
            "UPDATE orders SET floor_fee=0,status='服務中',actual_start_date='2026-10-01',"
            "service_start_time='09:00:00',service_end_time='17:00:00',service_end_day_offset=0 "
            "WHERE case_no=%s", (_CASE_NO,),
        )
        cursor.execute("UPDATE case_staff_assignments SET floor_fee_allocated=0 WHERE case_no=%s", (_CASE_NO,))
    connection.commit()

    repo = MySqlOpenAccountingRefreshRepository(connection)
    result = refresh_open_accounting(repo, actor="synthetic-accounting")
    assert result.failed_cases == 0
    assert cash_snapshot(connection) == cash
    assert result.blocked_settlement_cases == ((_CASE_NO,) if partial_overpayment else ())
    assert result.recomputed_principal_cases == int(not partial_overpayment)
    current_client, current_staff = principal()
    if partial_overpayment:
        assert (current_client, current_staff) == (original_client, original_staff)
    expected = 36_000 if partial_overpayment else 19_200
    for before, after in ((original_client, current_client), (original_staff, current_staff)):
        assert sum(item["amount_due_ntd"] for item in after) == expected
        assert [item["obligation_identity"] for item in after] == [item["obligation_identity"] for item in before]
    repeated = refresh_open_accounting(repo, actor="second-synthetic-actor")
    assert repeated.updated_cases == repeated.recomputed_principal_cases == 0
    assert repeated.blocked_settlement_cases == result.blocked_settlement_cases
    assert cash_snapshot(connection) == cash


@pytest.mark.parametrize('connection', (20,), indirect=True)
@pytest.mark.parametrize(
    ('scenario', 'scheme', 'cap', 'daily_cap', 'days', 'pay_first', 'protection', 'identity', 'new_hours'),
    [
        ('A-self-pay', None, 0, 4, 10, True, None, '一般市民', 8),
        ('A-self-pay-deferred', None, 0, 4, 10, True, None, '一般市民', 8),
        ('B-advance', 'advance', 100, 4, 15, True, None, '一般市民', 8),
        ('B-advance-deferred', 'advance', 100, 4, 15, True, None, '一般市民', 8),
        ('C-split-subsidy-reduced', 'split', 100, 8, 10, True, None, '一般市民', 8),
        ('C-split-subsidy-reduced-deferred', 'split', 100, 8, 10, True, None, '一般市民', 8),
        ('D-split-deposit-only', 'split', 80, 4, 15, False, None, '一般市民', 8),
        ('F-root-marker', None, 0, 4, 10, True, 'root', '一般市民', 8),
        ('F-client-manual', None, 0, 4, 10, True, 'client-manual', '一般市民', 8),
        ('F-staff-manual', None, 0, 4, 10, True, 'staff-manual', '一般市民', 8),
        ('A-noncitizen', None, 0, 0, 10, True, None, '非市民', 8),
        ('B-social-advance', 'advance', 100, 4, 15, True, None, '補助市民', 8),
        ('C-social-split', 'split', 100, 8, 10, True, None, '補助市民', 8),
        ('D-social-split', 'split', 8, 8, 15, False, None, '補助市民', 8),
        ('B-indigenous-advance', 'advance', 80, 4, 15, True, None, '原住民', 8),
        ('C-split-subsidy-reduced-below', 'split', 80, 8, 8, True, None, '一般市民', 8),
        ('2F-noncitizen-extension', None, 0, 0, 25, True, None, '非市民', 8),
        ('2G-social-split-extension', 'split', 100, 4, 25, True, None, '補助市民', 8),
        ('2H-noncitizen-hours', None, 0, 0, 20, True, None, '非市民', 9),
        ('2H-social-split-hours', 'split', 100, 4, 20, True, None, '補助市民', 9),
        ('2F-root-extension', None, 0, 0, 25, True, 'root', '非市民', 8),
        ('2H-client-manual-hours', None, 0, 0, 20, True, 'client-manual', '非市民', 9),
        ('2F-staff-manual-extension', None, 0, 0, 25, True, 'staff-manual', '非市民', 8),
    ],
    ids=['A-self-pay', 'A-self-pay-deferred', 'B-advance', 'B-advance-deferred',
         'C-split-subsidy-reduced', 'C-split-subsidy-reduced-deferred', 'D-split-deposit-only',
         'F-root-marker', 'F-client-manual', 'F-staff-manual', 'A-noncitizen', 'B-social-advance',
         'C-social-split', 'D-social-split', 'B-indigenous-advance', 'C-split-subsidy-reduced-below',
         '2F-noncitizen-extension', '2G-social-split-extension', '2H-noncitizen-hours', '2H-social-split-hours',
         '2F-root-extension', '2H-client-manual-hours', '2F-staff-manual-extension'],
)
def test_early_end_verified_mutable_accounting_real_mysql(
    connection, monkeypatch, scenario, scheme, cap, daily_cap, days, pay_first, protection, identity, new_hours,
):
    """Actual owner Apply, immutable cash, persisted automatic subsidy and payroll.

    The separate full-subsidy-to-zero and linked staff payout tests exercise
    E and the paid-principal peer of the manual protection cases here.
    """
    from decimal import Decimal
    from datetime import time
    from domains.orders.terms import ServiceTimeTerms
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule, PricingPolicy
    from domains.payroll.installments import confirmed_subsidy_installments
    from infrastructure.mysql.accounting_freeze import _subsidy_plan_hard_freeze
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    from infrastructure.mysql.payroll_installments import establish_confirmed_subsidy_installments
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication, pricing_payload

    price = PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    rates = HourlyRates(300, 300)
    rule = {'一般市民': IdentityRule.CITIZEN, '補助市民': IdentityRule.SOCIAL,
            '非市民': IdentityRule.NON_CITIZEN, '原住民': IdentityRule.CITIZEN}[identity]
    pricing = CasePricingTerms(
        identity, rule, Decimal(cap), rates, rates,
        deposit_service_days=1, daily_subsidy_hours=Decimal(daily_cap),
    )
    defaults = {
        '一般市民': CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(40), rates, rates),
        '補助市民': CasePricingTerms('補助市民', IdentityRule.SOCIAL, Decimal(120), rates, rates),
        '非市民': CasePricingTerms('非市民', IdentityRule.NON_CITIZEN, Decimal(0), rates, rates),
        '原住民': CasePricingTerms('原住民', IdentityRule.CITIZEN, Decimal(80), rates, rates),
    }
    defaults[identity] = pricing
    policy = PricingPolicy(date(2026, 9, 1), tuple(defaults.values()), rates, rates)
    with connection.cursor() as cursor:
        cursor.execute("UPDATE clients SET identity_status=%s WHERE case_no=%s", (identity, _CASE_NO))
        cursor.execute("SELECT COALESCE(MAX(id),0)+1 AS id FROM accounting_pricing_policies")
        policy_id = cursor.fetchone()['id']
        cursor.execute(
            "INSERT INTO accounting_pricing_policies(id,effective_on,policy_json,actor,reason,created_at_utc) "
            "VALUES(%s,%s,%s,'synthetic','initial pricing',UTC_TIMESTAMP(6))",
            (policy_id, policy.effective_on, json.dumps(pricing_payload(policy))),
        )
        cursor.execute("UPDATE orders SET pricing_policy_id=%s WHERE case_no=%s", (policy_id, _CASE_NO))
        cursor.execute(
            "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
            "deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,"
            "expected_account_version,source_event_identity,idempotency_key,actor,reason) "
            "SELECT case_no,policy_version,client_hourly_rate_ntd,1,deposit_due_date,first_payment_due_date,"
            "second_payment_due_date,expected_account_version,'early-end-matrix-payment-terms',"
            "'early-end-matrix-payment-terms','synthetic','synthetic stage fixture' "
            "FROM client_payment_terms_events WHERE id=(SELECT current_event_id FROM client_payment_terms WHERE case_no=%s)",
            (_CASE_NO,),
        )
        fixture_terms_event = cursor.lastrowid
        assert fixture_terms_event
        cursor.execute("UPDATE client_payment_terms SET deposit_service_days=1,current_event_id=%s WHERE case_no=%s",
                       (fixture_terms_event, _CASE_NO))
    connection.commit()
    pricing_facts, _ = price.query_case(_CASE_NO)
    price.apply_case(_CASE_NO, pricing, pricing_facts.revision, None,
                     'synthetic-accounting', '合成提前結束定價', 'early-end-matrix-price')
    original = {item['payment_stage']: item for item in receipt_facts(connection)['obligations']}
    original_subsidy = min(cap, 20 * daily_cap) * 300
    new_subsidy = min(cap, days * min(daily_cap, new_hours)) * 300
    social = rule is IdentityRule.SOCIAL
    assert sum(item['amount_due_ntd'] for item in original.values()) == 48000 - (original_subsidy if social else 0)
    if scenario.startswith(('A-', 'D-', 'F-')) or not social:
        assert original['second']['amount_due_ntd'] > 0, original
    received_items = [original['deposit']]
    if pay_first:
        received_items.append(original['first'])
    received_ntd = sum(item['amount_due_ntd'] for item in received_items)
    targets = tuple(item['obligation_identity'] for item in received_items)
    receive(connection, bank_source(connection, received_ntd, targets), targets, 'early-end-matrix-receipt')
    cash_before = cash_snapshot(connection)
    salary, = tuple(item for item in build_accounting_workspace(connection).query(_CASE_NO).staff_items
                    if item.summary_included and item.direction == 'payable')
    assert salary.expected_ntd == 48000

    if scheme:
        MySqlAccountingWorkspaceState(connection).append_subsidy_plan(
            _CASE_NO, 1, scheme, 'synthetic-accounting', 'early-end-matrix-plan',
        )
    with connection.cursor() as cursor:
        if scheme == 'split':
            # SOCIAL tiered pricing has already projected these two funding
            # portions, even before scheme confirmation. The replacement
            # guard correctly rejects replacing a schedule that isn't client-only.
            # Assert the real persisted amounts rather than manufacturing a
            # second funding schedule or overriding the mature calculation.
            cursor.execute(
                'SELECT funding_kind,amount_ntd FROM staff_obligation_installments WHERE obligation_identity=%s',
                (salary.identity,),
            )
            existing_funding = {row['funding_kind']: row['amount_ntd'] for row in cursor.fetchall()}
            if social:
                assert existing_funding == {'client': 48000 - original_subsidy, 'subsidy': original_subsidy}
            else:
                assert existing_funding.get('client') == 48000
                assert existing_funding.get('subsidy', 0) == 0
                establish_confirmed_subsidy_installments(
                    cursor, salary.identity,
                    confirmed_subsidy_installments(48000, original_subsidy, None, date(2026, 10, 20)),
                    replace_unpaid_client_only=True,
                )
        if cap:
            cursor.execute("INSERT IGNORE INTO government_subsidy_period_years(period_year) VALUES(2026)")
            cursor.execute(
                "INSERT INTO government_subsidy_amount_controls"
                "(case_no,period_year,amount_mode,computed_ntd,effective_ntd) VALUES(%s,2026,'automatic',%s,%s) "
                "ON DUPLICATE KEY UPDATE computed_ntd=VALUES(computed_ntd),effective_ntd=VALUES(effective_ntd)",
                (_CASE_NO, original_subsidy, original_subsidy),
            )
        if protection == 'root':
            cursor.execute(
                "INSERT INTO finance_case_accounting_markers"
                "(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
                "VALUES(%s,'synthetic root','synthetic','{}',JSON_OBJECT('amounts',JSON_ARRAY()),%s)",
                (_CASE_NO, 'early-end-matrix-root'),
            )
        elif protection == 'client-manual':
            cursor.execute(
                "INSERT INTO client_finance_amount_controls"
                "(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) VALUES(%s,%s,'manual',%s,%s) "
                "ON DUPLICATE KEY UPDATE amount_mode='manual',computed_ntd=VALUES(computed_ntd),effective_ntd=VALUES(effective_ntd)",
                (original['second']['obligation_identity'], _CASE_NO,
                 original['second']['amount_due_ntd'], original['second']['amount_due_ntd']),
            )
        elif protection == 'staff-manual':
            cursor.execute(
                "INSERT INTO payroll_amount_controls"
                "(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) VALUES(%s,%s,'manual',48000,48000) "
                "ON DUPLICATE KEY UPDATE amount_mode='manual',computed_ntd=VALUES(computed_ntd),effective_ntd=VALUES(effective_ntd)",
                (salary.identity, _CASE_NO),
            )
        cursor.execute(
            "UPDATE orders SET status='服務中',actual_start_date='2026-10-01',service_start_time='09:00:00',"
            "service_end_time='17:00:00',service_end_day_offset=0 WHERE case_no=%s", (_CASE_NO,),
        )
        cursor.execute(
            "SELECT a.id FROM case_staff_assignments a JOIN scheduling_aggregates s "
            "ON s.case_no=a.case_no AND s.effective_generation_id=a.generation_id WHERE a.case_no=%s", (_CASE_NO,),
        )
        assignment_id = int(cursor.fetchone()['id'])
    connection.commit()

    repository = MySqlOrderTermsRepository(connection)
    original_terms = repository.load_for_query(_CASE_NO).registry.order.terms
    proposed = replace(original_terms, service_days=days, service_hours_per_day=new_hours,
                       service_time=ServiceTimeTerms(time(9), time(9 + new_hours), 0))
    dates = tuple(date(2026, 10, 1) + timedelta(days=index) for index in range(days))
    replacement = _ServiceReplacement(
        replacement_service_dates=dates, replacement_allocations=((assignment_id, days),),
        replacement_assignment_dates=((assignment_id, dates),), allow_started_service_change=True,
    )
    deferred = scenario.endswith('-deferred')
    workflow = terms_workflow(connection, now=datetime(
        2026, 10, days if deferred else 10 if days >= 20 else 21,
        12 if deferred or days >= 20 else 18, tzinfo=TAIPEI_TIME_ZONE,
    ))
    preview = workflow.preview(_CASE_NO, proposed, **replacement)
    blocked = protection in {'root', 'client-manual'}
    shortening = days < 20
    assert preview.early_end_accounting_reconciled is (shortening and not blocked)
    assert preview.started_service_accounting_reconciled is (not blocked)
    assert (preview.client_finance_impact is None) is blocked
    assert (preview.payroll_impact is None) is blocked
    if protection == 'staff-manual':
        assert not preview.payroll_impact.actions
    request = OrderTermsApplyRequest(
        _CASE_NO, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint,
        IdempotencyKey('early-end-matrix-apply'), ActorContext('synthetic-accounting'),
        '合成提前結束', CorrelationId('early-end-matrix-apply'), **replacement,
    )
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert cash_snapshot(connection) == cash_before
    after = build_accounting_workspace(connection).query(_CASE_NO)
    expected_gross = days * new_hours * 300
    staff_after = [item for item in after.staff_items if item.direction == 'payable' and item.summary_included]
    assert sum(item.expected_ntd for item in staff_after) == (
        48000 if blocked or protection == 'staff-manual' else expected_gross
    )
    with connection.cursor() as cursor:
        cursor.execute('SELECT service_days,service_hours_per_day,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        result = cursor.fetchone()
        assert (result['service_days'], int(result['service_hours_per_day']), result['actual_end_date']) == (days, new_hours, dates[-1])
        cursor.execute(
            "SELECT result_snapshot FROM order_terms_apply_receipts WHERE case_no=%s ORDER BY id DESC LIMIT 1",
            (_CASE_NO,),
        )
        snap = json.loads(cursor.fetchone()['result_snapshot'])
        assert snap.get('early_end_accounting_reconciled', False) is (shortening and not blocked)
        assert snap.get('started_service_accounting_reconciled', False) is (not shortening and not blocked)
        if not shortening and not blocked:
            assert snap['started_service_refund_deferred'] is True
        if blocked or protection == 'staff-manual':
            # Genuine/manual freeze remains even after another unprotected part
            # of the case is shortened, and original protected amounts survive.
            assert snap['accounting_freeze_reminder']
        else:
            assert not _subsidy_plan_hard_freeze(cursor, _CASE_NO, lock=False)
        if not blocked and shortening:
            cursor.execute(
                "SELECT o.amount_due_ntd FROM client_obligations o WHERE o.case_no=%s AND o.obligation_type='second'",
                (_CASE_NO,),
            )
            second = cursor.fetchone()
            assert second is None or second['amount_due_ntd'] == 0
        if cap:
            cursor.execute("SELECT computed_ntd,effective_ntd FROM government_subsidy_amount_controls WHERE case_no=%s",
                           (_CASE_NO,))
            assert cursor.fetchone() == {'computed_ntd': new_subsidy, 'effective_ntd': new_subsidy}
        if scheme == 'split':
            if shortening:
                assert snap['early_end_split_basis'] == {
                    'self_pay_ntd': expected_gross - new_subsidy, 'subsidy_ntd': new_subsidy,
                    'gross_ntd': expected_gross - (new_subsidy if social else 0), 'formal_end_date': dates[-1].isoformat(), 'scheme_version': 1,
                }
            else:
                assert snap['started_service_refund_basis'] == {
                    'payable_ntd': expected_gross - new_subsidy, 'subsidy_ntd': new_subsidy,
                    'gross_ntd': expected_gross - (new_subsidy if social else 0), 'formal_end_date': dates[-1].isoformat(),
                    'scheme_version': 1, 'scheme': 'split', 'official_service_day_count': days,
                }
            new_salary, = staff_after
            cursor.execute(
                'SELECT funding_kind,amount_ntd FROM staff_obligation_installments WHERE obligation_identity=%s',
                (new_salary.identity,),
            )
            portions = {row['funding_kind']: row['amount_ntd'] for row in cursor.fetchall()}
            assert sum(portions.values()) == expected_gross
            assert portions.get('client', 0) == expected_gross - new_subsidy
            assert portions.get('subsidy', 0) == new_subsidy
    if not blocked:
        payable = expected_gross - new_subsidy if scheme == 'split' or social else expected_gross
        refund = sum(item.remaining_ntd for item in after.client_items if item.obligation_type == 'refund')
        expected_refund = max(0, received_ntd - payable)
        if not shortening:
            from infrastructure.mysql.client_difference_repository import _stage_snapshot
            with connection.cursor() as cursor:
                stage_amounts, _ = _stage_snapshot(cursor, _CASE_NO)
                assert sum(stage_amounts.values()) == expected_gross - (new_subsidy if social else 0)
            remaining_customer = sum(item.remaining_ntd for item in after.client_items
                                     if item.direction == 'receivable')
            assert remaining_customer == payable - received_ntd
        if deferred:
            assert refund == 0
            _finish_service_via_durable_worker(connection, monkeypatch, dates[-1])
            completed = build_accounting_workspace(connection).query(_CASE_NO)
            assert sum(item.remaining_ntd for item in completed.client_items if item.obligation_type == 'refund') == expected_refund
            assert cash_snapshot(connection) == cash_before
        else:
            assert refund == expected_refund
