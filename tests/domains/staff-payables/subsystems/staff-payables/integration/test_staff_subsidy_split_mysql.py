"""Scheme-one confirmation, absent Payroll schedules and payout share one MySQL UoW."""
import json
import os
from datetime import date
from uuid import uuid4

import pymysql
import pytest

from api.dependencies.staff_payout import build_staff_payout_application
from domains.staff_payables.reconciliation import StaffPayoutCandidate, StaffPayoutEventType, StaffPayoutDifferenceMode
from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.staff_payables.payout_reconciliation import StaffPayoutSelection, StaffPayoutApplyRequest, StaffPayoutReconciliationError

pytestmark = pytest.mark.skipif(os.getenv('STAFF_SUBSIDY_SPLIT_MYSQL') != '1', reason='explicit local isolated MySQL acceptance')


def test_split_flag_is_closed_to_payout_and_survives_the_original_job_payload():
    from pydantic import ValidationError
    from api.schemas.staff_payout import PayoutPreviewBody, PayoutDifferencePreviewBody
    from api.routes.staff_payout import _payout_selection, _staff_payout_payload
    from api.dependencies.durable_job_handlers import _staff_payout_request
    from shared_kernel.fingerprints import PreviewFingerprint
    fields = {'finance_import_row_ids':[1],'obligation_identities':['obligation:1'],'confirm_subsidy_split':True}
    selection = _payout_selection(PayoutPreviewBody(**fields))
    command = StaffPayoutApplyRequest(selection,ExpectedVersion(0),ExpectedVersion(0),PreviewFingerprint('a'*64),IdempotencyKey('split-contract'),ActorContext('synthetic'),'',CorrelationId('split-contract'))
    assert _staff_payout_request(_staff_payout_payload(command)) == command
    with pytest.raises(ValidationError): PayoutDifferencePreviewBody(**fields,mode='underpayment')
    with pytest.raises(ValidationError): PayoutPreviewBody(**{**fields,'confirm_subsidy_split':'true'})


@pytest.fixture(scope='module')
def disposable_schema():
    """Bootstrap a dedicated disposable schema; never mutate the caller's database."""
    from argparse import Namespace
    from scripts.bootstrap_disposable_mysql_schema import bootstrap

    assert os.environ['APP_ENV'] == 'development'
    host = os.environ['DB_HOST']
    assert host in {'localhost', '127.0.0.1'}
    config = dict(
        host=host, port=int(os.environ.get('DB_PORT', '3306')),
        user=os.environ['DB_USER'], password=os.environ.get('DB_PASSWORD', ''),
    )
    database = 'lu_test_staff_subsidy_' + uuid4().hex[:12]
    bootstrap(Namespace(**config, database=database, confirm_database=database))
    try:
        yield database
    finally:
        with pymysql.connect(**config, autocommit=True) as cleanup, cleanup.cursor() as cursor:
            cursor.execute(f'DROP DATABASE IF EXISTS `{database}`')


@pytest.fixture
def connection(disposable_schema):
    assert os.environ['APP_ENV'] == 'development'
    assert os.environ['DB_HOST'] in {'localhost', '127.0.0.1'}
    assert os.environ['DB_DATABASE'].startswith('lu_test_')
    c = pymysql.connect(host=os.environ['DB_HOST'], port=int(os.environ.get('DB_PORT', '3306')),
        user=os.environ['DB_USER'], password=os.environ.get('DB_PASSWORD'), database=disposable_schema,
        charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor, autocommit=False)
    yield c
    c.rollback()
    c.close()


def seed(c, *, installments=False, scheme=None, subsidy=12000, customer_terms=False, service_days=10,
         staff_source=None, service_month=9):
    client_due, subsidy_due = date(2026, service_month + 1, 15), date(2026, service_month + 2, 15)
    payable_ntd = service_days * 10 * 300
    tag = uuid4().hex
    case = f'87{int(tag[:8], 16) % 10000000:07d}'
    identity = 'split-command-test:' + tag
    name = '合成方案月嫂' + tag[:8].translate(str.maketrans('0123456789', 'qrstuvwxyz'))
    account = str(int(tag[:12], 16) % 10**12).zfill(12)
    if staff_source is not None:
        name, account = staff_source['name'], staff_source['account']
    with c.cursor() as q:
        q.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic Split Client','一般市民')", (case,))
        q.execute("INSERT INTO orders(case_no,client_id,status,actual_start_date,actual_end_date,service_days,service_hours_per_day) VALUES(%s,%s,'訂單完成',%s,%s,%s,10)",
                  (case, q.lastrowid, date(2026, service_month, 1), date(2026, service_month, service_days), service_days))
        q.execute('INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,0)', (case,))
        if staff_source is None:
            q.execute('INSERT INTO staff(name) VALUES(%s)', (name,))
            staff = q.lastrowid
            q.execute("INSERT INTO staff_bank_accounts(staff_id,bank_code,account_no,is_primary) VALUES(%s,'000',%s,1)", (staff, account))
        else:
            staff = staff_source['staff']
        q.execute('UPDATE orders SET staff_id=%s WHERE case_no=%s', (staff, case))
        q.execute("INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,status) VALUES(%s,%s,1,'completed')", (case, staff)); assignment = q.lastrowid
        q.execute("INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,%s,%s,%s,0,1,%s,'synthetic','split fixture')", (identity, assignment, case, staff, payable_ntd, client_due, 'a'*64, identity)); event = q.lastrowid
        q.execute("INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,amount_due_ntd,due_date,status,current_event_id,payroll_version) VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',%s,%s,'open',%s,1)", (identity, assignment, case, staff, payable_ntd, client_due, event))
        if subsidy is not None:
            q.execute("INSERT INTO government_subsidy_amount_controls(case_no,period_year,amount_mode,computed_ntd,effective_ntd) VALUES(%s,2026,'manual',%s,%s)", (case, subsidy, subsidy))
        if customer_terms:
            deposit = (payable_ntd - subsidy) // 3
            for stage, amount in zip(('deposit', 'first', 'second'), (deposit, deposit, payable_ntd - subsidy - 2 * deposit)):
                term = f'{case}:{stage}'
                q.execute("INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason) "
                    "VALUES(%s,%s,%s,'receivable_from_client','established',0,%s,%s,%s,0,%s,'synthetic','split customer term')",
                    (term, case, stage, amount, client_due, term, term))
                q.execute("INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,status,current_event_id,projection_version) "
                    "VALUES(%s,%s,%s,'receivable_from_client',%s,%s,'open',%s,0)", (term, case, stage, amount, client_due, q.lastrowid))
        if installments:
            q.executemany('INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) VALUES(%s,%s,%s,%s)',
                ((identity, 'client', payable_ntd-subsidy, client_due), (identity, 'subsidy', subsidy, subsidy_due)))
    if scheme:
        MySqlAccountingWorkspaceState(c).append_subsidy_plan(case, 1, scheme, 'synthetic', uuid4().hex)
    c.commit()
    return {'case': case, 'identity': identity, 'staff': staff, 'name': name, 'account': account}


def source(c, data, cash=17935, bank='sinopac', *, direction='outgoing', occurred_on=None):
    with c.cursor() as q:
        q.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,credit,direction,currency,warnings,raw_payload,memo,bank_references,matched_identity_ids,classification_type,reconciliation_status) VALUES(%s,%s,%s,%s,%s,%s,'TWD','[]','{}',%s,%s,%s,'staff_payout','pending')",
            (uuid4().hex+uuid4().hex, bank, occurred_on or ('2026-11-15' if bank == 'taishin' else '2026-10-15'),
             cash if direction == 'outgoing' else 0, cash if direction == 'incoming' else 0, direction,
             data['name'], json.dumps({'交易參考編號':data['account']}), json.dumps([f"staff:{data['staff']}"])))
        row = q.lastrowid
    c.commit()
    return str(row)


def selected(data, row, *, split=True, mode=None):
    return StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (row,), (data['identity'],),
        difference_mode=mode, confirm_subsidy_split=split)


def request(selection, preview, key=None):
    return StaffPayoutApplyRequest(selection, ExpectedVersion(preview.staff_payables_version), ExpectedVersion(preview.bank_facts_version),
        preview.fingerprint, IdempotencyKey(key or uuid4().hex), ActorContext('synthetic'), '確認方案一並核銷', CorrelationId('split-mysql'))


def counts(c, data):
    c.rollback()
    with c.cursor() as q:
        result = {}
        for table, clause, args in (
            ('finance_case_subsidy_plan_events','case_no=%s',(data['case'],)),
            ('staff_obligation_installments','obligation_identity=%s',(data['identity'],)),
            ('staff_payout_events','staff_id=%s',(data['staff'],)),
            ('staff_payables_apply_receipts','staff_id=%s',(data['staff'],)),
        ):
            q.execute(f'SELECT COUNT(*) n FROM {table} WHERE {clause}', args)
            result[table] = q.fetchone()['n']
    return result


@pytest.mark.parametrize('existing,prior,bank', [(False,0,'sinopac'), (True,0,'sinopac'), (False,5000,'sinopac'), (False,0,'legacy')])
def test_confirm_missing_plan_and_schedule_atomically_then_subsidy_settles_original(connection, existing, prior, bank):
    c = connection
    data = seed(c, installments=existing, customer_terms=True)
    application = build_staff_payout_application(c)
    if prior:
        old = selected(data, source(c, data, prior), split=False, mode=StaffPayoutDifferenceMode.UNDERPAYMENT)
        checked = application.preview(old, CorrelationId('prior'))
        application.apply(request(old, checked))
    selection = selected(data, source(c, data, 17935-prior, bank=bank))
    before = counts(c, data)
    checked = application.preview(selection, CorrelationId('preview'))
    assert checked.subsidy_split.subsidy_ntd == 12000
    assert checked.candidate.obligation_total.amount == 18000-prior
    assert checked.candidate.transfer_fee.amount == 65
    assert counts(c, data) == before, 'Preview must not save plan, schedule or payout'
    command = request(selection, checked)
    receipt = application.apply(command)
    assert receipt.resulting_status.value == 'partially_paid'
    assert application.apply(command) == receipt
    from dataclasses import replace
    with pytest.raises(StaffPayoutReconciliationError) as changed:
        application.apply(replace(command, selection=replace(selection, confirm_subsidy_split=False)))
    assert changed.value.error.code == 'idempotency_conflict'
    after = counts(c, data)
    assert after['finance_case_subsidy_plan_events'] == 1
    assert after['staff_obligation_installments'] == 2
    assert after['staff_payout_events'] == (2 if prior else 1)
    query = application.query(data['staff'])['obligations'][0]
    assert (int(query['net_paid_ntd']), int(query['balance_ntd']), query['payout_status']) == (18000,12000,'partially_paid')
    assert {p['funding_kind']:p['remaining_ntd'] for p in query['funding_portions']} == {'client':0,'subsidy':12000}
    assert {p['funding_kind']:p['due_date'] for p in query['funding_portions']} == {'client':'2026-10-15','subsidy':'2026-11-15'}
    assert MySqlAccountingWorkspaceState(c).subsidy_plan(data['case']).selected_scheme == 'split'
    with c.cursor() as q:
        q.execute('SELECT amount_due_ntd,due_date FROM staff_obligations WHERE obligation_identity=%s',(data['identity'],))
        assert q.fetchone() == {'amount_due_ntd':30000,'due_date':date(2026,10,15)}
    tail = selected(data, source(c,data,11970,'taishin'), split=False)
    tail_preview = application.preview(tail, CorrelationId('subsidy'))
    assert tail_preview.candidate.transfer_fee.amount == 30
    assert application.apply(request(tail,tail_preview)).resulting_status.value == 'completed'
    final = application.query(data['staff'])['obligations'][0]
    assert int(final['balance_ntd']) == 0 and all(p['remaining_ntd']==0 for p in final['funding_portions'])
    item = query_case_staff_accounting(c,data['case'])[0][0]
    assert item.remaining_ntd == 0 and item.settled


def test_failure_after_plan_and_schedule_rolls_back_everything(connection, monkeypatch):
    c = connection; data = seed(c)
    application = build_staff_payout_application(c)
    selection = selected(data, source(c,data))
    checked = application.preview(selection,CorrelationId('rollback'))
    before = counts(c,data)
    monkeypatch.setattr(application.repository, 'append_events', lambda *_: (_ for _ in ()).throw(RuntimeError('synthetic failure')))
    with pytest.raises(StaffPayoutReconciliationError):
        application.apply(request(selection,checked))
    assert counts(c,data)==before


@pytest.mark.parametrize('subsidy_amount',[12000,22000])
def test_payable_export_uses_bank_funding_balance_when_subsidy_was_paid_first(connection,subsidy_amount):
    from infrastructure.mysql.accounts_payable_export_sources import MySqlStaffPayableExportSource
    c=connection;data=seed(c,installments=True,scheme='split',subsidy=subsidy_amount,customer_terms=True)
    application=build_staff_payout_application(c)
    subsidy=selected(data,source(c,data,subsidy_amount-30,'taishin'),split=False)
    checked=application.preview(subsidy,CorrelationId('subsidy-first-export'))
    application.apply(request(subsidy,checked))
    export=MySqlStaffPayableExportSource(c)
    client_rows=[r for r in export.load(date(2026,10,15)) if r.obligation_identity==data['identity']]
    subsidy_rows=[r for r in export.load(date(2026,11,15)) if r.obligation_identity==data['identity']]
    assert len(client_rows)==1 and client_rows[0].amount.amount==30000-subsidy_amount
    assert client_rows[0].status.value=='payable'
    assert len(subsidy_rows)==1 and subsidy_rows[0].amount.amount==subsidy_amount
    assert subsidy_rows[0].status.value=='completed'
    audit=export.load_case(data['case'],date(2026,10,15))
    assert {r.funding_kind:r.balance.amount for r in audit if r.obligation_identity==data['identity']} == {'client':30000-subsidy_amount,'subsidy':0}


@pytest.mark.parametrize('kind', ['other_plan','missing_subsidy','subsidy_changed','plan_changed','wrong_bank','customer_amount_conflict','refund_conflict'])
def test_unsafe_or_stale_split_cannot_partially_save(connection,kind):
    c=connection
    data=seed(c,scheme='advance' if kind=='other_plan' else None,subsidy=None if kind=='missing_subsidy' else 12000)
    if kind=='customer_amount_conflict':
        with c.cursor() as q:
            for stage in ('deposit','first','second'):
                identity=uuid4().hex
                q.execute("INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason) VALUES(%s,%s,%s,'receivable_from_client','established',0,10000,'2026-10-15',%s,0,%s,'synthetic','conflict fixture')",(identity,data['case'],stage,identity,identity))
                event=q.lastrowid
                q.execute("INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,status,current_event_id,projection_version) VALUES(%s,%s,%s,'receivable_from_client',10000,'2026-10-15','open',%s,0)",(identity,data['case'],stage,event))
                q.execute(
                    "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
                    "reconciliation_reference,idempotency_key,actor,reason) "
                    "VALUES(%s,'receipt',10000,'2026-10-01',%s,%s,'synthetic','overpaid fixture')",
                    (data['case'], identity, uuid4().hex),
                )
                ledger_id=q.lastrowid
                q.execute(
                    "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,"
                    "amount_ntd,allocation_ordinal) VALUES(%s,%s,10000,1)",
                    (ledger_id, identity),
                )
        c.commit()
    if kind=='refund_conflict':
        with c.cursor() as q:
            identity=uuid4().hex
            q.execute("INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason) VALUES(%s,%s,'subsidy_return','payable_to_client','established',0,12000,'2026-11-15',%s,0,%s,'synthetic','refund fixture')",(identity,data['case'],identity,identity))
            event=q.lastrowid
            q.execute("INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,due_date,status,current_event_id,projection_version) VALUES(%s,%s,'subsidy_return','payable_to_client',12000,'2026-11-15','open',%s,0)",(identity,data['case'],event))
        c.commit()
    row=source(c,data,bank='taishin' if kind=='wrong_bank' else 'sinopac')
    application=build_staff_payout_application(c); selection=selected(data,row)
    before=counts(c,data)
    if kind in {'other_plan','missing_subsidy','wrong_bank','customer_amount_conflict','refund_conflict'}:
        with pytest.raises(StaffPayoutReconciliationError) as failure:
            application.preview(selection, CorrelationId('blocked'))
        if kind == 'customer_amount_conflict':
            assert failure.value.error.code == 'staff_subsidy_split_amount_conflict'
            assert failure.value.error.domain_blockers == ('staff_subsidy_split_customer_self_pay_exceeded',)
            assert '客戶實收超過' in failure.value.error.message
    else:
        checked=application.preview(selection,CorrelationId('stale'))
        if kind=='subsidy_changed':
            with c.cursor() as q:q.execute('UPDATE government_subsidy_amount_controls SET effective_ntd=13000 WHERE case_no=%s',(data['case'],))
        else:
            MySqlAccountingWorkspaceState(c).append_subsidy_plan(data['case'],1,'split','synthetic',uuid4().hex)
            before['finance_case_subsidy_plan_events']=1
        c.commit()
        with pytest.raises(StaffPayoutReconciliationError) as failure: application.apply(request(selection,checked))
        assert failure.value.error.category.value=='conflict'
    assert counts(c,data)==before

def _seed_full_customer_receipt(connection, case_no, total=30000):
    """Record three settled receivables and exact same-case receipt allocations."""
    reference = f'{case_no}:full-customer'
    amount = total // 3
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
            "reconciliation_reference,idempotency_key,actor,reason) "
            "VALUES(%s,'receipt',%s,'2026-09-11',%s,%s,'synthetic','fixture')",
            (case_no, total, reference, reference),
        )
        entry_id = cursor.lastrowid
        for ordinal, stage in enumerate(('deposit', 'first', 'second'), 1):
            term = f'{case_no}:{stage}'
            cursor.execute(
                "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,"
                "event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,"
                "expected_account_version,idempotency_key,actor,reason) "
                "VALUES(%s,%s,%s,'receivable_from_client','established',0,%s,'2026-10-15',%s,0,%s,'synthetic','fixture')",
                (term, case_no, stage, amount, term, term),
            )
            cursor.execute(
                "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,"
                "amount_due_ntd,due_date,status,current_event_id,projection_version) "
                "VALUES(%s,%s,%s,'receivable_from_client',0,'2026-10-15','settled',%s,0)",
                (term, case_no, stage, cursor.lastrowid),
            )
            cursor.execute(
                "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,"
                "amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,%s)",
                (entry_id, term, amount, ordinal),
            )
    connection.commit()


def _scheme_selection(data, row, scheme):
    return StaffPayoutSelection(
        StaffPayoutEventType.PAYOUT, (row,), (data['identity'],),
        confirm_subsidy_scheme=scheme,
    )


def _refunds(connection, case_no):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT amount_due_ntd,due_date,status FROM client_obligations "
            "WHERE case_no=%s AND obligation_type='subsidy_return'", (case_no,),
        )
        return tuple(cursor.fetchall())


@pytest.mark.parametrize('scheme,fee,already_confirmed,bank', [
    ('advance', 30, False, 'sinopac'), ('direct', 15, False, 'sinopac'), ('direct', 0, True, 'sinopac'),
    ('advance', 15, False, 'legacy'), ('direct', 15, False, 'legacy'),
])
def test_confirm_full_sinopac_payout_scheme_atomically(connection, scheme, fee, already_confirmed, bank):
    service_days = 24 if bank == 'legacy' else 10
    total = service_days * 10 * 300
    data = seed(connection, scheme=scheme if already_confirmed else None, service_days=service_days)
    _seed_full_customer_receipt(connection, data['case'], total)
    row = source(connection, data, total - fee, bank=bank)
    application = build_staff_payout_application(connection)
    selection = _scheme_selection(data, row, scheme)
    before = counts(connection, data)
    preview = application.preview(selection, CorrelationId('full-sinopac-preview'))
    summary = preview.subsidy_confirmation
    assert summary is not None
    assert (summary.scheme, summary.subsidy_ntd, summary.already_confirmed) == (scheme, 12000, already_confirmed)
    if scheme == 'advance':
        assert summary.refund_plan is not None
        assert (summary.refund_plan.amount.amount, summary.refund_plan.due_date) == (12000, date(2026, 11, 15))
    else:
        assert summary.refund_plan is None
    assert preview.candidate.obligation_total.amount == total
    assert preview.candidate.transfer_fee.amount == fee
    assert counts(connection, data) == before
    assert _refunds(connection, data['case']) == ()

    command = request(selection, preview)
    settled = application.apply(command)
    assert settled.resulting_status.value == 'completed'
    assert application.apply(command) == settled
    obligation, = application.query(data['staff'])['obligations']
    assert (int(obligation['net_paid_ntd']), int(obligation['balance_ntd'])) == (total, 0)
    _, transactions = query_case_staff_accounting(connection, data['case'])
    payout, = [item for item in transactions if item.kind == 'payout']
    assert payout.transfer_fee_ntd == fee

    after = counts(connection, data)
    assert after['finance_case_subsidy_plan_events'] == 1
    assert after['staff_obligation_installments'] == 0
    assert after['staff_payout_events'] == 1
    assert after['staff_payables_apply_receipts'] == 1
    assert MySqlAccountingWorkspaceState(connection).subsidy_plan(data['case']).selected_scheme == scheme
    expected = ({'amount_due_ntd': 12000, 'due_date': date(2026, 11, 15), 'status': 'open'},)
    assert _refunds(connection, data['case']) == (expected if scheme == 'advance' else ())


@pytest.mark.parametrize('scheme,scenario', [
    ('advance', 'existing_split'), ('direct', 'existing_split'), ('direct', 'fee_above_limit'),
])
def test_reject_full_sinopac_payout_scheme_without_writes(connection, scheme, scenario):
    data = seed(connection, scheme='split' if scenario == 'existing_split' else None)
    _seed_full_customer_receipt(connection, data['case'])
    row = source(connection, data, 29899 if scenario == 'fee_above_limit' else 29985)
    application = build_staff_payout_application(connection)
    before = counts(connection, data)
    with pytest.raises(StaffPayoutReconciliationError) as failure:
        application.preview(_scheme_selection(data, row, scheme), CorrelationId('full-sinopac-blocked'))
    assert failure.value.error.code == (
        'staff_payout_subsidy_scheme_conflict' if scenario == 'existing_split' else 'staff_payout_amount_mismatch'
    )
    assert counts(connection, data) == before
    assert _refunds(connection, data['case']) == ()


@pytest.mark.parametrize('scheme,bank,direction', [
    ('advance', 'taishin', 'outgoing'), ('direct', 'legacy', 'incoming'),
])
def test_full_sinopac_payout_scheme_still_rejects_non_sinopac_outgoing(
    connection, scheme, bank, direction,
):
    data = seed(connection)
    _seed_full_customer_receipt(connection, data['case'])
    row = source(connection, data, 29985, bank=bank, direction=direction)
    application = build_staff_payout_application(connection)
    before = counts(connection, data)
    with pytest.raises(StaffPayoutReconciliationError) as failure:
        application.preview(_scheme_selection(data, row, scheme), CorrelationId('wrong-bank-or-direction'))
    assert failure.value.error.code == 'staff_payout_subsidy_scheme_bank_source_unconfirmed'
    assert counts(connection, data) == before
    assert _refunds(connection, data['case']) == ()


def test_full_sinopac_payout_scheme_rolls_back_after_writes(connection, monkeypatch):
    data = seed(connection)
    _seed_full_customer_receipt(connection, data['case'])
    row = source(connection, data, 29970)
    application = build_staff_payout_application(connection)
    selection = _scheme_selection(data, row, 'advance')
    preview = application.preview(selection, CorrelationId('full-sinopac-rollback'))
    before = counts(connection, data)
    reached = False

    def fail_receipt(*_):
        nonlocal reached
        reached = True
        assert MySqlAccountingWorkspaceState(connection).subsidy_plan(data['case']).selected_scheme == 'advance'
        assert _refunds(connection, data['case'])
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) n FROM staff_payout_events WHERE staff_id=%s', (data['staff'],))
            assert cursor.fetchone()['n'] == 1
        raise RuntimeError('synthetic failure after all accounting writes')

    monkeypatch.setattr(application.repository, 'save_receipt', fail_receipt)
    with pytest.raises(StaffPayoutReconciliationError):
        application.apply(request(selection, preview))
    assert reached
    assert counts(connection, data) == before
    assert _refunds(connection, data['case']) == ()


@pytest.mark.parametrize('scheme', ['advance', 'direct'])
def test_full_sinopac_scheme_round_trips_durable_job_and_rejects_split(scheme):
    from pydantic import ValidationError
    from api.dependencies.durable_job_handlers import _staff_payout_request
    from api.routes.staff_payout import _payout_selection, _staff_payout_payload
    from api.schemas.staff_payout import PayoutPreviewBody
    from shared_kernel.fingerprints import PreviewFingerprint

    fields = dict(finance_import_row_ids=[1], obligation_identities=['obligation:1'], confirm_subsidy_scheme=scheme)
    selection = _payout_selection(PayoutPreviewBody.model_validate(fields))
    command = StaffPayoutApplyRequest(
        selection, ExpectedVersion(0), ExpectedVersion(0), PreviewFingerprint('a' * 64),
        IdempotencyKey('full-sinopac-contract'), ActorContext('synthetic'), '', CorrelationId('full-sinopac-contract'),
    )
    assert _staff_payout_request(_staff_payout_payload(command)) == command
    with pytest.raises((ValidationError, ValueError)):
        _payout_selection(PayoutPreviewBody.model_validate({**fields, 'confirm_subsidy_split': True}))


def _taishin_group_selection(row_id, *cases, confirm_combined=True):
    return StaffPayoutSelection(
        StaffPayoutEventType.PAYOUT, (row_id,), tuple(sorted(case['identity'] for case in cases)),
        confirm_taishin_combined=confirm_combined and len(cases) > 1,
    )


def test_taishin_staff_payout_cross_month_keeps_case_and_funding_limits(connection):
    case = seed(connection, installments=True, scheme='split', customer_terms=True, service_month=6)
    row_id = source(connection, case, 12000, 'taishin', occurred_on=date(2026, 9, 5))
    selection = _taishin_group_selection(row_id, case)
    application = build_staff_payout_application(connection)

    preview = application.preview(selection, CorrelationId('cross-month-taishin'))
    assert isinstance(preview.candidate, StaffPayoutCandidate)
    assert preview.candidate.obligation_total.amount == 12000
    application.apply(request(selection, preview))
    payables, _ = query_case_staff_accounting(connection, case['case'])
    payable, = payables
    assert {p.funding_kind: (p.remaining_ntd, p.due_date) for p in payable.funding_portions} == {
        'client': (18000, date(2026, 7, 15)), 'subsidy': (0, date(2026, 8, 15)),
    }


def test_taishin_one_outgoing_payout_settles_two_cases_with_15_ntd_fee(connection):
    first = seed(connection, installments=True, scheme='split', customer_terms=True, service_month=6)
    second = seed(connection, staff_source=first, customer_terms=True, service_month=7)
    row_id = source(connection, first, 23985, 'taishin', occurred_on=date(2026, 9, 5))
    application = build_staff_payout_application(connection)
    selection = _taishin_group_selection(row_id, first, second)
    before = counts(connection, second)

    without_confirmation = _taishin_group_selection(row_id, first, second, confirm_combined=False)
    with pytest.raises(StaffPayoutReconciliationError) as error:
        application.preview(without_confirmation, CorrelationId('combined-without-confirmation'))
    assert error.value.error.code == 'staff_installment_funding_unconfirmed'
    assert counts(connection, second) == before

    preview = application.preview(selection, CorrelationId('combined-taishin'))
    assert isinstance(preview.candidate, StaffPayoutCandidate)
    assert {line.obligation_identity: line.amount.amount for line in preview.candidate.allocations} == {
        first['identity']: 12000, second['identity']: 12000,
    }
    assert preview.candidate.transfer_fee.amount == 15
    assert len(preview.subsidy_splits) == 1
    assert preview.subsidy_splits[0].case_no == second['case']
    assert counts(connection, second) == before

    command = request(selection, preview)
    receipt = application.apply(command)
    assert receipt.obligation_link_count == 2
    assert application.apply(command) == receipt
    for case in (first, second):
        assert MySqlAccountingWorkspaceState(connection).subsidy_plan(case['case']).selected_scheme == 'split'
        assert counts(connection, case)['finance_case_subsidy_plan_events'] == 1
        payables, _ = query_case_staff_accounting(connection, case['case'])
        payable, = payables
        assert payable.identity == case['identity'] and payable.remaining_ntd == 18000
        assert {p.funding_kind: p.remaining_ntd for p in payable.funding_portions} == {
            'client': 18000, 'subsidy': 0,
        }
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT e.amount_ntd, SUM(l.allocated_amount_ntd) AS allocated '
            'FROM staff_payout_events e JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id '
            'WHERE e.finance_import_row_id=%s GROUP BY e.id, e.amount_ntd', (int(row_id),),
        )
        event, = cursor.fetchall()
        assert (int(event['amount_ntd']), int(event['allocated'])) == (23985, 24000)


@pytest.mark.parametrize('blocked', ['advance', 'direct', 'different_staff', 'fee_over_cap', 'full_customer_paid'])
def test_taishin_combined_selection_rejects_one_invalid_target_without_writes(connection, blocked):
    first = seed(connection, installments=True, scheme='split', customer_terms=True)
    if blocked == 'full_customer_paid':
        second = seed(connection, staff_source=first)
        _seed_full_customer_receipt(connection, second['case'])
        assert _refunds(connection, second['case']) == ()
    else:
        second = seed(
            connection, installments=True, customer_terms=True,
            scheme=blocked if blocked in ('advance', 'direct') else 'split',
            staff_source=None if blocked == 'different_staff' else first,
        )
    row_id = source(connection, first, 23899 if blocked == 'fee_over_cap' else 23985, 'taishin')
    application = build_staff_payout_application(connection)
    selection = _taishin_group_selection(row_id, first, second)
    before = [counts(connection, case) for case in (first, second)]

    with pytest.raises(StaffPayoutReconciliationError) as error:
        application.preview(selection, CorrelationId('blocked-combined-taishin'))
    expected = {
        'advance': 'staff_subsidy_split_plan_conflict',
        'direct': 'staff_subsidy_split_plan_conflict',
        'different_staff': 'cross_staff_allocation_forbidden',
        'fee_over_cap': 'staff_payout_amount_mismatch',
        'full_customer_paid': '客戶期款或實收款金額與分別入款安排不符，請由原帳務流程核對。',
    }
    assert error.value.error.code == expected[blocked]
    assert [counts(connection, case) for case in (first, second)] == before


def test_taishin_combined_apply_rolls_back_splits_plans_events_and_links(connection, monkeypatch):
    first = seed(connection, customer_terms=True)
    second = seed(connection, staff_source=first, customer_terms=True)
    row_id = source(connection, first, 24000, 'taishin')
    application = build_staff_payout_application(connection)
    selection = _taishin_group_selection(row_id, first, second)
    before = [counts(connection, case) for case in (first, second)]
    preview = application.preview(selection, CorrelationId('rollback-combined-taishin'))
    assert {split.case_no for split in preview.subsidy_splits} == {first['case'], second['case']}

    def reject_receipt(*_args):
        raise RuntimeError('synthetic receipt failure after all case and payout writes')

    monkeypatch.setattr(application.repository, 'save_receipt', reject_receipt)
    with pytest.raises(StaffPayoutReconciliationError):
        application.apply(request(selection, preview))
    assert [counts(connection, case) for case in (first, second)] == before
    with connection.cursor() as cursor:
        cursor.execute('SELECT reconciliation_status FROM finance_import_rows WHERE id=%s', (int(row_id),))
        assert cursor.fetchone() == {'reconciliation_status': 'pending'}


def test_many_to_one_with_fee_and_full_bank_return_on_disposable_mysql(connection):
    from infrastructure.mysql.staff_payout_repository import build_return_reopen_identity

    data = seed(connection, subsidy=None)
    rows = tuple(sorted(source(connection, data, cash) for cash in (15000, 14970)))
    application = build_staff_payout_application(connection)
    selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, rows, (data["identity"],))
    preview = application.preview(selection, CorrelationId("fin-h09-preview"))
    before = counts(connection, data)
    command = request(selection, preview)
    receipt = application.apply(command)
    assert receipt.resulting_status.value == "completed"
    assert application.apply(command) == receipt
    assert counts(connection, data)["staff_payout_events"] == before["staff_payout_events"] + 2

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT e.id,e.finance_import_row_id,e.amount_ntd,l.allocated_amount_ntd "
            "FROM staff_payout_events e LEFT JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
            "WHERE e.staff_id=%s AND e.event_type='payout' ORDER BY e.finance_import_row_id",
            (data["staff"],),
        )
        posted = cursor.fetchall()
    assert {str(row["finance_import_row_id"]) for row in posted} == set(rows)
    assert sum(row["amount_ntd"] for row in posted) == 29970
    assert all(row["allocated_amount_ntd"] is not None for row in posted)
    assert sum(row["allocated_amount_ntd"] for row in posted) == 30000
    assert all(row["allocated_amount_ntd"] >= row["amount_ntd"] > 0 for row in posted)
    original = next(row for row in posted if row["allocated_amount_ntd"] > row["amount_ntd"])

    def returned_row(amount):
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,currency,"
                "resolved_counterparty_account,bank_references,warnings,raw_payload,classification_type,reconciliation_status) "
                "VALUES(%s,'sinopac','2026-10-16','incoming',%s,0,'TWD',%s,'{}','[]','{}','staff_payout_return','pending')",
                (uuid4().hex * 2, amount, data["account"]),
            )
            row_id = cursor.lastrowid
        connection.commit()
        return StaffPayoutSelection(
            StaffPayoutEventType.RETURN, (), (data["identity"],),
            reopen_fact_identity=build_return_reopen_identity(row_id, original["id"]),
        )

    bad = returned_row(original["allocated_amount_ntd"])
    with pytest.raises(StaffPayoutReconciliationError) as mismatch:
        application.preview(bad, CorrelationId("fin-h10-mismatch"))
    assert mismatch.value.error.code == "staff_payout_reversal_invalid"
    assert counts(connection, data)["staff_payout_events"] == before["staff_payout_events"] + 2

    good = returned_row(original["amount_ntd"])
    reopening = application.preview(good, CorrelationId("fin-h10-return"))
    assert reopening.candidate.event.amount.amount == original["amount_ntd"]
    assert reopening.candidate.obligation_links[0].allocated_amount.amount == original["allocated_amount_ntd"]
    return_command = request(good, reopening)
    returned = application.apply(return_command)
    assert returned.resulting_status.value == "partially_paid"
    assert application.apply(return_command) == returned
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT net_paid_ntd FROM staff_payable_projections WHERE obligation_identity=%s",
            (data["identity"],),
        )
        assert cursor.fetchone()["net_paid_ntd"] == 30000 - original["allocated_amount_ntd"]


def test_owner_order_due_evidence_consistent_snapshot_on_disposable_mysql(connection):
    """Run the unmodified production root, recovery, installment and ledger SQL."""
    from infrastructure.mysql.staff_case_due_evidence_repository import read_staff_case_due_evidence

    overdue = seed(connection, installments=True)
    recovery = seed(connection, installments=True)
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO staff_overpayment_recoveries "
            "(recovery_identity,staff_id,original_amount_ntd,remaining_amount_ntd,"
            "source_bank_fact_identities,source_payout_event_ids,source_obligation_identities,actor,reason) "
            "VALUES (%s,%s,1,1,JSON_ARRAY(),JSON_ARRAY(),JSON_ARRAY(%s),'synthetic','due evidence recovery')",
            ("synthetic-due-recovery:" + uuid4().hex, recovery["staff"], recovery["identity"]),
        )
        cursor.execute("SELECT DATABASE() AS db")
        db = cursor.fetchone()["db"]
    assert db.startswith("lu_test_staff_subsidy_")
    connection.commit()

    today = date(2026, 10, 16)
    cases = (overdue["case"], recovery["case"])
    read_connection = pymysql.connect(
        host=os.environ["DB_HOST"], port=int(os.environ.get("DB_PORT", "3306")),
        user=os.environ["DB_USER"], password=os.environ.get("DB_PASSWORD", ""),
        database=db, charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor, autocommit=False,
    )
    statements = []

    class ObservedCursor:
        def __enter__(self):
            self.base = read_connection.cursor()
            return self

        def __exit__(self, *_):
            self.base.close()

        def execute(self, sql, parameters):
            statements.append(sql)
            self.base.execute(sql, parameters)
            # Interleave a real writer between root evidence and installment reads.
            if len(statements) == 1:
                with connection.cursor() as writer:
                    writer.execute(
                        "UPDATE staff_obligation_installments SET due_date=%s "
                        "WHERE obligation_identity=%s AND funding_kind='client'",
                        (today, overdue["identity"]),
                    )
                    assert writer.rowcount == 1
                connection.commit()

        def fetchall(self):
            return self.base.fetchall()

    class ObservedConnection:
        def cursor(self):
            return ObservedCursor()

    try:
        with read_connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        assert read_staff_case_due_evidence(ObservedConnection(), cases, today=today) == {
            overdue["case"]: "overdue",
            recovery["case"]: "review",
        }
        assert len(statements) == 3
        read_connection.rollback()
        # A fresh read sees the committed reschedule to today, which is not late.
        assert read_staff_case_due_evidence(read_connection, cases, today=today) == {
            overdue["case"]: "not_due",
            recovery["case"]: "review",
        }
    finally:
        read_connection.rollback()
        read_connection.close()
