"""SUBSIDY-FLOW: original ingestion, zero-write Preview, Apply and money owners."""
import os
from datetime import date, timedelta
from uuid import uuid4

import pandas as pd
import pymysql
import pytest

from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey

pytestmark = pytest.mark.skipif(os.getenv('SUBSIDY_CONFIRMATION_MYSQL') != '1', reason='explicit isolated MySQL acceptance')


def application(connection):
    from api.dependencies.finance_import import build_finance_import_application
    from infrastructure.mysql.finance_import_owning_domain_composite import MySqlFinanceImportOwningDomainComposite
    return build_finance_import_application(connection, MySqlFinanceImportOwningDomainComposite(connection))


@pytest.fixture
def connection(monkeypatch):
    from infrastructure.mysql import mysql_adapter
    config = dict(mysql_adapter.DB_CONFIG)
    assert os.getenv('APP_ENV') == 'development' and config['host'] in {'localhost','127.0.0.1'}
    assert config['database'].startswith('lu_test_subsidy_b_')
    c = pymysql.connect(**config, cursorclass=pymysql.cursors.DictCursor, autocommit=False)
    yield c
    c.rollback()
    c.close()


def seed(c, historical, scheme, *, paid=True, subsidy=12000, completed=True, actual_end=date(2026, 9, 10), staff=None,
         client_name='Synthetic Subsidy Client', total=30000, single_receivable=False, start_on=date(2026, 9, 1)):
    name = '合成月嫂' + uuid4().hex[:8].translate(str.maketrans('0123456789','qrstuvwxyz'))
    with c.cursor() as q:
        while True:
            case = f'{800+int(uuid4().hex[:3],16)%100:03d}{int(uuid4().hex[:3],16)%1000:06d}'
            q.execute('SELECT case_no FROM orders WHERE case_no=%s',(case,))
            if q.fetchone() is None:
                break
        status = ('歷史訂單－服務完成' if historical else '訂單完成') if completed else ('歷史訂單－服務中' if historical else '服務中')
        q.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,%s,'一般市民')",(case,client_name))
        q.execute("INSERT INTO orders(case_no,client_id,status,start_date,end_date,actual_start_date,actual_end_date,service_days,service_hours_per_day,floor_fee) "
                  "VALUES(%s,%s,%s,%s,%s,%s,%s,10,10,0)",
                  (case,q.lastrowid,status,start_on,start_on+timedelta(days=9),start_on,actual_end))
        q.execute('INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,0)',(case,))
        _seed_subsidy_pricing(q, case, total // 100)
        if historical:
            _seed_subsidy_historical_adoption(q, case, status)
        if staff is None:
            q.execute('INSERT INTO staff(name) VALUES(%s)', (name,))
            staff = q.lastrowid
        else:
            q.execute('SELECT name FROM staff WHERE id=%s', (staff,))
            name = q.fetchone()['name']
        q.execute('UPDATE orders SET staff_id=%s WHERE case_no=%s',(staff,case))
        q.execute("INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,status) VALUES(%s,%s,1,'completed')",(case,staff)); assignment=q.lastrowid
        identity='subsidy-fixture:'+uuid4().hex
        q.execute("INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) "
            "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,%s,'2026-10-15',%s,0,1,%s,'synthetic','Evidenced original payable fixture')",(identity,assignment,case,staff,total,'a'*64,identity)); event=q.lastrowid
        q.execute("INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,amount_due_ntd,due_date,status,current_event_id,payroll_version) "
            "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',%s,'2026-10-15','open',%s,1)",(identity,assignment,case,staff,total,event))
        if subsidy is not None:
            q.execute("INSERT INTO government_subsidy_amount_controls(case_no,period_year,amount_mode,computed_ntd,effective_ntd) VALUES(%s,2026,'manual',%s,%s)",(case,subsidy,subsidy))
        amounts=(5000,7000,total-12000-(subsidy if subsidy is not None else 12000)) if scheme=='split' else (5000,10000,total-15000)
        staged_amounts = (('first', total),) if single_receivable else zip(('deposit','first','second'), amounts)
        for stage,amount in staged_amounts:
            target=f'{case}:{stage}'
            q.execute("INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason) "
                "VALUES(%s,%s,%s,'receivable_from_client','established',0,%s,'2026-09-01',%s,0,%s,'synthetic','Evidenced original period fixture')",(target,case,stage,amount,target,target)); event=q.lastrowid
            q.execute("INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,status,current_event_id,projection_version) VALUES(%s,%s,%s,'receivable_from_client',%s,'2026-09-01','open',%s,0)",(target,case,stage,amount,event))
            if paid:
                q.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,'receipt',%s,'2026-09-01',%s,%s,'synthetic','Original allocated receipt fixture')",(case,amount,uuid4().hex,uuid4().hex)); entry=q.lastrowid
                q.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,1)',(entry,target,amount))
                q.execute("UPDATE client_obligations SET amount_due_ntd=0,status='settled' WHERE obligation_identity=%s",(target,))
        c.commit()
    return case,name,identity


def _seed_subsidy_pricing(cursor, case, rate):
    import json

    pricing = {
        'identity_name': '一般市民', 'rule': 'citizen', 'subsidy_hours': 40,
        'client': {'covered': rate, 'excess': rate},
        'payroll': {'covered': rate, 'excess': rate},
    }
    cursor.execute(
        "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
        "VALUES(%s,1,%s,'synthetic','case-specific rate',UTC_TIMESTAMP(6))",
        (case, json.dumps(pricing)),
    )
    cursor.execute("UPDATE orders SET pricing_revision=1,pricing_override_event_id=%s WHERE case_no=%s",
                   (cursor.lastrowid, case))


def _seed_subsidy_historical_adoption(cursor, case, status):
    cursor.execute(
        "INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,actor,"
        "business_date,expected_version,idempotency_key,facts_snapshot) VALUES(%s,'historical_order_adoption',"
        "'洽談中',%s,'synthetic','2026-09-10',0,%s,'{}')",
        (case, status, case + ':adopt-state'),
    )
    cursor.execute(
        "INSERT INTO historical_order_adoption_receipts(idempotency_key,command_fingerprint,source_event_identity,"
        "source_fingerprint,preview_fingerprint,case_no,outcome,expected_version,resulting_version,"
        "lifecycle_event_id,assignment_count,result_snapshot,actor,reason,correlation_id) "
        "VALUES(%s,%s,%s,%s,%s,%s,'adopted',0,1,%s,0,'{}','synthetic','original case',%s)",
        (case + ':adopt', 'a' * 64, case + ':original', 'b' * 64, 'c' * 64, case,
         cursor.lastrowid, case + ':adopt'),
    )
    cursor.execute("UPDATE orders SET lifecycle_version=1 WHERE case_no=%s", (case,))


def bank_source(c, tmp_path, case, name, scheme, *, cash=11970, bare_case=False, transaction_date=date(2026,11,15), memo_override=None):
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account
    memo = name+'補助款' if scheme=='split' else 'HC'+build_client_virtual_account(case)[-6:]+'雇主補助款'
    if bare_case:
        memo = 'HC'+build_client_virtual_account(case)[-6:]
    if memo_override is not None:
        memo = memo_override
    result = bank_workbook(c, tmp_path, [(transaction_date, cash, memo)])
    assert result.canonical_created_count == 1
    return result.batch_identity


def bank_workbook(c, tmp_path, transactions):
    from api.dependencies.finance_import import get_finance_import_ingestion_service

    path=tmp_path/(uuid4().hex+'.xlsx')
    rows = [['說明'], ['序號','交易日期','交易時間','帳務日期','摘要','支出金額','存入金額','帳戶餘額','備註']]
    for index, (transaction_date, cash, memo) in enumerate(transactions, start=1):
        date_text = transaction_date.strftime('%Y/%m/%d') if transaction_date else ''
        rows.append([f'{index:04d}', date_text, '09:00:00', date_text, '轉出', cash, '', 90000, memo])
    pd.DataFrame(rows).to_excel(path, index=False, header=False)
    ingest = get_finance_import_ingestion_service()
    result = ingest(str(path), IdempotencyKey('ingest:' + uuid4().hex), ActorContext('synthetic'))
    c.rollback()  # Refresh the read-only pre-ingest REPEATABLE READ snapshot.
    return result


def sinopac_staff_workbook(c, tmp_path, case, name, *, account='123456789012', cash=17985, transaction_date=date(2026, 10, 15),
                           balance=90000, reference=None):
    from api.dependencies.finance_import import get_finance_import_ingestion_service
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account

    path = tmp_path / (uuid4().hex + '.xlsx')
    headers = ['帳號', '交易日', '計息日', '入帳日', '摘要', '幣別', '支出', '存入', '餘額', '銷帳編號', '交易參考編號', '', '更正註記', '存摺備註']
    day = transaction_date.strftime('%Y/%m/%d')
    row = [account, f'{day} 09:00:00', day, day, '轉帳', 'TWD', cash, None, balance, '', reference or account,
           'synthetic', None, f'{name} 薪資 HC{build_client_virtual_account(case)[-6:]}']
    pd.DataFrame([headers, row]).to_excel(path, sheet_name='來源', index=False, header=False)
    result = get_finance_import_ingestion_service()(
        str(path), IdempotencyKey('ingest:' + uuid4().hex), ActorContext('synthetic'))
    c.rollback()
    return result


def snapshot(c, case):
    with c.cursor() as q:
        result={}
        for table in ('finance_case_subsidy_plan_events','client_obligation_events','client_ledger_entries','staff_obligation_events'):
            q.execute(f'SELECT COUNT(*) n FROM {table} WHERE case_no=%s',(case,));result[table]=q.fetchone()['n']
        q.execute('SELECT COUNT(*) n FROM staff_obligation_installments i JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s',(case,));result['installments']=q.fetchone()['n']
    return result


def original_receipt_snapshot(
    connection: pymysql.connections.Connection, case: str,
) -> tuple[tuple[dict[str, object], ...], tuple[dict[str, object], ...]]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT * FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt' ORDER BY id",
            (case,),
        )
        entries = tuple(cursor.fetchall())
        cursor.execute(
            "SELECT a.* FROM client_ledger_obligation_allocations a "
            "JOIN client_ledger_entries e ON e.id=a.ledger_entry_id "
            "WHERE e.case_no=%s AND e.entry_type='receipt' ORDER BY a.id",
            (case,),
        )
        allocations = tuple(cursor.fetchall())
    return entries, allocations


def _save_manual_plan(connection, case: str, scheme: str, *, event_only: bool = False) -> None:
    from infrastructure.mysql.accounting_workspace_repository import (
        MySqlAccountingWorkspaceState, build_accounting_workspace,
    )
    if event_only:
        MySqlAccountingWorkspaceState(connection).append_subsidy_plan(
            case, 1, scheme, 'synthetic', 'manual-fixture:' + uuid4().hex,
        )
        connection.commit()
        return
    workspace = build_accounting_workspace(connection)
    preview = workspace.preview_subsidy_plan(case, scheme, 0)
    assert preview.blocker is None, (case, scheme, preview.blocker)
    workspace.save_subsidy_plan(case, scheme, 0, 'manual-fixture:' + uuid4().hex, 'synthetic', preview.fingerprint.value)
    connection.commit()


@pytest.mark.parametrize('scenario', ['unique_month', 'first_day_of_month', 'same_month', 'no_month', 'suffix', 'wrong_suffix', 'missing_date', 'rematch'])
def test_shared_client_name_refund_uses_the_unique_eligible_case(connection, tmp_path, scenario):
    from contextlib import closing
    from api.dependencies.finance_import import get_finance_import_query_service
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest, PendingReconciliationRequest

    name = '合成同名客戶' + uuid4().hex[:8].translate(str.maketrans('0123456789', 'qrstuvwxyz'))
    first, _, _ = seed(connection, False, 'advance', client_name=name)
    second, _, _ = seed(connection, True, 'advance', client_name=name, subsidy=8000,
                       actual_end=date(2026, 9 if scenario in {'same_month', 'suffix'} else 10, 20))
    _save_manual_plan(connection, first, 'advance', event_only=True)
    _save_manual_plan(connection, second, 'advance', event_only=True)
    before_receipts = {case: original_receipt_snapshot(connection, case) for case in (first, second)}
    date_on = date(2026, 10 if scenario == 'no_month' else 11, 1 if scenario == 'first_day_of_month' else 15)
    memo = name + ' GB,轉入0000000000000003'
    if scenario in {'suffix', 'wrong_suffix'}:
        suffix_case = first
        if scenario == 'wrong_suffix':
            suffix_case, _, _ = seed(connection, False, 'advance')
            _save_manual_plan(connection, suffix_case, 'advance', event_only=True)
        memo = name + ' HC' + build_client_virtual_account(suffix_case)[-6:]
    receipt = bank_workbook(connection, tmp_path, [(None if scenario == 'missing_date' else date_on, 11970, memo)])
    if scenario == 'missing_date':
        assert receipt.canonical_created_count == 0 and receipt.source_warning_count == 1
        assert {case: original_receipt_snapshot(connection, case) for case in (first, second)} == before_receipts
        return
    assert receipt.canonical_created_count == 1
    before = {case: snapshot(connection, case) for case in (first, second)}
    app = application(connection)
    correlation = CorrelationId('synthetic-shared-client-name')
    plan = app.preview_batch(receipt.batch_identity, correlation, automatic=scenario == 'first_day_of_month')
    row, = plan.rows
    reason = {
        'same_month': 'client_subsidy_multiple_same_month_cases',
        'no_month': 'outgoing_client_refund_month_no_match',
        'wrong_suffix': 'client_subsidy_memo_recipient_unconfirmed',
    }.get(scenario)
    with closing(get_finance_import_query_service()) as query:
        listed, = next(query).bank_transactions(bank='taishin', direction='outgoing', status='pending',
            start=None, end=None, search='', limit=1, before_row_id=None,
            row_id=int(row.row_identity.rsplit(':', 1)[-1]))['items']
    if reason:
        assert not plan.dispatchable_rows and row.pending_reason == reason
        assert listed['cases'] == [] and listed['reconciliation_target'] is None
    else:
        assert plan.dispatchable_rows == (row,) and row.subsidy_preflight.case_no == first
        assert listed['cases'] == [first]
    assert {case: snapshot(connection, case) for case in (first, second)} == before
    assert {case: original_receipt_snapshot(connection, case) for case in (first, second)} == before_receipts

    request = FinanceImportApplyRequest(receipt.batch_identity, ExpectedVersion(plan.batch_version), plan.fingerprint,
        IdempotencyKey('shared-client:' + uuid4().hex), ActorContext('synthetic'), '', correlation)
    if scenario == 'rematch':
        applied = app.reconcile_pending(PendingReconciliationRequest(request.idempotency_key, request.actor, correlation))
        assert applied.reconciled_count >= 1
        assert snapshot(connection, second) == before[second]
        assert snapshot(connection, first)['client_ledger_entries'] == before[first]['client_ledger_entries'] + 1
        assert {case: original_receipt_snapshot(connection, case) for case in (first, second)} == before_receipts
        return
    applied = app.apply_batch(request)
    assert {case: original_receipt_snapshot(connection, case) for case in (first, second)} == before_receipts
    assert applied.reconciled_count == (0 if reason else 1)
    assert snapshot(connection, second) == before[second]
    if reason:
        assert snapshot(connection, first) == before[first]
    else:
        assert snapshot(connection, first)['client_ledger_entries'] == before[first]['client_ledger_entries'] + 1
        after = {case: snapshot(connection, case) for case in (first, second)}
        assert app.apply_batch(request) == applied
        assert {case: snapshot(connection, case) for case in (first, second)} == after
        assert {case: original_receipt_snapshot(connection, case) for case in (first, second)} == before_receipts


def test_mixed_statement_continues_with_eligible_rows_and_corrected_workbook(connection, tmp_path):
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest
    from subsystems.finance_import.query import FinanceImportQueryService

    good, _, _ = seed(connection, True, 'advance')
    conflict, staff_name, _ = seed(connection, False, 'split', completed=False)
    wrong_month, _, _ = seed(connection, True, 'advance')
    short_paid, _, _ = seed(connection, False, 'advance')
    no_advance, _, _ = seed(connection, False, 'advance', paid=False)
    for case in (good, wrong_month, short_paid, no_advance):
        _save_manual_plan(connection, case, 'advance', event_only=True)
    _save_manual_plan(connection, conflict, 'split', event_only=True)

    def memo(case, suffix='雇主補助款'):
        return 'HC' + build_client_virtual_account(case)[-6:] + suffix

    november = date(2026, 11, 15)
    good_row = (november, 11900, memo(good))
    imported = bank_workbook(connection, tmp_path, [
        good_row,
        (november, 12000, memo(conflict)),
        (november, 12000, memo(conflict, staff_name + '補助款')),
        (date(2026, 12, 15), 12000, memo(wrong_month)),
        (november, 11899, memo(short_paid)),
        (november, 12000, memo(no_advance)),
        (november, 12000, '無法辨識的合成備註'),
    ])
    assert imported.canonical_created_count == 6
    cases = (good, conflict, wrong_month, short_paid, no_advance)
    before = {case: snapshot(connection, case) for case in cases}
    app = application(connection)
    correlation = CorrelationId('synthetic-mixed-statement')
    plan = app.preview_batch(imported.batch_identity, correlation)
    assert {case: snapshot(connection, case) for case in cases} == before
    pending = {}
    for row in plan.rows:
        if row.pending_reason:
            key = row.subsidy_preflight.case_no if row.subsidy_preflight else conflict
            pending.setdefault(key, []).append(row.pending_reason)
    assert sorted(pending[conflict]) == ['subsidy_confirmation_plan_conflict', 'subsidy_service_not_completed']
    blocked_refund, = [row for row in plan.rows if row.pending_reason == 'subsidy_confirmation_plan_conflict']
    assert blocked_refund.verified_subsidy_case_no == conflict
    assert blocked_refund.subsidy_preflight is None
    assert pending[wrong_month] == ['outgoing_client_refund_month_no_match']
    assert pending[short_paid] == ['outgoing_client_refund_amount_mismatch']
    assert pending[no_advance] == ['客戶實際墊款依據不足，保留既有款項並待確認。']
    assert [row.subsidy_preflight.case_no for row in plan.dispatchable_rows] == [good]

    request = FinanceImportApplyRequest(imported.batch_identity, ExpectedVersion(plan.batch_version), plan.fingerprint,
        IdempotencyKey('mixed:' + uuid4().hex), ActorContext('synthetic'), '', correlation)
    receipt = app.apply_batch(request)
    assert receipt.reconciled_count == 1
    bank_query = FinanceImportQueryService(connection)
    for row in plan.rows:
        if row.pending_reason:
            saved, = bank_query.bank_transactions(bank='taishin', direction='outgoing', status='pending',
                start=None, end=None, search='', limit=1, before_row_id=None,
                row_id=int(row.row_identity.rsplit(':', 1)[-1]))['items']
            assert saved['recorded_pending_reason'] == row.pending_reason
    assert all(snapshot(connection, case) == before[case] for case in cases if case != good)
    assert app.apply_batch(request) == receipt

    corrected = bank_workbook(connection, tmp_path, [
        good_row, (november, 12000, memo(wrong_month)), (november, 11900, memo(short_paid)),
    ])
    assert (corrected.canonical_created_count, corrected.duplicate_occurrence_count) == (2, 1)
    plan = app.preview_batch(corrected.batch_identity, correlation)
    assert {row.subsidy_preflight.case_no for row in plan.dispatchable_rows} == {wrong_month, short_paid}
    receipt = app.apply_batch(FinanceImportApplyRequest(corrected.batch_identity, ExpectedVersion(plan.batch_version),
        plan.fingerprint, IdempotencyKey('corrected:' + uuid4().hex), ActorContext('synthetic'), '', correlation))
    assert receipt.reconciled_count == 2


def test_mixed_shared_name_statement_respects_order_and_refund_state(connection, tmp_path):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest

    base = '合成退款' + uuid4().hex[:8].translate(str.maketrans('0123456789', 'qrstuvwxyz'))
    workspace = build_accounting_workspace(connection)
    app = application(connection)
    correlation = CorrelationId('synthetic-shared-name-status-matrix')
    november = date(2026, 11, 15)
    cases = []
    targets = set()
    transactions = []
    for suffix in ('進行', '未墊', '已退', '皆未墊'):
        name = base + suffix
        eligible, _, _ = seed(connection, False, 'advance', client_name=name, paid=suffix != '皆未墊')
        other, _, _ = seed(connection, True, 'advance', client_name=name, completed=suffix != '進行',
                           paid=suffix not in {'未墊', '皆未墊'})
        _save_manual_plan(connection, eligible, 'advance', event_only=True)
        if suffix != '已退':
            _save_manual_plan(connection, other, 'advance', event_only=True)
        cases.extend((eligible, other))
        if suffix != '皆未墊':
            targets.add(eligible)
        if suffix == '已退':
            preview = workspace.preview_subsidy_plan(other, 'advance', 0)
            workspace.save_subsidy_plan(other, 'advance', 0, 'settled-fixture:' + uuid4().hex, 'synthetic', preview.fingerprint.value)
            connection.commit()
            original = bank_source(connection, tmp_path, other, name, 'advance')
            plan = app.preview_batch(original, correlation)
            assert app.apply_batch(FinanceImportApplyRequest(original, ExpectedVersion(plan.batch_version), plan.fingerprint,
                IdempotencyKey('settled-fixture:' + uuid4().hex), ActorContext('synthetic'), '', correlation)).reconciled_count == 1
        transactions.append((november, 11970, name + ' GB,轉入0000000000000003'))

    before = {case: snapshot(connection, case) for case in cases}
    before_receipts = {case: original_receipt_snapshot(connection, case) for case in cases}
    imported = bank_workbook(connection, tmp_path, transactions)
    assert imported.canonical_created_count == 4
    plan = app.preview_batch(imported.batch_identity, correlation)
    assert {row.subsidy_preflight.case_no for row in plan.dispatchable_rows} == targets
    assert [row.pending_reason for row in plan.rows if row.pending_reason] == ['outgoing_client_refund_month_no_match']
    assert {case: snapshot(connection, case) for case in cases} == before
    assert {case: original_receipt_snapshot(connection, case) for case in cases} == before_receipts
    request = FinanceImportApplyRequest(imported.batch_identity, ExpectedVersion(plan.batch_version), plan.fingerprint,
        IdempotencyKey('status-matrix:' + uuid4().hex), ActorContext('synthetic'), '', correlation)
    receipt = app.apply_batch(request)
    assert receipt.reconciled_count == 3
    for case in cases:
        after = snapshot(connection, case)
        if case in targets:
            assert after['client_ledger_entries'] == before[case]['client_ledger_entries'] + 1
        else:
            assert after == before[case]
    assert {case: original_receipt_snapshot(connection, case) for case in cases} == before_receipts
    after_apply = {case: snapshot(connection, case) for case in cases}
    assert app.apply_batch(request) == receipt
    assert {case: snapshot(connection, case) for case in cases} == after_apply
    assert {case: original_receipt_snapshot(connection, case) for case in cases} == before_receipts


def test_shared_name_with_suffix_can_manually_reconcile_cross_month(connection, tmp_path):
    from contextlib import closing
    from api.dependencies.client_refund_reversal import ClientRefundReversalApplication
    from api.dependencies.finance_import import get_finance_import_query_service
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType, ClientRefundPurpose
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_refund_reversal_repository import (
        ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
    )
    from subsystems.finance_import.import_workflow import PendingReconciliationRequest
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalError, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
    )
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account

    name = '合成跨月' + uuid4().hex[:8].translate(str.maketrans('0123456789', 'qrstuvwxyz'))
    first, _, _ = seed(connection, False, 'advance', client_name=name,
                        start_on=date(2026, 6, 1), actual_end=date(2026, 6, 10))
    second, _, _ = seed(connection, True, 'advance', client_name=name, actual_end=date(2026, 10, 20))
    workspace = build_accounting_workspace(connection)
    payable = workspace.preview_subsidy_plan(first, 'advance', 0)
    workspace.save_subsidy_plan(first, 'advance', 0, 'wrong-month-fixture:' + uuid4().hex, 'synthetic', payable.fingerprint.value)
    other_payable = workspace.preview_subsidy_plan(second, 'advance', 0)
    workspace.save_subsidy_plan(second, 'advance', 0, 'wrong-month-fixture:' + uuid4().hex, 'synthetic', other_payable.fingerprint.value)
    connection.commit()
    account = build_client_virtual_account(first)
    assert account is not None
    memo = name + ' HC' + account[-6:]
    original = bank_workbook(connection, tmp_path, [(date(2026, 9, 5), 11970, memo)])
    assert original.canonical_created_count == 1
    before = {case: snapshot(connection, case) for case in (first, second)}
    correlation = CorrelationId('shared-name-wrong-month')
    app = application(connection)
    plan = app.preview_batch(original.batch_identity, correlation, automatic=True)
    row, = plan.rows
    assert not plan.dispatchable_rows and row.pending_reason == 'outgoing_client_refund_month_no_match'
    row_id = row.row_identity.rsplit(':', 1)[-1]
    app.reconcile_pending(PendingReconciliationRequest(IdempotencyKey('cross-month-no-auto:' + uuid4().hex),
        ActorContext('synthetic'), correlation))
    assert app.preview_batch(original.batch_identity, correlation, automatic=True).dispatchable_rows == ()
    assert {case: snapshot(connection, case) for case in (first, second)} == before
    assert payable.refund_plan is not None and payable.refund_plan.due_date == date(2026, 8, 15)
    selection = ClientRefundReversalSelection(first, ClientFinanceCorrectionType.REFUND, ClientRefundPurpose.SUBSIDY_RETURN,
        bank_fact_identities=(row_id,), obligation_identities=(payable.refund_plan.obligation_identity,))
    refund_repository = MySqlClientRefundReversalRepository(connection)
    refund_workflow = ClientRefundReversalApplication(refund_repository, ClientRefundReversalWorkflow(
        refund_repository, lambda: ClientRefundReversalMySqlUnitOfWork(connection),
    ))
    preview = refund_workflow.preview(selection, correlation)
    assert preview.candidate.allocations[0].amount.amount == 12000
    assert other_payable.refund_plan is not None
    wrong_case = ClientRefundReversalSelection(second, ClientFinanceCorrectionType.REFUND, ClientRefundPurpose.SUBSIDY_RETURN,
        bank_fact_identities=(row_id,), obligation_identities=(other_payable.refund_plan.obligation_identity,))
    with pytest.raises(ClientRefundReversalError) as error:
        refund_workflow.preview(wrong_case, correlation)
    assert error.value.error.code == 'client_subsidy_memo_case_mismatch'
    with closing(get_finance_import_query_service()) as query:
        listed, = next(query).bank_transactions(bank='taishin', direction='outgoing', status='pending',
            start=None, end=None, search='', limit=1, before_row_id=None, row_id=int(row_id))['items']
    assert listed['cases'] == [first]
    target = listed['reconciliation_target']
    assert target is not None
    assert target['obligation_identities'] == [payable.refund_plan.obligation_identity]
    assert target['requires_selection']
    assert listed['client_subsidy_batch_identity'] is None
    assert {case: snapshot(connection, case) for case in (first, second)} == before

    command = ClientRefundReversalApplyRequest(selection, ExpectedVersion(preview.account_version),
        preview.fingerprint, IdempotencyKey('manual-cross-month:' + uuid4().hex), ActorContext('synthetic'), '', correlation)
    receipt = refund_workflow.apply(command)
    connection.commit()
    assert refund_workflow.apply(command) == receipt
    assert receipt.affected_obligations == selection.obligation_identities
    assert snapshot(connection, first)['client_ledger_entries'] == before[first]['client_ledger_entries'] + 1
    assert snapshot(connection, second) == before[second]
    with connection.cursor() as cursor:
        cursor.execute('SELECT status,amount_due_ntd FROM client_obligations WHERE obligation_identity=%s',
                       selection.obligation_identities)
        assert cursor.fetchone() == {'status':'settled','amount_due_ntd':0}
        cursor.execute('SELECT reconciliation_status FROM finance_import_rows WHERE id=%s', (row_id,))
        assert cursor.fetchone()['reconciliation_status'] == 'reconciled'


def test_taishin_subsidy_purpose_correction_is_case_scoped_versioned_and_does_not_post(connection, tmp_path):
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account
    from subsystems.finance_import.query import FinanceImportQueryService

    customer_name = '合成收款對象' + uuid4().hex[:8].translate(str.maketrans('0123456789', 'qrstuvwxyz'))
    case, _, _ = seed(connection, False, 'advance', client_name=customer_name)
    other, _, _ = seed(connection, False, 'advance', client_name=customer_name)
    suffix = build_client_virtual_account(case)[-6:]
    batch = bank_source(connection, tmp_path, case, '', 'advance',
                        memo_override=f'HC{suffix}{customer_name}補助款')
    app = application(connection)
    row, = app.preview_batch(batch, CorrelationId('subsidy-purpose')).rows
    assert row.classification_type.value == 'client_subsidy_return'
    row_id = int(row.row_identity.rsplit(':', 1)[-1])
    with connection.cursor() as cursor:
        cursor.execute('SELECT staff_id,client_id FROM orders WHERE case_no=%s', (case,))
        owner = cursor.fetchone()
        cursor.execute('SELECT client_id FROM orders WHERE case_no=%s', (other,))
        other_client = cursor.fetchone()['client_id']
        cursor.execute('UPDATE staff SET name=%s WHERE id=%s', (customer_name, owner['staff_id']))
    connection.commit()
    before = snapshot(connection, case), snapshot(connection, other)
    listed, = FinanceImportQueryService(connection).bank_transactions(
        bank='taishin', direction='outgoing', status='pending', start=None, end=None,
        search='', limit=1, before_row_id=None, row_id=row_id,
    )['items']
    review = listed['purpose_review']
    assert {(entry['case_no'], entry['purpose'], entry['person_id']) for entry in review['candidates']} == {
        (case, 'staff_salary', owner['staff_id']), (case, 'client_refund', owner['client_id']),
    }
    version = review['classification_version']
    correct = app.workflow.pair_unreconciled_bank_row
    actor = ActorContext('synthetic')
    assert correct(row_id, other, 'client_refund', other_client, actor,
                   expected_classification_version=version) == 'conflict'
    assert correct(row_id, case, 'staff_salary', owner['staff_id'], actor,
                   expected_classification_version=version + 1) == 'conflict'
    assert correct(row_id, case, 'staff_salary', owner['staff_id'], actor,
                   expected_classification_version=version) == 'paired'
    assert correct(row_id, case, 'staff_salary', owner['staff_id'], actor,
                   expected_classification_version=version) == 'conflict'
    assert (snapshot(connection, case), snapshot(connection, other)) == before
    with connection.cursor() as cursor:
        cursor.execute("SELECT classification_version,classification_type FROM finance_import_classification_events "
                       "WHERE finance_import_row_id=%s ORDER BY classification_version", (row_id,))
        assert cursor.fetchall() == [
            {'classification_version': version, 'classification_type': 'client_subsidy_return'},
            {'classification_version': version + 1, 'classification_type': 'staff_payout'},
        ]
        cursor.execute('SELECT reconciliation_status FROM finance_import_rows WHERE id=%s', (row_id,))
        assert cursor.fetchone() == {'reconciliation_status': 'pending'}


@pytest.mark.parametrize('close_older', (False, True), ids=('dates-only', 'exclude-root-closed'))
def test_cross_month_client_refund_candidates_are_sorted_and_pairing_stays_manual(connection, tmp_path, close_older):
    from contextlib import closing
    from api.dependencies.finance_import import get_finance_import_query_service
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.import_workflow import PendingReconciliationRequest

    name = '合成跨月群組' + uuid4().hex[:8].translate(str.maketrans('0123456789', 'qrstuvwxyz'))
    older, _, _ = seed(connection, close_older, 'advance', client_name=name)
    closer, _, _ = seed(connection, False, 'advance', client_name=name, actual_end=date(2026, 10, 20))
    ineligible, _, _ = seed(connection, False, 'advance', client_name=name, completed=False)
    workspace = build_accounting_workspace(connection)
    for case_no in (older, closer):
        preview = workspace.preview_subsidy_plan(case_no, 'advance', 0)
        assert preview.refund_plan is not None
        workspace.save_subsidy_plan(case_no, 'advance', 0, 'refund-fixture:' + uuid4().hex,
                                    'synthetic', preview.fingerprint.value)
    connection.commit()
    if close_older:
        from infrastructure.mysql.subsidy_confirmation_repository import match_client_subsidy_month
        from subsystems.finance_import.staging import dated_subsidy_refund_candidates

        current = workspace.query(older)
        versions = {item.identity: item.version for item in (*current.client_items, *current.staff_items)}
        with connection.cursor() as cursor:
            cursor.execute('SELECT case_no,client_id FROM orders WHERE case_no IN (%s,%s)', (older, closer))
            client_ids = {row['case_no']: row['client_id'] for row in cursor.fetchall()}
        old_due = date(2026, 11, 15)
        with connection.cursor() as cursor:
            assert match_client_subsidy_month(connection, cursor, old_due, tuple(client_ids.values())) == older
        workspace.mark_historical(older, '', versions, 'root-close-cross-month:'+older, 'synthetic',
                                  allow_existing_bank_evidence=True)
        with connection.cursor() as cursor:
            with pytest.raises(ValueError, match='^outgoing_client_refund_month_no_match$'):
                match_client_subsidy_month(connection, cursor, old_due, tuple(client_ids.values()))
            candidates = tuple({'case_no': case, 'person_id': person, 'purpose': 'client_subsidy_return'}
                               for case, person in client_ids.items())
            assert [row['case_no'] for row in dated_subsidy_refund_candidates(cursor, candidates, old_due)] == [closer]
    app = application(connection)
    monthly = bank_workbook(connection, tmp_path, [(date(2027, 1, 5), 11970, name + ' GB,轉入0000000000000003')])
    correlation = CorrelationId('taishin-refund-cross-month-candidates')
    plan = app.preview_batch(monthly.batch_identity, correlation, automatic=True)
    row, = plan.rows
    assert not plan.dispatchable_rows and row.pending_reason == 'outgoing_client_refund_month_no_match'
    row_id = int(row.row_identity.rsplit(':', 1)[-1])

    def query_row():
        with closing(get_finance_import_query_service()) as query:
            listed, = next(query).bank_transactions(bank='taishin', direction='outgoing', status='pending',
                start=None, end=None, search='', limit=1, before_row_id=None, row_id=row_id)['items']
        return listed

    before = {case: snapshot(connection, case) for case in (older, closer, ineligible)}
    listed = query_row()
    assert listed['reconciliation_target'] is None
    candidates = listed.get('pairing_candidates', ())
    assert tuple(candidate['case_no'] for candidate in candidates) == ((closer,) if close_older else (closer, older))
    actor = ActorContext('synthetic')
    assert app.workflow.pair_unreconciled_bank_row(row_id, closer, 'client_subsidy_return', candidates[0]['person_id'], actor) == 'paired'
    listed = query_row()
    target = listed['reconciliation_target']
    assert target is not None and target['case_no'] == closer and target['requires_selection']
    assert listed['client_subsidy_batch_identity'] is None
    app.reconcile_pending(PendingReconciliationRequest(IdempotencyKey('paired-no-auto:' + uuid4().hex), actor, correlation))
    assert {case: snapshot(connection, case) for case in (older, closer, ineligible)} == before


@pytest.mark.parametrize('other_status', ['different_month', 'same_month', 'in_service', 'paid', 'rematch'])
def test_staff_subsidy_case_match_with_multiple_assignments(connection, tmp_path, other_status):
    from dataclasses import replace
    from functools import partial

    from infrastructure.mysql.accounting_workspace_repository import (
        MySqlAccountingWorkspaceState, build_accounting_workspace,
    )
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest, PendingReconciliationRequest
    from subsystems.finance_import.query import FinanceImportQueryService
    from infrastructure.mysql.subsidy_confirmation_repository import qualify_staff_subsidy_manual_review

    case, name, _ = seed(connection, False, 'split', paid=False)
    with connection.cursor() as cursor:
        cursor.execute('SELECT staff_id FROM orders WHERE case_no=%s', (case,))
        staff = cursor.fetchone()['staff_id']
    other, _, _ = seed(connection, True, 'split', staff=staff, completed=other_status != 'in_service',
                       actual_end=date(2026, 10 if other_status in {'different_month', 'rematch'} else 9, 20), subsidy=8000, paid=False)
    workspace = build_accounting_workspace(connection)
    before = workspace.query(case)
    assert before.scheme == 'unknown'
    assert before.subsidy_ntd == 12000 and not before.subsidy_payments
    _save_manual_plan(connection, case, 'split', event_only=True)
    _save_manual_plan(connection, other, 'split', event_only=True)
    app = application(connection)
    correlation = CorrelationId('staff-subsidy-candidates')
    if other_status == 'paid':
        account = build_client_virtual_account(other)
        assert account is not None
        paid_batch = bank_source(connection, tmp_path, other, name, 'split', cash=8000,
            memo_override=name + ' HC' + account[-6:])
        paid_plan = app.preview_batch(paid_batch, correlation)
        assert app.apply_batch(FinanceImportApplyRequest(paid_batch, ExpectedVersion(paid_plan.batch_version),
            paid_plan.fingerprint, IdempotencyKey('paid-staff:' + uuid4().hex), ActorContext('synthetic'), '', correlation)).reconciled_count == 1
    other_before = workspace.query(other)
    batch = bank_source(connection, tmp_path, case, name, 'split',
                        memo_override=name + ' 　GB,轉入' + '0' * 15 + '3')
    plan = app.preview_batch(batch, correlation)
    row, = plan.rows
    row_id = int(row.row_identity.rsplit(':', 1)[-1])
    bank_query = FinanceImportQueryService(connection,
        qualify_staff_subsidy_manual_review=partial(qualify_staff_subsidy_manual_review, connection))
    bank_filters = dict(
        bank='taishin', direction='outgoing', status='pending', start=None, end=None,
        search='', limit=1, before_row_id=None, row_id=row_id,
    )
    bank_row, = bank_query.bank_transactions(**bank_filters)['items']
    assert bank_row['classification_type'] in {'staff_legacy_subsidy', 'staff_payout'}
    assert bank_row['staff_subsidy_batch_identity'] == batch
    actor = ActorContext('synthetic')
    selections = ()
    if other_status == 'same_month':
        assert not plan.dispatchable_rows
        assert row.pending_reason == 'staff_subsidy_multiple_same_month_cases'
        target = bank_row['reconciliation_target']
        assert target is not None
        assert bank_row['staff_subsidy_manual_review_allowed']
        assert set(bank_row['cases']) == {case, other}
        assert len(target['obligation_identities']) == 2
        app.reconcile_pending(PendingReconciliationRequest(IdempotencyKey('rematch-staff:' + uuid4().hex),
            actor, correlation))
        assert not app.preview_batch(batch, correlation).dispatchable_rows
        selections = ((row.row_identity, case),)
        plan = app.preview_batch(batch, correlation, selections)

    assert len(plan.dispatchable_rows) == 1, [item.pending_reason for item in plan.rows]
    preflight = plan.dispatchable_rows[0].subsidy_preflight
    assert preflight is not None
    assert (preflight.case_no, preflight.payable_amount_ntd) == (case, 12000)
    if other_status == 'rematch':
        receipt = app.reconcile_pending(PendingReconciliationRequest(IdempotencyKey('unique-staff-rematch:' + uuid4().hex),
            actor, correlation))
        assert receipt.reconciled_count >= 1
    else:
        receipt = app.apply_batch(FinanceImportApplyRequest(
            batch, ExpectedVersion(plan.batch_version), plan.fingerprint,
            IdempotencyKey('apply:' + uuid4().hex), actor, '', correlation, staff_subsidy_selections=selections,
        ))
        assert receipt.reconciled_count == 1
    assert app.preview_batch(batch, correlation).rows[0].disposition.value == 'existing'
    state = MySqlAccountingWorkspaceState(connection)
    assert state.subsidy_plan(case).selected_scheme == 'split'
    other_after = workspace.query(other)
    assert other_after.subsidy_plan == other_before.subsidy_plan
    assert other_after.subsidy_payments == other_before.subsidy_payments
    assert tuple(replace(item, version='') for item in other_after.staff_items) == tuple(
        replace(item, version='') for item in other_before.staff_items)


@pytest.mark.parametrize('existing_installment', [False, True])
def test_staff_subsidy_suffix_with_wrong_month_requires_manual_reconciliation(connection, tmp_path, existing_installment):
    from dataclasses import replace
    from functools import partial
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account
    from subsystems.finance_import.import_workflow import PendingReconciliationRequest
    from subsystems.finance_import.query import FinanceImportQueryService
    from infrastructure.mysql.subsidy_confirmation_repository import qualify_staff_subsidy_manual_review
    from subsystems.staff_payables.payout_reconciliation import (
        StaffPayoutApplyRequest, StaffPayoutReconciliationError, StaffPayoutSelection,
    )

    case, name, identity = seed(connection, False, 'split')
    with connection.cursor() as cursor:
        cursor.execute('SELECT staff_id FROM orders WHERE case_no=%s', (case,))
        staff = cursor.fetchone()['staff_id']
    other, _, other_identity = seed(connection, True, 'split', staff=staff, actual_end=date(2026, 10, 20))
    workspace = build_accounting_workspace(connection)
    if existing_installment:
        preview = workspace.preview_subsidy_plan(case, 'split', 0)
        workspace.save_subsidy_plan(case, 'split', 0, 'split-fixture:' + uuid4().hex, 'synthetic', preview.fingerprint.value)
        connection.commit()
    else:
        _save_manual_plan(connection, case, 'split', event_only=True)
    memo = name + ' HC' + build_client_virtual_account(case)[-6:]
    batch = bank_source(connection, tmp_path, case, name, 'split', transaction_date=date(2026, 12, 15), memo_override=memo)
    before = {case_no: workspace.query(case_no) for case_no in (case, other)}
    app = application(connection)
    correlation = CorrelationId('staff-subsidy-wrong-month')
    plan = app.preview_batch(batch, correlation)
    row, = plan.rows
    assert not plan.dispatchable_rows and row.pending_reason == 'outgoing_staff_payout_month_no_match'
    app.reconcile_pending(PendingReconciliationRequest(IdempotencyKey('rematch-wrong-month:' + uuid4().hex),
        ActorContext('synthetic'), correlation))
    assert app.preview_batch(batch, correlation).rows[0].pending_reason == 'outgoing_staff_payout_month_no_match'
    row_id = row.row_identity.rsplit(':', 1)[-1]
    query = FinanceImportQueryService(connection,
        qualify_staff_subsidy_manual_review=partial(qualify_staff_subsidy_manual_review, connection))
    listed, = query.bank_transactions(
        bank='taishin', direction='outgoing', status='pending', start=None, end=None,
        search='', limit=1, before_row_id=None, row_id=int(row_id),
    )['items']
    assert listed['reconciliation_target']['case_no'] == case
    assert listed['reconciliation_target']['obligation_identities'] == [identity]
    assert listed['staff_subsidy_manual_review_allowed']
    with connection.cursor() as cursor:
        cursor.execute("UPDATE finance_import_rows SET transaction_date='2026-11-15' WHERE id=%s", (row_id,))
    connection.commit()
    same_month, = query.bank_transactions(bank='taishin', direction='outgoing', status='pending', start=None,
        end=None, search='', limit=1, before_row_id=None, row_id=int(row_id))['items']
    assert not same_month['staff_subsidy_manual_review_allowed']
    with connection.cursor() as cursor:
        cursor.execute("UPDATE finance_import_rows SET transaction_date='2026-12-15' WHERE id=%s", (row_id,))
    connection.commit()
    selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (row_id,), (identity,))
    workflow = build_staff_payout_application(connection)
    with pytest.raises(StaffPayoutReconciliationError) as error:
        workflow.preview(replace(selection, obligation_identities=(other_identity,)), correlation)
    assert error.value.error.code == 'staff_memo_case_mismatch'
    checked = workflow.preview(selection, correlation)
    for case_no in (case, other):
        assert workspace.query(case_no).staff_items == before[case_no].staff_items

    request = StaffPayoutApplyRequest(selection, ExpectedVersion(checked.staff_payables_version),
        ExpectedVersion(checked.bank_facts_version), checked.fingerprint,
        IdempotencyKey('staff-manual-month:' + uuid4().hex), ActorContext('synthetic'), '人工確認跨月撥款', correlation)
    unchanged = snapshot(connection, case)
    with connection.cursor() as cursor:
        cursor.execute('UPDATE finance_import_rows SET memo=%s WHERE id=%s', ('無關收款人補助款', row_id))
    connection.commit()
    with pytest.raises(StaffPayoutReconciliationError) as error:
        workflow.apply(request)
    assert error.value.error.code == 'staff_memo_recipient_unconfirmed'
    assert snapshot(connection, case) == unchanged
    classification_history_sql = (
        'SELECT * FROM finance_import_classification_events WHERE finance_import_row_id=%s ORDER BY id'
    )
    append_classification_sql = (
        'INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,'
        'canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,'
        'evidence,available_actions,actor,reason) '
        'SELECT batch_id,finance_import_row_id,classification_version+1,canonical_fact_version,%s,disposition,'
        'decision_facts_fingerprint,target_identities,evidence,available_actions,%s,%s '
        'FROM finance_import_classification_events WHERE id=%s'
    )
    with connection.cursor() as cursor:
        cursor.execute('UPDATE finance_import_rows SET memo=%s WHERE id=%s', (memo, row_id))
        cursor.execute(classification_history_sql, (row_id,))
        original_classifications = cursor.fetchall()
        assert original_classifications[-1]['classification_type'] == 'staff_payout'
        cursor.execute(append_classification_sql, ('client_subsidy_return', 'synthetic',
            'Counterfactual wrong-purpose fixture', original_classifications[-1]['id']))
    connection.commit()
    with connection.cursor() as cursor:
        cursor.execute(classification_history_sql, (row_id,))
        wrong_classifications = cursor.fetchall()
    assert wrong_classifications[:-1] == original_classifications
    assert wrong_classifications[-1]['classification_type'] == 'client_subsidy_return'
    assert wrong_classifications[-1]['classification_version'] == original_classifications[-1]['classification_version'] + 1
    with pytest.raises(StaffPayoutReconciliationError):
        workflow.apply(request)
    assert snapshot(connection, case) == unchanged
    with connection.cursor() as cursor:
        cursor.execute(append_classification_sql, ('staff_payout', 'synthetic',
            'Restore staff-purpose fixture with a new event', wrong_classifications[-1]['id']))
    connection.commit()
    with connection.cursor() as cursor:
        cursor.execute(classification_history_sql, (row_id,))
        restored_classifications = cursor.fetchall()
    assert restored_classifications[:-1] == wrong_classifications
    assert restored_classifications[-1]['classification_type'] == 'staff_payout'
    assert restored_classifications[-1]['classification_version'] == wrong_classifications[-1]['classification_version'] + 1
    checked = workflow.preview(selection, correlation)
    request = replace(request, expected_staff_payables_version=ExpectedVersion(checked.staff_payables_version),
        expected_bank_facts_version=ExpectedVersion(checked.bank_facts_version), preview_fingerprint=checked.fingerprint)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    with connection.cursor() as cursor:
        cursor.execute('SELECT COUNT(*) n FROM staff_payout_events WHERE finance_import_row_id=%s', (row_id,))
        assert cursor.fetchone()['n'] == 1
    payment, = [item for item in workspace.query(case).staff_items if item.identity == identity]
    assert payment.actual_ntd == 12000
    assert app.preview_batch(batch, correlation).rows[0].disposition.value == 'existing'
    posted, = query.bank_transactions(bank='taishin', direction='outgoing', status='posted', start=None,
        end=None, search='', limit=1, before_row_id=None, row_id=int(row_id))['items']
    assert not posted['staff_subsidy_manual_review_allowed']
    assert tuple(replace(item, version='') for item in workspace.query(other).staff_items) == tuple(
        replace(item, version='') for item in before[other].staff_items)


@pytest.mark.parametrize('same_month', [False, True])
@pytest.mark.parametrize('existing_installment', [False, True])
def test_staff_subsidy_without_suffix_supports_manual_cross_month(connection, tmp_path, same_month, existing_installment):
    from functools import partial
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.subsidy_confirmation_repository import qualify_staff_subsidy_manual_review
    from subsystems.finance_import.query import FinanceImportQueryService
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutSelection

    case, name, identity = seed(connection, False, 'split')
    workspace = build_accounting_workspace(connection)
    if existing_installment:
        plan = workspace.preview_subsidy_plan(case, 'split', 0)
        workspace.save_subsidy_plan(case, 'split', 0, 'same-month-guard:' + uuid4().hex, 'synthetic', plan.fingerprint.value)
        connection.commit()
    else:
        _save_manual_plan(connection, case, 'split', event_only=True)
    batch = bank_source(connection, tmp_path, case, name, 'split',
        transaction_date=date(2026, 11 if same_month else 12, 15))
    row, = application(connection).preview_batch(batch, CorrelationId('month-guard')).rows
    row_id = row.row_identity.rsplit(':', 1)[-1]
    before = snapshot(connection, case)
    query = FinanceImportQueryService(connection,
        qualify_staff_subsidy_manual_review=partial(qualify_staff_subsidy_manual_review, connection))
    listed, = query.bank_transactions(bank='taishin', direction='outgoing', status='pending', start=None,
        end=None, search='', limit=1, before_row_id=None, row_id=int(row_id))['items']
    assert listed['staff_subsidy_manual_review_allowed'] is not same_month
    assert listed.get('staff_subsidy_cross_month_candidates', []) == ([] if same_month else [{
        'case_no': case, 'payable_due_date': '2026-11-15', 'payable_amount_ntd': 12000,
    }])
    if not same_month:
        assert row.pending_reason == 'outgoing_staff_payout_month_no_match'
        assert listed['reconciliation_target']['obligation_identities'] == [identity]
    workflow = build_staff_payout_application(connection)
    selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (row_id,), (identity,))
    workflow.preview(selection, CorrelationId('month-guard'))
    assert snapshot(connection, case) == before


@pytest.mark.parametrize('cash', [500, 15000])
@pytest.mark.parametrize('confirmed_split', [False, True])
def test_staff_subsidy_cross_month_qualification_preserves_manual_amount_choices(
    connection, tmp_path, cash, confirmed_split,
):
    from functools import partial
    from infrastructure.mysql.subsidy_confirmation_repository import qualify_staff_subsidy_manual_review
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account
    from subsystems.finance_import.query import FinanceImportQueryService

    case, name, identity = seed(connection, False, 'split')
    if confirmed_split:
        _save_manual_plan(connection, case, 'split', event_only=True)
    batch = bank_source(connection, tmp_path, case, name, 'split', cash=cash,
        transaction_date=date(2026, 12, 15), memo_override=name + ' HC' + build_client_virtual_account(case)[-6:])
    row, = application(connection).preview_batch(batch, CorrelationId('manual-amount-choices')).rows
    before = snapshot(connection, case)
    row_id = int(row.row_identity.rsplit(':', 1)[-1])
    query = FinanceImportQueryService(connection,
        qualify_staff_subsidy_manual_review=partial(qualify_staff_subsidy_manual_review, connection))
    listed, = query.bank_transactions(bank='taishin', direction='outgoing', status='pending', start=None,
        end=None, search='', limit=1, before_row_id=None, row_id=row_id)['items']
    assert listed['staff_subsidy_manual_review_allowed'] is confirmed_split
    if confirmed_split:
        assert listed['reconciliation_target']['obligation_identities'] == [identity]
    assert snapshot(connection, case) == before


@pytest.mark.parametrize(('scheme', 'bare_case'), [('split', False), ('advance', False), ('advance', True)])
def test_pending_rematch_settles_existing_confirmed_subsidy(connection, tmp_path, scheme, bare_case):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.import_workflow import PendingReconciliationRequest

    case, name, _ = seed(connection, False, scheme)
    workspace = build_accounting_workspace(connection)
    app = application(connection)
    correlation = CorrelationId('staff-subsidy-rematch')
    if bare_case:
        batch = bank_source(connection, tmp_path, case, name, scheme, bare_case=True)
        assert not app.preview_batch(batch, correlation).dispatchable_rows
        assert app.reconcile_pending(PendingReconciliationRequest(
            IdempotencyKey('rematch-before-scheme:' + uuid4().hex), ActorContext('synthetic'), correlation,
        )).reconciled_count == 0
    preview = workspace.preview_subsidy_plan(case, scheme, 0)
    assert preview.blocker is None
    workspace.save_subsidy_plan(case, scheme, 0, 'manual:' + uuid4().hex, 'synthetic', preview.fingerprint.value)
    connection.commit()
    if not bare_case:
        batch = bank_source(connection, tmp_path, case, name, scheme)
        plan = app.preview_batch(batch, correlation)
        assert len(plan.dispatchable_rows) == 1, [item.pending_reason for item in plan.rows]
        assert plan.dispatchable_rows[0].subsidy_preflight.existing_confirmed_payable
    receipt = app.reconcile_pending(PendingReconciliationRequest(
        IdempotencyKey('rematch:' + uuid4().hex), ActorContext('synthetic'), correlation,
    ))
    assert receipt.reconciled_count >= 1
    assert any(t.bank_amount_ntd == 11970 and t.transfer_fee_ntd == 30
               for t in workspace.query(case).transactions)
    if bare_case:
        row, = app.preview_batch(batch, correlation).rows
        assert row.classification_type.value == 'client_subsidy_return'
        assert row.disposition.value == 'existing'


@pytest.mark.parametrize('suffix_text', ['雇主補助款', '服務人員薪資'])
def test_existing_six_digit_subsidy_memos_still_ingest(connection, tmp_path, suffix_text):
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account

    case, name, _ = seed(connection, False, 'advance')
    memo = 'HC' + build_client_virtual_account(case)[-6:] + suffix_text
    bank_source(connection, tmp_path, case, name, 'advance', memo_override=memo)


@pytest.mark.parametrize('historical',[False,True])
@pytest.mark.parametrize(('scheme', 'customer_name_memo'), [('split', False), ('advance', False), ('advance', True)])
def test_bank_preview_then_apply_confirms_builds_and_settles_once(connection,tmp_path,historical,scheme,customer_name_memo):
    from api.dependencies.finance_import import build_finance_import_application
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace, MySqlAccountingWorkspaceState
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest
    client_name = '合成客戶' + uuid4().hex[:8].translate(str.maketrans('0123456789','qrstuvwxyz'))
    case,name,identity=seed(connection,historical,scheme,client_name=client_name)
    _save_manual_plan(connection, case, scheme, event_only=True)
    case_before=build_accounting_workspace(connection).query(case)
    assert case_before.subsidy_ntd==12000 and case_before.subsidy_plan.selected_scheme == scheme
    memo = client_name + ' 　GB,轉入0000000000000003' if customer_name_memo else None
    batch=bank_source(connection,tmp_path,case,name,scheme,memo_override=memo)
    before=snapshot(connection,case)
    app=application(connection)
    plan=app.preview_batch(batch,CorrelationId('subsidy-test'))
    assert snapshot(connection,case)==before
    assert len(plan.dispatchable_rows)==1,[(r.pending_reason,r.evidence,r.subsidy_preflight) for r in plan.rows]
    candidate=plan.dispatchable_rows[0]
    assert candidate.subsidy_preflight.scheme==scheme
    from api.routes.finance_import import _plan_payload
    from api.schemas.finance_import import FinanceImportBatchPreviewView
    displayed = FinanceImportBatchPreviewView.model_validate(_plan_payload(plan)).rows[0].subsidy_preflight
    assert displayed.subsidy_ntd == displayed.payable_amount_ntd == displayed.settlement_ntd == 12000
    assert displayed.bank_cash_ntd == 11970 and displayed.transfer_fee_ntd == 30 and displayed.remaining_ntd == 0
    if scheme=='advance':
        assert candidate.subsidy_preflight.proposed_refund.amount.amount==12000
    else:
        assert candidate.subsidy_preflight.staff_confirm_split
    command=FinanceImportApplyRequest(batch,ExpectedVersion(plan.batch_version),plan.fingerprint,IdempotencyKey('apply:'+uuid4().hex),ActorContext('synthetic'),'',CorrelationId('subsidy-test'))
    receipt=app.apply_batch(command)
    assert receipt.reconciled_count==1
    confirmed=MySqlAccountingWorkspaceState(connection).subsidy_plan(case)
    assert confirmed.selected_scheme == scheme and confirmed.confirmation_source == 'manual'
    after=snapshot(connection,case)
    readback=build_accounting_workspace(connection).query(case)
    assert any(t.bank_amount_ntd==11970 and t.transfer_fee_ntd==30 and t.amount_ntd==12000
        for t in readback.transactions)
    assert app.apply_batch(command)==receipt and snapshot(connection,case)==after
    assert after['finance_case_subsidy_plan_events']==1
    with connection.cursor() as q:
        if scheme=='advance':
            q.execute("SELECT amount_due_ntd FROM client_obligations WHERE case_no=%s AND obligation_type='subsidy_return'",(case,))
            assert q.fetchone()['amount_due_ntd']==0
        else:
            q.execute('SELECT funding_kind,amount_ntd FROM staff_obligation_installments WHERE obligation_identity=%s ORDER BY funding_kind',(identity,))
            assert [(r['funding_kind'],int(r['amount_ntd'])) for r in q.fetchall()]==[('client',18000),('subsidy',12000)]


@pytest.mark.parametrize('historical',[False,True])
def test_missing_advance_cash_blocks_financial_action_before_apply(connection,tmp_path,historical):
    from api.dependencies.finance_import import build_finance_import_application
    case,name,_=seed(connection,historical,'advance',paid=False)
    _save_manual_plan(connection, case, 'advance', event_only=True)
    batch=bank_source(connection,tmp_path,case,name,'advance')
    before=snapshot(connection,case)
    plan=application(connection).preview_batch(batch,CorrelationId('subsidy-blocked'))
    assert not plan.dispatchable_rows
    assert plan.rows[0].subsidy_preflight.scheme=='advance'
    assert plan.rows[0].pending_reason and snapshot(connection,case)==before


@pytest.mark.parametrize(('actual_end', 'expected_due'), [
    (None, date(2026, 11, 15)),
    (date(2026, 10, 1), date(2026, 12, 15)),
])
def test_historical_staff_subsidy_uses_same_due_date_in_both_previews(connection, tmp_path, actual_end, expected_due):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest

    case, name, _ = seed(connection, True, 'split', actual_end=actual_end)
    batch = bank_source(connection, tmp_path, case, name, 'split', transaction_date=expected_due,
                        memo_override=name + ' 　GB,轉入0000000000000')
    before = snapshot(connection, case)
    assert before['installments'] == 0

    manual = build_accounting_workspace(connection).preview_subsidy_plan(case, 'split', 0)
    assert manual.blocker is None
    manual_due = next(item.due_date for item in manual.payables if item.recipient == 'staff:subsidy')
    _save_manual_plan(connection, case, 'split', event_only=True)
    before = snapshot(connection, case)
    app = application(connection)
    correlation = CorrelationId('historical-staff-subsidy-date')
    bank = app.preview_batch(batch, correlation)
    assert len(bank.dispatchable_rows) == 1, [row.pending_reason for row in bank.rows]
    preflight = bank.dispatchable_rows[0].subsidy_preflight
    assert preflight.payable_due_date == manual_due == expected_due.isoformat()
    assert preflight.payable_amount_ntd == 12000
    assert snapshot(connection, case) == before
    command = FinanceImportApplyRequest(
        batch, ExpectedVersion(bank.batch_version), bank.fingerprint,
        IdempotencyKey('historical-date:' + uuid4().hex), ActorContext('synthetic'), '', correlation,
    )
    assert app.apply_batch(command).reconciled_count == 1
    readback = build_accounting_workspace(connection).query(case)
    subsidy_portion = next(
        portion for item in readback.staff_items for portion in item.funding_portions
        if portion.funding_kind == 'subsidy'
    )
    assert (subsidy_portion.due_date, subsidy_portion.amount_ntd, subsidy_portion.remaining_ntd) == (
        expected_due, 12000, 0,
    )
    assert any(t.amount_ntd == 12000 and t.bank_amount_ntd == 11970 and t.transfer_fee_ntd == 30
               for t in readback.transactions)


@pytest.mark.parametrize('historical',[False,True])
@pytest.mark.parametrize('scheme',['split','advance'])
def test_manual_confirmation_previews_and_establishes_without_payment(connection,historical,scheme):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    case,_,_=seed(connection,historical,scheme)
    app=build_accounting_workspace(connection);before=snapshot(connection,case)
    preview=app.preview_subsidy_plan(case,scheme,0)
    assert preview.blocker is None and len(preview.payables)=={'advance':1,'split':2,'direct':0}[scheme]
    assert snapshot(connection,case)==before
    with pytest.raises(ValueError,match='subsidy_plan_command_invalid'):
        app.save_subsidy_plan(case,scheme,0,'bank-subsidy:1:forged','synthetic',preview.fingerprint.value)
    app.save_subsidy_plan(case,scheme,0,'manual:'+uuid4().hex,'synthetic',preview.fingerprint.value)
    after=snapshot(connection,case)
    assert after['client_obligation_events']==before['client_obligation_events']+int(scheme=='advance')
    assert after['installments']==before['installments']+(2 if scheme=='split' else 0)
    assert after['client_ledger_entries']==before['client_ledger_entries']


def _confirmed_split_case(connection):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    case, name, identity = seed(connection, False, 'split')
    with connection.cursor() as cursor:
        cursor.execute('SELECT staff_id FROM orders WHERE case_no=%s', (case,))
        staff_id = cursor.fetchone()['staff_id']
        account = f"8{staff_id:011d}"
        cursor.execute(
            "INSERT INTO staff_bank_accounts(staff_id,bank_code,branch_code,account_no,is_primary) "
            "VALUES(%s,'807','0011',%s,1)",
            (staff_id, account),
        )
    workspace = build_accounting_workspace(connection)
    preview = workspace.preview_subsidy_plan(case, 'split', 0)
    assert preview.blocker is None
    workspace.save_subsidy_plan(case, 'split', 0, 'split-fixture:' + uuid4().hex, 'synthetic', preview.fingerprint.value)
    connection.commit()
    return case, name, identity, staff_id, account


def _staff_payout_state(connection, case):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(DISTINCT event.id) events,COALESCE(SUM(link.allocated_amount_ntd),0) allocated "
            "FROM staff_payout_events event "
            "JOIN staff_payout_obligation_links link ON link.payout_event_id=event.id "
            "JOIN staff_obligations obligation ON obligation.obligation_identity=link.obligation_identity "
            "WHERE obligation.case_no=%s",
            (case,),
        )
        return cursor.fetchone()


def test_reconciled_subsidy_payout_and_receipt_in_both_orders_confirmed_split_banks_clear_only_their_segments(connection, tmp_path):
    from domains.finance_import.planning import (
        CanonicalFinanceImportRow, FinanceClassificationType, FinanceImportDisposition,
        STAFF_FUNDING_SEGMENT_CLIENT_EVIDENCE, STAFF_FUNDING_SEGMENT_SUBSIDY_EVIDENCE,
        outgoing_payment_overlap_key,
    )
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.finance_import_owning_domain_composite import _resolve_staff_payout
    from shared_kernel.fingerprints import PreviewFingerprint
    from shared_kernel.money import MoneyNTD
    from subsystems.finance_import.import_workflow import PendingReconciliationRequest

    case, name, identity, staff_id, account = _confirmed_split_case(connection)
    before = snapshot(connection, case)
    assert before['installments'] == 2 and before['finance_case_subsidy_plan_events'] == 1
    sinopac = sinopac_staff_workbook(connection, tmp_path, case, name, account=account)
    assert sinopac.canonical_created_count == 1
    taishin_batch = bank_source(connection, tmp_path, case, name, 'split')
    app = application(connection)
    correlation = CorrelationId('confirmed-split-rematch')

    sinopac_plan = app.preview_batch(sinopac.batch_identity, correlation, automatic=True)
    assert len(sinopac_plan.dispatchable_rows) == 1, [row.pending_reason for row in sinopac_plan.rows]
    sinopac_row = sinopac_plan.dispatchable_rows[0]
    assert sinopac_row.target_identities == (identity,)
    assert STAFF_FUNDING_SEGMENT_CLIENT_EVIDENCE in sinopac_row.evidence
    assert outgoing_payment_overlap_key(sinopac_row, identity)[2] == 'client'

    taishin_plan = app.preview_batch(taishin_batch, correlation, automatic=True)
    assert len(taishin_plan.dispatchable_rows) == 1, [row.pending_reason for row in taishin_plan.rows]
    taishin_row = taishin_plan.dispatchable_rows[0]
    assert taishin_row.target_identities == (identity,)
    assert taishin_row.subsidy_preflight.existing_confirmed_payable
    assert STAFF_FUNDING_SEGMENT_SUBSIDY_EVIDENCE in taishin_row.evidence
    assert outgoing_payment_overlap_key(taishin_row, identity)[2] == 'subsidy'

    no_preflight = _resolve_staff_payout(connection, CanonicalFinanceImportRow(
        taishin_row.row_identity, 0, MoneyNTD(11970), FinanceClassificationType.STAFF_PAYOUT,
        FinanceImportDisposition.BUSINESS_PENDING, PreviewFingerprint('e' * 64),
        target_identities=(f'staff:{staff_id}',),
    ))
    assert no_preflight.disposition is FinanceImportDisposition.CREATE
    assert no_preflight.subsidy_preflight is None
    assert STAFF_FUNDING_SEGMENT_SUBSIDY_EVIDENCE in no_preflight.evidence
    assert outgoing_payment_overlap_key(no_preflight, identity)[2] == 'subsidy'
    assert snapshot(connection, case) == before
    assert _staff_payout_state(connection, case) == {'events': 0, 'allocated': 0}

    receipt = app.reconcile_pending(PendingReconciliationRequest(
        IdempotencyKey('confirmed-split-rematch:' + uuid4().hex), ActorContext('synthetic'), correlation))
    assert receipt.reconciled_count >= 2
    workspace = build_accounting_workspace(connection).query(case)
    staff_item, = workspace.staff_items
    assert staff_item.settled and staff_item.remaining_ntd == 0
    assert {portion.funding_kind: portion.remaining_ntd for portion in staff_item.funding_portions} == {
        'client': 0, 'subsidy': 0,
    }
    payouts = sorted(
        (item.bank_amount_ntd, item.transfer_fee_ntd)
        for item in workspace.transactions if item.kind == 'payout'
    )
    assert payouts == [(11970, 30), (17985, 15)]
    assert _staff_payout_state(connection, case) == {'events': 2, 'allocated': 30000}
    after = snapshot(connection, case)
    assert after['installments'] == before['installments']
    assert after['finance_case_subsidy_plan_events'] == before['finance_case_subsidy_plan_events']

    duplicate = sinopac_staff_workbook(connection, tmp_path, case, name, account=account)
    assert duplicate.canonical_created_count == 0 and duplicate.duplicate_occurrence_count == 1
    app.reconcile_pending(PendingReconciliationRequest(
        IdempotencyKey('confirmed-split-rematch-again:' + uuid4().hex), ActorContext('synthetic'), correlation))
    assert snapshot(connection, case) == after
    assert _staff_payout_state(connection, case) == {'events': 2, 'allocated': 30000}


def test_staff_subsidy_suffix_with_wrong_month_requires_manual_reconciliation_confirmed_split_contested_segment_stays_unwritten(connection, tmp_path):
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account
    from subsystems.finance_import.import_workflow import PendingReconciliationRequest

    case, name, _, _, account = _confirmed_split_case(connection)
    before = snapshot(connection, case)
    app = application(connection)
    correlation = CorrelationId('confirmed-split-negative-rematch')

    wrong_month = bank_source(
        connection, tmp_path, case, name, 'split', transaction_date=date(2026, 12, 15),
        memo_override=name + ' HC' + build_client_virtual_account(case)[-6:],
    )
    wrong_plan = app.preview_batch(wrong_month, correlation, automatic=True)
    assert not wrong_plan.dispatchable_rows
    assert wrong_plan.rows[0].pending_reason == 'outgoing_staff_payout_month_no_match'

    first = sinopac_staff_workbook(connection, tmp_path, case, name, account=account)
    second = sinopac_staff_workbook(
        connection, tmp_path, case, name, account=account, balance=89985, reference=account + ' 合成')
    assert first.canonical_created_count == second.canonical_created_count == 1
    for batch in (first.batch_identity, second.batch_identity):
        plan = app.preview_batch(batch, correlation, automatic=True)
        assert len(plan.dispatchable_rows) == 1, [row.pending_reason for row in plan.rows]
    assert snapshot(connection, case) == before

    app.reconcile_pending(PendingReconciliationRequest(
        IdempotencyKey('confirmed-split-negative-rematch:' + uuid4().hex), ActorContext('synthetic'), correlation))
    assert snapshot(connection, case) == before
    assert _staff_payout_state(connection, case) == {'events': 0, 'allocated': 0}


def test_manual_last_client_receipt_establishes_one_confirmed_advance_refund(connection):
    from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
    from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService

    case, _, _ = seed(connection, False, 'advance', paid=False)
    _save_manual_plan(connection, case, 'advance', event_only=True)
    service = CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection))

    def confirm_receipt(stage: str, amount: int):
        return service.execute(
            case_no=case, bank='sinopac', direction='client_receipt', target_item=f'{case}:{stage}',
            amount_ntd=amount, transaction_date='2026-09-10', reason=None,
            idempotency_key=f'manual-receipt:{case}:{stage}', actor='synthetic', settlement_mode='exact',
        )

    def refunds():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT obligation_identity, amount_due_ntd, status FROM client_obligations "
                "WHERE case_no=%s AND obligation_type='subsidy_return'", (case,),
            )
            return tuple(cursor.fetchall())

    confirm_receipt('deposit', 5000)
    confirm_receipt('first', 10000)
    assert refunds() == ()
    final = confirm_receipt('second', 15000)
    refund, = refunds()
    assert refund['amount_due_ntd'] == 12000 and refund['status'] == 'open'
    assert confirm_receipt('second', 15000) == final
    assert refunds() == (refund,)


def test_reconfirm_same_split_supersedes_stale_legacy_evidence(connection):
    from infrastructure.mysql.accounting_workspace_repository import (
        MySqlAccountingWorkspaceState,
        build_accounting_workspace,
    )

    case, _, _ = seed(connection, False, 'split', paid=False)
    state = MySqlAccountingWorkspaceState(connection)
    state.append_subsidy_plan(case, 1, 'split', 'synthetic', f'legacy:{case}', receipt_id=1)
    connection.commit()
    workspace = build_accounting_workspace(connection)
    before = workspace.query(case)
    assert before.scheme_pending_reason == 'subsidy_confirmation_evidence_changed'
    preview = workspace.preview_subsidy_plan(case, 'split', 1)
    assert preview.blocker is None
    result = workspace.save_subsidy_plan(
        case, 'split', 1, f'reconfirm:{case}', 'synthetic', preview.fingerprint.value,
    )
    assert result.applied_version == 2
    historical_event, current_event = result.plan.events
    assert historical_event == before.subsidy_plan.events[0] and historical_event.source == 'receipt'
    assert current_event.scheme == 'split' and current_event.source == 'manual'
    after = workspace.query(case)
    assert after.scheme == 'split' and after.scheme_pending_reason is None


def test_terminal_split_sync_preserves_frozen_client_installment(connection):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.automatic_client_accounting import synchronize_terminal_subsidy_outcomes

    case, _, staff_identity = seed(connection, False, 'split', paid=False)
    _save_manual_plan(connection, case, 'split', event_only=True)
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
            "VALUES (%s,'client',30000,'2026-10-15')", (staff_identity,),
        )
        cursor.execute("UPDATE staff_obligations SET payout_history_exists=1 WHERE obligation_identity=%s",
                       (staff_identity,))
    connection.commit()
    workspace = build_accounting_workspace(connection)
    preview = workspace.preview_subsidy_plan(case, 'split', 1)
    assert preview.confirmation_only and preview.manual_adjustment_reminder
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM staff_obligation_installments WHERE obligation_identity=%s", (staff_identity,))
        before = tuple(cursor.fetchall())
        for attempt in ('first', 'rerun'):
            synchronize_terminal_subsidy_outcomes(
                cursor, case, actor=ActorContext('synthetic'), key=IdempotencyKey(f'frozen:{case}:{attempt}'),
                correlation_id=CorrelationId(f'frozen:{case}'), source_family='service-completion', source_id=attempt,
            )
        cursor.execute("SELECT * FROM staff_obligation_installments WHERE obligation_identity=%s", (staff_identity,))
        assert tuple(cursor.fetchall()) == before


@pytest.mark.parametrize('protection', ['none', 'root_marker', 'stale_receipt'])
def test_terminal_split_sync_requires_current_scheme_and_unclosed_case(connection, protection):
    from infrastructure.mysql.accounting_workspace_repository import (
        MySqlAccountingWorkspaceState,
        build_accounting_workspace,
    )
    from infrastructure.mysql.automatic_client_accounting import (
        synchronize_terminal_subsidy_outcomes,
        synchronize_terminal_subsidy_return,
    )

    case, _, identity = seed(connection, protection == 'root_marker', 'split', paid=False)
    state = MySqlAccountingWorkspaceState(connection)
    workspace = build_accounting_workspace(connection)
    if protection == 'stale_receipt':
        state.append_subsidy_plan(case, 1, 'split', 'synthetic', f'legacy:{case}', receipt_id=1)
        connection.commit()
        assert workspace.query(case).scheme_pending_reason == 'subsidy_confirmation_evidence_changed'
        assert workspace.query(case).scheme == 'unknown'
    else:
        _save_manual_plan(connection, case, 'split', event_only=True)
    if protection == 'root_marker':
        current = workspace.query(case)
        versions = {item.identity: item.version for item in (*current.client_items, *current.staff_items)}
        workspace.mark_historical(case, '', versions, f'close:{case}', 'synthetic')
        assert workspace.query(case).historical_marker is not None

    with connection.cursor() as cursor:
        if protection == 'none':
            synchronize_terminal_subsidy_return(
                cursor, case, actor=ActorContext('synthetic'), key=IdempotencyKey(f'migration:{case}'),
                correlation_id=CorrelationId(f'migration:{case}'), source_family='migration', source_id=case,
            )
            cursor.execute("SELECT funding_kind FROM staff_obligation_installments WHERE obligation_identity=%s",
                           (identity,))
            assert not cursor.fetchall()
        synchronize_terminal_subsidy_outcomes(
            cursor, case, actor=ActorContext('synthetic'), key=IdempotencyKey(f'sync:{case}'),
            correlation_id=CorrelationId(f'sync:{case}'), source_family='service-completion', source_id=1,
        )
        cursor.execute("SELECT funding_kind,amount_ntd FROM staff_obligation_installments "
                       "WHERE obligation_identity=%s ORDER BY funding_kind", (identity,))
        amounts = tuple((row['funding_kind'], row['amount_ntd']) for row in cursor.fetchall())
    if protection == 'none':
        assert amounts == (('client', 18000), ('subsidy', 12000))
    else:
        assert amounts == ()


@pytest.mark.parametrize('historical',[False,True])
@pytest.mark.parametrize('restore_from', ['plan', 'single_bank_row'])
def test_reconfirm_advance_restores_cancelled_refund_for_bank_reconciliation(connection,tmp_path,historical,restore_from):
    from dataclasses import replace
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.subsidy_confirmation_repository import persist_confirmed_refund
    from shared_kernel.money import MoneyNTD
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest

    case, name, _ = seed(connection, historical, 'advance', actual_end=date(2026, 8, 10))
    workspace = build_accounting_workspace(connection)
    initial = workspace.preview_subsidy_plan(case, 'advance', 0)
    workspace.save_subsidy_plan(case, 'advance', 0, 'original:'+uuid4().hex, 'synthetic', initial.fingerprint.value)
    persist_confirmed_refund(
        connection, case, replace(initial.refund_plan, amount=MoneyNTD(0)),
        ActorContext('synthetic'), IdempotencyKey('cancel:'+uuid4().hex),
        CorrelationId('cancelled-refund'), 'synthetic-cancellation',
    )
    connection.commit()
    assert not any(item.obligation_type == 'subsidy_return' for item in workspace.query(case).client_items)
    batch = bank_source(connection, tmp_path, case, name, 'advance', cash=12000, transaction_date=date(2026, 10, 15))
    app = application(connection)
    before_refund = app.preview_batch(batch, CorrelationId('missing-refund'))
    assert not before_refund.dispatchable_rows
    before = snapshot(connection, case)
    identity = initial.refund_plan.obligation_identity
    correlation = CorrelationId('restored-refund')
    row_id = None
    if restore_from == 'plan':
        preview = workspace.preview_subsidy_plan(case, 'advance', 1)
        assert preview.blocker is None and snapshot(connection, case) == before
        payment, = preview.payables
        assert (payment.identity, payment.amount_ntd, payment.due_date) == (identity, 12000, '2026-10-15')
        workspace.save_subsidy_plan(case, 'advance', 1, 'reconfirm:'+uuid4().hex, 'synthetic', preview.fingerprint.value)
        refund, = [item for item in workspace.query(case).client_items if item.obligation_type == 'subsidy_return']
        assert refund.identity == identity and refund.remaining_ntd == 12000
        assert snapshot(connection, case)['client_ledger_entries'] == before['client_ledger_entries']
    else:
        row, = before_refund.rows
        assert row.pending_reason == 'subsidy_requires_manual_confirmation'
        row_id = row.row_identity

    plan = app.preview_batch(batch, correlation, review_row_identity=row_id)
    candidate, = plan.dispatchable_rows
    assert candidate.target_identities == (identity,)
    if row_id:
        assert candidate.subsidy_preflight.proposed_refund.obligation_identity == identity
        assert snapshot(connection, case) == before
    request = FinanceImportApplyRequest(
        batch, ExpectedVersion(plan.batch_version), plan.fingerprint,
        IdempotencyKey('restored:'+uuid4().hex), ActorContext('synthetic'), '', correlation,
        review_row_identity=row_id,
    )
    receipt = app.apply_batch(request)
    assert receipt.reconciled_count == 1
    assert app.apply_batch(request) == receipt
    final, = [item for item in workspace.query(case).client_items if item.obligation_type == 'subsidy_return']
    assert final.identity == identity and final.remaining_ntd == 0
    with connection.cursor() as cursor:
        cursor.execute("SELECT obligation_identity,status FROM client_obligations "
                       "WHERE case_no=%s AND obligation_type='subsidy_return'", (case,))
        assert tuple(cursor.fetchall()) == ({'obligation_identity': identity, 'status': 'settled'},)
        cursor.execute("SELECT after_amount_ntd FROM client_obligation_events "
                       "WHERE obligation_identity=%s ORDER BY id", (identity,))
        assert [event['after_amount_ntd'] for event in cursor.fetchall()] == [12000, 0, 12000]


@pytest.mark.parametrize('historical',[False,True])
def test_confirmed_advance_with_lawful_refund_keeps_original_bare_case_bank_evidence(connection,tmp_path,historical):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest
    case,name,_=seed(connection,historical,'advance')
    workspace=build_accounting_workspace(connection)
    preview=workspace.preview_subsidy_plan(case,'advance',0)
    workspace.save_subsidy_plan(case,'advance',0,'original:'+uuid4().hex,'synthetic',preview.fingerprint.value)
    batch=bank_source(connection,tmp_path,case,name,'advance',bare_case=True)
    app=application(connection)
    plan=app.preview_batch(batch,CorrelationId('original-evidence'))
    assert len(plan.dispatchable_rows)==1 and plan.rows[0].subsidy_preflight.proposed_refund is None
    receipt=app.apply_batch(FinanceImportApplyRequest(batch,ExpectedVersion(plan.batch_version),plan.fingerprint,
        IdempotencyKey('bare:'+uuid4().hex),ActorContext('synthetic'),'',CorrelationId('original-evidence')))
    assert receipt.reconciled_count==1 and snapshot(connection,case)['finance_case_subsidy_plan_events']==1


@pytest.mark.parametrize('historical',[False,True])
def test_subsidy_candidate_before_service_completion_cannot_confirm_scheme(connection, tmp_path, historical):
    case, name, _ = seed(connection, historical, 'advance', completed=False)
    _save_manual_plan(connection, case, 'advance', event_only=True)
    batch = bank_source(connection, tmp_path, case, name, 'advance')
    app = application(connection)
    before = snapshot(connection, case)
    plan = app.preview_batch(batch, CorrelationId('early-bank'))
    assert not plan.dispatchable_rows
    assert plan.rows[0].pending_reason == 'subsidy_service_not_completed'
    assert snapshot(connection, case) == before


@pytest.mark.parametrize('historical',[False,True])
def test_apply_failure_rolls_back_confirmation_new_payable_and_settlement(connection,tmp_path,monkeypatch,historical):
    from infrastructure.mysql.client_refund_reversal_repository import MySqlClientRefundReversalRepository
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest,FinanceImportWorkflowError
    case,name,_=seed(connection,historical,'advance')
    _save_manual_plan(connection, case, 'advance', event_only=True)
    batch=bank_source(connection,tmp_path,case,name,'advance')
    app=application(connection);before=snapshot(connection,case)
    plan=app.preview_batch(batch,CorrelationId('atomic-bank'))
    assert len(plan.dispatchable_rows)==1
    request=FinanceImportApplyRequest(batch,ExpectedVersion(plan.batch_version),plan.fingerprint,
        IdempotencyKey('atomic:'+uuid4().hex),ActorContext('synthetic'),'',CorrelationId('atomic-bank'))
    with monkeypatch.context() as fault:
        fault.setattr(MySqlClientRefundReversalRepository,'append_allocations',lambda *_:(_ for _ in ()).throw(RuntimeError('synthetic failure after ledger')))
        with pytest.raises(FinanceImportWorkflowError):
            app.apply_batch(request)
    assert snapshot(connection,case)==before
    receipt = app.apply_batch(request)
    assert receipt.reconciled_count == 1
    after = snapshot(connection, case)
    assert after['finance_case_subsidy_plan_events'] == before['finance_case_subsidy_plan_events']
    assert after['client_ledger_entries'] == before['client_ledger_entries'] + 1
    assert app.apply_batch(request) == receipt and snapshot(connection, case) == after


@pytest.mark.parametrize('historical',[False,True])
def test_changed_subsidy_source_requires_new_preview(connection,tmp_path,historical):
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest,FinanceImportWorkflowError
    case,name,_=seed(connection,historical,'advance')
    _save_manual_plan(connection, case, 'advance', event_only=True)
    batch=bank_source(connection,tmp_path,case,name,'advance')
    app=application(connection)
    plan=app.preview_batch(batch,CorrelationId('changed-bank'))
    assert len(plan.dispatchable_rows)==1
    with connection.cursor() as q:
        q.execute('UPDATE government_subsidy_amount_controls SET effective_ntd=13000 WHERE case_no=%s',(case,))
    connection.commit();before=snapshot(connection,case)
    request=FinanceImportApplyRequest(batch,ExpectedVersion(plan.batch_version),plan.fingerprint,
        IdempotencyKey('changed:'+uuid4().hex),ActorContext('synthetic'),'',CorrelationId('changed-bank'))
    with pytest.raises(FinanceImportWorkflowError) as error:
        app.apply_batch(request)
    assert error.value.error.code=='stale_preview'
    assert snapshot(connection,case)==before


@pytest.mark.parametrize('status',['訂單完成','歷史訂單－服務完成'])
def test_original_service_volume_computes_subsidy_before_any_scheme(status):
    from subsystems.government_subsidy.reconciliation_register_query import project_receivable_estimate
    source={'order_status':status,'identity_status':'一般市民','service_days':2,'service_hours_per_day':8,
        'payroll_hourly_rate_ntd':300,'historical_actual_service_hours':None}
    assert project_receivable_estimate(source).amount_ntd==2400
    assert project_receivable_estimate({**source,'payroll_hourly_rate_ntd':None}).amount_ntd is None
    assert project_receivable_estimate({**source,'pricing_active':1,'pricing_rule':'non_citizen'}).amount_ntd==0


def test_adopted_history_computes_subsidy_from_original_rates_without_daily_schedule(connection):
    from tests.domains.orders.subsystems.orders.integration.historical_accounting_scenarios import create_historical_scenario
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    case=f'79{int(uuid4().hex[:7],16)%10000000:07d}'
    create_historical_scenario(connection,case,paid=0,waiting=1000)
    with connection.cursor() as q:
        q.execute("UPDATE government_subsidy_amount_controls SET computed_ntd=12000,effective_ntd=12000 WHERE case_no=%s",(case,))
    connection.commit()
    before=snapshot(connection,case)
    detail=build_accounting_workspace(connection).query(case)
    assert detail.subsidy_ntd==12000 and detail.subsidy_plan.selected_scheme is None
    assert snapshot(connection,case)==before
    with connection.cursor() as q:
        q.execute('SELECT COUNT(*) n FROM staff_schedule WHERE case_no=%s',(case,))
        assert q.fetchone()['n']==0


def test_adopted_history_single_original_period_can_preflight_and_refund_its_real_advance(connection,tmp_path):
    from tests.domains.orders.subsystems.orders.integration.historical_accounting_scenarios import create_historical_scenario
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest
    with connection.cursor() as q:
        while True:
            case=f'797000{1+int(uuid4().hex[:4],16)%998:03d}'
            q.execute('SELECT case_no FROM orders WHERE case_no=%s',(case,))
            if q.fetchone() is None:break
    from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService

    original=create_historical_scenario(connection,case,paid=0,waiting=1000)
    with MySqlUnitOfWork(connection) as unit:
        CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection)).execute(
            case,'sinopac','client_receipt',original.client_obligation,72000,
            '2025-02-15','合成原收款',case+'-client-receipt','synthetic',settlement_mode='exact',
        )
        unit.commit()
    with connection.cursor() as q:
        q.execute("UPDATE government_subsidy_amount_controls SET computed_ntd=12000,effective_ntd=12000 WHERE case_no=%s",(case,))
    connection.commit()
    workspace=build_accounting_workspace(connection)
    detail=workspace.query(case)
    assert detail.customer_amount_ntd==detail.customer_paid_ntd==72000
    assert detail.customer_fully_received and detail.collection_progress.stage=='scheme'
    assert len([i for i in detail.client_items if i.payment_stage])==1
    assert detail.subsidy_plan.selected_scheme is None and detail.subsidy_ntd==12000
    projected=workspace.preview_subsidy_plan(case,'advance',0)
    assert projected.blocker is None and projected.payables[0].amount_ntd==12000
    _save_manual_plan(connection, case, 'advance', event_only=True)
    with connection.cursor() as q:
        q.execute('SELECT name FROM staff WHERE id=%s',(original.staff_id,));name=q.fetchone()['name']
    batch=bank_source(connection,tmp_path,case,name,'advance',transaction_date=date.fromisoformat(projected.payables[0].due_date))
    app=application(connection);before=snapshot(connection,case)
    plan=app.preview_batch(batch,CorrelationId('historical-original-period'))
    assert len(plan.dispatchable_rows)==1 and snapshot(connection,case)==before
    receipt=app.apply_batch(FinanceImportApplyRequest(batch,ExpectedVersion(plan.batch_version),plan.fingerprint,
        IdempotencyKey('history-single:'+uuid4().hex),ActorContext('synthetic'),'',CorrelationId('historical-original-period')))
    assert receipt.reconciled_count==1
    readback=workspace.query(case)
    assert readback.subsidy_plan.confirmation_source=='manual' and readback.customer_paid_ntd==72000
    assert any(t.amount_ntd==12000 and t.bank_amount_ntd==11970 and t.transfer_fee_ntd==30 for t in readback.transactions)
    with connection.cursor() as q:
        q.execute('SELECT COUNT(*) n FROM staff_schedule WHERE case_no=%s',(case,));assert q.fetchone()['n']==0


def _seed_partial_subsidy_receipt(connection, historical: bool) -> tuple[str, str, int]:
    import hashlib
    import json

    case = 'receipt-subsidy-' + uuid4().hex[:12]
    obligation = case + ':first'
    status = '歷史訂單－服務完成' if historical else '服務中'
    pricing = {
        'identity_name': '一般市民', 'rule': 'citizen', 'subsidy_hours': 25,
        'client': {'covered': 480, 'excess': 480},
        'payroll': {'covered': 480, 'excess': 480},
    }
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic receipt client','一般市民')",
            (case,),
        )
        cursor.execute(
            "INSERT INTO orders(case_no,client_id,status,start_date,end_date,actual_start_date,actual_end_date,"
            "service_days,service_hours_per_day,floor_fee) VALUES(%s,%s,%s,'2026-09-01','2026-09-10',"
            "'2026-09-01',%s,10,10,0)",
            (case, cursor.lastrowid, status, date(2026, 9, 10) if historical else None),
        )
        cursor.execute(
            "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
            "VALUES(%s,1,%s,'synthetic','case-specific rate',UTC_TIMESTAMP(6))",
            (case, json.dumps(pricing)),
        )
        cursor.execute(
            "UPDATE orders SET pricing_revision=1,pricing_override_event_id=%s WHERE case_no=%s",
            (cursor.lastrowid, case),
        )
        cursor.execute("INSERT INTO client_finance_accounts(case_no) VALUES(%s)", (case,))
        if historical:
            cursor.execute(
                "INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,actor,"
                "business_date,expected_version,idempotency_key,facts_snapshot) VALUES(%s,'historical_order_adoption',"
                "'洽談中',%s,'synthetic','2026-09-10',0,%s,'{}')",
                (case, status, case + ':adopt-state'),
            )
            cursor.execute(
                "INSERT INTO historical_order_adoption_receipts(idempotency_key,command_fingerprint,source_event_identity,"
                "source_fingerprint,preview_fingerprint,case_no,outcome,expected_version,resulting_version,"
                "lifecycle_event_id,assignment_count,result_snapshot,actor,reason,correlation_id) "
                "VALUES(%s,%s,%s,%s,%s,%s,'adopted',0,1,%s,0,'{}','synthetic','original case',%s)",
                (case + ':adopt', 'a' * 64, case + ':original', 'b' * 64, 'c' * 64, case,
                 cursor.lastrowid, case + ':adopt'),
            )
            cursor.execute("UPDATE orders SET lifecycle_version=1 WHERE case_no=%s", (case,))
        cursor.execute(
            "INSERT INTO government_subsidy_amount_controls(case_no,period_year,amount_mode,computed_ntd,effective_ntd) "
            "VALUES(%s,2026,'manual',12000,12000)",
            (case,),
        )
        cursor.execute(
            "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
            "idempotency_key,actor,reason) VALUES(%s,%s,'first','receivable_from_client','established',0,48000,"
            "'2026-09-01',%s,0,%s,'synthetic','original amount')",
            (obligation, case, obligation, obligation),
        )
        cursor.execute(
            "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
            "due_date,status,current_event_id,projection_version) VALUES(%s,%s,'first','receivable_from_client',"
            "48000,'2026-09-01','open',%s,0)",
            (obligation, case, cursor.lastrowid),
        )
        cursor.execute(
            "INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) "
            "VALUES('sinopac','synthetic',1,1)",
        )
        batch = cursor.lastrowid
        cursor.execute(
            "INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,credit,"
            "direction,bank_references,warnings,raw_payload,classification_type) "
            "VALUES (%s,%s,'sinopac','2026-09-02',36000,'incoming','{}','[]','{}','client_receipt')",
            (hashlib.sha256(case.encode()).hexdigest(), batch),
        )
        row_id = int(cursor.lastrowid)
        cursor.execute(
            "INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,"
            "canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,"
            "evidence,available_actions,actor,reason) VALUES(%s,%s,1,1,'client_receipt','manual_review',%s,%s,"
            "'[]','[]','synthetic','same-case match')",
            (batch, row_id, 'a' * 64, json.dumps([obligation])),
        )
    connection.commit()
    return case, obligation, row_id


@pytest.mark.parametrize('historical', [False, True], ids=['ordinary', 'historical'])
def test_reconciled_partial_receipt_preserves_unset_scheme_and_allows_reversal(connection, historical):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.dependencies.accounting_pricing import get_pricing_application
    from api.routes.accounting_pricing import router as pricing_router
    from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication
    from api.dependencies.admin_auth import require_system_admin
    from api.dependencies.client_receipt_reconciliation import (
        ClientReceiptReconciliationApplication, get_client_receipt_reconciliation_application,
    )
    from api.routes.client_receipt_reconciliation import router
    from api.routes.finance_statement_workspace import _case_view
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_receipt_reconciliation_repository import (
        ClientReceiptMySqlUnitOfWork, MySqlClientReceiptReconciliationRepository,
    )
    from infrastructure.mysql.client_refund_reversal_repository import (
        ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
    )
    from subsystems.access.authentication_session import AdminPrincipal
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
    )
    from subsystems.client_finance.reconciliation_workflow import ClientReconciliationWorkflow

    case, obligation, row_id = _seed_partial_subsidy_receipt(connection, historical)
    workspace = build_accounting_workspace(connection)
    repository = MySqlClientReceiptReconciliationRepository(connection)
    application = ClientReceiptReconciliationApplication(
        repository, ClientReconciliationWorkflow(repository, lambda: ClientReceiptMySqlUnitOfWork(connection)),
    )
    app = FastAPI()
    app.include_router(router)
    app.include_router(pricing_router)
    app.dependency_overrides[get_pricing_application] = lambda: PricingConfigurationApplication(
        MySqlPricingConfigurationRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    app.dependency_overrides[get_client_receipt_reconciliation_application] = lambda: application
    app.dependency_overrides[require_system_admin] = lambda: AdminPrincipal(
        id=None, username='synthetic', display_name='Synthetic', role='system_admin',
    )
    url = f'/api/v1/orders/{case}/client-finance/receipt-reconciliation'
    selection = {'finance_import_row_ids': [row_id], 'obligation_identities': [obligation]}
    headers = {'Idempotency-Key': case + ':receipt', 'X-Correlation-ID': case + ':receipt'}
    before = snapshot(connection, case)
    initial = workspace.query(case)
    assert initial.scheme in {'unknown', 'waiting'}
    assert initial.subsidy_plan.selected_scheme is None
    assert initial.subsidy_ntd == 12000 and initial.staff_receivable_ntd is None
    assert _case_view(initial).case_total_ntd == 48000
    if not historical:
        assert initial.customer_amount_ntd is None

    with TestClient(app) as client:
        if not historical:
            pricing_url = f'/api/v1/accounting-pricing/cases/{case}'
            pricing_response = client.get(pricing_url)
            assert pricing_response.status_code == 200, pricing_response.text
            pricing = pricing_response.json()['data']
            assert pricing['terms']['client']['covered'] == 480
            assert pricing['impact']['case_total_amount'] == 48000
            assert pricing['impact']['client_amount'] is None
            assert pricing['impact']['staff_total_amount'] is None
            assert 'client_finance_bootstrap_required' in pricing['accounting_pending']
            guarded = client.post(pricing_url + '/preview', json={
                'terms': pricing['terms'], 'expected_revision': pricing['revision'],
            })
            assert guarded.status_code == 422
            assert guarded.json()['detail']['error']['code'] == 'client_finance_bootstrap_required'
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1 FROM client_payment_terms WHERE case_no=%s', (case,))
                assert cursor.fetchone() is None
            assert snapshot(connection, case) == before
        exact = client.post(url + '/preview', json=selection)
        assert exact.status_code == 200, exact.text
        assert exact.json()['data']['candidate']['status'] == 'review_required'
        partial = client.post(url + '/partial/preview', json=selection)
        assert partial.status_code == 200, partial.text
        preview = partial.json()['data']
        assert preview['candidate']['status'] == 'partial'
        assert snapshot(connection, case) == before
        request = {
            **selection, 'expected_account_version': 0,
            'preview_fingerprint': preview['preview_fingerprint'], 'reason': '核對部分實收',
        }
        response = client.post(url + '/partial/apply', json=request, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()['data']['status'] == 'partial'
        replay = client.post(url + '/partial/apply', json=request, headers=headers)
        assert replay.json()['data'] == response.json()['data']

    after = workspace.query(case)
    assert after.scheme == 'unknown' and after.scheme_pending_reason is None
    assert _case_view(after).case_total_ntd == 48000
    assert after.subsidy_plan.selected_scheme is None and after.subsidy_plan.events == ()
    assert not after.ongoing_completed and after.staff_receivable_ntd is None
    item, = after.client_items
    assert (item.expected_ntd, item.actual_ntd, item.remaining_ntd) == (48000, 36000, 12000)
    assert item.settled is False
    with connection.cursor() as cursor:
        cursor.execute("SELECT id,amount_ntd FROM client_ledger_entries WHERE case_no=%s", (case,))
        entry, = cursor.fetchall()
    assert entry['amount_ntd'] == 36000

    reversal_repository = MySqlClientRefundReversalRepository(connection)
    reversal = ClientRefundReversalWorkflow(
        reversal_repository, lambda: ClientRefundReversalMySqlUnitOfWork(connection),
    )
    reverse_selection = ClientRefundReversalSelection(
        case, ClientFinanceCorrectionType.REVERSAL, reversal_target_identities=(str(entry['id']),),
        reversal_occurred_on='2026-09-03',
    )
    correlation = CorrelationId(case + ':reverse')
    reverse_preview = reversal.preview(reverse_selection, correlation)
    reverse_request = ClientRefundReversalApplyRequest(
        reverse_selection, ExpectedVersion(1), reverse_preview.fingerprint, IdempotencyKey(case + ':reverse'),
        ActorContext('synthetic'), '確認原實收沖正', correlation,
    )
    reversal_repository.bind_apply_request(reverse_request)
    try:
        reversal.apply(reverse_request)
    finally:
        reversal_repository.clear_apply_request()
    reversed_case = workspace.query(case)
    assert reversed_case.scheme == 'unknown'
    assert reversed_case.subsidy_plan.events == ()
    reversed_item, = reversed_case.client_items
    assert (reversed_item.expected_ntd, reversed_item.actual_ntd, reversed_item.remaining_ntd) == (48000, 0, 48000)


@pytest.mark.parametrize('scheme', ['split', 'advance'])
@pytest.mark.parametrize('payout_first', [False, True], ids=['receipt-first', 'payout-first'])
def test_reconciled_subsidy_payout_and_receipt_in_both_orders(connection, tmp_path, scheme, payout_first):
    import hashlib
    import json

    from domains.client_finance.obligation_planning import confirmed_subsidy_return_plan
    from domains.client_finance.reconciliation import ReconciliationStatus
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_receipt_reconciliation_repository import (
        ClientReceiptMySqlUnitOfWork, MySqlClientReceiptReconciliationRepository,
    )
    from infrastructure.mysql.subsidy_confirmation_repository import persist_confirmed_refund
    from shared_kernel.money import MoneyNTD
    from subsystems.client_finance.reconciliation_workflow import (
        ClientReconciliationApplyRequest, ClientReconciliationWorkflow, ReconciliationSelection,
    )
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest

    case, name, _ = seed(connection, False, scheme, paid=False, total=48000, single_receivable=True)
    correlation = CorrelationId(case + ':settlement')
    actor = ActorContext('synthetic')
    if payout_first and scheme == 'advance':
        # An existing formal same-case obligation can be settled independently.
        # Without it the preflight must wait for verified advance cash.
        refund = confirmed_subsidy_return_plan(case, MoneyNTD(12000), date(2026, 9, 10))
        persist_confirmed_refund(connection, case, refund, actor, IdempotencyKey(case + ':original-refund'),
                                 correlation, 'synthetic:original-refund')
        connection.commit()
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) VALUES('sinopac','synthetic',1,1)")
        batch = cursor.lastrowid
        cursor.execute(
            "INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,credit,"
            "direction,bank_references,warnings,raw_payload,classification_type) VALUES "
            "(%s,%s,'sinopac','2026-09-02',48000,'incoming','{}','[]','{}','client_receipt')",
            (hashlib.sha256(case.encode()).hexdigest(), batch),
        )
        receipt_row_id = int(cursor.lastrowid)
        target = case + ':first'
        cursor.execute(
            "INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,"
            "canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,"
            "evidence,available_actions,actor,reason) VALUES(%s,%s,1,1,'client_receipt','manual_review',%s,%s,"
            "'[]','[]','synthetic','same-case match')",
            (batch, receipt_row_id, 'a' * 64, json.dumps([target])),
        )
    connection.commit()

    payout_batch = bank_source(connection, tmp_path, case, name, scheme)
    workspace = build_accounting_workspace(connection)
    initial = workspace.query(case)
    assert initial.scheme == 'unknown' and not initial.subsidy_plan.events
    assert initial.scheme_case_total_ntd == 48000 and initial.subsidy_ntd == 12000
    app = application(connection)

    def reconcile_receipt():
        repository = MySqlClientReceiptReconciliationRepository(connection)
        workflow = ClientReconciliationWorkflow(repository, lambda: ClientReceiptMySqlUnitOfWork(connection))
        selection = ReconciliationSelection(case, None, (str(receipt_row_id),), (target,))
        preview = workflow.preview(selection)
        assert preview.candidate.status == ReconciliationStatus.EXACT
        command = ClientReconciliationApplyRequest(
            selection, ExpectedVersion(preview.account_version), preview.fingerprint, IdempotencyKey(case + ':receipt'),
            actor, '確認同案客戶款', correlation,
        )
        repository.bind_apply_request(command)
        try:
            receipt = workflow.apply(command)
            assert workflow.apply(command) == receipt
        finally:
            repository.clear_apply_request()

    def reconcile_payout():
        before = snapshot(connection, case)
        preview = app.preview_batch(payout_batch, correlation)
        assert snapshot(connection, case) == before
        assert len(preview.dispatchable_rows) == 1, [row.pending_reason for row in preview.rows]
        command = FinanceImportApplyRequest(
            payout_batch, ExpectedVersion(preview.batch_version), preview.fingerprint, IdempotencyKey(case + ':payout'),
            actor, '確認同案台新補助出款', correlation,
        )
        receipt = app.apply_batch(command)
        assert receipt.reconciled_count == 1
        assert app.apply_batch(command) == receipt

    first, second = (reconcile_payout, reconcile_receipt) if payout_first else (reconcile_receipt, reconcile_payout)
    if payout_first:
        assert app.preview_batch(payout_batch, correlation).rows[0].pending_reason == 'subsidy_scheme_selection_required'
        _save_manual_plan(connection, case, scheme, event_only=True)
    first()
    interim = workspace.query(case)
    assert interim.scheme_pending_reason is None
    if not payout_first:
        assert interim.scheme == 'unknown' and not interim.subsidy_plan.events
        assert not any(item.obligation_type == 'refund' for item in interim.client_items)
        _save_manual_plan(connection, case, scheme, event_only=True)
    second()
    final = workspace.query(case)
    assert final.scheme == scheme and final.subsidy_plan.version == 1
    assert final.subsidy_plan.confirmation_source == 'manual'
    assert not final.ongoing_completed
    ordinary_refunds = [item for item in final.client_items if item.obligation_type == 'refund']
    if scheme == 'split' and not payout_first:
        with connection.cursor() as cursor:
            from infrastructure.mysql.client_difference_repository import reconcile_refund_at_service_completion
            reconcile_refund_at_service_completion(cursor, case, key='phase2:manual-refund', actor='synthetic', reason='scheme1 manual confirmation')
        connection.commit()
        final = workspace.query(case)
        ordinary_refunds = [item for item in final.client_items if item.obligation_type == 'refund']
    assert [(item.expected_ntd, item.actual_ntd, item.remaining_ntd, str(item.due_date))
            for item in ordinary_refunds] == ([(12000, 0, 12000, '2026-10-15')] if scheme == 'split' else [])
    final_stage = next(item for item in final.client_items if item.identity == target)
    assert (final_stage.expected_ntd, final_stage.actual_ntd, final_stage.remaining_ntd) == (48000, 48000, 0)

    if scheme == 'split' and not payout_first:
        _assert_original_split_payout_and_government_reversals(connection, case)


@pytest.mark.parametrize(('last_source', 'multi_stage', 'ambiguous', 'historical'), [
    ('client', False, False, False), ('client', False, False, True),
    ('staff', False, False, False),
    ('refresh', False, False, False), ('refresh', False, False, True),
    ('government', True, False, False), ('government', True, True, False),
], ids=[
    'client-no-government', 'historical-client-no-government', 'staff-no-government',
    'refresh-no-government', 'historical-refresh-no-government',
    'legacy-one-payout-clears-two-stages', 'multi-payout-lineage-ambiguous',
])
def test_subsidy_coverage_written_by_last_original_entry(connection, tmp_path, last_source, multi_stage, ambiguous, historical):
    """22A split: original self-pay plus verified subsidy payout can settle without government cash."""
    import hashlib
    import json

    from domains.government_subsidy.period_reconciliation import SubsidyPeriod, SubsidyPeriodLine
    from infrastructure.mysql.client_receipt_reconciliation_repository import (
        ClientReceiptMySqlUnitOfWork, MySqlClientReceiptReconciliationRepository,
    )
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts
    from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.client_finance.reconciliation_workflow import (
        ClientReconciliationApplyRequest, ClientReconciliationWorkflow, ReconciliationSelection,
    )
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest
    from subsystems.government_subsidy.period_reconciliation import SubsidyPeriodView

    # The multi-stage control starts with gross customer receivables before adopting the split plan.
    case, name, staff_identity = seed(connection, historical, 'advance' if multi_stage else 'split',
                                     paid=False, total=48000, single_receivable=not multi_stage)
    target = case + ':first'
    correlation = CorrelationId(case + ':coverage-last')
    actor = ActorContext('synthetic')
    government_id = None

    def seed_client_cash():
        with connection.cursor() as q:
            q.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
                      "reconciliation_reference,idempotency_key,actor,reason) "
                      "VALUES(%s,'receipt',36000,'2026-09-02',%s,%s,'synthetic','Original allocated receipt fixture')",
                      (case, case + ':cash-ref', case + ':cash'))
            entry = q.lastrowid
            allocations = (('deposit', 5000, 0), ('first', 4000, 6000), ('second', 27000, 6000)) if multi_stage else (
                ('first', 36000, 12000),
            )
            for ordinal, (stage, receipts, remaining) in enumerate(allocations, 1):
                identity = f'{case}:{stage}'
                q.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,'
                          'amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,%s)', (entry, identity, receipts, ordinal))
                q.execute('UPDATE client_obligations SET amount_due_ntd=%s,status=%s WHERE obligation_identity=%s',
                          (remaining, 'open' if remaining else 'settled', identity))
        connection.commit()

    def seed_staff_payout():
        with connection.cursor() as q:
            q.execute('SELECT staff_id FROM staff_obligations WHERE obligation_identity=%s', (staff_identity,))
            staff_id = q.fetchone()['staff_id']
            for index, amount in enumerate((5000, 7000) if ambiguous else (12000,), 1):
                q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,"
                          "bank_references,warnings,raw_payload,classification_type) "
                          "VALUES(%s,'taishin','2026-11-15',%s,'outgoing','{}','[]','{}','staff_payout')",
                          (uuid4().hex + uuid4().hex, amount))
                bank_id = q.lastrowid
                q.execute("INSERT INTO staff_payout_events(staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,"
                          "bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason) "
                          "VALUES(%s,%s,'payout',%s,'2026-11-15',%s,%s,%s,'synthetic','Original Taishin payout fixture')",
                          (staff_id, bank_id, amount, 'a' * 64, case + f':staff-payout:{index}', case + f':staff-payout:{index}'))
                event_id = q.lastrowid
                q.execute('INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,'
                          'allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,1)', (event_id, staff_identity, amount))
            q.execute("INSERT INTO staff_payable_projections(obligation_identity,staff_id,obligation_amount_ntd,"
                      "net_paid_ntd,balance_ntd,status,aggregate_version,current_event_id) "
                      "VALUES(%s,%s,48000,12000,36000,'partially_paid',1,%s)", (staff_identity, staff_id, event_id))
            q.execute("INSERT INTO staff_payable_accounts(staff_id,aggregate_version) VALUES(%s,1) "
                      "ON DUPLICATE KEY UPDATE aggregate_version=1", (staff_id,))
        connection.commit()

    def seed_split_plan():
        with connection.cursor() as q:
            q.execute("INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) "
                      "VALUES(%s,1,'split','synthetic',%s)", (case, case + ':split-plan'))
        connection.commit()

    def apply_client_entry():
        with connection.cursor() as q:
            q.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) "
                      "VALUES('sinopac','synthetic',1,1)")
            batch = q.lastrowid
            q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,credit,"
                      "direction,bank_references,warnings,raw_payload,classification_type) "
                      "VALUES(%s,%s,'sinopac','2026-09-02',36000,'incoming','{}','[]','{}','client_receipt')",
                      (hashlib.sha256(case.encode()).hexdigest(), batch))
            row_id = int(q.lastrowid)
            q.execute("INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,"
                      "canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,"
                      "evidence,available_actions,actor,reason) VALUES(%s,%s,1,1,'client_receipt','manual_review',%s,%s,"
                      "'[]','[]','synthetic','same-case match')", (batch, row_id, 'a' * 64, json.dumps([target])))
        connection.commit()
        repository = MySqlClientReceiptReconciliationRepository(connection)
        workflow = ClientReconciliationWorkflow(repository, lambda: ClientReceiptMySqlUnitOfWork(connection))
        selection = ReconciliationSelection(case, None, (str(row_id),), (target,), allow_partial_receipt=True)
        preview = workflow.preview(selection)
        command = ClientReconciliationApplyRequest(
            selection, ExpectedVersion(preview.account_version), preview.fingerprint,
            IdempotencyKey(case + ':receipt'), actor, '確認同案部分實收', correlation,
        )
        repository.bind_apply_request(command)
        try:
            receipt = workflow.apply(command)
            assert workflow.apply(command) == receipt
        finally:
            repository.clear_apply_request()

    def apply_government_entry():
        nonlocal government_id
        period = SubsidyPeriod('month', 2026, 9)
        with connection.cursor() as q:
            q.execute("INSERT IGNORE INTO government_subsidy_period_years(period_year) VALUES (%s)", (period.year,))
            q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,"
                      "currency,bank_references,warnings,raw_payload,classification_type) "
                      "VALUES(%s,'legacy','2026-11-20','incoming',12000,0,'TWD','{}','[]','{}','government_subsidy')",
                      (uuid4().hex + uuid4().hex,))
            bank_id = q.lastrowid
        connection.commit()
        view = SubsidyPeriodView(
            period, 0, (SubsidyPeriodLine(case, date(2026, 9, 10), 12000, None),), 12000,
            (), (), (), (), True,
        )
        with MySqlUnitOfWork(connection) as work:
            government_id = MySqlGovernmentSubsidyPeriodRepository(connection).save(
                view, bank_id, case + ':gov-entry', 'synthetic',
            )
            work.commit()

    def apply_staff_entry():
        payout_batch = bank_source(connection, tmp_path, case, name, 'split')
        app = application(connection)
        preview = app.preview_batch(payout_batch, correlation)
        assert len(preview.dispatchable_rows) == 1, [row.pending_reason for row in preview.rows]
        command = FinanceImportApplyRequest(
            payout_batch, ExpectedVersion(preview.batch_version), preview.fingerprint,
            IdempotencyKey(case + ':payout'), actor, '確認同案台新補助出款', correlation,
        )
        receipt = app.apply_batch(command)
        assert receipt.reconciled_count == 1
        assert app.apply_batch(command) == receipt

    def read_case_response():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.routes.finance_statement_workspace import get_accounting_workspace, require_admin, router
        from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[require_admin] = lambda: object()
        app.dependency_overrides[get_accounting_workspace] = lambda: build_accounting_workspace(connection)
        with TestClient(app) as client:
            response = client.get(f"/cases/{case}/accounting")
        assert response.status_code == 200, response.text
        return response

    if last_source == 'client':
        seed_staff_payout()
        seed_split_plan()
        apply_client_entry()
    elif last_source == 'government':
        seed_client_cash()
        seed_staff_payout()
        seed_split_plan()
        if ambiguous:
            assert "subsidy_coverage_stage_ambiguous" in read_case_response().json()["data"]["accounting_pending_reasons"]
        apply_government_entry()
    elif last_source == 'refresh':
        from infrastructure.mysql.mysql_adapter import DB_CONFIG
        from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository

        seed_client_cash()
        seed_staff_payout()
        seed_split_plan()
        refresh = MySqlOpenAccountingRefreshRepository(connection)
        assert case in refresh.candidates('', 10_000)
        assert not read_case_response().json()["data"]["ongoing_completed"]
        result = refresh.refresh_case(case, actor='synthetic')
        assert result.changed and not result.settlement_blocked
        coverage_reader = MySqlClientSubsidyCoverageReceipts(connection)
        # A second connection must see the receipt, not just the connection
        # that attempted the write before its unit of work exited.
        with pymysql.connect(**DB_CONFIG, cursorclass=pymysql.cursors.DictCursor, autocommit=True) as reader:
            committed = MySqlClientSubsidyCoverageReceipts(reader).list_for_case(case).receipts
            assert len(committed) == 1
        assert not refresh.refresh_case(case, actor='synthetic-after').changed
        assert coverage_reader.list_for_case(case).receipts == committed
    else:
        seed_client_cash()
        seed_split_plan()
        apply_staff_entry()

    with connection.cursor() as q:
        q.execute("SELECT receipt_id FROM government_subsidy_period_members WHERE case_no=%s", (case,))
        assert [row['receipt_id'] for row in q.fetchall()] == ([government_id] if government_id is not None else [])
        q.execute('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (target,))
        assert q.fetchone() == ({'amount_due_ntd': 6000, 'status': 'open'} if ambiguous else
                                {'amount_due_ntd': 0, 'status': 'settled'})
        if multi_stage:
            q.execute('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (case + ':second',))
            assert q.fetchone() == ({'amount_due_ntd': 6000, 'status': 'open'} if ambiguous else
                                    {'amount_due_ntd': 0, 'status': 'settled'})
        q.execute("SELECT amount_ntd FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt' ORDER BY id", (case,))
        assert [row['amount_ntd'] for row in q.fetchall()] == [36000]
        q.execute("SELECT COUNT(*) AS refund_count FROM client_obligations WHERE case_no=%s AND obligation_type='refund'", (case,))
        assert q.fetchone()['refund_count'] == 0
    receipts = MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts
    if ambiguous:
        assert government_id is not None
        assert receipts == ()
        response = read_case_response()
        data = response.json()["data"]
        assert "subsidy_coverage_stage_ambiguous" in data["accounting_pending_reasons"]
        open_stages = {item["identity"]: item for item in data["client_items"] if item["remaining_ntd"] > 0}
        assert set(open_stages) == {target, case + ':second'}
        assert all(item["remaining_ntd"] == 6000 and item["subsidy_covered_ntd"] == 0
                   for item in open_stages.values())
        assert MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts == ()
        if contract_path := os.environ.get("SUBSIDY_COVERAGE_CONTRACT_PATH"):
            from pathlib import Path

            output = Path(contract_path).with_stem(Path(contract_path).stem + "-ambiguous")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(response.text, encoding="utf-8")
        return
    assert len(receipts) == 1
    assert receipts[0].payload.government_period_receipt_id is None
    expected_targets = {target: 6000, case + ':second': 6000} if multi_stage else {target: 12000}
    assert {row.obligation_identity: row.amount_ntd for row in receipts[0].payload.targets} == expected_targets

    response = read_case_response()
    data = response.json()["data"]
    assert "subsidy_coverage_stage_ambiguous" not in data["accounting_pending_reasons"]
    assert data['ongoing_completed'] is True
    assert not _coverage_case_on_ongoing_list(connection, case)
    assert (data["case_total_ntd"], data["subsidy_ntd"], data["client_net_payable_ntd"]) == (48000, 12000, 36000)
    assert data["remaining_in_ntd"] == data["collection_progress"]["remaining_ntd"] == 0
    covered_items = {row["identity"]: row for row in response.json()["data"]["client_items"]
                     if row["subsidy_covered_ntd"] > 0}
    assert {identity: row["subsidy_covered_ntd"] for identity, row in covered_items.items()} == expected_targets
    assert all(row["noncash_ntd"] == 0 and row["remaining_ntd"] == 0 and row["settled"]
               for row in covered_items.values())
    assert sum(row["actual_ntd"] for row in response.json()["data"]["client_items"]) == 36000
    if (contract_path := os.environ.get("SUBSIDY_COVERAGE_CONTRACT_PATH")) and (
        last_source == "government" or (last_source == "client" and not historical)
    ):
        from pathlib import Path

        output = Path(contract_path)
        if multi_stage:
            output = output.with_stem(output.stem + "-multi")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(response.text, encoding="utf-8")

    if last_source == 'staff' or (last_source == 'client' and not historical):
        if last_source == 'staff':
            _reverse_original_coverage_staff_payout(connection, case)
        else:
            _reverse_original_coverage_client_cash(connection, case)
        original, reversal = MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts
        assert original == receipts[0] and original.payload.government_period_receipt_id is None
        assert reversal.payload.reversal.original_receipt_id == original.id
        assert reversal.payload.government_period_receipt_id is None
        reopened = read_case_response().json()["data"]
        assert reopened["ongoing_completed"] is False
        assert not any(row["subsidy_covered_ntd"] for row in reopened["client_items"])
        assert _coverage_case_on_ongoing_list(connection, case)
        with connection.cursor() as q:
            q.execute("SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s", (target,))
            assert q.fetchone() == {
                'amount_due_ntd': 12000 if last_source == 'staff' else 48000, 'status': 'open',
            }

    if multi_stage:
        from subsystems.government_subsidy.period_reconciliation import PeriodReconciliationApplication

        # Install the exact prior-release JSON representation as a fixture. The
        # newly minted receipt above must not have this legacy government key.
        assert MySqlClientSubsidyCoverageReceipts(connection).list_active_for_source(
            case, source_kind='government_receipt', source_id=government_id,
        ) == ()
        legacy = _plant_old_government_coverage_reference(connection, case, receipts[0].id, government_id)
        assert legacy.payload.government_period_receipt_id == government_id
        assert read_case_response().json()["data"]["ongoing_completed"] is True
        assert MySqlClientSubsidyCoverageReceipts(connection).list_active_for_source(
            case, source_kind='government_receipt', source_id=government_id,
        ) == (legacy,)
        with connection.cursor() as q:
            q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,"
                      "currency,bank_references,warnings,raw_payload,classification_type) "
                      "VALUES(%s,'legacy','2026-11-21','outgoing',0,12000,'TWD','{}','[]','{}','government_subsidy')",
                      (uuid4().hex + uuid4().hex,))
            bank_id = q.lastrowid
        connection.commit()
        government = PeriodReconciliationApplication(
            MySqlGovernmentSubsidyPeriodRepository(connection), lambda: MySqlUnitOfWork(connection),
        )
        key = case + ':reverse-coverage'
        reversed_result = government.reverse(government_id, bank_id, key, 'synthetic')
        assert government.reverse(government_id, bank_id, key, 'synthetic') == reversed_result
        after = read_case_response().json()["data"]["client_items"]
        assert {row["identity"]: row["remaining_ntd"] for row in after if row["remaining_ntd"] > 0} == expected_targets
        assert not any(row["subsidy_covered_ntd"] for row in after)
        assert sum(row["actual_ntd"] for row in after) == 36000
        old_original, old_reversal = MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts
        assert old_original == legacy
        assert old_reversal.payload.reversal.original_receipt_id == legacy.id
        assert old_reversal.payload.government_period_receipt_id == government_id



def _plant_old_government_coverage_reference(connection, case, receipt_id, government_id):
    import hashlib
    import json

    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts

    assert isinstance(government_id, int) and government_id > 0
    with connection.cursor() as q:
        q.execute("SELECT result_snapshot FROM client_finance_apply_receipts WHERE id=%s", (receipt_id,))
        snapshot = json.loads(q.fetchone()["result_snapshot"])
        snapshot["government_period_receipt_id"] = government_id
        prior = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        q.execute(
            "UPDATE client_finance_apply_receipts SET result_snapshot=%s,command_fingerprint=%s "
            "WHERE case_no=%s AND id=%s", (prior, hashlib.sha256(prior.encode()).hexdigest(), case, receipt_id),
        )
    connection.commit()
    receipt, = MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts
    return receipt


def _coverage_case_on_ongoing_list(connection, case):
    from functools import partial

    from api.dependencies.orders_stage_projection import build_orders_stage_projection_application
    from infrastructure.mysql.case_list_accounting_repository import query_case_list_accounting_batch
    from infrastructure.mysql.order_summary_query_repository import MySqlOrderSummaryQueryRepository
    from subsystems.finance_import.case_list_query import CaseListFilter, query_finance_case_list_page
    from subsystems.orders.summary_query import OrderSummaryQueryService

    page = query_finance_case_list_page(
        OrderSummaryQueryService(MySqlOrderSummaryQueryRepository(connection)).query,
        build_orders_stage_projection_application(connection).query,
        partial(query_case_list_accounting_batch, connection),
        filters=CaseListFilter("ongoing", None, "all", date(2026, 11, 20)),
        query_text=case, after_case_no=None, page_size=50,
    )
    return any(entry.order.case_no == case for entry in page.items)


def _reverse_original_coverage_staff_payout(connection, case):
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from infrastructure.mysql.staff_payout_repository import build_reversal_reopen_identity
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutApplyRequest, StaffPayoutSelection

    with connection.cursor() as q:
        q.execute("SELECT e.id,l.obligation_identity FROM staff_payout_events e "
                  "JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
                  "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
                  "WHERE o.case_no=%s AND e.event_type='payout'", (case,))
        payout, = q.fetchall()
    workflow = build_staff_payout_application(connection)
    selected = StaffPayoutSelection(
        StaffPayoutEventType.REVERSAL, (), (payout['obligation_identity'],),
        reopen_fact_identity=build_reversal_reopen_identity(payout['id'], date(2026, 11, 20)),
    )
    correlation = CorrelationId(case + ':reverse-original-payout')
    preview = workflow.preview(selected, correlation)
    command = StaffPayoutApplyRequest(
        selected, ExpectedVersion(preview.staff_payables_version), ExpectedVersion(preview.bank_facts_version),
        preview.fingerprint, IdempotencyKey(case + ':reverse-original-payout'),
        ActorContext('synthetic'), 'Reopen original Taishin payout', correlation,
    )
    applied = workflow.apply(command)
    assert applied.event_type is StaffPayoutEventType.REVERSAL
    assert workflow.apply(command) == applied


def _reverse_original_coverage_client_cash(connection, case):
    from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType
    from infrastructure.mysql.client_refund_reversal_repository import (
        ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
    )
    from subsystems.client_finance.client_refund_reversal_workflow import (
        ClientRefundReversalApplyRequest, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
    )

    with connection.cursor() as q:
        q.execute("SELECT id FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt'", (case,))
        paid, = q.fetchall()
    repository = MySqlClientRefundReversalRepository(connection)
    workflow = ClientRefundReversalWorkflow(repository, lambda: ClientRefundReversalMySqlUnitOfWork(connection))
    selected = ClientRefundReversalSelection(
        case, ClientFinanceCorrectionType.REVERSAL, reversal_target_identities=(str(paid['id']),),
        reversal_occurred_on='2026-09-03',
    )
    correlation = CorrelationId(case + ':reverse-original-cash')
    preview = workflow.preview(selected, correlation)
    command = ClientRefundReversalApplyRequest(
        selected, ExpectedVersion(preview.account_version), preview.fingerprint,
        IdempotencyKey(case + ':reverse-original-cash'), ActorContext('synthetic'),
        'Reopen original self-pay receipt', correlation,
    )
    repository.bind_apply_request(command)
    try:
        applied = workflow.apply(command)
        assert workflow.apply(command) == applied
    finally:
        repository.clear_apply_request()


def _seed_coverage_lock_case(connection, *, with_government, with_staff_payout=True):
    from domains.government_subsidy.period_reconciliation import SubsidyPeriod
    from infrastructure.mysql.government_period_difference_repository import initialize_balance
    from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository

    case, _name, staff_identity = seed(
        connection, False, 'split', paid=False, total=48000, single_receivable=True,
    )
    if with_government:
        period = SubsidyPeriod('month', 2026, 9)
        government = MySqlGovernmentSubsidyPeriodRepository(connection)
        with connection.cursor() as q:
            q.execute("INSERT IGNORE INTO government_subsidy_period_years(period_year) VALUES (%s)", (period.year,))
            q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,"
                      "currency,bank_references,warnings,raw_payload,classification_type) "
                      "VALUES(%s,'legacy','2026-11-20','incoming',12000,0,'TWD','{}','[]','{}','government_subsidy')",
                      (uuid4().hex + uuid4().hex,))
            government_id = government._insert(q, period, q.lastrowid, 12000, None, case + ':gov-source', 'synthetic')
            q.execute("INSERT INTO government_subsidy_period_members(receipt_id,case_no,service_end_date,amount_ntd) "
                      "VALUES(%s,%s,'2026-09-10',12000)", (government_id, case))
            initialize_balance(q, government_id, 12000, 12000)
    if not with_staff_payout:
        # Confirming the plan is independent of either formal coverage source.
        # Keep the payout genuinely absent when testing projected collection.
        _save_manual_plan(connection, case, 'split', event_only=True)
        return case
    with connection.cursor() as q:
        q.execute('SELECT staff_id FROM staff_obligations WHERE obligation_identity=%s', (staff_identity,))
        staff_id = q.fetchone()['staff_id']
        q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,"
                  "bank_references,warnings,raw_payload,classification_type) "
                  "VALUES(%s,'taishin','2026-11-15',12000,'outgoing','{}','[]','{}','staff_payout')",
                  (uuid4().hex + uuid4().hex,))
        bank_id = q.lastrowid
        q.execute("INSERT INTO staff_payout_events(staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,"
                  "bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason) "
                  "VALUES(%s,%s,'payout',12000,'2026-11-15',%s,%s,%s,'synthetic','Original Taishin payout fixture')",
                  (staff_id, bank_id, 'a' * 64, case + ':staff-payout', case + ':staff-payout'))
        event_id = q.lastrowid
        q.execute('INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,'
                  'allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,12000,1)', (event_id, staff_identity))
        q.execute("INSERT INTO staff_payable_projections(obligation_identity,staff_id,obligation_amount_ntd,"
                  "net_paid_ntd,balance_ntd,status,aggregate_version,current_event_id) "
                  "VALUES(%s,%s,48000,12000,36000,'partially_paid',1,%s)", (staff_identity, staff_id, event_id))
        q.execute("INSERT INTO staff_payable_accounts(staff_id,aggregate_version) VALUES(%s,1) "
                  "ON DUPLICATE KEY UPDATE aggregate_version=1", (staff_id,))
    _save_manual_plan(connection, case, 'split', event_only=True)
    return case


def _coverage_lock_client_command(connection, case, *, amount=36000):
    import hashlib
    import json

    from infrastructure.mysql.client_receipt_reconciliation_repository import (
        ClientReceiptMySqlUnitOfWork, MySqlClientReceiptReconciliationRepository,
    )
    from subsystems.client_finance.reconciliation_workflow import (
        ClientReconciliationApplyRequest, ClientReconciliationWorkflow, ReconciliationSelection,
    )

    target = case + ':first'
    with connection.cursor() as q:
        q.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) "
                  "VALUES('sinopac','synthetic',1,1)")
        batch = q.lastrowid
        q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,credit,"
                  "direction,bank_references,warnings,raw_payload,classification_type) "
                  "VALUES(%s,%s,'sinopac','2026-09-02',%s,'incoming','{}','[]','{}','client_receipt')",
                  (hashlib.sha256(case.encode()).hexdigest(), batch, amount))
        row_id = int(q.lastrowid)
        q.execute("INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,"
                  "canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,"
                  "evidence,available_actions,actor,reason) VALUES(%s,%s,1,1,'client_receipt','manual_review',%s,%s,"
                  "'[]','[]','synthetic','same-case match')", (batch, row_id, 'a' * 64, json.dumps([target])))
    connection.commit()
    repository = MySqlClientReceiptReconciliationRepository(connection)
    workflow = ClientReconciliationWorkflow(repository, lambda: ClientReceiptMySqlUnitOfWork(connection))
    selection = ReconciliationSelection(case, None, (str(row_id),), (target,), allow_partial_receipt=True)
    preview = workflow.preview(selection)
    command = ClientReconciliationApplyRequest(
        selection, ExpectedVersion(preview.account_version), preview.fingerprint,
        IdempotencyKey(case + ':receipt'), ActorContext('synthetic'), '確認同案部分實收',
        CorrelationId(case + ':coverage-lock'),
    )
    return workflow, repository, command


def _lock_staff_allocation(case):
    from infrastructure.mysql import mysql_adapter

    holder = pymysql.connect(**mysql_adapter.DB_CONFIG, cursorclass=pymysql.cursors.DictCursor, autocommit=False)
    with holder.cursor() as q:
        q.execute('SELECT links.id FROM staff_payout_obligation_links links '
                  'JOIN staff_obligations obligations ON obligations.obligation_identity=links.obligation_identity '
                  'WHERE obligations.case_no=%s', (case,))
        link_id = q.fetchone()['id']
        # Lock only the allocation link row: the same row the coverage
        # writer locks NOWAIT, without widening the holder to obligations.
        q.execute('SELECT id FROM staff_payout_obligation_links WHERE id=%s FOR UPDATE', (link_id,))
        assert q.fetchone() is not None
    return holder


def test_subsidy_coverage_lock_contention_rolls_back_last_client_entry_then_retries(connection):
    from infrastructure.mysql.client_receipt_reconciliation_repository import ClientReceiptRepositoryUnavailable
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts

    case = _seed_coverage_lock_case(connection, with_government=True)
    workflow, repository, command = _coverage_lock_client_command(connection, case)
    holder = _lock_staff_allocation(case)
    try:
        repository.bind_apply_request(command)
        try:
            with pytest.raises(ClientReceiptRepositoryUnavailable, match='subsidy coverage lock contention'):
                workflow.apply(command)
        finally:
            repository.clear_apply_request()
        # Read on the original connection before a test-side rollback: a leaked
        # transaction would expose the receipt that Apply attempted to write.
        with connection.cursor() as q:
            q.execute('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (case + ':first',))
            assert q.fetchone() == {'amount_due_ntd': 48000, 'status': 'open'}
            q.execute("SELECT COUNT(*) AS n FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt'", (case,))
            assert q.fetchone()['n'] == 0
        assert MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts == ()
    finally:
        holder.rollback()
        holder.close()
    repository.bind_apply_request(command)
    try:
        receipt = workflow.apply(command)
        assert workflow.apply(command) == receipt
    finally:
        repository.clear_apply_request()
    with connection.cursor() as q:
        q.execute('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (case + ':first',))
        assert q.fetchone() == {'amount_due_ntd': 0, 'status': 'settled'}
        q.execute("SELECT amount_ntd FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt' ORDER BY id", (case,))
        assert [row['amount_ntd'] for row in q.fetchall()] == [36000]
    assert len(MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts) == 1


@pytest.mark.parametrize('missing_source', ['staff', 'taishin', 'self-pay'])
def test_subsidy_coverage_missing_source_does_not_block_client_entry(connection, missing_source):
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts

    # A genuinely missing source is different from a locked formal allocation.
    case = _seed_coverage_lock_case(
        connection, with_government=False, with_staff_payout=missing_source != 'staff',
    )
    if missing_source == 'taishin':
        with connection.cursor() as q:
            q.execute("UPDATE finance_import_rows b JOIN staff_payout_events e ON e.finance_import_row_id=b.id "
                      "JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
                      "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
                      "SET b.format_id='sinopac' WHERE o.case_no=%s", (case,))
        connection.commit()
    amount = 35999 if missing_source == 'self-pay' else 36000
    workflow, repository, command = _coverage_lock_client_command(connection, case, amount=amount)
    repository.bind_apply_request(command)
    try:
        receipt = workflow.apply(command)
        assert workflow.apply(command) == receipt
    finally:
        repository.clear_apply_request()
    with connection.cursor() as q:
        q.execute('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (case + ':first',))
        assert q.fetchone() == {'amount_due_ntd': 48000 - amount, 'status': 'open'}
        q.execute("SELECT amount_ntd FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt' ORDER BY id", (case,))
        assert [row['amount_ntd'] for row in q.fetchall()] == [amount]
        q.execute("SELECT COUNT(*) AS refund_count FROM client_obligations WHERE case_no=%s AND obligation_type='refund'", (case,))
        assert q.fetchone()['refund_count'] == 0
    assert MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts == ()

    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    # The original gross obligation stays open for the future evidence chain,
    # but the customer does not owe any of the unposted subsidy.
    before_coverage = build_accounting_workspace(connection).query(case)
    assert before_coverage.scheme == "split" and not before_coverage.ongoing_completed
    assert before_coverage.client_net_payable_ntd == 36000
    assert before_coverage.remaining_in_ntd == before_coverage.collection_progress.remaining_ntd == 36000 - amount
    assert MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts == ()


def _government_period_manual_client(connection):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.dependencies.admin_auth import require_system_admin
    from api.routes.government_subsidy_periods import get_application, router
    from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.access.authentication_session import AdminPrincipal
    from subsystems.government_subsidy.period_reconciliation import PeriodReconciliationApplication

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application] = lambda: PeriodReconciliationApplication(
        MySqlGovernmentSubsidyPeriodRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    app.dependency_overrides[require_system_admin] = lambda: AdminPrincipal(
        id=None, username='synthetic', display_name='Synthetic', role='system_admin',
    )
    return TestClient(app)


def _seed_government_manual_coverage_case(connection, year, *, with_client_cash):
    case, _name, staff_identity = seed(
        connection, False, 'split', paid=False, total=48000, single_receivable=True,
        actual_end=date(year, 5, 10),
    )
    target = case + ':first'
    with connection.cursor() as q:
        q.execute("UPDATE orders SET start_date=%s, end_date=%s, actual_start_date=%s WHERE case_no=%s",
                  (date(year, 5, 1), date(year, 5, 10), date(year, 5, 1), case))
        q.execute("UPDATE government_subsidy_amount_controls SET period_year=%s WHERE case_no=%s", (year, case))
        if with_client_cash:
            q.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
                      "reconciliation_reference,idempotency_key,actor,reason) "
                      "VALUES(%s,'receipt',36000,%s,%s,%s,'synthetic','Original allocated receipt fixture')",
                      (case, date(year, 5, 2), case + ':cash-ref', case + ':cash'))
            entry = q.lastrowid
            q.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,'
                      'amount_ntd,allocation_ordinal) VALUES(%s,%s,36000,1)', (entry, target))
            q.execute("UPDATE client_obligations SET amount_due_ntd=12000 WHERE obligation_identity=%s", (target,))
        q.execute("INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) "
                  "VALUES(%s,1,'split','synthetic',%s)", (case, case + ':split-plan'))
        q.execute('SELECT staff_id FROM staff_obligations WHERE obligation_identity=%s', (staff_identity,))
        staff_id = q.fetchone()['staff_id']
        q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,"
                  "bank_references,warnings,raw_payload,classification_type) "
                  "VALUES(%s,'taishin',%s,12000,'outgoing','{}','[]','{}','staff_payout')",
                  (uuid4().hex + uuid4().hex, date(year, 6, 1)))
        bank_id = q.lastrowid
        q.execute("INSERT INTO staff_payout_events(staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,"
                  "bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason) "
                  "VALUES(%s,%s,'payout',12000,%s,%s,%s,%s,'synthetic','Original Taishin payout fixture')",
                  (staff_id, bank_id, date(year, 6, 1), 'a' * 64, case + ':staff-payout', case + ':staff-payout'))
        event_id = q.lastrowid
        q.execute('INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,'
                  'allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,12000,1)', (event_id, staff_identity))
        q.execute("INSERT INTO staff_payable_projections(obligation_identity,staff_id,obligation_amount_ntd,"
                  "net_paid_ntd,balance_ntd,status,aggregate_version,current_event_id) "
                  "VALUES(%s,%s,48000,12000,36000,'partially_paid',1,%s)", (staff_identity, staff_id, event_id))
        q.execute("INSERT INTO staff_payable_accounts(staff_id,aggregate_version) VALUES(%s,1) "
                  "ON DUPLICATE KEY UPDATE aggregate_version=1", (staff_id,))
        q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,"
                  "currency,bank_references,warnings,raw_payload,classification_type) "
                  "VALUES(%s,'legacy',%s,'incoming',12000,0,'TWD','{}','[]','{}','government_subsidy')",
                  (uuid4().hex + uuid4().hex, date(year, 6, 1)))
        government_bank_id = q.lastrowid
    connection.commit()
    return case, government_bank_id


def test_government_period_manual_reconcile_lock_contention_conflicts_then_retries(connection):
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts

    case, bank_id = _seed_government_manual_coverage_case(connection, 2077, with_client_cash=True)
    client = _government_period_manual_client(connection)
    view = client.get('/api/v1/government-subsidy/periods', params={'unit': 'month', 'year': 2077, 'index': 5})
    assert view.status_code == 200, view.text
    body = {'unit': 'month', 'year': 2077, 'index': 5, 'bank_row_id': bank_id,
            'expected_version': view.json()['data']['version'], 'idempotency_key': case + ':gov-manual'}
    holder = _lock_staff_allocation(case)
    try:
        conflicted = client.post('/api/v1/government-subsidy/periods/reconcile', json=body)
    finally:
        holder.rollback()
        holder.close()
    assert conflicted.status_code == 409, conflicted.text
    error = conflicted.json()['detail']['error']
    assert error['code'] == 'subsidy_period_write_conflict'
    assert error['retryable'] is True
    with connection.cursor() as q:
        q.execute('SELECT COUNT(*) AS n FROM government_subsidy_period_members WHERE case_no=%s', (case,))
        assert q.fetchone()['n'] == 0
        q.execute('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (case + ':first',))
        assert q.fetchone() == {'amount_due_ntd': 12000, 'status': 'open'}
    assert MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts == ()
    receipt = client.post('/api/v1/government-subsidy/periods/reconcile', json=body)
    assert receipt.status_code == 200, receipt.text
    replay = client.post('/api/v1/government-subsidy/periods/reconcile', json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()['data'] == receipt.json()['data']
    with connection.cursor() as q:
        q.execute('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (case + ':first',))
        assert q.fetchone() == {'amount_due_ntd': 0, 'status': 'settled'}
    assert len(MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts) == 1


def test_government_period_manual_reconcile_incomplete_evidence_still_succeeds(connection):
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts

    case, bank_id = _seed_government_manual_coverage_case(connection, 2078, with_client_cash=False)
    client = _government_period_manual_client(connection)
    view = client.get('/api/v1/government-subsidy/periods', params={'unit': 'month', 'year': 2078, 'index': 5})
    assert view.status_code == 200, view.text
    body = {'unit': 'month', 'year': 2078, 'index': 5, 'bank_row_id': bank_id,
            'expected_version': view.json()['data']['version'], 'idempotency_key': case + ':gov-manual'}
    receipt = client.post('/api/v1/government-subsidy/periods/reconcile', json=body)
    assert receipt.status_code == 200, receipt.text
    with connection.cursor() as q:
        q.execute('SELECT COUNT(*) AS n FROM government_subsidy_period_members WHERE case_no=%s', (case,))
        assert q.fetchone()['n'] == 1
        q.execute('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (case + ':first',))
        assert q.fetchone() == {'amount_due_ntd': 48000, 'status': 'open'}
    assert MySqlClientSubsidyCoverageReceipts(connection).list_for_case(case).receipts == ()


def _assert_original_split_payout_and_government_reversals(connection, case):
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.government_subsidy.period_reconciliation import SubsidyPeriod
    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from infrastructure.mysql.government_period_difference_repository import initialize_balance
    from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository
    from infrastructure.mysql.staff_payout_repository import build_reversal_reopen_identity
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.government_subsidy.period_reconciliation import PeriodReconciliationApplication
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutApplyRequest, StaffPayoutSelection

    period = SubsidyPeriod('month', 2026, 9)
    government = MySqlGovernmentSubsidyPeriodRepository(connection)
    with connection.cursor() as q:
        q.execute("SELECT e.id,e.amount_ntd,l.obligation_identity,l.allocated_amount_ntd "
                  "FROM staff_payout_events e JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
                  "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
                  "WHERE o.case_no=%s AND e.event_type='payout'", (case,))
        payout, = q.fetchall()
        assert (payout['amount_ntd'], payout['allocated_amount_ntd']) == (11970, 12000)
        q.execute("INSERT IGNORE INTO government_subsidy_period_years(period_year) VALUES (%s)", (period.year,))
        for direction, credit, debit in (('incoming', 12000, 0), ('outgoing', 0, 12000)):
            q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,"
                      "currency,bank_references,warnings,raw_payload,classification_type) "
                      "VALUES(%s,'legacy','2026-11-20',%s,%s,%s,'TWD','{}','[]','{}','government_subsidy')",
                      (uuid4().hex + uuid4().hex, direction, credit, debit))
            if direction == 'incoming':
                original_government = government._insert(q, period, q.lastrowid, credit, None, case + ':gov-source', 'synthetic')
                q.execute("INSERT INTO government_subsidy_period_members(receipt_id,case_no,service_end_date,amount_ntd) "
                          "VALUES(%s,%s,'2026-09-10',%s)", (original_government, case, credit))
                initialize_balance(q, original_government, credit, credit)
            else:
                government_reversal_row = q.lastrowid
    connection.commit()
    assert [row['receipt_id'] for row in government.case_coverage(case)['coverage']] == [original_government]

    staff = build_staff_payout_application(connection)
    selection = StaffPayoutSelection(
        StaffPayoutEventType.REVERSAL, (), (payout['obligation_identity'],),
        reopen_fact_identity=build_reversal_reopen_identity(payout['id'], date(2026, 11, 20)),
    )
    correlation = CorrelationId(case + ':original-payout-reversal')
    preview = staff.preview(selection, correlation)
    command = StaffPayoutApplyRequest(
        selection, ExpectedVersion(preview.staff_payables_version), ExpectedVersion(preview.bank_facts_version),
        preview.fingerprint, IdempotencyKey(case + ':original-payout-reversal'),
        ActorContext('synthetic'), 'Reopen original payout', correlation,
    )
    reversed_staff = staff.apply(command)
    assert reversed_staff.event_type is StaffPayoutEventType.REVERSAL
    assert staff.apply(command) == reversed_staff
    assert [row['receipt_id'] for row in government.case_coverage(case)['coverage']] == [original_government]

    app = PeriodReconciliationApplication(government, lambda: MySqlUnitOfWork(connection))
    key = case + ':original-government-reversal'
    reversed_government = app.reverse(original_government, government_reversal_row, key, 'synthetic')
    assert app.reverse(original_government, government_reversal_row, key, 'synthetic') == reversed_government
    assert not government.case_coverage(case)['coverage']
    with connection.cursor() as q:
        q.execute("SELECT amount_ntd FROM staff_payout_events WHERE reversal_of_event_id=%s", (payout['id'],))
        assert [row['amount_ntd'] for row in q.fetchall()] == [12000]
        q.execute("SELECT amount_ntd FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt'", (case,))
        assert [row['amount_ntd'] for row in q.fetchall()] == [48000]
    connection.rollback()


def test_confirmed_direct_preserves_normal_refund_entry_and_receipt(connection):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
    from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService

    case, _, _ = seed(connection, False, 'direct', total=48000)
    workspace = build_accounting_workspace(connection)
    initial = workspace.query(case)
    assert initial.scheme == 'unknown' and initial.can_confirm_direct
    workspace.confirm_arrangement(case, 'confirm_direct', '經辦確認政府直退客戶', 0, case + ':direct', 'synthetic')
    direct = workspace.query(case)
    assert direct.scheme == 'direct' and direct.subsidy_payments == ()
    withdrawn = workspace.confirm_arrangement(case, 'withdraw_direct', '', 1, case + ':withdraw-empty', 'synthetic')
    assert withdrawn.arrangement.events[-1].reason == ''
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT reason FROM finance_case_arrangement_events WHERE case_no=%s AND action='withdraw_direct'",
            (case,),
        )
        assert cursor.fetchone() == {'reason': ''}
    workspace.confirm_arrangement(case, 'confirm_direct', '經辦再次確認直退', 2, case + ':reconfirm', 'synthetic')
    direct = workspace.query(case)
    assert direct.subsidy_plan.events == ()
    assert not any(item.obligation_type == 'refund' for item in direct.client_items)

    target = case + ':normal-refund'
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
            "idempotency_key,actor,reason) VALUES(%s,%s,'refund','payable_to_client','established',0,500,"
            "'2026-10-19',%s,0,%s,'synthetic','original general refund')",
            (target, case, target, target),
        )
        cursor.execute(
            "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
            "due_date,status,current_event_id,projection_version) VALUES(%s,%s,'refund','payable_to_client',"
            "500,'2026-10-19','open',%s,0)",
            (target, case, cursor.lastrowid),
        )
    connection.commit()

    refund = CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection))
    result = refund.execute(case, 'sinopac', 'client_refund', target, 500, '2026-10-20',
                            '確認一般退款已出款', case + ':normal-refund', 'synthetic')
    assert result.reconciled
    connection.commit()
    final = workspace.query(case)
    assert final.scheme == 'direct' and final.arrangement == direct.arrangement
    assert final.reconciled_subsidy_evidence.customer_received == 48000
    assert any(item.identity == target and item.settled for item in final.client_items)
    assert not any(item.obligation_type == 'subsidy_return' for item in final.client_items)


def test_unset_scheme_never_auto_selects_or_creates_obligations_despite_complete_evidence(connection, tmp_path):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest, PendingReconciliationRequest

    case, name, staff_identity = seed(connection, False, 'advance', paid=True, total=30000)
    batch = bank_source(connection, tmp_path, case, name, 'advance')
    before = snapshot(connection, case)
    workspace = build_accounting_workspace(connection)
    app = application(connection)
    correlation = CorrelationId('unset-scheme-complete-evidence')

    preview = app.preview_batch(batch, correlation)
    assert not preview.dispatchable_rows
    assert preview.rows[0].pending_reason == 'subsidy_scheme_selection_required'
    assert preview.rows[0].subsidy_preflight is None

    apply_request = FinanceImportApplyRequest(
        batch, ExpectedVersion(preview.batch_version), preview.fingerprint,
        IdempotencyKey('unset-apply:' + uuid4().hex), ActorContext('synthetic'), '', correlation,
    )
    receipt = app.apply_batch(apply_request)
    assert receipt.reconciled_count == 0
    assert app.apply_batch(apply_request) == receipt
    rematch = app.reconcile_pending(PendingReconciliationRequest(
        IdempotencyKey('unset-rematch:' + uuid4().hex), ActorContext('synthetic'), correlation,
    ))
    assert rematch.reconciled_count == 0

    after = snapshot(connection, case)
    assert after['finance_case_subsidy_plan_events'] == 0
    assert after['installments'] == 0
    assert after['client_obligation_events'] == before['client_obligation_events']
    queried = workspace.query(case)
    assert queried.subsidy_plan.selected_scheme is None
    assert queried.scheme == 'unknown'
    assert queried.scheme_pending_reason is None



@pytest.mark.parametrize(("selected_scheme", "full_subsidy"), [
    (None, False), ("split", False), ("split", True), ("split", None),
], ids=["no-scheme", "unsplit-scheme-one", "full-subsidy-blocked", "unknown-eligibility-blocked"])
def test_sinopac_underpayment_preserves_unsplit_payable(connection, selected_scheme, full_subsidy):
    import hashlib
    import json
    from decimal import Decimal

    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.staff_payables.reconciliation import StaffPayoutDifferenceMode, StaffPayoutEventType
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms
    from subsystems.client_finance.pricing_configuration import pricing_payload
    from subsystems.staff_payables.payout_reconciliation import (
        StaffPayoutApplyRequest, StaffPayoutReconciliationError, StaffPayoutSelection,
    )

    case, name, identity = seed(connection, full_subsidy is not None, "split", paid=False, total=26000)
    if selected_scheme:
        _save_manual_plan(connection, case, selected_scheme, event_only=True)
    with connection.cursor() as q:
        if full_subsidy:
            pricing = CasePricingTerms(
                "補助市民", IdentityRule.SOCIAL, Decimal("100"), HourlyRates(260, 260), HourlyRates(260, 260),
            )
            q.execute("UPDATE clients SET identity_status='補助市民' WHERE case_no=%s", (case,))
            q.execute(
                "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                "VALUES(%s,2,%s,'synthetic','full subsidy',UTC_TIMESTAMP(6))", (case, json.dumps(pricing_payload(pricing))),
            )
            q.execute("UPDATE orders SET pricing_revision=2,pricing_override_event_id=%s WHERE case_no=%s",
                      (q.lastrowid, case))
            q.execute("UPDATE government_subsidy_amount_controls SET computed_ntd=26000,effective_ntd=26000 "
                      "WHERE case_no=%s", (case,))
        q.execute("SELECT staff_id FROM staff_obligations WHERE obligation_identity=%s", (identity,))
        staff_id = int(q.fetchone()["staff_id"])
        account = f"9{staff_id:011d}"
        q.execute("INSERT INTO staff_bank_accounts(staff_id,bank_code,branch_code,account_no,is_primary) "
                  "VALUES(%s,'807','0011',%s,1)", (staff_id, account))
        q.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) "
                  "VALUES('sinopac','synthetic underpayment',1,1)")
        batch = q.lastrowid
        q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,"
                  "debit,direction,memo,bank_references,matched_identity_ids,warnings,raw_payload,classification_type) "
                  "VALUES(%s,%s,'sinopac','2026-10-15',12000,'outgoing',%s,%s,%s,'[]','{}','staff_payout')",
                  (hashlib.sha256((case + ":underpayment").encode()).hexdigest(), batch, name,
                   json.dumps({"交易參考編號": account}), json.dumps([f"staff:{staff_id}"])))
        bank_id = str(q.lastrowid)
    connection.commit()
    assert query_case_payment_terms(connection, case).full_subsidy_eligibility is full_subsidy
    app = build_staff_payout_application(connection)
    correlation = CorrelationId(case + ":partial")
    if selected_scheme:
        with pytest.raises(StaffPayoutReconciliationError, match="staff_installment_funding_unconfirmed"):
            app.preview(StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (bank_id,), (identity,)), correlation)
    selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (bank_id,), (identity,),
        difference_mode=StaffPayoutDifferenceMode.UNDERPAYMENT)
    if full_subsidy is not False:
        with pytest.raises(StaffPayoutReconciliationError, match="staff_installment_funding_unconfirmed"):
            app.preview(selection, correlation)
        with connection.cursor() as q:
            q.execute("SELECT COUNT(*) AS n FROM staff_payout_events WHERE finance_import_row_id=%s", (bank_id,))
            assert q.fetchone()["n"] == 0
        return
    preview = app.preview(selection, correlation)
    with connection.cursor() as q:
        q.execute("SELECT COUNT(*) AS n FROM staff_payout_events WHERE finance_import_row_id=%s", (bank_id,))
        assert q.fetchone()["n"] == 0
    command = StaffPayoutApplyRequest(
        selection, ExpectedVersion(preview.staff_payables_version), ExpectedVersion(preview.bank_facts_version),
        preview.fingerprint, IdempotencyKey(case + ":partial"), ActorContext("synthetic"), "核銷實付", correlation,
    )
    assert app.apply(command).resulting_status.value == "partially_paid"
    assert app.apply(command).resulting_status.value == "partially_paid"
    with connection.cursor() as q:
        q.execute("SELECT COUNT(*) AS n FROM staff_payout_events WHERE finance_import_row_id=%s", (bank_id,))
        assert q.fetchone()["n"] == 1
        q.execute("SELECT obligation_amount_ntd,net_paid_ntd,balance_ntd FROM staff_payable_projections "
                  "WHERE obligation_identity=%s", (identity,))
        assert q.fetchone() == {"obligation_amount_ntd": 26000, "net_paid_ntd": 12000, "balance_ntd": 14000}
        q.execute("SELECT COUNT(*) AS n FROM staff_obligation_installments WHERE obligation_identity=%s", (identity,))
        assert q.fetchone()["n"] == 0
        q.execute("SELECT scheme FROM finance_case_subsidy_plan_events WHERE case_no=%s ORDER BY version", (case,))
        assert [row["scheme"] for row in q.fetchall()] == ([selected_scheme] if selected_scheme else [])


@pytest.mark.parametrize(
    'full_subsidy, refund_entry',
    [(False, 'case'), (False, 'bank'), (True, None)],
    ids=['ordinary-case-confirmation', 'ordinary-single-bank-confirmation', 'full-subsidy-exempt'],
)
def test_sinopac_exact_reconciliation_succeeds_without_scheme_then_manual_selection_and_switch_freeze(
    connection, full_subsidy, refund_entry, tmp_path,
):
    from decimal import Decimal
    import hashlib
    import json
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_receipt_reconciliation_repository import (
        ClientReceiptMySqlUnitOfWork, MySqlClientReceiptReconciliationRepository,
    )
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from subsystems.client_finance.pricing_configuration import pricing_payload
    from subsystems.client_finance.reconciliation_workflow import (
        ClientReconciliationApplyRequest, ClientReconciliationWorkflow, ReconciliationSelection,
    )
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from subsystems.staff_payables.payout_reconciliation import (
        StaffPayoutApplyRequest, StaffPayoutSelection,
    )

    case, _name, staff_identity = seed(connection, False, 'split', paid=False, total=30000, single_receivable=True)
    if full_subsidy:
        pricing = {
            'identity_name': '低收入戶', 'rule': 'exempt', 'subsidy_hours': 100,
            'client': {'covered': 300, 'excess': 300},
            'payroll': {'covered': 300, 'excess': 300},
        }
        with connection.cursor() as q:
            q.execute("UPDATE clients SET identity_status='低收入戶' WHERE case_no=%s", (case,))
            q.execute(
                "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                "VALUES(%s,2,%s,'synthetic','full subsidy',UTC_TIMESTAMP(6))",
                (case, json.dumps(pricing)),
            )
            q.execute("UPDATE orders SET pricing_revision=2,pricing_override_event_id=%s WHERE case_no=%s",
                      (q.lastrowid, case))
            q.execute("UPDATE government_subsidy_amount_controls SET computed_ntd=30000,effective_ntd=30000 WHERE case_no=%s",
                      (case,))
        connection.commit()

    with connection.cursor() as q:
        q.execute(
            'SELECT a.staff_id, s.name FROM case_staff_assignments a '
            'JOIN staff s ON s.id=a.staff_id WHERE a.case_no=%s ORDER BY a.id LIMIT 1',
            (case,),
        )
        staff_row = q.fetchone()
        staff_id, staff_name = staff_row['staff_id'], staff_row['name']
        account = f'9{staff_id:011d}'
        q.execute(
            "INSERT INTO staff_bank_accounts(staff_id,bank_code,branch_code,account_no,is_primary) "
            "VALUES(%s,'807','0011',%s,1)",
            (staff_id, account),
        )
        q.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) VALUES('sinopac','phase2',1,2)")
        batch = q.lastrowid
        receipt_row_id = None
        if not full_subsidy:
            q.execute(
                "INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,credit,"
                "direction,bank_references,warnings,raw_payload,classification_type) "
                "VALUES(%s,%s,'sinopac','2026-09-02',30000,'incoming','{}','[]','{}','client_receipt')",
                (hashlib.sha256((case + ':in').encode()).hexdigest(), batch),
            )
            receipt_row_id = int(q.lastrowid)
            q.execute(
                "INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,"
                "canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,"
                "evidence,available_actions,actor,reason) VALUES(%s,%s,1,1,'client_receipt','manual_review',%s,%s,"
                "'[]','[]','synthetic','sinopac exact match')",
                (batch, receipt_row_id, 'a' * 64, json.dumps([case + ':first'])),
            )
        q.execute(
            "INSERT INTO finance_import_rows(dedup_fingerprint,batch_id,format_id,transaction_date,debit,"
            "direction,memo,bank_references,matched_identity_ids,warnings,raw_payload,classification_type) "
            "VALUES(%s,%s,'sinopac','2026-10-15',30000,'outgoing',%s,%s,%s,'[]','{}','staff_payout')",
            (
                hashlib.sha256((case + ':out').encode()).hexdigest(), batch, staff_name,
                json.dumps({'交易參考編號': account}), json.dumps([f'staff:{staff_id}']),
            ),
        )
        payout_row_id = int(q.lastrowid)
    connection.commit()

    correlation = CorrelationId(case + ':sinopac-unset')
    actor = ActorContext('synthetic')
    if not full_subsidy:
        rec_repo = MySqlClientReceiptReconciliationRepository(connection)
        rec_wf = ClientReconciliationWorkflow(rec_repo, lambda: ClientReceiptMySqlUnitOfWork(connection))
        rec_sel = ReconciliationSelection(case, None, (str(receipt_row_id),), (case + ':first',))
        rec_prev = rec_wf.preview(rec_sel)
        assert rec_prev.candidate.status.value == 'exact'
        rec_req = ClientReconciliationApplyRequest(
            rec_sel, ExpectedVersion(rec_prev.account_version), rec_prev.fingerprint,
            IdempotencyKey(case + ':sinopac-in'), actor, '未設方案永豐足額收款', correlation,
        )
        rec_repo.bind_apply_request(rec_req)
        try:
            rec_wf.apply(rec_req)
        finally:
            rec_repo.clear_apply_request()

    payout_app = build_staff_payout_application(connection)
    payout_sel = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (str(payout_row_id),), (staff_identity,))
    payout_prev = payout_app.preview(payout_sel, correlation)
    assert payout_prev.candidate.obligation_total.amount == 30000
    payout_receipt = payout_app.apply(StaffPayoutApplyRequest(
        payout_sel, ExpectedVersion(payout_prev.staff_payables_version), ExpectedVersion(payout_prev.bank_facts_version),
        payout_prev.fingerprint, IdempotencyKey(case + ':sinopac-out'), actor, '未設方案永豐足額出款', correlation,
    ))
    assert payout_receipt.resulting_status.value == 'completed'

    workspace = build_accounting_workspace(connection)
    before_manual = snapshot(connection, case)
    assert workspace.query(case).subsidy_plan.selected_scheme is None

    # 已付永豐原交易保留；方案一不補建，符合資格的方案二可獨立結算。
    if not full_subsidy:
        p_split = workspace.preview_subsidy_plan(case, 'split', 0)
        assert p_split.confirmation_only is True
        assert p_split.manual_adjustment_reminder == ACCOUNTING_FREEZE_REMINDER
        assert not p_split.payables
        r_split = workspace.save_subsidy_plan(case, 'split', 0, case + ':post-split', 'synthetic', p_split.fingerprint.value)
        assert r_split.manual_adjustment_reminder == ACCOUNTING_FREEZE_REMINDER

        if refund_entry == 'case':
            p_adv = workspace.preview_subsidy_plan(case, 'advance', 1)
            assert not p_adv.confirmation_only
            assert p_adv.manual_adjustment_reminder == ACCOUNTING_FREEZE_REMINDER
            assert len(p_adv.payables) == 1 and p_adv.payables[0].amount_ntd == 12000
            r_adv = workspace.save_subsidy_plan(case, 'advance', 1, case + ':post-switch', 'synthetic', p_adv.fingerprint.value)
            assert r_adv.manual_adjustment_reminder == ACCOUNTING_FREEZE_REMINDER
        else:
            # Imported state left by the old confirmation-only behavior.
            workspace.state.append_subsidy_plan(case, 2, 'advance', 'synthetic', case + ':old-post-switch')
            connection.commit()
        from subsystems.finance_import.import_workflow import FinanceImportApplyRequest, PendingReconciliationRequest

        refund_batch = bank_source(connection, tmp_path, case, staff_name, 'advance', cash=12000,
                                   transaction_date=date(2026, 11, 1))
        app = application(connection)
        batch_plan = app.preview_batch(refund_batch, correlation, automatic=True)
        row, = batch_plan.rows
        before_review = snapshot(connection, case)
        if refund_entry == 'bank':
            assert not batch_plan.dispatchable_rows
            assert row.pending_reason == 'subsidy_requires_manual_confirmation'
            assert not app.preview_batch(refund_batch, correlation).dispatchable_rows
            app.reconcile_pending(PendingReconciliationRequest(
                IdempotencyKey(case + ':pending-try'), actor, correlation,
            ))
            assert snapshot(connection, case) == before_review
            plan = app.preview_batch(refund_batch, correlation, review_row_identity=row.row_identity)
            assert plan.dispatchable_rows
        else:
            assert batch_plan.dispatchable_rows
            plan = batch_plan
        request = FinanceImportApplyRequest(
            refund_batch, ExpectedVersion(plan.batch_version), plan.fingerprint,
            IdempotencyKey(case + ':refund-apply'), actor, '', correlation,
            automatic=refund_entry == 'case',
            review_row_identity=row.row_identity if refund_entry == 'bank' else None,
        )
        assert snapshot(connection, case) == before_review
        result = app.apply_batch(request)
        assert result.reconciled_count == 1
        after_apply = snapshot(connection, case)
        assert app.apply_batch(request) == result
        assert snapshot(connection, case) == after_apply
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.status,o.amount_due_ntd,e.after_amount_ntd FROM client_obligations o "
                "JOIN client_obligation_events e ON e.id=o.current_event_id "
                "WHERE o.case_no=%s AND o.obligation_type='subsidy_return'", (case,),
            )
            assert tuple(cursor.fetchall()) == (
                {'status': 'settled', 'amount_due_ntd': 0, 'after_amount_ntd': 12000},
            )
        expected_events = 2
    else:
        p_split = workspace.preview_subsidy_plan(case, 'split', 0)
        assert p_split.confirmation_only is True
        assert p_split.manual_adjustment_reminder == ACCOUNTING_FREEZE_REMINDER
        assert not p_split.payables
        r_split = workspace.save_subsidy_plan(case, 'split', 0, case + ':post-split', 'synthetic', p_split.fingerprint.value)
        assert r_split.manual_adjustment_reminder == ACCOUNTING_FREEZE_REMINDER
        expected_events = 1

    after_manual = snapshot(connection, case)
    for unchanged_key in (
        'staff_obligation_events', 'installments',
    ):
        assert after_manual[unchanged_key] == before_manual[unchanged_key]
    assert after_manual['client_ledger_entries'] == before_manual['client_ledger_entries'] + int(not full_subsidy)
    if full_subsidy:
        assert after_manual['client_obligation_events'] == before_manual['client_obligation_events']
    assert after_manual['finance_case_subsidy_plan_events'] == before_manual['finance_case_subsidy_plan_events'] + expected_events


@pytest.mark.parametrize('full_subsidy', [False, True], ids=['ordinary-citizen', 'full-subsidy-exempt'])
def test_scheme3_direct_for_citizen_and_full_subsidy_creates_no_union_subsidy_obligations(connection, full_subsidy):
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routes.finance_statement_workspace import get_accounting_workspace, require_admin, router
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    case, _, _ = seed(connection, False, 'split', paid=False, total=30000)
    if full_subsidy:
        pricing = {
            'identity_name': '低收入戶', 'rule': 'exempt', 'subsidy_hours': 100,
            'client': {'covered': 300, 'excess': 300},
            'payroll': {'covered': 300, 'excess': 300},
        }
        with connection.cursor() as q:
            q.execute("UPDATE clients SET identity_status='低收入戶' WHERE case_no=%s", (case,))
            q.execute("UPDATE client_obligations SET amount_due_ntd=0,status='settled' WHERE case_no=%s", (case,))
            q.execute(
                "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                "VALUES(%s,2,%s,'synthetic','full subsidy direct',UTC_TIMESTAMP(6))",
                (case, json.dumps(pricing)),
            )
            q.execute("UPDATE orders SET pricing_revision=2,pricing_override_event_id=%s WHERE case_no=%s",
                      (q.lastrowid, case))
            q.execute("UPDATE government_subsidy_amount_controls SET computed_ntd=30000,effective_ntd=30000 WHERE case_no=%s",
                      (case,))
        connection.commit()

    before = snapshot(connection, case)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: type('P', (), {'id': 1, 'username': 'synthetic'})()
    app.dependency_overrides[get_accounting_workspace] = lambda: build_accounting_workspace(connection)

    with TestClient(app) as client:
        preview_resp = client.post(
            f'/cases/{case}/accounting/subsidy-plan/preview',
            json={'scheme': 'direct', 'expected_version': 0},
        )
        assert preview_resp.status_code == 200, preview_resp.text
        preview_data = preview_resp.json()['data']
        assert preview_data['blocker'] is None
        assert preview_data['payables'] == []

        apply_resp = client.post(
            f'/cases/{case}/accounting/subsidy-plan',
            headers={'Idempotency-Key': case + ':direct-apply'},
            json={
                'scheme': 'direct',
                'expected_version': 0,
                'preview_fingerprint': preview_data['preview_fingerprint'],
            },
        )
        assert apply_resp.status_code == 200, apply_resp.text
        assert apply_resp.json()['data']['plan']['events'][-1]['scheme'] == 'direct'

    after = snapshot(connection, case)
    assert after['finance_case_subsidy_plan_events'] == before['finance_case_subsidy_plan_events'] + 1
    assert after['client_obligation_events'] == before['client_obligation_events']
    assert after['installments'] == 0
    with connection.cursor() as q:
        q.execute(
            "SELECT COUNT(*) n FROM client_obligations WHERE case_no=%s AND obligation_type='subsidy_return'",
            (case,),
        )
        assert q.fetchone()['n'] == 0
        q.execute(
            "SELECT COUNT(*) n FROM staff_obligation_installments i "
            "JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity "
            "WHERE o.case_no=%s AND i.funding_kind='subsidy'",
            (case,),
        )
        assert q.fetchone()['n'] == 0


def test_mark_historical_accepts_empty_reason_and_persists_empty_string(connection):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    case, _, _ = seed(connection, True, 'split', paid=False, total=48000)
    workspace = build_accounting_workspace(connection)
    before = workspace.query(case)
    versions = {item.identity: item.version for item in (*before.client_items, *before.staff_items)}
    marker = workspace.mark_historical(case, '   ', versions, case + ':mark-empty', 'synthetic')
    assert marker.reason == ''
    with connection.cursor() as cursor:
        cursor.execute('SELECT reason FROM finance_case_accounting_markers WHERE case_no=%s', (case,))
        assert cursor.fetchone() == {'reason': ''}



def test_released_subsidy_policy_replay_writes_only_confirmed_advance_refund(connection):
    from infrastructure.mysql.subsidy_confirmation_repository import preview_manual_subsidy_plan
    from scripts.migrate_subsidy_period_policy import apply, plan

    advance, _, _ = seed(connection, False, 'advance')
    split, _, split_identity = seed(connection, False, 'split', paid=False)
    _save_manual_plan(connection, advance, 'advance', event_only=True)
    _save_manual_plan(connection, split, 'split', event_only=True)
    # The split can be written by the live synchronizer, but not by this released migration.
    advance_preview = preview_manual_subsidy_plan(connection, advance, 'advance', 1, require_effective_scheme=True)
    assert advance_preview.blocker is None and not advance_preview.confirmation_only and advance_preview.refund_plan
    split_preview = preview_manual_subsidy_plan(connection, split, 'split', 1, require_effective_scheme=True)
    assert split_preview.blocker is None and not split_preview.confirmation_only and split_preview.installments

    assert plan(connection) == []
    def refund_and_split_rows():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT obligation_identity,amount_due_ntd,due_date,status FROM client_obligations "
                "WHERE case_no=%s AND obligation_type='subsidy_return'", (advance,),
            )
            refunds = tuple(cursor.fetchall())
            cursor.execute("SELECT funding_kind FROM staff_obligation_installments WHERE obligation_identity=%s",
                           (split_identity,))
            return refunds, tuple(cursor.fetchall())

    assert refund_and_split_rows() == ((), ())
    apply(connection, [])
    refunds, installments = refund_and_split_rows()
    refund, = refunds
    assert (refund['amount_due_ntd'], refund['due_date'], refund['status']) == (12000, date(2026, 11, 15), 'open')
    assert installments == ()
    apply(connection, [])
    assert refund_and_split_rows() == (refunds, ())


@pytest.mark.parametrize('entry', ('manual-switch', 'refresh', 'bank-new'))
def test_verified_legacy_staff_cash_allows_only_subsidy_refund(connection, tmp_path, entry):
    """22A §2.2: 36k verified legacy self-pay remains immutable; only R台 changes."""
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.accounting_freeze import has_only_verified_self_pay_funding
    from subsystems.finance_import.import_workflow import FinanceImportApplyRequest

    case, name, identity = seed(connection, False, 'advance', total=36000, single_receivable=True)
    state = build_accounting_workspace(connection).state
    state.append_subsidy_plan(case, 1, 'split' if entry == 'manual-switch' else 'advance',
                              'synthetic', case + ':imported-plan')
    with connection.cursor() as cur:
        cur.execute("SELECT staff_id FROM staff_obligations WHERE obligation_identity=%s", (identity,))
        staff_id = cur.fetchone()['staff_id']
        if entry != 'bank-new':
            # Legal principal already corrected; the old 48k survives only in the funding projection.
            cur.execute(
                "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
                "VALUES(%s,'client',36000,'2026-09-15'),(%s,'subsidy',12000,'2026-11-15')", (identity, identity),
            )
        cur.execute(
            "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,"
            "bank_references,warnings,raw_payload,classification_type,reconciliation_status) "
            "VALUES(%s,'legacy','2026-09-15',36000,'outgoing','{}','[]','{}','staff_salary','reconciled')",
            (uuid4().hex + uuid4().hex,),
        )
        bank_id = cur.lastrowid
        cur.execute(
            "INSERT INTO staff_payout_events(staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,"
            "bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason) "
            "VALUES(%s,%s,'payout',36000,'2026-09-15',%s,%s,%s,'synthetic','Original historical bank payout')",
            (staff_id, bank_id, 'a' * 64, case + ':pay-ref', case + ':pay'),
        )
        payout_id = cur.lastrowid
        cur.execute(
            "INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,"
            "allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,36000,1)", (payout_id, identity),
        )
        cur.execute(
            "INSERT INTO staff_payable_projections(obligation_identity,staff_id,obligation_amount_ntd,"
            "net_paid_ntd,balance_ntd,status,aggregate_version,current_event_id) VALUES(%s,%s,36000,36000,0,'completed',1,%s)",
            (identity, staff_id, payout_id),
        )
        # The payout projection settles the balance; the obligation retains its original principal.
        cur.execute("UPDATE staff_obligations SET payout_history_exists=1 WHERE obligation_identity=%s", (identity,))
        cur.execute("SELECT * FROM staff_payout_events WHERE id=%s", (payout_id,))
        original_payout = cur.fetchone()
        assert has_only_verified_self_pay_funding(cur, case, lock=False, require_paid=True)
    connection.commit()
    before = original_receipt_snapshot(connection, case)
    workspace = build_accounting_workspace(connection)
    if entry == 'manual-switch':
        proposal = workspace.preview_subsidy_plan(case, 'advance', 1)
        assert not proposal.confirmation_only
        assert len(proposal.payables) == 1 and proposal.payables[0].amount_ntd == 12000
        workspace.save_subsidy_plan(case, 'advance', 1, case + ':switch', 'synthetic', proposal.fingerprint.value)
    elif entry == 'refresh':
        from infrastructure.mysql.open_accounting_refresh_repository import MySqlOpenAccountingRefreshRepository

        refresh = MySqlOpenAccountingRefreshRepository(connection)
        assert refresh.candidates(str(int(case) - 1).zfill(len(case)), 1) == (case,)
        before_refresh = snapshot(connection, case)
        receipt = refresh.refresh_case(case, actor='synthetic')
        assert receipt.changed and not receipt.settlement_blocked
        assert receipt.created_subsidy_refunds == 1 and receipt.retired_subsidy_installments == 1
        after = snapshot(connection, case)
        assert after['finance_case_subsidy_plan_events'] == before_refresh['finance_case_subsidy_plan_events']
        replay = refresh.refresh_case(case, actor='synthetic')
        assert not replay.settlement_blocked
        assert replay.created_subsidy_refunds == 0 and replay.retired_subsidy_installments == 0
        assert snapshot(connection, case) == after
    if entry != 'bank-new':
        with connection.cursor() as cur:
            cur.execute("SELECT funding_kind,amount_ntd FROM staff_obligation_installments "
                        "WHERE obligation_identity=%s", (identity,))
            assert tuple(cur.fetchall()) == ({'funding_kind': 'client', 'amount_ntd': 36000},)
            cur.execute(
                "SELECT status,amount_due_ntd FROM client_obligations "
                "WHERE case_no=%s AND obligation_type='subsidy_return'", (case,),
            )
            assert tuple(cur.fetchall()) == ({'status': 'open', 'amount_due_ntd': 12000},)

    batch = bank_source(connection, tmp_path, case, name, 'advance', cash=12000,
                        transaction_date=date(2026, 11, 1))
    app = application(connection)
    correlation = CorrelationId(case + ':legacy-refund')
    candidate, = app.preview_batch(batch, correlation).rows
    plan = app.preview_batch(batch, correlation, review_row_identity=candidate.row_identity)
    assert plan.dispatchable_rows
    if entry == 'bank-new':
        assert plan.rows[0].subsidy_preflight.requires_single_row_confirmation
        assert plan.rows[0].subsidy_preflight.proposed_refund.amount.amount == 12000
    request = FinanceImportApplyRequest(
        batch, ExpectedVersion(plan.batch_version), plan.fingerprint, IdempotencyKey(case + ':refund'),
        ActorContext('synthetic'), '', correlation, review_row_identity=candidate.row_identity,
    )
    receipt = app.apply_batch(request)
    assert receipt.reconciled_count == 1
    assert app.apply_batch(request) == receipt
    assert original_receipt_snapshot(connection, case) == before
    with connection.cursor() as cur:
        cur.execute("SELECT * FROM staff_payout_events WHERE id=%s", (payout_id,))
        assert cur.fetchone() == original_payout
        cur.execute(
            "SELECT o.status,o.amount_due_ntd,e.after_amount_ntd FROM client_obligations o "
            "JOIN client_obligation_events e ON e.id=o.current_event_id "
            "WHERE o.case_no=%s AND o.obligation_type='subsidy_return'", (case,),
        )
        assert tuple(cur.fetchall()) == ({'status': 'settled', 'amount_due_ntd': 0, 'after_amount_ntd': 12000},)
