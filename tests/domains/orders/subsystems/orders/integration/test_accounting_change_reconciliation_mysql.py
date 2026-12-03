"""Real owner writes: corrected terms -> current bank candidates -> original-source receipt."""
from argparse import Namespace
from dataclasses import replace
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

_fixture = runpy.run_path(str(Path(__file__).with_name('test_order_terms_empty_service_time_disposable_mysql.py')))
# The shared Terms fixture accepts arbitrary IDs. This bank acceptance must use
# a canonical imported case number so the real virtual-account resolver can bind it.
_CASE_NO = '115000337'
_seed, _seed_effective_assignment = (_fixture[name] for name in ('_seed', '_seed_effective_assignment'))
_seed.__globals__['_CASE_NO'] = _CASE_NO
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
        schema_state = local_additive_target_state(
            ReadOnlyRuntimeConfig({**config, 'database': name}), name, artifact,
            release.owned_object_descriptors(ROOT)[artifact],
        )
        assert schema_state['state'] == 'exact', 'The real feature schema must match the strict 1081 descriptor.'
        from infrastructure.mysql.nas_mutations import ensure_nas_procedures
        ensure_nas_procedures(connection)
        service_days = getattr(request, 'param', 5)
        _seed(connection, service_days=service_days)
        _seed_effective_assignment(connection, service_days=service_days)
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
    items = receipt_application(connection).query(_CASE_NO)['obligations']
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
    assert sum(item['amount_due_ntd'] for item in receipt_application(connection).query(_CASE_NO)['obligations']) == 500
    with pytest.raises(TermsWorkflowError):
        workflow.apply(replace(request, proposed_terms=replace(request.proposed_terms, floor_fee=MoneyNTD(3000))))


def test_case_pricing_recalculates_terms_and_reconciles_waiting_original_source(connection):
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication
    change_fee(connection, 1000, 'terms-before-pricing')
    initial = receipt_application(connection).query(_CASE_NO)['obligations']
    waiting = bank_source(connection, 19000, [item['obligation_identity'] for item in initial])
    application = PricingConfigurationApplication(MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection))
    facts, _ = application.query_case(_CASE_NO)
    terms = CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(0), HourlyRates(350,450), HourlyRates(350,450))
    revision = application.apply_case(_CASE_NO, terms, facts.revision, None, 'synthetic-accounting', '個案費率更正', 'pricing-change')
    assert application.apply_case(_CASE_NO, terms, facts.revision, None, 'synthetic-accounting', '個案費率更正', 'pricing-change') == revision
    current = receipt_application(connection).query(_CASE_NO)['obligations']
    assert sum(item['amount_due_ntd'] for item in current) == 19000
    target = bank_candidate(connection, waiting)['reconciliation_target']
    assert target is not None
    receive(connection, waiting, target['obligation_identities'], 'pricing-receipt')
    assert bank_candidate(connection, waiting)['status'] == 'posted'


@pytest.mark.parametrize('paid', (0, 1000))
def test_early_service_end_replaces_bank_candidates_and_receives_original_source(connection, paid, monkeypatch):
    change_fee(connection, 1000, 'terms-before-early-end')
    original = receipt_application(connection).query(_CASE_NO)['obligations']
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
    client_before_early_end = receipt_application(connection).query(_CASE_NO)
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
    replacement = dict(replacement_service_dates=days, replacement_allocations=((assignment_id, 2),),
                       replacement_assignment_dates=((assignment_id, days),), allow_started_service_change=True)
    preview = workflow.preview(_CASE_NO, proposed, **replacement)
    assert MySqlOrderTermsRepository(connection).load_for_query(_CASE_NO) == before
    request = OrderTermsApplyRequest(_CASE_NO, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version),preview.fingerprint,IdempotencyKey('early-end'),
        ActorContext('synthetic-accounting'),'確認實際提前結束',CorrelationId('early-end'), **replacement)
    if paid:
        class FailingRepository(MySqlOrderTermsRepository):
            def persist_payroll_impact(self, command):
                super().persist_payroll_impact(command)
                raise RuntimeError('synthetic early-end payroll rollback')
        failure = OrderTermsWorkflow(FailingRepository(connection), lambda: MySqlUnitOfWork(connection),
            FixedBusinessClock(datetime(2026,10,3,12,tzinfo=TAIPEI_TIME_ZONE)))
        with pytest.raises(RuntimeError, match='synthetic early-end payroll rollback'):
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
    current_client = receipt_application(connection).query(_CASE_NO)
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
@pytest.mark.parametrize(('deposit_paid', 'partial_first_paid', 'followup'), (
    (False, 0, False), (True, 0, False), (True, 3000, False),
    pytest.param(True, 3000, 'partial-refund', id='partially-refunded-then-corrected'),
    pytest.param(True, 3000, 'reversed-refund', id='refund-reversed-then-corrected'),
    pytest.param(True, 0, 'price-round-trip', id='raised-then-restored-unpaid-adjustment'),
    pytest.param(True, 0, 'partially-paid-adjustment', id='raised-part-paid-then-restored'),
    pytest.param(True, 3000, 'closed-refund', id='waived-refund-stays-closed'),
    pytest.param(True, 3000, 'closed-then-reversed-refund', id='waived-refund-reversed-then-corrected'),
    pytest.param(True, 3000, 'closed-reversed-cancelled-refund', id='waived-refund-cancelled-then-corrected'),
    pytest.param(True, 3000, 'cancelled-then-rebuilt-refund', id='corrected-cancelled-refund-rebuilt'),
))
def test_early_end_creates_refund_only_for_formally_received_surplus(
        connection, deposit_paid, partial_first_paid, followup, monkeypatch):
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication

    pricing = PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection))
    pricing_facts, _ = pricing.query_case(_CASE_NO)
    no_subsidy = CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(0),
                                  HourlyRates(300, 400), HourlyRates(300, 300))
    pricing.apply_case(_CASE_NO, no_subsidy, pricing_facts.revision, None,
                       'synthetic-accounting', '本案補助上限為零', 'pricing-no-subsidy')
    assert query_case_subsidy_amount(connection, _CASE_NO).amount_ntd == 0

    change_fee(connection, 1000, 'terms-before-shortening')
    original = {item['payment_stage']: item for item in receipt_application(connection).query(_CASE_NO)['obligations']}
    assert int(original['deposit']['amount_due_ntd']) == 17000
    assert int(original['first']['amount_due_ntd']) == 16000
    if deposit_paid:
        target = original['deposit']['obligation_identity']
        receive(connection, bank_source(connection, 17000, (target,)), (target,), 'original-deposit')
    if partial_first_paid:
        target = original['first']['obligation_identity']
        receive(connection, bank_source(connection, partial_first_paid, (target,)), (target,),
                'original-partial-first', partial=True)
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
    cash = cash_snapshot(connection)
    before = workspace.query(_CASE_NO)
    assert not any(item.obligation_type == 'refund' for item in before.client_items)
    assert sum(item.expected_ntd for item in before.staff_items
               if item.direction == 'payable' and item.summary_included) == 25000
    repository = MySqlOrderTermsRepository(connection)
    facts = repository.load_for_query(_CASE_NO)
    proposed = replace(facts.registry.order.terms, service_days=5)
    days = tuple(date(2026, 10, 1) + timedelta(days=index) for index in range(5))
    replacement = dict(replacement_service_dates=days, replacement_allocations=((assignment_id, 5),),
                       replacement_assignment_dates=((assignment_id, days),), allow_started_service_change=True)
    clock = FixedBusinessClock(datetime(2026, 10, 6, 12, tzinfo=TAIPEI_TIME_ZONE))
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection), clock)
    preview = workflow.preview(_CASE_NO, proposed, **replacement)
    assert [item.direction_amount_ntd for item in preview.client_finance_impact.actions
            if item.direction.value == 'refund_due'] == ([3000] if partial_first_paid else [])
    readback = workspace.query(_CASE_NO)
    assert readback.client_items == before.client_items
    assert readback.staff_items == before.staff_items
    request = OrderTermsApplyRequest(_CASE_NO, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint, IdempotencyKey('shorten-10-to-5'),
        ActorContext('synthetic-accounting'), '確認實際服務五天', CorrelationId('shorten-10-to-5'), **replacement)

    if partial_first_paid:
        class FailingRepository(MySqlOrderTermsRepository):
            def persist_payroll_impact(self, command):
                super().persist_payroll_impact(command)
                raise RuntimeError('synthetic rollback after planned refund')

        failing = OrderTermsWorkflow(FailingRepository(connection), lambda: MySqlUnitOfWork(connection), clock)
        with pytest.raises(RuntimeError, match='synthetic rollback after planned refund'):
            failing.apply(request)
        assert workspace.query(_CASE_NO).client_items == before.client_items
        assert repository.load_for_query(_CASE_NO) == facts
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert cash_snapshot(connection) == cash
    after = workspace.query(_CASE_NO)
    refunds = [item for item in after.client_items if item.obligation_type == 'refund']
    assert [(item.remaining_ntd, item.actual_ntd) for item in refunds] == ([(3000, 0)] if partial_first_paid else [])
    assert sum(item.expected_ntd for item in after.staff_items
               if item.direction == 'payable' and item.summary_included) == 13000
    assert repository.load_for_query(_CASE_NO).registry.order.terms.service_days == 5
    with connection.cursor() as cursor:
        cursor.execute('SELECT actual_end_date,status FROM orders WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone() == {'actual_end_date': days[-1], 'status': '服務中'}

    # The Terms Apply already projects the refund once the final shift is past.
    # The separately committed lifecycle transition must not issue another one.
    refund_snapshot = tuple(
        (item.identity, item.remaining_ntd, item.actual_ntd, item.due_date)
        for item in refunds
    )
    assert [(str(item.due_date), item.remaining_ntd) for item in refunds] == (
        [('2026-11-15', 3000)] if partial_first_paid else []
    )
    _finish_service_via_durable_worker(connection, monkeypatch, days[-1])
    finalized = workspace.query(_CASE_NO)
    assert tuple(
        (item.identity, item.remaining_ntd, item.actual_ntd, item.due_date)
        for item in finalized.client_items if item.obligation_type == 'refund'
    ) == refund_snapshot
    assert cash_snapshot(connection) == cash
    correction_clock = datetime(2026, 11, 16, 12, tzinfo=TAIPEI_TIME_ZONE)
    if followup in {'price-round-trip', 'partially-paid-adjustment'}:
        def open_adjustments():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT obligation_identity,amount_due_ntd FROM client_obligations "
                    "WHERE case_no=%s AND obligation_type='adjustment' AND direction='receivable_from_client' "
                    "AND status='open' ORDER BY obligation_identity", (_CASE_NO,),
                )
                return tuple(cursor.fetchall())

        assert open_adjustments() == ()
        change_fee(connection, 3000, 'raise-completed-floor-fee', closed=True, now=correction_clock)
        [adjustment] = open_adjustments()
        assert adjustment['amount_due_ntd'] == 2000
        paid = followup == 'partially-paid-adjustment'
        if paid:
            target = adjustment['obligation_identity']
            receive(connection, bank_source(connection, 1000, (target,)), (target,),
                    'original-partial-adjustment', partial=True)
            assert open_adjustments() == ({'obligation_identity': target, 'amount_due_ntd': 1000},)
        actual_cash = cash_snapshot(connection)
        change_fee(connection, 1000, 'restore-completed-floor-fee', closed=True, now=correction_clock)
        assert open_adjustments() == ()
        with connection.cursor() as cursor:
            cursor.execute("SELECT status,amount_due_ntd FROM client_obligations WHERE obligation_identity=%s",
                           (adjustment['obligation_identity'],))
            assert cursor.fetchone() == {'status': 'settled' if paid else 'cancelled', 'amount_due_ntd': 0}
        open_refunds = [item.remaining_ntd for item in workspace.query(_CASE_NO).client_items if item.obligation_type == 'refund']
        assert open_refunds == ([1000] if paid else [])
        assert cash_snapshot(connection) == actual_cash
    elif followup == 'closed-refund':
        from infrastructure.mysql.client_difference_repository import MySqlClientDifferenceRepository
        from subsystems.client_finance.difference_resolution import ClientDifferenceApplication, ClientDifferenceCommand

        differences = ClientDifferenceApplication(MySqlClientDifferenceRepository(connection), lambda: MySqlUnitOfWork(connection))
        close = ClientDifferenceCommand(
            _CASE_NO, refunds[0].identity, 'close_refund', None, '客戶確認不用再退款',
            differences.query(_CASE_NO).version, 'close-general-refund', 'synthetic-accounting',
        )
        closed = differences.apply(close)
        target = next(item for item in closed.items if item.identity == refunds[0].identity)
        assert (target.status, target.remaining_ntd, target.actual_ntd) == ('已確認不用再退款', 0, 0)
        change_fee(connection, 2500, 'correct-after-waived-general-refund', closed=True, now=correction_clock)
        readback = [item for item in differences.query(_CASE_NO).items if item.kind == 'refund']
        assert [(item.identity, item.status, item.remaining_ntd) for item in readback] == [
            (target.identity, '已確認不用再退款', 0),
        ]
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS n FROM client_obligations WHERE case_no=%s "
                "AND obligation_type='adjustment' AND direction='receivable_from_client' AND status='open'",
                (_CASE_NO,),
            )
            assert cursor.fetchone()['n'] == 0
        assert cash_snapshot(connection) == cash
    elif followup == 'closed-then-reversed-refund':
        _assert_waived_refund_survives_reversal_and_correction(
            connection, workspace, refunds[0].identity)
    elif followup == 'closed-reversed-cancelled-refund':
        _assert_waived_refund_survives_cancellation_and_correction(
            connection, workspace, refunds[0].identity)
    elif followup == 'cancelled-then-rebuilt-refund':
        _assert_cancelled_refund_rebuilt_after_later_correction(
            connection, workspace, refunds[0].identity)
    elif followup:
        _assert_partial_refund_survives_later_terms_correction(
            connection, workspace, refunds[0].identity, reverse=followup == 'reversed-refund',
        )


def _assert_waived_refund_survives_reversal_and_correction(connection, workspace, refund_identity):
    """Waived principal stays waived when the paid part is reversed and corrected."""
    from api.dependencies.client_refund_reversal import ClientRefundReversalApplication
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType
    from infrastructure.mysql.client_difference_repository import MySqlClientDifferenceRepository
    from infrastructure.mysql.client_refund_reversal_repository import (
        ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
    )
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
    )
    from subsystems.client_finance.difference_resolution import ClientDifferenceApplication, ClientDifferenceCommand

    repo = MySqlClientRefundReversalRepository(connection)
    app = ClientRefundReversalApplication(repo, ClientRefundReversalWorkflow(
        repo, lambda: ClientRefundReversalMySqlUnitOfWork(connection)))

    def read_refunds():
        return [item for item in workspace.query(_CASE_NO).client_items if item.obligation_type == 'refund']

    bank_row = _sinopac_refund_bank_fact(connection, 1000)
    selection = ClientRefundReversalSelection(
        _CASE_NO, ClientFinanceCorrectionType.REFUND, bank_fact_identities=(str(bank_row),),
        obligation_identities=(refund_identity,), allow_partial_refund_recovery=True)
    correlation = CorrelationId('waived-partial-general-refund')
    preview = app.preview(selection, correlation)
    request = ClientRefundReversalApplyRequest(
        selection, ExpectedVersion(preview.account_version), preview.fingerprint,
        IdempotencyKey('waived-partial-general-refund'), ActorContext('synthetic-accounting'),
        '核銷部分一般退款', correlation)
    receipt = app.apply(request)
    assert app.apply(request) == receipt
    [partial] = read_refunds()
    assert (partial.identity, partial.actual_ntd, partial.remaining_ntd) == (refund_identity, 1000, 2000)

    differences = ClientDifferenceApplication(
        MySqlClientDifferenceRepository(connection), lambda: MySqlUnitOfWork(connection))
    close = ClientDifferenceCommand(
        _CASE_NO, refund_identity, 'close_refund', None, '客戶確認餘下不用再退款',
        differences.query(_CASE_NO).version, 'close-remaining-general-refund', 'synthetic-accounting')
    closed = differences.apply(close)
    target = next(item for item in closed.items if item.identity == refund_identity)
    assert (target.status, target.expected_ntd, target.actual_ntd, target.remaining_ntd) == (
        '已確認不用再退款', 3000, 1000, 0)

    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM client_ledger_entries WHERE case_no=%s AND entry_type='refund'", (_CASE_NO,))
        original_id = cursor.fetchone()['id']
    selection = ClientRefundReversalSelection(
        _CASE_NO, ClientFinanceCorrectionType.REVERSAL,
        reversal_target_identities=(str(original_id),), reversal_occurred_on='2026-11-16')
    key = 'reverse-waived-general-refund'
    correlation = CorrelationId(key)
    preview = app.preview(selection, correlation)
    assert tuple(entry.entry_type for entry in preview.candidate.entries) == ('refund_reversal',)
    request = ClientRefundReversalApplyRequest(
        selection, ExpectedVersion(preview.account_version), preview.fingerprint,
        IdempotencyKey(key), ActorContext('synthetic-accounting'), '沖正原一般退款', correlation)
    receipt = app.apply(request)
    assert app.apply(request) == receipt
    [reopened] = read_refunds()
    assert (reopened.identity, reopened.actual_ntd, reopened.remaining_ntd) == (refund_identity, 0, 1000)
    reversed_cash = cash_snapshot(connection)

    change_fee(connection, 1500, 'correct-after-waived-refund-reversal', closed=True,
               now=datetime(2026, 11, 16, 12, tzinfo=TAIPEI_TIME_ZONE))
    [corrected] = read_refunds()
    assert (corrected.identity, corrected.actual_ntd, corrected.remaining_ntd, str(corrected.due_date)) == (
        refund_identity, 0, 500, '2026-11-15')
    assert cash_snapshot(connection) == reversed_cash
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.amount_due_ntd,e.after_amount_ntd nominal FROM client_obligations o "
            "JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=%s",
            (refund_identity,))
        row = cursor.fetchone()
        assert (int(row['nominal']), int(row['amount_due_ntd'])) == (2500, 500)
        cursor.execute(
            "SELECT COUNT(*) AS n FROM client_obligations WHERE case_no=%s "
            "AND obligation_type='adjustment' AND direction='receivable_from_client' AND status='open'",
            (_CASE_NO,))
        assert cursor.fetchone()['n'] == 0


def _assert_waived_refund_survives_cancellation_and_correction(connection, workspace, refund_identity):
    """A waived row cancelled by a later reduction keeps its waived gap."""
    from api.dependencies.client_refund_reversal import ClientRefundReversalApplication
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType
    from infrastructure.mysql.client_difference_repository import MySqlClientDifferenceRepository
    from infrastructure.mysql.client_refund_reversal_repository import (
        ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
    )
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
    )
    from subsystems.client_finance.difference_resolution import ClientDifferenceApplication, ClientDifferenceCommand

    repo = MySqlClientRefundReversalRepository(connection)
    app = ClientRefundReversalApplication(repo, ClientRefundReversalWorkflow(
        repo, lambda: ClientRefundReversalMySqlUnitOfWork(connection)))

    def read_refunds():
        return [item for item in workspace.query(_CASE_NO).client_items if item.obligation_type == 'refund']

    def refund_row():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.status,o.amount_due_ntd,e.after_amount_ntd nominal FROM client_obligations o "
                "JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=%s",
                (refund_identity,))
            return cursor.fetchone()

    bank_row = _sinopac_refund_bank_fact(connection, 1000)
    selection = ClientRefundReversalSelection(
        _CASE_NO, ClientFinanceCorrectionType.REFUND, bank_fact_identities=(str(bank_row),),
        obligation_identities=(refund_identity,), allow_partial_refund_recovery=True)
    correlation = CorrelationId('waived-cancel-partial-refund')
    preview = app.preview(selection, correlation)
    request = ClientRefundReversalApplyRequest(
        selection, ExpectedVersion(preview.account_version), preview.fingerprint,
        IdempotencyKey('waived-cancel-partial-refund'), ActorContext('synthetic-accounting'),
        '核銷部分一般退款', correlation)
    assert app.apply(request) == app.apply(request)

    differences = ClientDifferenceApplication(
        MySqlClientDifferenceRepository(connection), lambda: MySqlUnitOfWork(connection))
    close = ClientDifferenceCommand(
        _CASE_NO, refund_identity, 'close_refund', None, '客戶確認餘下不用再退款',
        differences.query(_CASE_NO).version, 'close-remaining-cancel-refund', 'synthetic-accounting')
    differences.apply(close)

    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM client_ledger_entries WHERE case_no=%s AND entry_type='refund'", (_CASE_NO,))
        original_id = cursor.fetchone()['id']
    selection = ClientRefundReversalSelection(
        _CASE_NO, ClientFinanceCorrectionType.REVERSAL,
        reversal_target_identities=(str(original_id),), reversal_occurred_on='2026-11-16')
    correlation = CorrelationId('reverse-waived-cancel-refund')
    preview = app.preview(selection, correlation)
    request = ClientRefundReversalApplyRequest(
        selection, ExpectedVersion(preview.account_version), preview.fingerprint,
        IdempotencyKey('reverse-waived-cancel-refund'), ActorContext('synthetic-accounting'),
        '沖正原一般退款', correlation)
    assert app.apply(request) == app.apply(request)
    [reopened] = read_refunds()
    assert (reopened.actual_ntd, reopened.remaining_ntd) == (0, 1000)
    reversed_cash = cash_snapshot(connection)
    correction_clock = datetime(2026, 11, 16, 12, tzinfo=TAIPEI_TIME_ZONE)

    change_fee(connection, 2500, 'cancel-waived-refund-by-correction', closed=True, now=correction_clock)
    assert read_refunds() == []
    row = refund_row()
    assert (row['status'], int(row['nominal']), int(row['amount_due_ntd'])) == ('cancelled', 2000, 0)
    assert cash_snapshot(connection) == reversed_cash

    change_fee(connection, 2000, 'raise-after-waived-refund-cancelled', closed=True, now=correction_clock)
    assert read_refunds() == []
    row = refund_row()
    assert (row['status'], int(row['nominal']), int(row['amount_due_ntd'])) == ('cancelled', 2000, 0)
    assert cash_snapshot(connection) == reversed_cash
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS n FROM client_obligations WHERE case_no=%s "
            "AND obligation_type='adjustment' AND direction='receivable_from_client' AND status='open'",
            (_CASE_NO,))
        assert cursor.fetchone()['n'] == 0


def _assert_cancelled_refund_rebuilt_after_later_correction(connection, workspace, refund_identity):
    """A pure correction cancellation has no waived gap and can be rebuilt."""
    def read_refunds():
        return [item for item in workspace.query(_CASE_NO).client_items if item.obligation_type == 'refund']

    original_cash = cash_snapshot(connection)
    correction_clock = datetime(2026, 11, 16, 12, tzinfo=TAIPEI_TIME_ZONE)
    change_fee(connection, 4000, 'cancel-refund-by-correction', closed=True, now=correction_clock)
    assert read_refunds() == []
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.status,o.amount_due_ntd,e.after_amount_ntd nominal FROM client_obligations o "
            "JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=%s",
            (refund_identity,))
        row = cursor.fetchone()
        assert (row['status'], int(row['nominal']), int(row['amount_due_ntd'])) == ('cancelled', 0, 0)

    change_fee(connection, 2000, 'rebuild-refund-after-cancellation', closed=True, now=correction_clock)
    rebuilt = read_refunds()
    assert sum(item.remaining_ntd for item in rebuilt) == 2000
    assert sum(item.actual_ntd for item in rebuilt) == 0
    assert all(str(item.due_date) == '2026-11-15' for item in rebuilt)
    assert cash_snapshot(connection) == original_cash


def _assert_partial_refund_survives_later_terms_correction(connection, workspace, refund_identity, *, reverse=False):
    """A paid refund stays paid when a later correction changes the total."""
    from api.dependencies.client_refund_reversal import ClientRefundReversalApplication
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType
    from infrastructure.mysql.client_refund_reversal_repository import (
        ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
    )
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
    )

    repo = MySqlClientRefundReversalRepository(connection)
    app = ClientRefundReversalApplication(repo, ClientRefundReversalWorkflow(
        repo, lambda: ClientRefundReversalMySqlUnitOfWork(connection)))
    bank_row = _sinopac_refund_bank_fact(connection, 1000)
    selection = ClientRefundReversalSelection(
        _CASE_NO, ClientFinanceCorrectionType.REFUND, bank_fact_identities=(str(bank_row),),
        obligation_identities=(refund_identity,), allow_partial_refund_recovery=True)
    correlation = CorrelationId('partial-general-refund')
    preview = app.preview(selection, correlation)
    request = ClientRefundReversalApplyRequest(
        selection, ExpectedVersion(preview.account_version), preview.fingerprint,
        IdempotencyKey('partial-general-refund'), ActorContext('synthetic-accounting'),
        '核銷部分一般退款', correlation)
    receipt = app.apply(request)
    assert app.apply(request) == receipt

    def read_refunds():
        return [item for item in workspace.query(_CASE_NO).client_items if item.obligation_type == 'refund']

    [partial] = read_refunds()
    assert (partial.identity, partial.actual_ntd, partial.remaining_ntd) == (refund_identity, 1000, 2000)
    if reverse:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM client_ledger_entries WHERE case_no=%s AND entry_type='refund'", (_CASE_NO,))
            original_id = cursor.fetchone()['id']
        selection = ClientRefundReversalSelection(
            _CASE_NO, ClientFinanceCorrectionType.REVERSAL,
            reversal_target_identities=(str(original_id),), reversal_occurred_on='2026-11-16',
        )
        key = 'reverse-general-refund'
        correlation = CorrelationId(key)
        preview = app.preview(selection, correlation)
        assert tuple(entry.entry_type for entry in preview.candidate.entries) == ('refund_reversal',)
        request = ClientRefundReversalApplyRequest(
            selection, ExpectedVersion(preview.account_version), preview.fingerprint,
            IdempotencyKey(key), ActorContext('synthetic-accounting'), '沖正原一般退款', correlation,
        )
        receipt = app.apply(request)
        assert app.apply(request) == receipt
        [reopened] = read_refunds()
        assert (reopened.identity, reopened.actual_ntd, reopened.remaining_ntd) == (refund_identity, 0, 3000)
        reversed_cash = cash_snapshot(connection)
        change_fee(connection, 2500, 'correct-after-general-refund-reversal', closed=True,
                   now=datetime(2026, 11, 16, 12, tzinfo=TAIPEI_TIME_ZONE))
        [corrected] = read_refunds()
        assert (corrected.identity, corrected.actual_ntd, corrected.remaining_ntd, str(corrected.due_date)) == (
            refund_identity, 0, 1500, '2026-11-15',
        )
        assert cash_snapshot(connection) == reversed_cash
        return
    original_cash = cash_snapshot(connection)
    correction_clock = datetime(2026, 11, 16, 12, tzinfo=TAIPEI_TIME_ZONE)
    change_fee(connection, 2500, 'correct-floor-increase-after-partial-refund', closed=True, now=correction_clock)
    [reduced] = read_refunds()
    assert (reduced.identity, reduced.actual_ntd, reduced.remaining_ntd, str(reduced.due_date)) == (
        refund_identity, 1000, 500, '2026-11-15')
    assert cash_snapshot(connection) == original_cash

    change_fee(connection, 500, 'correct-floor-decrease-after-partial-refund', closed=True, now=correction_clock)
    revised = read_refunds()
    assert sum(item.actual_ntd for item in revised) == 1000
    assert sum(item.remaining_ntd for item in revised) == 2500
    assert all(str(item.due_date) == '2026-11-15' for item in revised)
    assert next(item for item in revised if item.identity == refund_identity).actual_ntd == 1000
    assert cash_snapshot(connection) == original_cash


@pytest.mark.parametrize('connection', (10,), indirect=True)
def test_early_end_creates_refund_only_for_formally_received_surplus_blocks_before_last_shift(connection):
    """The same calendar day is insufficient before the last shift ends."""
    change_fee(connection, 1000, 'terms-before-future-shortening')
    original = {item['payment_stage']: item for item in receipt_application(connection).query(_CASE_NO)['obligations']}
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
    replacement = dict(replacement_service_dates=days, replacement_allocations=((assignment_id, 5),),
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

    Independent oracle from the pricing inputs chosen here: citizen rule,
    300 NTD/hour, 40 subsidy hours, 8 service hours/day, and an explicit 8-hour daily subsidy cap. Only the deposit
    stage (12,000) is received, below the original 26,400 total and unequal to the original 14,400 self-pay. After
    shortening to 6 days the salary total is 48*300=14,400, the subsidy is
    40*300=12,000, and the formal self-pay is 2,400, so the general refund
    must be 12,000-2,400=9,600 once scheme 1 is confirmed at completion.
    The subsidy is never client cash.
    """
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication

    pricing = PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection))
    facts, _ = pricing.query_case(_CASE_NO)
    terms = CasePricingTerms('一般市民', IdentityRule.CITIZEN, Decimal(40),
                             HourlyRates(300, 300), HourlyRates(300, 300), daily_subsidy_hours=Decimal(8))
    pricing.apply_case(_CASE_NO, terms, facts.revision, None,
                       'synthetic-accounting', '補助計價', 'pricing-split-deposit-only')

    original = {item['payment_stage']: item for item in receipt_application(connection).query(_CASE_NO)['obligations']}
    assert int(original['deposit']['amount_due_ntd']) == 12000
    assert int(original['first']['amount_due_ntd']) == 14400
    deposit = original['deposit']['obligation_identity']
    bank_row = bank_source(connection, 12000, (deposit,))
    if deposit_reconciled:
        receive(connection, bank_row, (deposit,), 'split-deposit-only-receipt')
    cash_before = cash_snapshot(connection)
    initial = build_accounting_workspace(connection).query(_CASE_NO)
    assert initial.subsidy_plan.selected_scheme is None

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
    repository = MySqlOrderTermsRepository(connection)
    facts = repository.load_for_query(_CASE_NO)
    proposed = replace(facts.registry.order.terms, service_days=6)
    days = tuple(date(2026, 10, 1) + timedelta(days=index) for index in range(6))
    replacement = dict(replacement_service_dates=days, replacement_allocations=((assignment_id, 6),),
                       replacement_assignment_dates=((assignment_id, days),), allow_started_service_change=True)
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection),
        FixedBusinessClock(datetime(2026, 10, 7, 12, tzinfo=TAIPEI_TIME_ZONE)))
    preview = workflow.preview(_CASE_NO, proposed, **replacement)
    request = OrderTermsApplyRequest(_CASE_NO, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint, IdempotencyKey('split-shorten-11-to-6'),
        ActorContext('synthetic-accounting'), '確認實際服務六天', CorrelationId('split-shorten-10-to-6'), **replacement)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert cash_snapshot(connection) == cash_before

    after = workspace.query(_CASE_NO)
    stages = [item for item in after.client_items if item.payment_stage in {'deposit', 'first', 'second'}]
    assert sum(item.expected_ntd for item in stages) == 14400
    assert after.subsidy_ntd == 12000
    salary_total = sum(item.expected_ntd for item in after.staff_items
                       if item.direction == 'payable' and item.summary_included)
    assert 0 < after.subsidy_ntd < salary_total == 14400
    assert not any(item.obligation_type == 'subsidy_return' for item in after.client_items)
    with connection.cursor() as cursor:
        cursor.execute('SELECT status,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
        assert cursor.fetchone() == {'status': '服務中', 'actual_end_date': date(2026, 10, 6)}

    if not confirm_before_completion:
        _finish_service_via_durable_worker(connection, monkeypatch, date(2026, 10, 6))

    before_plan = workspace.query(_CASE_NO)
    assert before_plan.subsidy_plan.selected_scheme is None
    assert not any(item.obligation_type in {'refund', 'subsidy_return'} for item in before_plan.client_items)
    assert cash_snapshot(connection) == cash_before
    if not deposit_reconciled:
        assert before_plan.reconciled_subsidy_evidence.customer_received == 0
        assert before_plan.subsidy_ntd == 12000
        assert not before_plan.subsidy_plan.events
        with connection.cursor() as cursor:
            cursor.execute('SELECT status,actual_end_date FROM orders WHERE case_no=%s', (_CASE_NO,))
            assert cursor.fetchone() == {'status': '訂單完成', 'actual_end_date': date(2026, 10, 6)}
        return
    plan_version = before_plan.subsidy_plan.version
    plan = workspace.preview_subsidy_plan(_CASE_NO, 'split', plan_version)
    assert workspace.query(_CASE_NO).client_items == before_plan.client_items
    assert plan.blocker is None, f'scheme-1 confirmation blocked: {plan.blocker}'
    assert plan.confirmation_only is confirm_before_completion
    if confirm_before_completion:
        assert not plan.payables
    else:
        assert {(item.recipient, item.amount_ntd) for item in plan.payables} == {
            ('staff:client', 2400), ('staff:subsidy', 12000)}
        with connection.cursor() as cursor:
            cursor.execute('SELECT funding_kind,amount_ntd FROM staff_obligation_installments '
                           'WHERE obligation_identity=%s', (plan.payables[0].identity,))
            assert {(row['funding_kind'], int(row['amount_ntd'])) for row in cursor.fetchall()} == {
                ('client', 14400), ('subsidy', 0)}
    applied = workspace.save_subsidy_plan(_CASE_NO, 'split', plan_version,
        'manual:split-deposit-only', 'synthetic-accounting', plan.fingerprint.value)
    assert workspace.save_subsidy_plan(_CASE_NO, 'split', plan_version,
        'manual:split-deposit-only', 'synthetic-accounting', plan.fingerprint.value) == applied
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
    from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff

    assert query_subsidy_payable_handoff(connection, _CASE_NO).staff_subsidy_reason is None
    staff_item = next(item for item in confirmed.staff_items
                      if item.direction == 'payable' and item.summary_included)
    with connection.cursor() as cursor:
        cursor.execute('SELECT funding_kind,amount_ntd FROM staff_obligation_installments '
                       'WHERE obligation_identity=%s', (staff_item.identity,))
        assert {(row['funding_kind'], int(row['amount_ntd'])) for row in cursor.fetchall()} == {
            ('client', 2400), ('subsidy', 12000)}

    confirmed_refunds = [item for item in confirmed.client_items if item.obligation_type == 'refund']
    assert [(item.expected_ntd, item.actual_ntd, item.remaining_ntd) for item in confirmed_refunds] == [
        (9600, 0, 9600)
    ], 'Confirmed scheme 1 must not wait for staff payouts to establish the client refund.'
    assert str(confirmed_refunds[0].due_date) == '2026-11-15'
    assert [(item.identity, item.expected_ntd, item.actual_ntd)
            for item in confirmed.client_items if item.payment_stage in {'deposit', 'first', 'second'}] == [
        (item.identity, item.expected_ntd, item.actual_ntd)
        for item in before_plan.client_items if item.payment_stage in {'deposit', 'first', 'second'}]
    assert not any(item.obligation_type == 'subsidy_return' for item in confirmed.client_items)
    assert staff_item.expected_ntd == 14400

    from subsystems.staff_payables.payout_reconciliation import StaffPayoutReconciliationError

    supplement = CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection))
    before_payout = cash_snapshot(connection)
    with pytest.raises(StaffPayoutReconciliationError, match='staff_payout_difference_mode_invalid'):
        with MySqlUnitOfWork(connection):
            supplement.execute(_CASE_NO, 'taishin', 'staff_salary', staff_item.identity, 12000, '2026-12-15',
                '完整付清台新分段不是少付', 'split-deposit-invalid-partial', 'synthetic-accounting', 'partial')
    assert cash_snapshot(connection) == before_payout
    for bank, amount, when, key, mode in (
        ('taishin', 12000, '2026-12-15', 'split-deposit-staff-subsidy', 'exact'),
        ('sinopac', 2400, '2026-11-15', 'split-deposit-staff-client', 'exact'),
    ):
        with MySqlUnitOfWork(connection) as unit:
            supplement.execute(_CASE_NO, bank, 'staff_salary', staff_item.identity, amount, when,
                '合成原出款', key, 'synthetic-accounting', mode)
            unit.commit()

    settled_staff = workspace.query(_CASE_NO)
    staff_item = next(item for item in settled_staff.staff_items
                      if item.direction == 'payable' and item.summary_included)
    assert (staff_item.actual_ntd, staff_item.remaining_ntd) == (14400, 0)
    refunds = [item for item in settled_staff.client_items if item.obligation_type == 'refund']
    refund_total = sum(item.expected_ntd for item in refunds)
    assert refund_total == 9600, (
        f'expected general refund 9600 (verified client cash 12000 - formal self-pay 2400), '
        f'actual {refund_total} from {[(item.expected_ntd, item.actual_ntd, item.remaining_ntd) for item in refunds]}')
    assert str(refunds[0].due_date) == '2026-11-15'

    with MySqlUnitOfWork(connection) as unit:
        supplement.execute(_CASE_NO, 'sinopac', 'client_refund', refunds[0].identity, 9600,
            '2026-11-15', '合成原出款', 'split-deposit-general-refund', 'synthetic-accounting')
        unit.commit()

    settled = workspace.query(_CASE_NO)
    refund = next(item for item in settled.client_items if item.obligation_type == 'refund')
    assert (refund.actual_ntd, refund.remaining_ntd) == (9600, 0)
    after_cash = cash_snapshot(connection)
    assert all(row in after_cash[table] for table, rows in cash_before.items() for row in rows)
    with connection.cursor() as cursor:
        cursor.execute("SELECT COALESCE(SUM(amount_ntd),0) total FROM client_ledger_entries "
                       "WHERE case_no=%s AND entry_type='receipt'", (_CASE_NO,))
        assert int(cursor.fetchone()['total']) == 12000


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

    original = {item['payment_stage']: item for item in receipt_application(connection).query(_CASE_NO)['obligations']}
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
    original = {item['payment_stage']: item for item in receipt_application(connection).query(_CASE_NO)['obligations']}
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
