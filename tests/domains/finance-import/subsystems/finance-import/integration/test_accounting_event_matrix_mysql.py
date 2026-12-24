"""Real MySQL event matrix: accounting follows service and bank owner events.

Initial execution, recipient master data and already classified bank return
sources are synthetic source fixtures.
All subsequent schedule changes, receipts, refunds, returns, period receipts and
reconciliation use public APIs. No provider worker or product lifespan runs.
"""
import os
import pytest
from argparse import Namespace
DATABASE = os.getenv('LABOR_UNION_TEST_MYSQL_DATABASE')
pytestmark = pytest.mark.skipif(not DATABASE, reason='requires disposable localhost MySQL')
from datetime import date, timedelta
from io import BytesIO
import json, runpy
from uuid import uuid4
import pandas as pd
from fastapi.testclient import TestClient
from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql import mysql_adapter
h = runpy.run_path('tests/domains/scheduling/subsystems/scheduling/integration/test_complex_service_accounting_mysql.py')
http = None
rows = h['rows']
checked = h['checked']

def write(sql, args=()):
    c = mysql_adapter.get_connection()
    try:
        with c.cursor() as q:
            q.execute(sql, args)
            identity = q.lastrowid
        c.commit()
        return identity
    finally:
        c.close()

def snapshot(case):
    result = {}
    for key, sql in {'order': 'SELECT status,lifecycle_version,staff_payment_due_date,actual_start_date,actual_end_date FROM orders WHERE case_no=%s', 'client': 'SELECT obligation_identity,obligation_type,direction,amount_due_ntd,status,due_date FROM client_obligations WHERE case_no=%s ORDER BY obligation_identity', 'ledger': 'SELECT id,entry_type,amount_ntd FROM client_ledger_entries WHERE case_no=%s ORDER BY id', 'payroll': 'SELECT obligation_identity,staff_id,obligation_kind,direction,amount_due_ntd,status,due_date FROM staff_obligations WHERE case_no=%s ORDER BY obligation_identity', 'recovery': 'SELECT recovery_identity,staff_id,remaining_amount_ntd,status FROM staff_overpayment_recoveries WHERE staff_id IN (SELECT staff_id FROM case_staff_assignments WHERE case_no=%s) ORDER BY recovery_identity', 'schedule': 'SELECT staff_id,work_date,is_double_pay FROM staff_schedule WHERE case_no=%s AND effective_marker=1 AND is_work_day=1 ORDER BY work_date,staff_id'}.items():
        result[key] = rows(sql, (case,))
    result['government_accounts'] = rows('SELECT a.* FROM government_subsidy_batch_accounts a WHERE a.batch_id IN (SELECT batch_id FROM subsidy_claim_batch_items WHERE case_no=%s) ORDER BY a.batch_id', (case,))
    result['government_transactions'] = rows('SELECT id,claim_batch_id,finance_import_row_id,transaction_type,amount FROM government_subsidy_transactions WHERE claim_batch_id IN (SELECT batch_id FROM subsidy_claim_batch_items WHERE case_no=%s) ORDER BY id', (case,))
    result['government_allocations'] = rows('SELECT a.id,a.transaction_id,a.allocation_type,a.allocated_amount FROM government_subsidy_allocations a JOIN subsidy_claim_batch_items i ON i.id=a.claim_item_id WHERE i.case_no=%s ORDER BY a.id', (case,))
    return result

def next_case(prefix: str = '115'):
    return f"{prefix}{rows('SELECT COUNT(*) AS n FROM orders')[0]['n'] + 1:06d}"

def _register_historical_case_virtual_account(case: str) -> None:
    from hashlib import sha256

    from subsystems.client_finance.virtual_account_resolution import (
        build_client_virtual_account,
        uses_imported_case_virtual_account,
    )

    if not uses_imported_case_virtual_account(case):
        return
    virtual = build_client_virtual_account(case)
    assert virtual is not None
    write(
        "INSERT INTO client_legacy_virtual_accounts "
        "(case_no,virtual_account,source_content_digest,source_row,created_by) "
        "VALUES (%s,%s,%s,2,'event-matrix-fixture')",
        (case, virtual, sha256(f"event-matrix:{case}".encode()).hexdigest()),
    )
    assert rows(
        "SELECT virtual_account FROM client_legacy_virtual_accounts WHERE case_no=%s", (case,)
    ) == [{"virtual_account": virtual}]


def new_case(*, service=False, identity='一般市民', days=30, hours=8, floor=0, survey=None, pricing_policy_id=None, case_no: str | None = None, start_on: date = date(2026, 10, 1)):
    case = case_no or next_case()
    if service and identity == '一般市民' and (days == 30) and (hours == 8) and (floor == 0) and (survey is None) and start_on == date(2026, 10, 1):
        staff = h['seed_case'](http, case)
        _register_historical_case_virtual_account(case)
        return (case, staff)
    client = write("INSERT INTO clients(case_no,name,identity_status,service_type,created_at) VALUES (%s,'Synthetic event acceptance',%s,'連續服務','2026-09-01')", (case, identity))
    write("INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,service_days,service_hours_per_day,floor_fee,service_start_time,service_end_time,service_end_day_offset) VALUES (%s,%s,'待補件',0,%s,%s,%s,%s,'08:00:00','17:00:00',0)", (case, client, start_on, days, hours, floor))
    _register_historical_case_virtual_account(case)
    if survey is not None:
        write('INSERT INTO beclass_records(query_no,bound_case_no,client_id,survey_details) VALUES (%s,%s,%s,%s)', (case, case, client, json.dumps(survey, ensure_ascii=False)))
    if pricing_policy_id is not None:
        write('UPDATE orders SET pricing_policy_id=%s WHERE case_no=%s', (pricing_policy_id, case))
    url = f'/api/v1/orders/{case}/intake-completion'
    before = snapshot(case)
    plan = checked(http.post(url + '/preview', json={}))
    assert snapshot(case) == before
    checked(http.post(url + '/apply', json={'expected_lifecycle_version': plan['lifecycle_version'], 'preview_fingerprint': plan['preview_fingerprint'], 'reason': ''}, headers={'Idempotency-Key': case + ':intake'}))
    return (case, [])

def bank(case, amount, sequence, account=None):
    due_date = None
    if account is None:
        stages = rows(
            "SELECT due_date FROM client_obligations WHERE case_no=%s AND direction='receivable_from_client' "
            "AND status='open' AND amount_due_ntd=%s AND obligation_type IN ('deposit','first','second') "
            "ORDER BY FIELD(obligation_type,'deposit','first','second')",
            (case, amount),
        )
        assert stages and stages[0]['due_date'] is not None
        due_date = stages[0]['due_date']
    return h['bank'](http, case, amount, sequence, account=account, transaction_date=due_date)


def classified_return(case, amount, transaction_date, classification, *, account=None):
    reference = {'case_no': case} if classification == 'client_refund_return' else {}
    return write(
        "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,currency,"
        "counterparty_account,resolved_counterparty_account,bank_references,warnings,raw_payload,classification_type) "
        "VALUES(%s,'sinopac',%s,'incoming',%s,0,'TWD',%s,%s,%s,'[]','{}',%s)",
        (uuid4().hex + uuid4().hex, transaction_date, amount, account, account, json.dumps(reference), classification),
    )

def stage(case, amount, sequence, *, account=None, incoming=False, government=False, refund_account=None,
          sinopac_staff_payout=False):
    day = f'2026/11/{sequence:02d}'
    if refund_account:
        refund_due = rows("SELECT due_date FROM client_obligations WHERE case_no=%s AND obligation_type='refund' "
                          "AND status='open'", (case,))
        assert len(refund_due) == 1 and refund_due[0]['due_date'] is not None
        day = refund_due[0]['due_date'].strftime('%Y/%m/%d')
    if government:
        headers = ['序號', '交易日期', '交易時間', '帳務日期', '摘要', '支出金額', '存入金額', '帳戶餘額', '備註']
        row = [f'{int(case[3:]) * 100 + sequence}', day, '09:08:07', day, '轉帳', None if incoming else amount, amount if incoming else None, 300000 + int(case[3:]) * 100 + sequence, '新竹市政府']
    else:
        headers = ['帳號', '交易日', '計息日', '入帳日', '摘要', '幣別', '支出', '存入', '餘額', '銷帳編號', '交易參考編號', '', '更正註記', '存摺備註']
        virtual = f'99781699{int(case[:3]):03d}{int(case[3:]):03d}'
        reference = refund_account or account
        memo = f'HC{virtual[-6:]} 客戶退款' if refund_account else 'synthetic'
        row = ['1' * 12, day + f' 09:08:{sequence:02d}', day, day, '轉帳', 'TWD', None if incoming else amount, amount if incoming else None, 300000 + int(case[3:]) * 100 + sequence, None if reference else virtual, reference or f'{case}:{sequence}', memo, None, 'fixture']
    if sinopac_staff_payout:
        assert account and not (incoming or government or refund_account)
    if sinopac_staff_payout or refund_account or (incoming and not government):
        from domains.finance_import.statement_archive import STATEMENT_COLUMNS
        headers = list(STATEMENT_COLUMNS)
        row.insert(9, None)  # 票據號碼
    out = BytesIO()
    pd.DataFrame([headers, row]).to_excel(out, sheet_name='來源', index=False, header=False)
    ingestion = http.post('/api/v1/finance-import/workbooks/ingest', headers={'Idempotency-Key': f'{case}:stage:{sequence}'}, files={'workbook': (f'synthetic-{case}-{sequence}.xlsx', out.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')})
    batch = checked(ingestion)['batch_identity']
    preview = http.post('/api/v1/finance-import/batches/preview', json={'batch_identity': batch})
    plan = checked(preview)
    assert len(plan['rows']) == 1, plan
    row_id = int(plan['rows'][0]['row_identity'].split(':')[-1])
    if incoming and not government:
        source, = rows(
            "SELECT format_id,direction,classification_type,classification_reason,"
            "JSON_UNQUOTE(JSON_EXTRACT(bank_references,'$.\"銷帳編號\"')) AS account_code "
            "FROM finance_import_rows WHERE id=%s", (row_id,),
        )
        assert (source['format_id'], source['direction'], source['classification_type'],
                source['account_code']) == ('sinopac', 'incoming', 'client_receipt', virtual), source
        events = rows('SELECT classification_type,reason FROM finance_import_classification_events '
                      'WHERE finance_import_row_id=%s ORDER BY id', (row_id,))
        assert events and events[-1]['classification_type'] == 'client_receipt', events
    if sinopac_staff_payout:
        source, = rows("SELECT format_id,direction,debit,COALESCE(credit,0) AS credit "
                       "FROM finance_import_rows WHERE id=%s", (row_id,))
        assert (source['format_id'], source['direction'], source['debit'], source['credit']) == (
            'sinopac', 'outgoing', amount, 0,
        )
    return row_id, plan

def jobs(accepted, *, expected_status="succeeded"):
    from api.dependencies.durable_job_handlers import default_job_handlers
    from infrastructure.mysql.background_job_repository import BackgroundJobRepository
    from subsystems.jobs.durable_job_worker import DurableJobWorker
    connection = mysql_adapter.get_connection()
    try:
        handlers = {name: handler for name, handler in default_job_handlers().items() if name in {'finance_import_batch_apply', 'finance_import_correction_apply', 'government_subsidy_apply', 'staff_payout_apply', 'payroll_rebuild_apply'}}
        worker = DurableJobWorker(BackgroundJobRepository(connection), connection, handlers, 'isolated-event-matrix')
        assert worker.recover_and_run_once()
    finally:
        connection.close()
    result = checked(http.get('/api/v1/jobs/' + accepted['job_id']))
    assert result['status'] == expected_status, result
    return result

def owner_apply(url, body, *, case, key, versions):
    before = snapshot(case)
    plan = checked(http.post(url + '/preview', json=body))
    assert snapshot(case) == before
    body = {**body, **{f'expected_{owner}_version': plan[field] for owner, field in versions.items()}, 'preview_fingerprint': plan['preview_fingerprint'], 'reason': ''}
    headers = {'Idempotency-Key': key}
    response = http.post(url + '/apply', json=body, headers=headers)
    if response.status_code == 202:
        jobs(checked(response, 202))
    else:
        checked(response)
    saved = snapshot(case)
    replay = http.post(url + '/apply', json=body, headers=headers)
    assert replay.status_code == response.status_code, replay.text
    assert snapshot(case) == saved
    return (plan, response.json()['data'])

def all_receipts(case):
    for index in range(1, 6):
        open_stages = rows("SELECT obligation_type,amount_due_ntd FROM client_obligations WHERE case_no=%s AND direction='receivable_from_client' AND obligation_type IN ('deposit','first','second') AND status='open' AND amount_due_ntd>0 ORDER BY FIELD(obligation_type,'deposit','first','second')", (case,))
        if not open_stages:
            return
        bank(case, int(open_stages[0]['amount_due_ntd']), index)
    raise AssertionError('unexpected stage loop')

def complete(case):
    url = f'/api/v1/orders/{case}/service-completion'
    before = snapshot(case)
    plan = checked(http.post(url + '/preview', json={'evaluation_at': '2026-12-01T00:00:00+08:00'}))
    assert snapshot(case) == before
    body = {'evaluation_at': plan['evaluation_at'], 'expected_order_version': plan['expected_order_version'], 'preview_fingerprint': plan['fingerprint'], 'reason': ''}
    headers = {'Idempotency-Key': case + ':complete'}
    checked(http.post(url + '/apply', json=body, headers=headers))
    after = snapshot(case)
    checked(http.post(url + '/apply', json=body, headers=headers))
    assert snapshot(case) == after

def seed_service(case, days=30, *, splits=None, double_days=(), start_on: date = date(2026, 10, 1)):
    policy = rows('SELECT policy_version,policy_kind,hourly_rate_ntd,source_identity_status FROM case_payroll_rate_policy_snapshots WHERE case_no=%s', (case,))[0]
    splits = splits or (days,)
    connection = mysql_adapter.get_connection()
    staff = []
    offset = 0
    try:
        with connection.cursor() as q:
            q.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,status,effective_marker,created_by,change_reason) VALUES (%s,1,1,'effective',1,'synthetic','confirmed execution fixture')", (case,))
            generation = q.lastrowid
            q.execute('UPDATE scheduling_aggregates SET effective_generation_id=%s,generation_counter=1,aggregate_version=1 WHERE case_no=%s', (generation, case))
            for sequence, count in enumerate(splits, 1):
                q.execute("INSERT INTO staff(name,status) VALUES (%s,'active')", (f'Synthetic {case} segment {sequence}',))
                sid = q.lastrowid
                staff.append(sid)
                q.execute("INSERT INTO staff_bank_accounts(staff_id,is_primary,bank_code,account_no) VALUES (%s,1,'synthetic',%s)", (sid, h['staff_account'](sid)))
                start = start_on + timedelta(days=offset)
                end = start + timedelta(days=count - 1)
                q.execute("INSERT INTO case_staff_assignments(case_no,generation_id,candidate_key,staff_id,assignment_sequence,assigned_start_date,assigned_end_date,status) VALUES (%s,%s,%s,%s,%s,%s,%s,'active')", (case, generation, f'{case}:g1:a{sequence}', sid, sequence, start, end))
                assignment = q.lastrowid
                q.execute('INSERT INTO assignment_payroll_rate_snapshots(assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) VALUES (%s,%s,%s,%s,%s)', (assignment, policy['policy_version'], policy['policy_kind'], policy['hourly_rate_ntd'], policy['source_identity_status']))
                for i in range(count):
                    day = start + timedelta(days=i)
                    double = day.isoformat() in double_days
                    q.execute('INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,is_work_day,is_double_pay,effective_marker) VALUES (%s,%s,%s,%s,%s,1,%s,1)', (case, sid, assignment, generation, day, double))
                    q.execute("INSERT INTO scheduling_effective_occupancy(staff_id,occupancy_date,generation_id,assignment_id,occupancy_type) VALUES (%s,%s,%s,%s,'assignment_interval')", (sid, day, generation, assignment))
                    if double:
                        q.execute("INSERT INTO payroll_special_pay_events(assignment_id,service_date,event_type,source_event_identity,actor,reason,idempotency_key) VALUES (%s,%s,'double_pay',%s,'synthetic','confirmed special day',%s)", (assignment, day, f'{case}:special', f'{case}:special:{day}'))
                offset += count
            q.execute("UPDATE orders SET status='服務中',actual_start_date=%s,actual_end_date=%s WHERE case_no=%s", (start_on, start_on + timedelta(days=days - 1), case))
        connection.commit()
    finally:
        connection.close()
    return staff

def identities():
    matrix = [('一般市民', 30, 0, None, 72000), ('補助市民', 15, 0, None, 42000), ('社福', 16, 0, None, 44800), ('非市民', 30, 0, None, 76800), ('一般市民', 30, 0, {'特殊計費:胎數': '雙胞胎'}, 108000)]
    for identity, days, floor, survey, expected in matrix:
        case, _ = new_case(identity=identity, days=days, floor=floor, survey=survey)
        seed_service(case, days)
        all_receipts(case)
        complete(case)
        total = sum((int(r['amount_due_ntd']) for r in rows("SELECT amount_due_ntd FROM staff_obligations WHERE case_no=%s AND obligation_kind='service_pay' AND status<>'cancelled'", (case,))))
        assert total == expected, (case, identity, total, expected)
    case, _ = new_case(floor=1001)
    staff = seed_service(case, splits=(10, 20), double_days=('2026-10-02',))
    all_receipts(case)
    complete(case)
    amounts = rows("SELECT staff_id,amount_due_ntd FROM staff_obligations WHERE case_no=%s AND obligation_kind='service_pay' AND status<>'cancelled' ORDER BY staff_id", (case,))
    assert amounts == [{'staff_id': staff[0], 'amount_due_ntd': 24334}, {'staff_id': staff[1], 'amount_due_ntd': 48667}], amounts

def government():
    # Current whole-period owner oracle also proves real workbook bank consumption.
    current=runpy.run_path('tests/domains/government-subsidy/subsystems/government-subsidy/integration/test_period_reconciliation_mysql.py')
    current['test_real_bank_workbook_government_receipt_stays_pending_until_period_selected'](http)

def cancel(case, days, *, fee=0):
    url = f'/api/v1/orders/{case}/cancellation'
    body = {'confirmed_service_days': days}
    if fee:
        body.update(fee_ntd=fee, fee_reason='synthetic agreed cancellation fee')
    before = snapshot(case)
    plan = checked(http.post(url + '/preview', json=body))
    assert snapshot(case) == before
    body.update({f'expected_{key}_version': plan[f'{key}_version'] for key in ('order', 'scheduling', 'client_finance', 'payroll')})
    body.update(preview_fingerprint=plan['preview_fingerprint'], reason='')
    headers = {'Idempotency-Key': case + ':cancel'}
    checked(http.post(url + '/apply', json=body, headers=headers))
    after = snapshot(case)
    checked(http.post(url + '/apply', json=body, headers=headers))
    assert snapshot(case) == after
    return plan

def cancellation():
    case, _ = new_case()
    bank(case, 12000, 1)
    plan = cancel(case, [])
    assert rows('SELECT status FROM orders WHERE case_no=%s', (case,)) == [{'status': '訂單取消'}]
    assert sum(int(r['amount_due_ntd']) for r in snapshot(case)['client'] if r['obligation_type'] == 'refund') == 12000
    case, staff = new_case(service=True)
    all_receipts(case)
    days = [{'service_date': f'2026-10-{d:02d}', 'staff_id': staff[0], 'reason': 'synthetic confirmed service'} for d in range(1, 5)]
    plan = cancel(case, days)
    assert len(snapshot(case)['schedule']) == 4
    assert all(item['after_due_date'] is not None for item in plan['client_finance_impact']['actions'] if item['direction'] == 'refund_due')
    assert sum(int(r['amount_due_ntd']) for r in snapshot(case)['client'] if r['obligation_type'] == 'refund') == 62400
    assert not any(r['obligation_type'] == 'subsidy_return' for r in snapshot(case)['client'])
    assert sum(int(r['amount_ntd']) for r in snapshot(case)['ledger'] if r['entry_type'] == 'receipt') == 72000
    assert sum((int(r['amount_due_ntd']) for r in rows("SELECT amount_due_ntd FROM staff_obligations WHERE case_no=%s AND direction='payable_to_staff' AND status<>'cancelled'", (case,)))) == 9600

def terms():
    for change in ({'service_days': 25}, {'service_hours_per_day': 7.5}, {'floor_fee_ntd': 1001}, {'planned_start_date': '2026-10-03'}):
        case, _ = new_case()
        bank(case, 12000, 1)
        url = f'/api/v1/orders/{case}/terms'
        query = checked(http.get(url))
        before = snapshot(case)
        proposed = {**query['terms'], **change}
        body = {'proposed_terms': proposed}
        plan = checked(http.post(url + '/preview', json=body))
        assert snapshot(case) == before
        body.update({f'expected_{key}_version': plan[f'{key}_version'] for key in ('order', 'scheduling', 'client_finance', 'payroll')})
        body.update(preview_fingerprint=plan['preview_fingerprint'], requires_formal_apply=plan['requires_formal_apply'], reason='synthetic change')
        headers = {'Idempotency-Key': case + ':terms'}
        checked(http.post(url + '/apply', json=body, headers=headers))
        saved = snapshot(case)
        checked(http.post(url + '/apply', json=body, headers=headers))
        assert snapshot(case) == saved
        assert saved['ledger'] == before['ledger']
        expected_total = 60000 if 'service_days' in change else 67500 if 'service_hours_per_day' in change else 73001 if 'floor_fee_ntd' in change else 72000
        receivable = sum(int(r['amount_due_ntd']) for r in saved['client'] if r['direction'] == 'receivable_from_client')
        refund = sum(int(r['amount_due_ntd']) for r in saved['client'] if r['obligation_type'] == 'refund')
        assert 12000 + receivable - refund == expected_total
        if 'planned_start_date' in change:
            stages = {r['obligation_type']: str(r['due_date']) for r in saved['client']}
            assert stages['first'] == '2026-10-03' and stages['second'] == '2026-10-18'


def handover(case, staff_id, new_staff, start, key):
    assignments = checked(http.get(f'/api/v1/orders/{case}/leave-substitution/assignments'))
    source = next((a for a in assignments if a['staff_id'] == staff_id and a['assigned_end_date'] >= start))
    body = {'original_assignment_id': source['assignment_id'], 'handover_date': start, 'items': [{'original_schedule_id': d['schedule_id'], 'work_date': d['work_date'], 'resolution_type': 'substitute', 'substitute_staff_id': new_staff, 'is_double_pay': d['is_double_pay']} for d in source['official_schedules'] if d['work_date'] >= start]}
    return leave(case, body, key)

def leave(case, body, key):
    url = f'/api/v1/orders/{case}/leave-substitution'
    before = snapshot(case)
    plan = checked(http.post(url + '/preview', json=body))
    assert snapshot(case) == before
    assert plan['apply_readiness']['status'] == 'ready', plan['apply_readiness']
    body.update({f'expected_{owner}_version': plan[f'{owner}_version'] for owner in ('order', 'scheduling', 'client_finance', 'payroll')})
    body.update(preview_fingerprint=plan['preview_fingerprint'], reason='')
    checked(http.post(url + '/apply', json=body, headers={'Idempotency-Key': key}))
    saved = snapshot(case)
    checked(http.post(url + '/apply', json=body, headers={'Idempotency-Key': key}))
    assert snapshot(case) == saved
    return plan

def prepare_recovery():
    case, staff = new_case(service=True)
    all_receipts(case)
    bank(case, 36000, 6, h['staff_account'](staff[1]))
    plan = handover(case, staff[1], staff[2], '2026-10-24', case + ':handover')
    return (case, staff)

def recovery():
    case, staff = prepare_recovery()
    recovery = rows('SELECT recovery_identity,remaining_amount_ntd FROM staff_overpayment_recoveries WHERE staff_id=%s', (staff[1],))[0]
    rid = recovery['recovery_identity']
    amount = int(recovery['remaining_amount_ntd'])
    bank_id = classified_return(case, amount, date(2026, 11, 20), 'staff_payout_return',
                                account=h['staff_account'](staff[1]))
    body = {'recovery_identity': rid, 'finance_import_row_id': bank_id, 'evidence_reference': 'synthetic return confirmation'}
    versions = {'recovery': 'recovery_version', 'staff_payables': 'staff_payables_version'}
    _, matching = owner_apply('/api/v1/staff-payables/overpayment-recoveries/matching', body, case=case, key=case + ':matching', versions=versions)
    body.update(matching_identity=matching['matching_identity'], matching_version=matching['matching_version'])
    owner_apply('/api/v1/staff-payables/overpayment-recoveries/matched', body, case=case, key=case + ':recovery', versions=versions)
    assert rows('SELECT remaining_amount_ntd,status FROM staff_overpayment_recoveries WHERE recovery_identity=%s', (rid,)) == [{'remaining_amount_ntd': 0, 'status': 'recovered'}]

def differences():
    case, staff = new_case(service=True)
    all_receipts(case)
    root = rows("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s AND staff_id=%s AND status<>'cancelled'", (case, staff[0]))[0]['obligation_identity']
    for sequence, amount in ((20, 12000), (21, 24000)):
        bank_id, staged = stage(case, amount, sequence, account=h['staff_account'](staff[0]))
        review_url = '/api/v1/finance-import/batches/' + staged['batch_identity'] + '/review-rows'
        if sequence == 20:
            assert any(row['row_id'] == bank_id for row in checked(http.get(review_url))['items'])
        else:
            assert staged['counts']['ready_dispatch'] == 1, staged
        body = {'finance_import_row_ids': [bank_id], 'obligation_identities': [root]}
        url = '/api/v1/staff-payables/payout'
        if sequence == 20:
            body['mode'] = 'underpayment'
            url += '-difference'
        if sequence == 20:
            owner_apply(url, body, case=case, key=f'{case}:partial:{sequence}', versions={'staff_payables': 'staff_payables_version', 'bank_facts': 'bank_facts_version'})
        else:
            request = {'batch_identity': staged['batch_identity'], 'expected_batch_version': staged['batch_version'], 'preview_fingerprint': staged['preview_fingerprint'], 'reason': ''}
            jobs(checked(http.post('/api/v1/finance-import/batches/apply', json=request, headers={'Idempotency-Key': case + ':automatic-supplement'}), 202))
        assert all(row['row_id'] != bank_id for row in checked(http.get(review_url))['items'])
        assert rows('SELECT COUNT(*) AS n FROM staff_payables_outbox WHERE staff_id=%s', (staff[0],))[0]['n'] == (1 if sequence == 20 else 2)
        assert rows('SELECT balance_ntd FROM staff_payable_projections WHERE obligation_identity=%s', (root,)) == [{'balance_ntd': 36000 - 12000 if sequence == 20 else 0}]
    assert rows('SELECT balance_ntd FROM staff_payable_projections WHERE obligation_identity=%s', (root,)) == [{'balance_ntd': 0}]
    case, staff = new_case(service=True)
    all_receipts(case)
    root = rows("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s AND staff_id=%s AND status<>'cancelled'", (case, staff[0]))[0]['obligation_identity']
    bank_id, _ = stage(case, 40000, 20, account=h['staff_account'](staff[0]))
    owner_apply('/api/v1/staff-payables/payout-difference', {'finance_import_row_ids': [bank_id], 'obligation_identities': [root], 'mode': 'overpayment'}, case=case, key=case + ':overpaid', versions={'staff_payables': 'staff_payables_version', 'bank_facts': 'bank_facts_version'})
    assert rows('SELECT remaining_amount_ntd FROM staff_overpayment_recoveries WHERE staff_id=%s', (staff[0],)) == [{'remaining_amount_ntd': 4000}]

def reversals():
    case, _ = new_case()
    bank(case, 12000, 1)
    entry = rows("SELECT id FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt'", (case,))[0]['id']
    owner_apply(f'/api/v1/orders/{case}/client-finance/reversal', {'ledger_entry_ids': [entry], 'occurred_on': '2026-11-02'}, case=case, key=case + ':receipt-reversal', versions={'account': 'account_version'})
    assert rows("SELECT amount_due_ntd FROM client_obligations WHERE case_no=%s AND obligation_type='deposit'", (case,)) == [{'amount_due_ntd': 12000}]
    case, staff = new_case(service=True)
    all_receipts(case)
    bank(case, 36000, 6, h['staff_account'](staff[0]))
    source = rows('SELECT event.id,link.obligation_identity FROM staff_payout_events event JOIN staff_payout_obligation_links link ON link.payout_event_id=event.id JOIN staff_obligations o ON o.obligation_identity=link.obligation_identity WHERE o.case_no=%s', (case,))[0]
    owner_apply('/api/v1/staff-payables/reversal', {'source_payout_event_id': source['id'], 'occurred_on': '2026-11-07', 'obligation_identities': [source['obligation_identity']]}, case=case, key=case + ':staff-reversal', versions={'staff_payables': 'staff_payables_version', 'bank_facts': 'bank_facts_version'})

def complex_scheduling():
    case, staff = new_case(service=True)
    all_receipts(case)
    handover(case, staff[1], staff[2], '2026-10-24', case + ':first-change')
    handover(case, staff[2], staff[1], '2026-10-27', case + ':returning')
    complete(case)
    assert len(snapshot(case)['schedule']) == 30
    assert sum((int(r['amount_due_ntd']) for r in rows("SELECT amount_due_ntd FROM staff_obligations WHERE case_no=%s AND obligation_kind='service_pay' AND status<>'cancelled'", (case,)))) == 72000

def current_period_oracles():
    return runpy.run_path('tests/domains/government-subsidy/subsystems/government-subsidy/integration/test_period_reconciliation_mysql.py')

def government_extra():
    current=current_period_oracles()
    current['test_real_query_totals_are_consistent_and_quarter_covers_months_without_split_receipts'](http)
    current['test_each_month_can_advance_and_whole_period_receipt_recovers_without_second_payout'](http)

def bank_return():
    case, staff = new_case(service=True)
    all_receipts(case)
    root = rows("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s AND staff_id=%s AND status<>'cancelled'", (case, staff[0]))[0]['obligation_identity']
    for sequence, amount in ((24, 12000), (25, 24000)):
        bid, _ = stage(case, amount, sequence, account=h['staff_account'](staff[0]))
        body = {'finance_import_row_ids': [bid], 'obligation_identities': [root]}
        url = '/api/v1/staff-payables/payout'
        if sequence == 24:
            url += '-difference'
            body['mode'] = 'underpayment'
        owner_apply(url, body, case=case, key=case + f':paid:{sequence}', versions={'staff_payables': 'staff_payables_version', 'bank_facts': 'bank_facts_version'})
    source = rows('SELECT event.id FROM staff_payout_events event JOIN staff_payout_obligation_links link ON link.payout_event_id=event.id WHERE link.obligation_identity=%s AND event.amount_ntd=12000', (root,))[0]['id']
    bid = classified_return(case, 12000, date(2026, 11, 26), 'staff_payout_return',
                            account=h['staff_account'](staff[0]))
    owner_apply('/api/v1/staff-payables/return', {'return_finance_import_row_id': bid, 'source_payout_event_id': source, 'obligation_identities': [root]}, case=case, key=case + ':returned', versions={'staff_payables': 'staff_payables_version', 'bank_facts': 'bank_facts_version'})
    assert rows('SELECT balance_ntd,status FROM staff_payable_projections WHERE obligation_identity=%s', (root,)) == [{'balance_ntd': 12000, 'status': 'partially_paid'}]
    return (case, staff)

def compound():
    case, staff = new_case(service=True)
    all_receipts(case)
    bank(case, 36000, 6, h['staff_account'](staff[1]))
    handover(case, staff[1], staff[2], '2026-10-24', case + ':out')
    handover(case, staff[2], staff[1], '2026-10-27', case + ':back')
    for day, kind in [('2026-10-28', 'substitute'), ('2026-10-30', 'defer_following_assignments')]:
        assignments = checked(http.get(f'/api/v1/orders/{case}/leave-substitution/assignments'))
        source = next((a for a in assignments if a['staff_id'] == staff[1] and any((d['work_date'] == day for d in a['official_schedules']))))
        schedule = next((d for d in source['official_schedules'] if d['work_date'] == day))
        item = {'original_schedule_id': schedule['schedule_id'], 'work_date': day, 'resolution_type': kind, 'is_double_pay': False}
        if kind == 'substitute':
            item['substitute_staff_id'] = staff[2]
        else:
            item['replacement_work_date'] = '2026-11-02'
        if kind == 'substitute':
            before = snapshot(case)
            blocked = http.post(f'/api/v1/orders/{case}/leave-substitution/preview', json={'original_assignment_id': source['assignment_id'], 'items': [item]})
            assert blocked.status_code == 409 and 'assignment_limit_exceeded' in blocked.text and (snapshot(case) == before), blocked.text
            continue
        leave(case, {'original_assignment_id': source['assignment_id'], 'items': [item]}, case + ':' + kind)
    complete(case)
    assert len(snapshot(case)['schedule']) == 30
    assert max((str(r['work_date']) for r in snapshot(case)['schedule'])) == '2026-11-02'

def customer_refund():
    case, _ = new_case()
    bank(case, 12000, 1)
    cancel(case, [])
    root = rows("SELECT obligation_identity,amount_due_ntd,due_date FROM client_obligations WHERE case_no=%s AND direction='payable_to_client' AND obligation_type='refund' AND status='open'", (case,))[0]
    account = '7' * 12 + case[-4:]
    write("INSERT INTO client_refund_recipient_snapshots(refund_obligation_identity,case_no,bank_code,bank_account,source_kind) VALUES (%s,%s,'0040000',%s,'synthetic-acceptance')", (root['obligation_identity'], case, account))
    amount = int(root['amount_due_ntd'])
    target_month = root['due_date'].strftime('%Y-%m')
    client = http
    assert client is not None

    def exported_refund_amounts() -> list[int]:
        report = checked(client.get(f'/api/v1/finance-reports/accounts-payable?target_month={target_month}'))
        return [row['amount_ntd'] for row in report['rows']
                if row['payment_type'] == 'client_refund' and case in row['case_numbers']]

    assert exported_refund_amounts() == [amount]
    bid, _ = stage(case, amount, 24, refund_account=account)
    owner_apply(f'/api/v1/orders/{case}/client-finance/refund', {'finance_import_row_ids': [bid], 'obligation_identities': [root['obligation_identity']]}, case=case, key=case + ':refund', versions={'account': 'account_version'})
    entry = rows("SELECT id FROM client_ledger_entries WHERE case_no=%s AND entry_type='refund'", (case,))[0]['id']
    assert rows('SELECT status FROM client_obligations WHERE obligation_identity=%s', (root['obligation_identity'],)) == [{'status': 'settled'}]
    assert exported_refund_amounts() == [amount]
    bid = classified_return(case, amount, date(2026, 11, 25), 'client_refund_return')
    owner_apply(f'/api/v1/orders/{case}/client-finance/refund-return',
                {'finance_import_row_id': bid, 'refund_ledger_entry_id': entry},
                case=case, key=case + ':refund-return', versions={'account': 'account_version'})
    assert rows('SELECT status FROM client_obligations WHERE obligation_identity=%s', (root['obligation_identity'],)) == [{'status': 'open'}]
    assert exported_refund_amounts() == [amount]

def partial_customer_refund():
    case, _ = new_case()
    bank(case, 12000, 1)
    cancel(case, [])
    # A repeat customer has another cancelled case awaiting refund. The account
    # identifies the customer; the memo carries the required unique case reference.
    other_case, _ = new_case()
    client_id = rows('SELECT client_id FROM orders WHERE case_no=%s', (case,))[0]['client_id']
    write('UPDATE orders SET client_id=%s WHERE case_no=%s', (client_id, other_case))
    bank(other_case, 12000, 1)
    cancel(other_case, [])
    other_before = snapshot(other_case)
    root = rows("SELECT obligation_identity,amount_due_ntd FROM client_obligations WHERE case_no=%s AND direction='payable_to_client' AND obligation_type='refund' AND status='open'", (case,))[0]
    account = '7' * 12 + case[-4:]
    write("INSERT INTO client_refund_recipient_snapshots(refund_obligation_identity,case_no,bank_code,bank_account,source_kind) VALUES (%s,%s,'0040000',%s,'synthetic-acceptance')", (root['obligation_identity'], case, account))
    target_month = rows('SELECT due_date FROM client_obligations WHERE obligation_identity=%s',
                        (root['obligation_identity'],))[0]['due_date'].strftime('%Y-%m')
    partial, topup = {}, {}
    bid, bank_plan = stage(case, 4000, 26, refund_account=account)

    def readback(batch):
        before = snapshot(case)
        result = {}
        for name, url in {
            'manifest': f'/api/v1/finance-import/batches/{batch}/manifest',
            'reviews': f'/api/v1/finance-import/batches/{batch}/review-rows',
            'settlement': f'/api/v1/orders/{case}/client-finance/settlement-remediation?include_not_due=true',
            'cash': '/api/v1/finance-reports/accounts-payable/cash-requirements?page_size=100',
            'payables': f'/api/v1/finance-reports/accounts-payable?target_month={target_month}',
        }.items():
            response = http.get(url)
            checked(response)
            result[name] = response.json()
        assert snapshot(case) == before, 'review and balance queries must not mutate owner facts'
        assert result['manifest']['data']['review_count'] == len(result['reviews']['data']['items'])
        return result

    partial['before'] = readback(bank_plan['batch_identity'])
    pending = partial['before']['reviews']['data']['items']
    assert len(pending) == 1 and pending[0]['row_identity'] == f'finance-import-row:{bid}'
    assert pending[0]['classification_type'] == 'client_refund'
    assert set(pending[0]['available_actions']) & {'preview_manual_correction', 'resolve_owning_domain_target', 'review_suspected_duplicate_business_match'}
    assert partial['before']['settlement']['data']['refund_obligations'][0]['amount_due_ntd'] == 12000
    assert bank_plan['counts']['ready_dispatch'] == 0, 'partial refund requires explicit review'
    selection = {'row_identity': f'finance-import-row:{bid}', 'classification_type': 'client_refund',
                 'target_obligation_identities': [root['obligation_identity']], 'refund_ledger_entry_identity': None,
                 'allow_partial_refund_recovery': True, 'allow_refund_overage_recovery': False,
                 'allow_client_receipt_overage': False, 'reason': '', 'evidence': ['來源#2']}
    before = snapshot(case)
    preview = http.post('/api/v1/finance-import/corrections/preview', json=selection)
    plan = checked(preview)
    assert snapshot(case) == before
    body = {**selection, **{f'expected_{key}_version': plan[f'{key}_version'] for key in ('batch', 'canonical_fact', 'alert')}, 'preview_fingerprint': plan['preview_fingerprint']}
    headers = {'Idempotency-Key': case + ':partial-refund-review'}
    accepted = http.post('/api/v1/finance-import/corrections/apply', json=body, headers=headers)
    jobs(checked(accepted, 202))
    outcome = http.get(f"/api/v1/finance-import/jobs/{accepted.json()['data']['job_id']}/correction-outcome")
    assert checked(outcome)['receipt']['row_identity'] == f'finance-import-row:{bid}'
    after = snapshot(case)
    assert checked(http.post('/api/v1/finance-import/corrections/apply', json=body, headers=headers), 202)['replayed'] is True
    assert snapshot(case) == after, 'same-key partial refund must not pay twice'
    assert rows('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (root['obligation_identity'],)) == [{'amount_due_ntd': 8000, 'status': 'open'}]
    report = checked(http.get(f'/api/v1/finance-reports/accounts-payable?target_month={target_month}'))
    assert any(case in row['case_numbers'] and row['amount_ntd'] == 8000 for row in report['rows'])
    partial['after'] = readback(bank_plan['batch_identity'])
    assert partial['after']['reviews']['data']['items'] == []
    assert partial['after']['settlement']['data']['refund_obligations'][0]['obligation_identity'] == root['obligation_identity']
    assert sum(row['unpaid_amount_ntd'] for row in partial['after']['cash']['data']['rows'] if row['case_no'] == case and row['payment_type'] == 'client_refund') == 8000
    bid, topup_plan = stage(case, 8000, 27, refund_account=account)
    topup['before'] = readback(topup_plan['batch_identity'])
    assert topup_plan['counts']['ready_dispatch'] == 1, repr(topup_plan['rows'][0])
    assert topup_plan['rows'][0]['target_identities'] == [root['obligation_identity']]
    body = {'batch_identity': topup_plan['batch_identity'],
            'expected_batch_version': topup_plan['batch_version'],
            'preview_fingerprint': topup_plan['preview_fingerprint'], 'reason': ''}
    headers = {'Idempotency-Key': case + ':refund-topup'}
    url = '/api/v1/finance-import/batches/apply'
    jobs(checked(http.post(url, json=body, headers=headers), 202))
    after = snapshot(case)
    assert checked(http.post(url, json=body, headers=headers), 202)['replayed'] is True
    assert snapshot(case) == after, 'same-key top-up must not pay twice'
    topup['after'] = readback(topup_plan['batch_identity'])
    assert topup['after']['reviews']['data']['items'] == []
    assert topup['after']['settlement']['data']['refund_obligations'] == []
    settled_rows = [row for row in topup['after']['cash']['data']['rows'] if row['case_no'] == case and row['payment_type'] == 'client_refund']
    assert settled_rows and all(row['unpaid_amount_ntd'] == 0 and row['payment_status'] == 'paid' for row in settled_rows)
    assert rows('SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s', (root['obligation_identity'],)) == [{'amount_due_ntd': 0, 'status': 'settled'}]
    report = checked(http.get(f'/api/v1/finance-reports/accounts-payable?target_month={target_month}'))
    assert not any(case in row['case_numbers'] for row in report['rows'])
    assert sum(int(row['amount_ntd']) for row in rows("SELECT amount_ntd FROM client_ledger_entries WHERE case_no=%s AND entry_type='refund'", (case,))) == 12000
    assert rows('SELECT COUNT(*) AS n FROM line_delivery_tasks') == [{'n': 0}]
    assert snapshot(other_case) == other_before, 'selecting this refund must not change another case of the same customer'



def government_reversal():
    current_period_oracles()['test_whole_reversal_keeps_evidence_and_reopens_coverage'](http)

@pytest.fixture(scope='module', autouse=True)
def isolated_event_matrix():
    global http
    assert DATABASE.startswith('lu_test_') and os.environ['APP_ENV'] == 'development'
    assert os.environ['LABOR_UNION_TEST_MYSQL_HOST'] in {'localhost', '127.0.0.1'}
    from scripts.bootstrap_disposable_mysql_schema import bootstrap
    from infrastructure.mysql.nas_mutations import PROCEDURES
    from api.dependencies import admin_auth
    from subsystems.access.authentication_session import AdminPrincipal
    from fastapi import FastAPI
    from importlib import import_module
    target = DATABASE + '_event_matrix'
    bootstrap(Namespace(host=os.environ['LABOR_UNION_TEST_MYSQL_HOST'], port=int(os.environ['LABOR_UNION_TEST_MYSQL_PORT']), user=os.environ['LABOR_UNION_TEST_MYSQL_USER'], password=os.environ['LABOR_UNION_TEST_MYSQL_PASSWORD'], database=target, confirm_database=target))
    app = FastAPI()
    for name in ('finance_import', 'order_intake_terms_bootstrap', 'order_terms', 'order_cancellation', 'order_auto_completion', 'leave_substitution', 'staff_payout', 'client_refund_reversal', 'government_subsidy', 'government_subsidy_periods', 'jobs', 'finance_reports'):
        app.include_router(import_module('api.routes.' + name).router)
    principal = AdminPrincipal(1, 'event-matrix', 'Synthetic accounting verifier', 'system_admin')
    for name in ('require_admin', 'require_system_admin', 'require_persisted_admin'):
        app.dependency_overrides[getattr(admin_auth, name)] = lambda: principal
    for route in import_module('api.routes.government_subsidy').router.routes:
        for dependency in route.dependant.dependencies:
            if getattr(dependency.call, '__module__', '') == admin_auth.__name__ and getattr(dependency.call, '__name__', '') == 'dependency':
                app.dependency_overrides[dependency.call] = lambda: principal
    from api.dependencies.leave_substitution import get_leave_substitution_application
    from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
    from datetime import datetime
    def fixed_leave_application():
        for application in get_leave_substitution_application():
            clock = FixedBusinessClock(datetime(2026, 10, 22, 10, tzinfo=TAIPEI_TIME_ZONE))
            application.workflow._clock = clock
            application.workflow._orders_port._clock = clock
            yield application
    app.dependency_overrides[get_leave_substitution_application] = fixed_leave_application
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(mysql_adapter.DB_CONFIG, 'database', target)
        connection = mysql_adapter.get_connection()
        try:
            parameters, body, _ = PROCEDURES['lu_nas_cancel_occupancy_v1']
            with connection.cursor() as cursor:
                cursor.execute(f'CREATE PROCEDURE lu_nas_cancel_occupancy_v1 ({parameters}) SQL SECURITY INVOKER BEGIN {body} END')
            connection.commit()
        finally:
            connection.close()
        http = TestClient(app, headers={'X-Correlation-ID': 'accounting-event-matrix'})
        try:
            yield
        finally:
            http.close()

@pytest.mark.parametrize('event', [cancellation, terms, recovery, differences, reversals, complex_scheduling, identities, government, bank_return, compound, customer_refund, partial_customer_refund, government_extra, government_reversal], ids=lambda event: event.__name__)
def test_accounting_updates_after_each_real_event(event):
    event()


@pytest.mark.parametrize(("status", "policy_id"), [
    (OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED, 99512),
    (OrderLifecycleStatus.CANCELLED, 99513),
    (OrderLifecycleStatus.ESTABLISHED_UNSERVED, 99514),
])
def test_root_historical_marker_preserves_refund_without_receipt_and_excludes_reports(
    monkeypatch: pytest.MonkeyPatch, status: OrderLifecycleStatus, policy_id: int,
) -> None:
    from dataclasses import replace

    from fastapi import FastAPI

    from api.dependencies.admin_auth import require_admin
    from subsystems.access.authentication_session import AdminPrincipal

    assert http is not None and isinstance(http.app, FastAPI)
    _record_funding_policy(policy_id)
    case, _ = new_case(identity='非市民', days=6, pricing_policy_id=policy_id)
    staff_id, = seed_service(case, 6)
    complete(case)
    due = date(2026, 11, 15)
    refund = case + ':historical-refund'
    write("UPDATE orders SET status=%s WHERE case_no=%s", (status, case))
    write("UPDATE staff_bank_accounts SET bank_code='012' WHERE staff_id=%s", (staff_id,))
    event_id = write(
        "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
        "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
        "idempotency_key,actor,reason) "
        "VALUES(%s,%s,'refund','payable_to_client','established',0,1200,%s,%s,0,%s,'synthetic','original refund')",
        (refund, case, due, refund + ':source', refund + ':establish'),
    )
    write(
        "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
        "due_date,status,current_event_id,projection_version) "
        "VALUES(%s,%s,'refund','payable_to_client',800,%s,'open',%s,1)",
        (refund, case, due, event_id),
    )
    write(
        "INSERT INTO client_refund_recipient_snapshots(refund_obligation_identity,case_no,bank_code,bank_account,"
        "source_kind) VALUES(%s,%s,'0040000',%s,'synthetic-acceptance')",
        (refund, case, '7' * 12 + case[-4:]),
    )
    bank_id = write(
        "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,"
        "currency,bank_references,warnings,raw_payload,classification_type) "
        "VALUES(%s,'sinopac',%s,'outgoing',0,400,'TWD','{}','[]','{}','client_refund')",
        (uuid4().hex + uuid4().hex, due),
    )
    ledger_id = write(
        "INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,"
        "reconciliation_reference,idempotency_key,actor,reason) "
        "VALUES(%s,%s,'refund',400,%s,%s,%s,'synthetic','original partial refund')",
        (case, bank_id, due, refund + ':cash', refund + ':cash'),
    )
    write(
        "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,"
        "allocation_ordinal) VALUES(%s,%s,400,1)", (ledger_id, refund),
    )
    accounting_url = f'/api/v1/finance-import/cases/{case}/accounting'
    marker_url = accounting_url + '/historical-marker'
    ongoing_url = f'/api/v1/finance-import/accounting/case-list?sub_tab=ongoing&query_text={case}'
    all_url = f'/api/v1/finance-import/accounting/case-list?sub_tab=all&query_text={case}'
    monthly_url = '/api/v1/finance-import/accounting/monthly?start_month=2026-11&end_month=2026-11&category=all'
    payables_url = '/api/v1/finance-reports/accounts-payable?target_month=2026-11'
    forecast_url = '/api/v1/finance-reports/accounts-payable/cash-requirements?page_size=200'
    current = checked(http.get(accounting_url))
    assert current['historical_stages'] is (status is OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED)
    assert current['accounting_close_eligible'] is True and current['historical_marker'] is None
    assert [item['kind'] for item in current['transactions']] == ['refund']
    assert current['bank_facts']
    before = snapshot(case)
    original_bank = rows('SELECT * FROM finance_import_rows WHERE id=%s', (bank_id,))
    original_ledger = rows('SELECT * FROM client_ledger_entries WHERE id=%s', (ledger_id,))
    original_allocation = rows('SELECT * FROM client_ledger_obligation_allocations WHERE ledger_entry_id=%s', (ledger_id,))
    if status is OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED:
        assert checked(http.get(ongoing_url))['items'][0]['order']['case_no'] == case
    before_month, = checked(http.get(monthly_url))['rows']
    assert {item['identity'] for item in before_month['items'] if item['case_no'] == case} >= {refund}
    assert any(case in item['cases'] for item in before_month['bank_facts'])
    before_payables = checked(http.get(payables_url))['rows']
    assert {row['payment_type'] for row in before_payables if case in row['case_numbers']} == {
        'staff_payable', 'client_refund',
    }, (before_payables, current['staff_items'], current['scheme'], current['subsidy_ntd'])
    assert {row['payment_type'] for row in checked(http.get(forecast_url))['rows'] if row['case_no'] == case} == {
        'staff_payable', 'client_refund',
    }
    body = {'confirmed_unverifiable': True,
            'source_versions': {item['identity']: item['version']
                                for item in current['client_items'] + current['staff_items']}}
    override = {**body, 'allow_existing_bank_evidence': True}
    key = {'Idempotency-Key': case + ':historical-marker'}
    assert http.post(marker_url, json=override, headers=key).status_code == 403
    root = replace(AdminPrincipal(1, 'event-matrix', 'Synthetic accounting verifier', 'system_admin'), is_root=True)
    with monkeypatch.context() as auth:
        auth.setitem(http.app.dependency_overrides, require_admin, lambda: root)
        refused = http.post(marker_url, json=body, headers=key)
        assert refused.status_code == 409, refused.text
        assert refused.json()['detail']['error']['code'] == 'historical_accounting_has_bank_transactions'
        assert checked(http.get(accounting_url))['historical_marker'] is None
        assert snapshot(case) == before

        marker = checked(http.post(marker_url, json=override, headers=key))
        assert marker['case_no'] == case and marker['reason'] == ''
        assert checked(http.post(marker_url, json=override, headers=key)) == marker

    saved = checked(http.get(accounting_url))
    assert saved['historical_marker'] == marker
    assert saved['transactions'] == current['transactions'] and saved['bank_facts'] == current['bank_facts']

    for family in ('client_items', 'staff_items'):
        prior = {item['identity']: item for item in current[family]}
        closed = {item['identity']: item for item in saved[family]}
        assert closed.keys() == prior.keys()
        assert any(item['remaining_ntd'] > 0 for item in prior.values()), family
        for identity, item in prior.items():
            result = closed[identity]
            assert result['actual_ntd'] == item['actual_ntd'], identity
            assert result['expected_ntd'] == item['expected_ntd'], identity
            assert result['remaining_ntd'] == 0, identity
            assert result['root_settled_ntd'] == item['remaining_ntd'], identity
            assert result['noncash_ntd'] == item['noncash_ntd'] + item['remaining_ntd'], identity
    assert snapshot(case) == before
    assert rows('SELECT status FROM orders WHERE case_no=%s', (case,))[0]['status'] == status
    assert rows('SELECT * FROM finance_import_rows WHERE id=%s', (bank_id,)) == original_bank
    assert rows('SELECT * FROM client_ledger_entries WHERE id=%s', (ledger_id,)) == original_ledger
    assert rows('SELECT * FROM client_ledger_obligation_allocations WHERE ledger_entry_id=%s', (ledger_id,)) == original_allocation
    assert checked(http.get(ongoing_url))['items'] == []
    # The same client and caregiver can still have another open case. A
    # committed memo for the closed case must not redirect to that live case.
    from infrastructure.mysql.bank_pairing_candidate_amounts import load_bank_pairing_candidate_amounts
    from infrastructure.mysql.finance_import_repository import _load_client_and_staff_obligations
    from infrastructure.mysql.finance_import_owning_domain_composite import _load_client_refund_targets
    from subsystems.finance_import.query import BankPairingAmountScope
    from subsystems.finance_import.staging import bank_case_candidates, sinopac_purpose_candidates

    client_id = rows('SELECT client_id FROM orders WHERE case_no=%s', (case,))[0]['client_id']
    live_case, _ = new_case(identity='非市民', days=6, pricing_policy_id=policy_id)
    write('UPDATE orders SET staff_id=%s,client_id=%s WHERE case_no=%s', (staff_id, client_id, live_case))
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        old_salary = next(item['identity'] for item in current['staff_items'] if item['remaining_ntd'] > 0)
        assert _load_client_and_staff_obligations(cursor, (refund, old_salary), False) == ()
        assert _load_client_refund_targets(connection, client_id, case) == ()
        for bank_name in ('sinopac', 'taishin'):
            bank_row = {'direction': 'outgoing', 'format_id': bank_name, 'memo': '跨行轉出'}
            purpose = 'client_refund' if bank_name == 'sinopac' else 'client_subsidy_return'
            matching = bank_case_candidates(cursor, bank_row, {}, recipient_evidence=(
                ('staff_salary', (staff_id,)), (purpose, (client_id,)),
            ))
            assert {(row['case_no'], row['purpose']) for row in matching} >= {(live_case, 'staff_salary'), (live_case, purpose)}
            assert not any(row['case_no'] == case for row in matching)
            assert sinopac_purpose_candidates(cursor, bank_row, 'staff_payout', (f'bank-paired-case:{case}',), ()) == ()
            assert sinopac_purpose_candidates(cursor, bank_row, 'staff_payout', (), (), case_no=case) == ()
            staff_scope = BankPairingAmountScope(case, 'staff_salary', staff_id, bank_name)
            client_scope = BankPairingAmountScope(case, purpose, client_id, bank_name)
            assert load_bank_pairing_candidate_amounts(cursor, (staff_scope, client_scope)) == {
                staff_scope: {'status': 'not_established'}, client_scope: {'status': 'not_established'},
            }
    assert checked(http.get(all_url))['items'][0]['order']['case_no'] == case
    after_month, = checked(http.get(monthly_url))['rows']
    # The marker excludes historic cash, receivables and forecasts, not any
    # obligations already established as formal monthly payables.
    before_formal = {
        item['identity']: (item['expected_ntd'], item['actual_ntd'])
        for item in before_month['items'] if item['case_no'] == case and item['direction'] == 'payable'
    }
    month_items = [item for item in after_month['items'] if item['case_no'] == case]
    assert refund in before_formal
    assert len(month_items) == len(before_formal)
    assert all(item['direction'] == 'payable' and item['remaining_ntd'] == 0 for item in month_items)
    assert {item['identity']: (item['expected_ntd'], item['actual_ntd']) for item in month_items} == before_formal
    assert not any(item['case_no'] == case for item in after_month['forecast_items'])
    assert not any(case in item['cases'] for item in after_month['bank_facts'])
    assert {row['payment_type'] for row in checked(http.get(payables_url))['rows'] if case in row['case_numbers']} == {
        'staff_payable', 'client_refund',
    }
    assert not any(row['case_no'] == case for row in checked(http.get(forecast_url))['rows'])

    later_bank_id, _ = stage(case, 800, 29, refund_account='7' * 12 + case[-4:])
    before_retry = snapshot(case)
    rejected_refund = http.post(f'/api/v1/orders/{case}/client-finance/refund/preview', json={
        'finance_import_row_ids': [later_bank_id], 'obligation_identities': [refund],
    })
    assert rejected_refund.status_code == 409, rejected_refund.text
    assert rejected_refund.json()['detail']['error']['code'] == 'outgoing_client_refund_no_open_obligation'
    staff_payable = next(item['identity'] for item in current['staff_items']
                        if item['direction'] == 'payable' and item['remaining_ntd'] > 0)
    rejected_payout = http.post('/api/v1/staff-payables/payout/preview', json={
        'finance_import_row_ids': [later_bank_id], 'obligation_identities': [staff_payable],
    })
    assert rejected_payout.status_code == 409, rejected_payout.text
    assert rejected_payout.json()['detail']['error']['code'] == 'staff_obligation_root_settled'
    assert snapshot(case) == before_retry


def _record_funding_policy(policy_id, *, citizen_daily_cap=None):
    def pricing_identity(name, rule, subsidy_hours, rate):
        rates = {'covered': rate, 'excess': rate}
        daily = {'daily_subsidy_hours': citizen_daily_cap} if name == '一般市民' and citizen_daily_cap is not None else {}
        return {'identity_name': name, 'rule': rule, 'subsidy_hours': subsidy_hours,
                'client': rates, 'payroll': rates, 'deposit_service_days': 5, **daily}

    policy = {
        'effective_on': '2026-01-01',
        'identities': [
            pricing_identity('一般市民', 'citizen', 40, 300),
            pricing_identity('補助市民', 'social', 120, 350),
            pricing_identity('非市民', 'non_citizen', 0, 320),
        ],
        'twins_client': {'covered': 450, 'excess': 450},
        'twins_payroll': {'covered': 450, 'excess': 450},
    }
    write(
        "INSERT INTO accounting_pricing_policies(id,effective_on,policy_json,actor,reason,created_at_utc) "
        "VALUES (%s,%s,%s,'synthetic','completion test',UTC_TIMESTAMP(6))",
        (policy_id, policy['effective_on'], json.dumps(policy, ensure_ascii=False)),
    )
@pytest.mark.parametrize(('identity', 'days', 'expected_payable', 'full_subsidy'), [
    ('一般市民', 6, 14400, False),
    ('補助市民', 15, 42000, True),
    ('補助市民', 16, 44800, False),
])
def test_completed_service_establishes_payable_with_or_without_deposit(identity, days, expected_payable, full_subsidy):
    policy_id = 9900 + days
    _record_funding_policy(policy_id)
    case, _ = new_case(identity=identity, days=days, pricing_policy_id=policy_id)
    seed_service(case, days)
    deposit = rows(
        "SELECT amount_due_ntd FROM client_obligations "
        "WHERE case_no=%s AND obligation_type='deposit' AND status<>'cancelled' AND amount_due_ntd>0",
        (case,),
    )
    assert bool(deposit) is not full_subsidy
    assert not rows("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s", (case,))

    complete(case)

    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    with mysql_adapter.get_connection() as connection:
        view = build_accounting_workspace(connection).query(case)
    payables = tuple(item for item in view.staff_items if item.direction == 'payable')
    assert len(payables) == 1
    assert payables[0].remaining_ntd == expected_payable
    assert payables[0].due_date == ('2026-12-15' if full_subsidy else '2026-11-15')
    assert not any(item.obligation_type == 'subsidy_return' for item in view.client_items)
    if full_subsidy:
        assert view.scheme == 'split' and view.subsidy_ntd == expected_payable
        assert view.customer_amount_ntd == 0 and view.customer_fully_received
        payment, = view.subsidy_payments
        assert (payment.recipient, payment.amount_ntd, payment.due_date, payment.source) == (
            'staff', expected_payable, '2026-12-15', 'formal',
        )



def _assert_monthly_batch_matches_single_on_mysql(advance_case, policy_id):
    from api.dependencies.finance_import import get_monthly_accounting_query
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery

    ordinary_case, _ = new_case(identity='非市民', days=6, pricing_policy_id=policy_id)
    seed_service(ordinary_case, 6)
    complete(ordinary_case)
    cases = (advance_case, ordinary_case)
    before = {case: snapshot(case) for case in cases}

    with mysql_adapter.get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        try:
            batch = get_monthly_accounting_query(build_accounting_workspace(connection))
            assert batch.monthly_cases_batch is not None
            assert batch.advance_route_batch is not None
            advance_route = batch.advance_route
            assert advance_route is not None
            single = MonthlyAccountingQuery(
                batch.source,
                batch.case_query,
                monthly_case_query=batch.monthly_case_query,
                advance_route=advance_route,
            )
            today = date(2026, 12, 31)
            expected = single.query('2026-10', '2026-12', 'all', today=today)
            actual = batch.query('2026-10', '2026-12', 'all', today=today)
            assert actual == expected

            expected_routes = {advance_case: True, ordinary_case: False}
            assert {case: advance_route(case) for case in cases} == expected_routes
            assert set(batch.monthly_cases_batch(cases)) == set(cases)
            assert batch.advance_route_batch(cases) == expected_routes
            november_staff_payables = {
                case: [
                    item for month in actual.rows if month.month == '2026-11'
                    for item in month.items
                    if item.case_no == case and item.direction == 'payable'
                    and item.staff_id is not None and item.remaining_ntd > 0
                ]
                for case in cases
            }
            # Advance is an unsplit root; the normal self-pay case has a
            # formal client funding portion, not a second payable root.
            advance, = november_staff_payables[advance_case]
            ordinary, = november_staff_payables[ordinary_case]
            assert ':portion:' not in advance.identity
            assert ordinary.identity.endswith(':portion:client')
            assert (advance.due_date, advance.remaining_ntd, advance.payout_account) == (
                '2026-11-15', 14400, 'sinopac',
            )
            assert (ordinary.due_date, ordinary.remaining_ntd, ordinary.payout_account) == (
                '2026-11-15', 15360, 'sinopac',
            )
        finally:
            connection.rollback()
    assert {case: snapshot(case) for case in cases} == before


@pytest.mark.parametrize('receipt_first', [True, False], ids=['completion-last', 'receipt-last'])
def test_terminal_sinopac_receipt_or_completion_materializes_confirmed_customer_subsidy(receipt_first):
    assert http is not None
    policy_id = 9960 + int(receipt_first)
    _record_funding_policy(policy_id, citizen_daily_cap=8)
    case, _ = new_case(days=6, pricing_policy_id=policy_id)
    seed_service(case, 6)
    plan_url = f'/api/v1/finance-import/cases/{case}/accounting/subsidy-plan'
    command = {'scheme': 'advance', 'expected_version': 0}
    preview = checked(http.post(plan_url + '/preview', json=command))
    assert preview['confirmation_only'] and not preview['payables']
    checked(http.post(plan_url, json={**command, 'preview_fingerprint': preview['preview_fingerprint']},
                      headers={'Idempotency-Key': f'{case}:advance-before-completion'}))
    assert not any(row['obligation_type'] == 'subsidy_return' for row in snapshot(case)['client'])
    if receipt_first:
        all_receipts(case)
        assert not any(row['obligation_type'] == 'subsidy_return' for row in snapshot(case)['client'])

    complete(case)
    if not receipt_first:
        assert not any(row['obligation_type'] == 'subsidy_return' for row in snapshot(case)['client'])
        all_receipts(case)

    result = checked(http.get(f'/api/v1/finance-import/cases/{case}/accounting'))
    payment, = [item for item in result['subsidy_payments'] if item['recipient'] == 'client']
    assert payment['source'] == 'formal', (payment, checked(http.post(
        plan_url + '/preview', json={'scheme': 'advance', 'expected_version': 1},
    )))
    assert int(payment['amount_ntd']) == 12000 and payment['due_date'] == '2026-12-15'
    assert len([row for row in snapshot(case)['client'] if row['obligation_type'] == 'subsidy_return']) == 1

    if receipt_first:
        # Only one parametrization needs the second case and paired reads.
        _assert_monthly_batch_matches_single_on_mysql(case, policy_id)

    from infrastructure.mysql.client_registry_query_repository import MySqlClientRegistryQueryRepository
    from subsystems.client_profile.registry_query import ClientRegistryQueryApplication

    with mysql_adapter.get_connection() as connection:
        roster = ClientRegistryQueryApplication(MySqlClientRegistryQueryRepository(connection))
        item, = roster.list(query=case, limit=10, after=None).items
    assert [row['due_date'] for row in item.client_obligation_dates if row['obligation_type'] == 'subsidy_return'] == [date(2026, 12, 15)]


@pytest.mark.parametrize("import_before,prior_cancellation", [(True, True), (False, False)])
def test_terminal_sinopac_receipt_after_formal_historical_unserved_correction(
    import_before: bool, prior_cancellation: bool,
) -> None:
    assert http is not None
    row: int | None = None
    case, _ = new_case()
    refund_account = '7' * 12 + case[-4:]
    write(
        'INSERT INTO beclass_records(query_no,bound_case_no,refund_bank_code,refund_account_no) VALUES (%s,%s,%s,%s)',
        (case,case,'0040000',refund_account),
    )
    if prior_cancellation:
        cancel(case, [])
    else:
        write("UPDATE orders SET status='歷史訂單－未服務' WHERE case_no=%s", (case,))
    if import_before:
        row, _ = stage(case, 12000, 19, incoming=True)
    url = f"/api/v1/orders/{case}/cancellation"
    correction = {"confirmed_service_days": [], "historical_unserved_correction": {
        "reason": "Synthetic workbook correction", "confirmed_actual_service_day_count": 0,
    }}
    before_correction = snapshot(case)
    plan = checked(http.post(url + "/preview", json=correction))
    assert snapshot(case) == before_correction
    assert plan["historical_unserved_correction"]["classification_only"] is prior_cancellation
    correction.update({f"expected_{owner}_version": plan[f"{owner}_version"] for owner in (
        "order", "scheduling", "client_finance", "payroll",
    )})
    correction["preview_fingerprint"] = plan["preview_fingerprint"]
    key = {"Idempotency-Key": case + ":historical-unserved"}
    corrected = checked(http.post(url + "/apply", json=correction, headers=key))
    assert corrected["lifecycle_status"] == "成立後未服務"
    correction_after = snapshot(case)
    assert checked(http.post(url + "/apply", json=correction, headers=key)) == corrected
    assert snapshot(case) == correction_after
    if not import_before:
        row, _ = stage(case, 12000, 19, incoming=True)
    assert row is not None

    before = snapshot(case)
    assert before["ledger"] == []
    assert not any(item["status"] == "open" for item in before["client"])
    query_url = f"/api/v1/finance-import/bank-transactions?row_id={row}&transaction_status=all"
    original, = checked(http.get(query_url))["items"]
    assert original["service_end_receipt_case_no"] == case, original
    assert original["service_end_receipt_new_refund_ntd"] == 12000
    url = "/api/v1/finance-import/corrections"
    selection = {
        "row_identity": f"finance-import-row:{row}", "classification_type": "client_receipt",
        "target_obligation_identities": [], "service_end_case_no": case,
        "reason": "Verified original incoming deposit", "evidence": ["Synthetic original Sinopac statement"],
    }
    other, _ = new_case()
    cancel(other, [])
    other_before = snapshot(other)
    assert http.post(url + "/preview", json={**selection, "service_end_case_no": other}).status_code == 409
    assert snapshot(other) == other_before
    assert snapshot(case) == before

    preview = checked(http.post(url + "/preview", json=selection))
    assert preview["candidate"]["allocations"] == []
    assert preview["candidate"]["service_end_receipt"]["new_refund_ntd"] == 12000
    assert preview["candidate"]["service_end_receipt"]["original_deposit_ntd"] is None
    assert snapshot(case) == before
    body = {**selection, **{f"expected_{owner}_version": preview[f"{owner}_version"]
                           for owner in ("batch", "canonical_fact", "alert")},
            "preview_fingerprint": preview["preview_fingerprint"]}
    key = {"Idempotency-Key": case + ":historical-deposit-confirm"}
    accepted = checked(http.post(url + "/apply", json=body, headers=key), 202)
    jobs(accepted)
    outcome = checked(http.get(f"/api/v1/finance-import/jobs/{accepted['job_id']}/correction-outcome"))
    assert outcome["receipt"]["row_identity"] == selection["row_identity"]
    after = snapshot(case)
    for unchanged in ("order", "schedule", "payroll"):
        assert after[unchanged] == before[unchanged]
    assert [(item["entry_type"], item["amount_ntd"]) for item in after["ledger"]] == [("receipt", 12000)]
    original_cash, = rows(
        "SELECT finance_import_row_id FROM client_ledger_entries WHERE case_no=%s", (case,),
    )
    assert original_cash["finance_import_row_id"] == row
    assert [item for item in after["client"] if item["direction"] == "receivable_from_client"] == [
        item for item in before["client"] if item["direction"] == "receivable_from_client"
    ]
    assert [(item["status"], item["amount_due_ntd"]) for item in after["client"]
            if item["obligation_type"] == "refund"] == [("open", 12000)]
    transaction, = checked(http.get(query_url))["items"]
    assert transaction["status"] == "posted"
    from infrastructure.mysql.client_payments_query_repository import query_cancellation_accounting

    connection = mysql_adapter.get_connection()
    try:
        settlement = query_cancellation_accounting(connection, case)
        assert settlement is not None and settlement.net_received_ntd == 12000
        assert settlement.refund_due_ntd == 12000 and settlement.bank_refunded_ntd == 0
    finally:
        connection.close()
    assert checked(http.post(url + "/apply", json=body, headers=key), 202)["replayed"] is True
    assert http.post(url + "/preview", json=selection).status_code == 409
    assert snapshot(case) == after
    refund, = rows(
        "SELECT obligation_identity,due_date FROM client_obligations WHERE case_no=%s AND obligation_type='refund'",
        (case,),
    )
    formal_end, = rows(
        "SELECT cancellation_date FROM order_cancellation_events WHERE case_no=%s ORDER BY id LIMIT 1",
        (case,),
    )
    terminal = formal_end["cancellation_date"]
    next_month = (terminal.replace(day=28) + timedelta(days=4)).replace(day=15)
    assert refund["due_date"] == next_month
    report_url = f"/api/v1/finance-reports/accounts-payable?target_month={next_month:%Y-%m}"
    client = http
    assert client is not None

    def exported_refund_amounts() -> list[int]:
        return [item['amount_ntd'] for item in checked(client.get(report_url))["rows"]
                if item['payment_type'] == 'client_refund' and case in item['case_numbers']]
    assert exported_refund_amounts() == [12000]
    outgoing, _ = stage(case, 12000, 24, refund_account=refund_account)
    owner_apply(f'/api/v1/orders/{case}/client-finance/refund',
                {'finance_import_row_ids': [outgoing], 'obligation_identities': [refund['obligation_identity']]},
                case=case, key=case + ':late-refund-payout', versions={'account': 'account_version'})
    assert rows("SELECT status,amount_due_ntd FROM client_obligations WHERE obligation_identity=%s",
                (refund["obligation_identity"],)) == [{"status":"settled","amount_due_ntd":0}]
    assert exported_refund_amounts() == [12000]


def test_terminal_sinopac_receipt_reports_unverified_termination_without_installment_fallback() -> None:
    assert http is not None
    case, _ = new_case()
    write("UPDATE orders SET status='成立後未服務' WHERE case_no=%s", (case,))
    row, _ = stage(case, 5000, 21, incoming=True)
    before = snapshot(case)
    item, = checked(http.get(f"/api/v1/finance-import/bank-transactions?row_id={row}&transaction_status=all"))["items"]
    assert item["status"] == "pending" and item["cases"] == [case]
    assert item.get("service_end_receipt_case_no") is None
    assert item["reconciliation_target"] is None
    assert item["reconciliation_unavailable_reason"] == "late_service_end_receipt_cancellation_not_verified"
    assert snapshot(case) == before


def test_terminal_sinopac_receipt_reconciles_historical_unserved_without_prior_finance_owner() -> None:
    assert http is not None
    case = next_case()
    client = write(
        "INSERT INTO clients(case_no,name,identity_status,service_type,created_at) "
        "VALUES (%s,'Synthetic legacy receipt','一般市民','連續服務','2026-09-01')", (case,),
    )
    write(
        "INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,service_days,"
        "service_hours_per_day,floor_fee,service_start_time,service_end_time,service_end_day_offset) "
        "VALUES (%s,%s,'歷史訂單－未服務',0,'2026-10-01',30,8,0,'08:00:00','17:00:00',0)",
        (case, client),
    )
    _register_historical_case_virtual_account(case)
    url = f"/api/v1/orders/{case}/cancellation"
    correction = {"confirmed_service_days": [], "historical_unserved_correction": {
        "reason": "Synthetic workbook correction with no finance root", "confirmed_actual_service_day_count": 0,
    }}
    plan = checked(http.post(url + "/preview", json=correction))
    correction.update({f"expected_{owner}_version": plan[f"{owner}_version"] for owner in (
        "order", "scheduling", "client_finance", "payroll",
    )})
    correction["preview_fingerprint"] = plan["preview_fingerprint"]
    corrected = checked(http.post(url + "/apply", json=correction,
                                  headers={"Idempotency-Key": case + ":historical-unserved"}))
    assert corrected["lifecycle_status"] == "成立後未服務"
    row, _ = stage(case, 5000, 22, incoming=True)
    before = snapshot(case)
    item, = checked(http.get(f"/api/v1/finance-import/bank-transactions?row_id={row}&transaction_status=all"))["items"]
    assert item["status"] == "pending" and item["cases"] == [case]
    assert item["service_end_receipt_case_no"] == case
    assert item["reconciliation_unavailable_reason"] is None
    assert rows("SELECT case_no FROM client_finance_accounts WHERE case_no=%s", (case,)) == []
    assert snapshot(case) == before

    corr_url = "/api/v1/finance-import/corrections"
    selection = {
        "row_identity": f"finance-import-row:{row}", "classification_type": "client_receipt",
        "target_obligation_identities": [], "service_end_case_no": case,
        "reason": "Confirmed historical unserved deposit", "evidence": ["Synthetic Sinopac statement"],
    }
    preview = checked(http.post(corr_url + "/preview", json=selection))
    assert preview["candidate"]["service_end_receipt"]["new_refund_ntd"] == 5000
    assert rows("SELECT case_no FROM client_finance_accounts WHERE case_no=%s", (case,)) == []
    assert snapshot(case) == before

    body = {**selection, **{f"expected_{owner}_version": preview[f"{owner}_version"]
                           for owner in ("batch", "canonical_fact", "alert")},
            "preview_fingerprint": preview["preview_fingerprint"]}
    accepted = checked(http.post(corr_url + "/apply", json=body,
                                 headers={"Idempotency-Key": case + ":historical-unserved-deposit"}), 202)
    jobs(accepted)
    after = snapshot(case)
    assert [(entry["entry_type"], entry["amount_ntd"]) for entry in after["ledger"]] == [("receipt", 5000)]
    assert [(ob["status"], ob["amount_due_ntd"]) for ob in after["client"]
            if ob["obligation_type"] == "refund"] == [("open", 5000)]
    assert rows("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s", (case,)) == [{"aggregate_version": 1}]


@pytest.mark.parametrize("import_before_cancellation,fee", [(True, 0), (False, 0), (False, 1000)])
def test_terminal_sinopac_receipt_cancels_without_inventing_receivable(import_before_cancellation, fee, monkeypatch):
    case, _ = new_case()
    if import_before_cancellation:
        row, _ = stage(case, 5000, 13, incoming=True)
    cancel(case, [], fee=fee)
    refund_due = 5000 - fee
    if not import_before_cancellation:
        row, _ = stage(case, 5000, 13, incoming=True)
    before = snapshot(case)
    assert before["ledger"] == []
    url = '/api/v1/finance-import/corrections'
    selection = {
        'row_identity': f'finance-import-row:{row}', 'classification_type': 'client_receipt',
        'target_obligation_identities': [], 'service_end_case_no': case,
        'reason': 'confirmed same-case bank receipt', 'evidence': ['synthetic original Sinopac statement'],
    }
    if import_before_cancellation:
        other_case, _ = new_case()
        cancel(other_case, [])
        other_before = snapshot(other_case)
        assert http.post(url + '/preview', json={**selection, 'service_end_case_no': other_case}).status_code == 409
        assert snapshot(other_case) == other_before
    preview = checked(http.post(url + '/preview', json=selection))
    assert sum(item['amount_ntd'] for item in preview['candidate']['allocations']) == fee
    assert preview['candidate']['service_end_receipt']['new_refund_ntd'] == refund_due
    review_list = checked(http.get(f'/api/v1/finance-import/bank-transactions?row_id={row}&transaction_status=all'))
    assert review_list['items'][0]['service_end_receipt_case_no'] == case, review_list
    assert snapshot(case) == before
    body = {**selection, **{f'expected_{key}_version': preview[f'{key}_version'] for key in
                            ('batch', 'canonical_fact', 'alert')}, 'preview_fingerprint': preview['preview_fingerprint']}
    if import_before_cancellation:
        from infrastructure.mysql import client_service_end_receipt_writer

        def fail_after_financial_writes(cursor, identity, case_no, *_args, **_kwargs):
            assert case_no == case
            cursor.execute("SELECT id FROM client_ledger_entries WHERE case_no=%s AND finance_import_row_id=%s",
                           (case_no, row))
            assert cursor.fetchone() is not None
            cursor.execute("SELECT obligation_identity FROM client_obligations WHERE obligation_identity=%s",
                           (identity,))
            assert cursor.fetchone() is not None
            raise RuntimeError("isolated injected refund recipient write failure")

        def bank_facts():
            return (
                rows('SELECT reconciliation_status FROM finance_import_rows WHERE id=%s', (row,)),
                rows('SELECT id FROM finance_import_classification_events WHERE finance_import_row_id=%s', (row,)),
                rows('SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s', (case,)),
                rows('SELECT id FROM client_finance_apply_receipts WHERE case_no=%s', (case,)),
            )

        facts_before = bank_facts()
        with monkeypatch.context() as patch:
            patch.setattr(client_service_end_receipt_writer, '_insert_refund_recipient_snapshot',
                          fail_after_financial_writes)
            failure = checked(http.post(url + '/apply', json=body,
                                        headers={'Idempotency-Key': case + ':injected-failure'}), 202)
            result = jobs(failure, expected_status='failed')
            assert result['outcome']['error']['code'] == 'transaction_failed'
            assert 'isolated injected refund recipient write failure' in result['outcome']['error']['message']
        assert bank_facts() == facts_before
        assert snapshot(case) == before
    key = {'Idempotency-Key': case + ':terminal-late-receipt'}
    accepted = checked(http.post(url + '/apply', json=body, headers=key), 202)
    jobs(accepted)
    outcome = checked(http.get(f"/api/v1/finance-import/jobs/{accepted['job_id']}/correction-outcome"))
    assert outcome['receipt']['row_identity'] == selection['row_identity']
    after = snapshot(case)
    assert after['order'] == before['order'] and after['schedule'] == before['schedule']
    assert [(item['entry_type'], item['amount_ntd']) for item in after['ledger']] == [('receipt', 5000)]
    previous_receivables = {item['obligation_identity']: item for item in before['client']
                            if item['direction'] == 'receivable_from_client'}
    current_receivables = {item['obligation_identity']: item for item in after['client']
                           if item['direction'] == 'receivable_from_client'}
    assert previous_receivables.keys() == current_receivables.keys()
    if fee:
        adjustment, = [i for i in current_receivables.values() if i['obligation_type'] == 'adjustment']
        assert adjustment['status'] == 'settled' and adjustment['amount_due_ntd'] == 0
    else:
        assert current_receivables == previous_receivables
    assert [(item['status'], item['amount_due_ntd']) for item in after['client']
            if item['obligation_type'] == 'refund'] == [('open', refund_due)]
    assert checked(http.post(url + '/apply', json=body, headers=key), 202)['replayed'] is True
    assert http.post(url + '/preview', json=selection).status_code == 409
    from infrastructure.mysql.client_payments_query_repository import query_cancellation_accounting
    connection = mysql_adapter.get_connection()
    try:
        readback = query_cancellation_accounting(connection, case)
        assert readback is not None and readback.net_received_ntd == 5000
        assert readback.refund_due_ntd == refund_due and readback.bank_refunded_ntd == 0
        if fee:
            from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource
            cash = rows('SELECT UNIX_TIMESTAMP(created_at) AS epoch FROM client_ledger_entries WHERE case_no=%s',
                        (case,))[0]
            from datetime import datetime
            from shared_kernel.clock import TAIPEI_TIME_ZONE
            apply_date = datetime.fromtimestamp(int(cash['epoch']), TAIPEI_TIME_ZONE).date()
            month = apply_date.replace(day=1)
            recognition, = [i for i in MySqlMonthlyAccountingSource(connection).recognitions(month, month)
                            if i.cases == (case,)]
            assert recognition.action == 'cancellation_fee_revenue'
            assert recognition.amount_ntd == fee and recognition.confirmed_on == apply_date.isoformat()
    finally:
        connection.close()
    assert snapshot(case) == after


def test_terminal_preview_preserves_formal_zero_without_inventing_a_deposit_obligation():
    policy_id = 9970
    _record_funding_policy(policy_id)
    case, _ = new_case(identity="補助市民", days=15, pricing_policy_id=policy_id)
    write("UPDATE orders SET status='訂單成立' WHERE case_no=%s", (case,))
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms
    from domains.client_finance.reconciliation import PaymentStage

    with mysql_adapter.get_connection() as connection:
        assert PaymentStage.DEPOSIT in query_case_payment_terms(connection, case).zero_stages
    assert not rows("SELECT id FROM client_obligation_events WHERE case_no=%s AND obligation_type='deposit'", (case,))
    cancel(case, [])
    row, _ = stage(case, 1000, 29, incoming=True)
    before = snapshot(case)
    quote = checked(http.post("/api/v1/finance-import/corrections/preview", json={
        "row_identity": f"finance-import-row:{row}", "classification_type": "client_receipt",
        "target_obligation_identities": [], "service_end_case_no": case,
        "reason": "Verified bank receipt independent of a formal deposit exemption",
        "evidence": ["Synthetic original Sinopac statement"],
    }))["candidate"]["service_end_receipt"]
    assert quote["original_deposit_ntd"] == 0
    assert quote["new_refund_ntd"] == 1000
    assert snapshot(case) == before


def _record_original_precontract_deposit(case: str) -> None:
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
        build_precontract_deposit_candidate, precontract_deposit_terms_impact,
    )
    from infrastructure.mysql.client_finance_terms_writer import persist_client_finance_terms_impact
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from shared_kernel.money import MoneyNTD
    from subsystems.orders.contract_completion_workflow import ContractCompletionClientFinanceCommand

    existing = rows(
        "SELECT e.after_amount_ntd FROM client_obligations o "
        "JOIN client_obligation_events e ON e.id=o.current_event_id "
        "WHERE o.obligation_identity=%s AND o.case_no=%s "
        "AND o.obligation_type='deposit' AND o.direction='receivable_from_client'",
        (f"client-obligation:{case}:deposit", case),
    )
    if existing:
        # Formal intake already established the canonical deposit; signing
        # reuses it and records the contract-completion receipt boundary.
        assert [int(row["after_amount_ntd"]) for row in existing] == [12600]
        from domains.orders.contract_completion import ContractCompletionIntent
        from infrastructure.mysql.order_contract_completion_repository import (
            MySqlOrderContractCompletionRepository,
        )
        from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
        from shared_kernel.clock import SystemBusinessClock
        from shared_kernel.identities import ExpectedVersion
        from subsystems.orders.contract_completion_workflow import (
            ContractCompletionApplyRequest,
            ContractCompletionWorkflow,
        )

        staff_id = write(
            "INSERT INTO staff(name,status) VALUES (%s,'active')", (f"Synthetic {case} signer",),
        )
        matching_id = write(
            "INSERT INTO caregiver_matching_plans(case_no,start_date,end_date,created_by) "
            "VALUES (%s,'2026-10-01','2026-10-05','synthetic')", (case,),
        )
        segment_id = write(
            "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
            "VALUES (%s,1,%s,'2026-10-01','2026-10-05')",
            (matching_id, staff_id),
        )
        commitment_id = write(
            "INSERT INTO precontract_service_commitments "
            "(case_no,matching_plan_id,commitment_key,plan_snapshot_sha256,created_by) "
            "VALUES (%s,%s,%s,%s,'synthetic')",
            (case, matching_id, f'{case}:precontract-deposit', 'a' * 64),
        )
        for day_offset in range(5):
            write(
                "INSERT INTO precontract_service_commitment_days(commitment_id,matching_segment_id,staff_id,service_date) "
                "VALUES (%s,%s,%s,%s)",
                (commitment_id, segment_id, staff_id, (date(2026, 10, 1) + timedelta(days=day_offset)).isoformat()),
            )
        contract_identity = f"contract:{case}"
        connection = mysql_adapter.get_connection()
        try:
            repository = MySqlOrderContractCompletionRepository(connection)
            workflow = ContractCompletionWorkflow(
                repository, lambda: MySqlUnitOfWork(connection), SystemBusinessClock(),
            )
            preview = workflow.preview_with_identity(
                case, ContractCompletionIntent.CONFIRM_COMPLETED, contract_identity,
            )
            with MySqlUnitOfWork(connection) as unit_of_work:
                workflow.apply_borrowed_with_identity(
                    ContractCompletionApplyRequest(
                        case, ContractCompletionIntent.CONFIRM_COMPLETED,
                        ExpectedVersion(preview.candidate.expected_order_version),
                        ExpectedVersion(preview.client_finance_impact.expected_account_version),
                        preview.fingerprint, IdempotencyKey(f"{case}:contract-completion"),
                        ActorContext("synthetic"), "Signing reuses intake-established deposit",
                        CorrelationId(f"{case}:contract-completion"),
                    ),
                    contract_identity,
                )
                unit_of_work.commit()
        finally:
            connection.close()
        return
    # The matching snapshot is a source fixture; the deposit event is written
    # by the same Client Finance planner/writer as the actual signing path.
    matching_id = write(
        "INSERT INTO caregiver_matching_plans(case_no,start_date,end_date,created_by) "
        "VALUES (%s,'2026-10-01','2026-10-05','synthetic')", (case,),
    )
    commitment_id = write(
        "INSERT INTO precontract_service_commitments "
        "(case_no,matching_plan_id,commitment_key,plan_snapshot_sha256,created_by) "
        "VALUES (%s,%s,%s,%s,'synthetic')",
        (case, matching_id, f'{case}:precontract-deposit', 'a' * 64),
    )
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case,))
            version = int(cursor.fetchone()["aggregate_version"])
            start = date(2026, 10, 1)
            facts = ClientFinanceTermsFacts(
                case, version, 8, MoneyNTD(600),
                tuple(ClientChargeDay(start + timedelta(days=n), False) for n in range(5)),
                ClientPaymentTerms(5, MoneyNTD(300), start, start, None), (),
            )
            plan = build_precontract_deposit_candidate(facts, f"precontract-commitment:{commitment_id}")
            assert plan.deposit_stage.amount == MoneyNTD(12600)
            persist_client_finance_terms_impact(cursor, ContractCompletionClientFinanceCommand(
                precontract_deposit_terms_impact(plan), IdempotencyKey(f"{case}:precontract-write"),
                ActorContext("synthetic"), "Original deposit on completed signing commitment",
                CorrelationId(f"{case}:precontract"), "precontract-commitment", commitment_id,
            ))
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize("first_imported_before_cancellation", [True, False])
def test_terminal_sinopac_receipt_distinct_rows_only_add_their_confirmed_cash(
    first_imported_before_cancellation: bool,
) -> None:
    assert http is not None
    case, _ = new_case(days=5, floor=600)
    _record_original_precontract_deposit(case)
    write("UPDATE orders SET status='訂單成立' WHERE case_no=%s", (case,))
    first = None
    if first_imported_before_cancellation:
        first, _ = stage(case, 4000, 25, incoming=True)
    cancel(case, [], fee=2000)
    if first is None:
        first, _ = stage(case, 4000, 25, incoming=True)
    second, _ = stage(case, 3700, 26, incoming=True)
    assert first != second

    initial = snapshot(case)
    assert initial["order"][0]["status"] == "成立後未服務"
    assert initial["ledger"] == []
    assert not any(item["obligation_type"] == "refund" for item in initial["client"])
    url = "/api/v1/finance-import/corrections"
    for row, amount, incremental_refund, expected_total in (
        (first, 4000, 2000, 4000),
        (second, 3700, 3700, 7700),
    ):
        selection = {
            "row_identity": f"finance-import-row:{row}",
            "classification_type": "client_receipt",
            "target_obligation_identities": [],
            "service_end_case_no": case,
            "reason": "Verified original incoming payment",
            "evidence": ["Synthetic original Sinopac statement"],
        }
        before = snapshot(case)
        preview = checked(http.post(url + "/preview", json=selection))
        assert preview["candidate"]["bank_amount_ntd"] == amount
        assert preview["candidate"]["service_end_receipt"]["original_deposit_ntd"] == 12600
        assert preview["candidate"]["service_end_receipt"]["new_refund_ntd"] == incremental_refund
        assert snapshot(case) == before
        body = {
            **selection,
            **{f"expected_{owner}_version": preview[f"{owner}_version"]
               for owner in ("batch", "canonical_fact", "alert")},
            "preview_fingerprint": preview["preview_fingerprint"],
        }
        key = {"Idempotency-Key": f"{case}:terminal-receipt:{row}"}
        accepted = checked(http.post(url + "/apply", json=body, headers=key), 202)
        jobs(accepted)
        outcome = checked(http.get(
            f"/api/v1/finance-import/jobs/{accepted['job_id']}/correction-outcome"))
        assert outcome["receipt"]["row_identity"] == selection["row_identity"]
        after = snapshot(case)
        assert [item["entry_type"] for item in after["ledger"]] == ["receipt"] * (
            len(before["ledger"]) + 1
        )
        assert [int(item["amount_ntd"]) for item in after["ledger"]] == [
            *(int(item["amount_ntd"]) for item in before["ledger"]), amount,
        ]
        assert sum(int(item["amount_ntd"]) for item in after["ledger"]) == expected_total
        assert checked(http.post(url + "/apply", json=body, headers=key), 202)["replayed"] is True
        assert http.post(url + "/preview", json=selection).status_code == 409
        assert snapshot(case) == after

    after = snapshot(case)
    for unchanged in ("order", "schedule", "payroll"):
        assert after[unchanged] == initial[unchanged]
    assert not any(item["status"] == "open" and item["direction"] == "receivable_from_client"
                   for item in after["client"])
    refunds = [item for item in after["client"] if item["obligation_type"] == "refund"]
    assert sorted((item["status"], int(item["amount_due_ntd"])) for item in refunds) == [
        ("open", 2000), ("open", 3700),
    ]
    from infrastructure.mysql.client_payments_query_repository import query_cancellation_accounting

    connection = mysql_adapter.get_connection()
    try:
        settlement = query_cancellation_accounting(connection, case)
        assert settlement is not None and settlement.net_received_ntd == 7700
        assert settlement.refund_due_ntd == 5700 and settlement.bank_refunded_ntd == 0
    finally:
        connection.close()


def _seed_older_service_total(case):
    write("INSERT INTO admin_command_receipts "
          "(command_family,idempotency_key,request_fingerprint,preview_fingerprint,actor,reason,result_snapshot) "
          "VALUES ('scheduling_holiday_maintenance/v2', %s, %s, %s, 'fixture', 'before shortening', %s)",
          (case + ':previous-holiday-total', '1' * 64, '2' * 64,
           json.dumps({'case_results': [{'case_no': case, 'case_total_amount': 72000}]})))


def _shorten_matrix_service(case, service_dates, *, seed_legacy_staleness):
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER

    terms_url = f'/api/v1/orders/{case}/terms'
    initial = checked(http.get(terms_url))
    assignment = rows('SELECT id FROM case_staff_assignments WHERE case_no=%s', (case,))[0]['id']
    terms = {
        'proposed_terms': {**initial['terms'], 'service_days': len(service_dates)},
        'replacement_service_dates': service_dates,
        'replacement_allocations': [{'assignment_id': assignment, 'service_days': len(service_dates),
                                     'service_dates': service_dates}],
        'allow_started_service_change': True,
    }
    # These terminal-bank tests also exercise the pre-fix legacy stale
    # principal case. The fixture alone suppresses reconciliation for that
    # historical Terms call. The ordinary production entry now recalculates.
    from dataclasses import replace
    from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
    preview_source = MySqlOrderTermsRepository.load_for_preview
    apply_source = MySqlOrderTermsRepository.load_for_apply

    def legacy_snapshot(method):
        def load(repository, case_no, *args, **kwargs):
            facts = method(repository, case_no, *args, **kwargs)
            if case_no == case:
                return replace(facts, accounting_frozen=True, early_end_reconciliation_allowed=False)
            return facts
        return load

    with pytest.MonkeyPatch.context() as patch:
        if seed_legacy_staleness:
            patch.setattr(MySqlOrderTermsRepository, 'load_for_preview', legacy_snapshot(preview_source))
            patch.setattr(MySqlOrderTermsRepository, 'load_for_apply', legacy_snapshot(apply_source))
        plan = checked(http.post(terms_url + '/preview', json=terms))
        expected_reminder = ACCOUNTING_FREEZE_REMINDER if seed_legacy_staleness else None
        assert plan['accounting_freeze_reminder'] == expected_reminder
        applied_terms = {**terms, **{f'expected_{k}_version': plan[f'{k}_version'] for k in
                                     ('order', 'scheduling', 'client_finance', 'payroll')},
                         'preview_fingerprint': plan['preview_fingerprint'],
                         'requires_formal_apply': plan['requires_formal_apply'], 'reason': 'synthetic actual early end'}
        receipt = checked(http.post(terms_url + '/apply', json=applied_terms, headers={'Idempotency-Key': case + ':shorten'}))
        assert receipt['accounting_freeze_reminder'] == expected_reminder


def _confirm_matrix_split_scheme(case, *, expect_frozen):
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER

    plan_url = f'/api/v1/finance-import/cases/{case}/accounting/subsidy-plan'
    command = {'scheme': 'split', 'expected_version': 0}
    plan = checked(http.post(plan_url + '/preview', json=command))
    body = {**command, 'preview_fingerprint': plan['preview_fingerprint']}
    headers = {'Idempotency-Key': case + ':terminal-receipt-split'}
    applied = checked(http.post(plan_url, json=body, headers=headers))
    expected_reminder = ACCOUNTING_FREEZE_REMINDER if expect_frozen else None
    assert applied['manual_adjustment_reminder'] == expected_reminder
    after = snapshot(case)
    assert checked(http.post(plan_url, json=body, headers=headers)) == applied
    assert snapshot(case) == after


@pytest.mark.parametrize("import_before_completion", [True, False])
@pytest.mark.parametrize(
    "days,bank_amount,confirmed_split",
    [(15, 50000, False), (15, 24000, False), (6, 12000, True)],
    ids=['unconfirmed-surplus', 'unconfirmed-self-pay', 'formal-split-before-receipt'],
)
def test_terminal_sinopac_receipt_uses_formally_shortened_service_without_cancellation(
    import_before_completion, days, bank_amount, confirmed_split,
):
    case, _ = new_case()
    seed_service(case)
    accounting_url = f'/api/v1/finance-import/cases/{case}/accounting'
    if not confirmed_split:
        _seed_older_service_total(case)
    assert int(checked(http.get(accounting_url))['case_total_ntd']) == 72000
    if import_before_completion:
        bid, _ = stage(case, bank_amount, 14, incoming=True)
    service_dates = [f'2026-10-{day:02d}' for day in range(1, days + 1)]
    before_shortening = snapshot(case)
    _shorten_matrix_service(case, service_dates, seed_legacy_staleness=not confirmed_split)
    after_shortening = snapshot(case)
    if not confirmed_split:
        for key in ('client', 'ledger', 'payroll', 'recovery'):
            assert after_shortening[key] == before_shortening[key]
    if after_shortening['order'][0]['status'] != '訂單完成':
        complete(case)
    if confirmed_split:
        _confirm_matrix_split_scheme(case, expect_frozen=False)
    if not import_before_completion:
        bid, _ = stage(case, bank_amount, 14, incoming=True)
    before = snapshot(case)
    before_accounting = checked(http.get(accounting_url))
    assert before['order'][0]['status'] == '訂單完成'
    assert [str(row['work_date']) for row in before['schedule']] == service_dates
    assert not rows('SELECT id FROM order_cancellation_apply_receipts WHERE case_no=%s', (case,))
    before_scheme = 'split' if confirmed_split else 'unknown'
    assert (int(before_accounting['case_total_ntd']), int(before_accounting['subsidy_ntd']), before_accounting['scheme']) == (
        days * 8 * 300, min(40, days * 4) * 300, before_scheme,
    )
    url = '/api/v1/finance-import/corrections'
    selection = {'row_identity': f'finance-import-row:{bid}', 'classification_type': 'client_receipt',
                 'target_obligation_identities': [], 'service_end_case_no': case,
                 'evidence': ['synthetic bank receipt after actual service'], 'reason': 'confirmed exact case'}
    response = http.post(url + '/preview', json=selection)
    if not confirmed_split:
        assert response.status_code == 409, response.text
        error = response.json()['detail']['error']
        assert error['code'] == 'late_service_end_receipt_open_amount_requires_review'
        assert snapshot(case) == before
        assert not before['ledger']
        assert rows('SELECT direction,reconciliation_status FROM finance_import_rows WHERE id=%s', (bid,)) == [
            {'direction': 'incoming', 'reconciliation_status': 'pending'},
        ]
        accounting = checked(http.get(accounting_url))
        assert accounting['scheme'] == 'unknown'
        assert not accounting['subsidy_plan']['events']
        if bank_amount == 50000:
            _confirm_matrix_split_scheme(case, expect_frozen=True)
            assert snapshot(case) == before
            confirmed = checked(http.get(accounting_url))['subsidy_plan']
            assert [event['scheme'] for event in confirmed['events']] == ['split']
        return

    preview = checked(response)
    summary = preview['candidate']['service_end_receipt']
    service_due, refund_due = 7200, 4800
    assert summary['service_due_ntd'] == service_due and summary['new_refund_ntd'] == refund_due
    assert summary['pending_refund_ntd'] == refund_due
    assert snapshot(case) == before
    assert checked(http.get(accounting_url))['scheme'] == before_scheme
    body = {**selection, **{f'expected_{k}_version': preview[f'{k}_version'] for k in
                            ('batch', 'canonical_fact', 'alert')}, 'preview_fingerprint': preview['preview_fingerprint']}
    headers = {'Idempotency-Key': case + ':late-early-end'}
    jobs(checked(http.post(url + '/apply', json=body, headers=headers), 202))
    after = snapshot(case)
    assert after['order'] == before['order'] and after['schedule'] == before['schedule']
    assert [(item['entry_type'], item['amount_ntd']) for item in after['ledger']] == [('receipt', bank_amount)]
    assert [(item['status'], item['amount_due_ntd']) for item in after['client']
            if item['obligation_type'] == 'refund'] == [('open', refund_due)]
    assert [str(item['due_date']) for item in after['client']
            if item['obligation_type'] == 'refund'] == ['2026-11-15']
    assert not any(item['obligation_type'] == 'subsidy_return' for item in after['client'])
    assert rows('SELECT finance_import_row_id FROM client_ledger_entries WHERE id=%s',
                (after['ledger'][0]['id'],)) == [{'finance_import_row_id': bid}]
    assert rows('SELECT direction,reconciliation_status FROM finance_import_rows WHERE id=%s', (bid,)) == [
        {'direction': 'incoming', 'reconciliation_status': 'reconciled'},
    ]
    assert checked(http.post(url + '/apply', json=body, headers=headers), 202)['replayed'] is True
    assert snapshot(case) == after
    accounting = checked(http.get(accounting_url))
    assert accounting['scheme'] == 'split'
    assert accounting['subsidy_plan']['events'][-1]['source'] == 'manual'


def test_terminal_sinopac_receipt_keeps_current_shortened_total_after_holiday_change():
    from infrastructure.mysql.holiday_repricing import MySqlHolidayRepricing
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.holiday_maintenance import HolidayCommand, HolidayMaintenanceApplication

    case, _ = new_case()
    bank(case, 12000, 1)
    seed_service(case)
    _seed_older_service_total(case)
    _shorten_matrix_service(case, [f'2026-10-{day:02d}' for day in range(1, 16)], seed_legacy_staleness=True)
    accounting_url = f'/api/v1/finance-import/cases/{case}/accounting'
    assert int(checked(http.get(accounting_url))['case_total_ntd']) == 36000

    before_ledger = snapshot(case)['ledger']
    connection = mysql_adapter.get_connection()
    try:
        repricing = MySqlHolidayRepricing(connection)
        application = HolidayMaintenanceApplication(
            MySqlSchedulingHolidayQuery(connection), lambda: MySqlUnitOfWork(connection), lambda: None,
            repricing, repricing.prepare,
        )
        holiday_date = date(2026, 10, 2)
        command = HolidayCommand('upsert', holiday_date, 'Synthetic holiday', True, holiday_date, holiday_date)
        preview = application.preview(command)
        receipt = application.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
                                    case + ':post-shortening-holiday', 'fixture', 'frozen after payment')
    finally:
        connection.close()

    case_result = next(result for result in receipt.case_results if result.case_no == case)
    assert (case_result.outcome, case_result.case_total_amount) == ('preserved_cash_history', 36000)
    assert snapshot(case)['ledger'] == before_ledger
    assert int(checked(http.get(accounting_url))['case_total_ntd']) == 36000


def test_monthly_advance_settled_root_closed_and_uncompleted_batch_parity_on_mysql(
    monkeypatch: pytest.MonkeyPatch,
):
    from dataclasses import replace

    from fastapi import FastAPI

    from api.dependencies.admin_auth import require_admin
    from api.dependencies.finance_import import get_monthly_accounting_query
    from infrastructure.mysql.accounting_workspace_repository import (
        build_accounting_workspace,
        query_subsidy_payable_handoff,
    )
    from infrastructure.mysql.accounts_payable_export_sources import _staff_payment_route
    from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.access.authentication_session import AdminPrincipal
    from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow

    client = http
    assert client is not None and isinstance(client.app, FastAPI)
    policy_id = 9975
    _record_funding_policy(policy_id, citizen_daily_cap=8)

    def _confirm_advance(case_no: str, key: str):
        plan_url = f'/api/v1/finance-import/cases/{case_no}/accounting/subsidy-plan'
        command = {'scheme': 'advance', 'expected_version': 0}
        preview = checked(client.post(plan_url + '/preview', json=command))
        checked(
            client.post(
                plan_url,
                json={**command, 'preview_fingerprint': preview['preview_fingerprint']},
                headers={'Idempotency-Key': f'{case_no}:{key}'},
            )
        )

    # 1. Completed + fully settled advance case (remaining_ntd == 0)
    # An earlier matrix case creates a double-pay holiday on Oct 2. Keep
    # this settled agreement (pricing and payroll alike) outside that window.
    settled_start = date(2026, 10, 3)
    assert not rows(
        "SELECT holiday_date FROM holidays WHERE holiday_date BETWEEN %s AND %s AND is_double_pay_default=1",
        (settled_start, settled_start + timedelta(days=5)),
    )
    settled_case, _ = new_case(days=6, pricing_policy_id=policy_id, start_on=settled_start)
    settled_staff_id, = seed_service(settled_case, 6, start_on=settled_start)
    _confirm_advance(settled_case, 'settled-adv')
    all_receipts(settled_case)
    complete(settled_case)
    settled_row, = rows(
        "SELECT obligation_identity,amount_due_ntd FROM staff_obligations "
        "WHERE case_no=%s AND staff_id=%s AND status<>'cancelled' "
        "AND obligation_kind='service_pay' AND direction='payable_to_staff'",
        (settled_case, settled_staff_id),
    )
    settled_ob = settled_row['obligation_identity']
    settled_amount = int(settled_row['amount_due_ntd'])
    with mysql_adapter.get_connection() as connection:
        settled_pricing = build_accounting_workspace(connection).query(settled_case)
    fixture_funding = settled_pricing.funding
    assert fixture_funding is not None
    assert fixture_funding.total_ntd == settled_pricing.staff_receivable_ntd == settled_amount == 6 * 8 * 300
    bank_row, _ = stage(
        settled_case, settled_amount, 15, account=h['staff_account'](settled_staff_id),
        sinopac_staff_payout=True,
    )
    # This case verifies monthly reporting after a formal payout, not whether
    # the general bank batch happens to auto-dispatch the source row.
    owner_apply(
        '/api/v1/staff-payables/payout',
        {'finance_import_row_ids': [bank_row], 'obligation_identities': [settled_ob]},
        case=settled_case,
        key=settled_case + ':settled-adv-payout',
        versions={'staff_payables': 'staff_payables_version', 'bank_facts': 'bank_facts_version'},
    )
    assert rows(
        "SELECT event.amount_ntd FROM staff_payout_events event "
        "JOIN staff_payout_obligation_links link ON link.payout_event_id=event.id "
        "WHERE event.finance_import_row_id=%s AND link.obligation_identity=%s",
        (bank_row, settled_ob),
    ) == [{'amount_ntd': settled_amount}]
    assert rows(
        'SELECT balance_ntd FROM staff_payable_projections WHERE obligation_identity=%s',
        (settled_ob,),
    ) == [{'balance_ntd': 0}]

    # 2. Completed + Root-closed advance case (historically_marked=True, remaining_ntd == 0)
    root_case, _ = new_case(days=6, pricing_policy_id=policy_id)
    seed_service(root_case, 6)
    _confirm_advance(root_case, 'root-adv')
    all_receipts(root_case)
    complete(root_case)
    # Mark a historical service fixture, not a regular completed order.
    write("UPDATE orders SET status=%s WHERE case_no=%s",
          (OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED, root_case))
    root_accounting_url = f'/api/v1/finance-import/cases/{root_case}/accounting'
    root_current = checked(client.get(root_accounting_url))
    assert root_current['accounting_close_eligible'] is True
    root_principal = replace(
        AdminPrincipal(1, 'event-matrix', 'Synthetic accounting verifier', 'system_admin'),
        is_root=True,
    )
    with monkeypatch.context() as auth:
        auth.setitem(client.app.dependency_overrides, require_admin, lambda: root_principal)
        checked(
            client.post(
                root_accounting_url + '/historical-marker',
                json={
                    'confirmed_unverifiable': True,
                    'allow_existing_bank_evidence': True,
                    'source_versions': {
                        item['identity']: item['version']
                        for item in root_current['client_items'] + root_current['staff_items']
                    },
                },
                headers={'Idempotency-Key': root_case + ':root-adv-close'},
            )
        )

    # 3. Confirmed advance case still in service (service_completed=False, remaining_ntd > 0)
    future_case, _ = new_case(days=6, pricing_policy_id=policy_id)
    seed_service(future_case, 6)
    _confirm_advance(future_case, 'future-adv')
    # seed_service writes the actual start fixture directly, bypassing its
    # regular payroll synchronization. Materialize the same formal payable.
    with mysql_adapter.get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT IGNORE INTO payroll_case_accounts(case_no) VALUES(%s)", (future_case,))
        PayrollRebuildWorkflow(
            MySqlPayrollRebuildRepository(connection), lambda: MySqlUnitOfWork(connection),
        ).synchronize_in_unit_of_work(
            future_case, actor=ActorContext('event-matrix'),
            key=IdempotencyKey(f'{future_case}:actual-start-payroll-fixture'),
            correlation_id=CorrelationId(f'{future_case}:actual-start-payroll-fixture'),
        )
        with connection.cursor() as cursor:
            sync_unpaid_case_due_dates(cursor, future_case, actor='event-matrix')
        connection.commit()

    target_cases = (settled_case, root_case, future_case)
    with mysql_adapter.get_connection() as connection:
        # The incomplete-service warning belongs to the subsidy handoff;
        # it does not override the ordinary, unsplit staff-payable row.
        future_handoff = query_subsidy_payable_handoff(connection, future_case)
        assert future_handoff.service_completed is False
        assert future_handoff.staff_subsidy_reason == '服務尚未正式結束，補助款尚未交接應付流程。'
        ordinary_ap_row = {'export_amount_ntd': 14400, 'payout_status': 'payable'}
        ap_route = _staff_payment_route(ordinary_ap_row, future_handoff)
        assert ap_route == {**ordinary_ap_row, 'outgoing_bank': '31'}

        batch = get_monthly_accounting_query(build_accounting_workspace(connection))
        assert batch.monthly_cases_batch is not None
        assert batch.advance_route_batch is not None
        single_advance_route = batch.advance_route
        assert single_advance_route is not None
        single = MonthlyAccountingQuery(
            batch.source,
            batch.case_query,
            monthly_case_query=batch.monthly_case_query,
            advance_route=single_advance_route,
        )
        today = date(2026, 12, 31)
        expected = single.query('2026-10', '2026-12', 'all', today=today)
        actual = batch.query('2026-10', '2026-12', 'all', today=today)
        assert actual == expected
        verified_routes = batch.advance_route_batch(target_cases)
        if verified_routes != {c: True for c in target_cases}:
            # Diagnostics are restricted to this synthetic settled obligation.
            settled_handoff = query_subsidy_payable_handoff(connection, settled_case)
            settled_ap = _staff_payment_route(
                {'export_amount_ntd': settled_amount, 'payout_status': 'payable'}, settled_handoff,
            )
            from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource
            from subsystems.finance_import.monthly_accounting import MonthlyAccountingReport

            bank_facts = MySqlMonthlyAccountingSource(connection).case_bank_facts(settled_case)
            settled_bank = [
                {
                    'bank': fact.bank,
                    'direction': fact.direction,
                    'cash_flow': fact.cash_flow,
                    'amount_ntd': fact.amount_ntd,
                }
                for fact in bank_facts if fact.identity == f'bank:{bank_row}'
            ]
            bank_source = rows(
                "SELECT b.format_id,b.direction,b.classification_type,l.allocated_amount_ntd "
                "FROM finance_import_rows b JOIN staff_payout_events e ON e.finance_import_row_id=b.id "
                "JOIN staff_payout_obligation_links l ON l.payout_event_id=e.id "
                "WHERE b.id=%s AND l.obligation_identity=%s",
                (bank_row, settled_ob),
            )

            def _settled_monthly(report: MonthlyAccountingReport):
                return [
                    {
                        'month': month.month, 'kind': 'split' if ':portion:' in item.identity else 'root',
                        'expected_ntd': item.expected_ntd, 'actual_ntd': item.actual_ntd,
                        'remaining_ntd': item.remaining_ntd, 'payout_account': item.payout_account,
                    }
                    for month in report.rows for item in month.items
                    if item.case_no == settled_case and item.staff_id == settled_staff_id
                    and item.direction == 'payable'
                ]

            print("synthetic settled route diagnostics:", {
                'handoff': {
                    key: getattr(settled_handoff, key)
                    for key in ('scheme', 'confirmed', 'full_subsidy', 'subsidy_ntd', 'service_completed',
                                'confirmation_required', 'staff_subsidy_reason')
                },
                'ap_route': (settled_ap.get('outgoing_bank'), settled_ap.get('payout_status')),
                'bank_source': bank_source,
                'monthly_bank': settled_bank,
                'single_verified': single_advance_route(settled_case),
                'batch_verified': verified_routes[settled_case],
                'single_monthly': _settled_monthly(expected),
                'batch_monthly': _settled_monthly(actual),
            })
        assert verified_routes == {c: True for c in target_cases}
        assert {c: single_advance_route(c) for c in target_cases} == {c: True for c in target_cases}

        nov_items = {
            item.case_no: item
            for month in actual.rows if month.month == '2026-11'
            for item in month.items
            if item.case_no in target_cases and item.direction == 'payable' and item.staff_id is not None
        }
        assert nov_items[settled_case].payout_account == 'sinopac'
        assert nov_items[settled_case].remaining_ntd == 0
        assert nov_items[root_case].payout_account == 'sinopac'
        assert nov_items[root_case].remaining_ntd == 0
        assert nov_items[future_case].payout_account == 'sinopac'
        assert nov_items[future_case].remaining_ntd > 0


def test_monthly_sinopac_payout_does_not_classify_another_caregivers_unpaid_obligation():
    from api.dependencies.finance_import import get_monthly_accounting_query
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery
    from subsystems.staff_payables.case_accounting_query import StaffAccountingTransaction

    policy_id = 9976
    _record_funding_policy(policy_id, citizen_daily_cap=8)
    case, _ = new_case(days=6, pricing_policy_id=policy_id)
    staff_a, staff_b = seed_service(case, 6, splits=(4, 2))
    # A posted customer deposit makes this the normal completion path for a
    # case with prior accounting. Its payroll gap backfill creates real
    # payable roots without inventing funding installments for either one.
    deposit, = rows(
        "SELECT amount_due_ntd FROM client_obligations WHERE case_no=%s "
        "AND obligation_type='deposit' AND direction='receivable_from_client' AND status='open'",
        (case,),
    )
    bank(case, int(deposit['amount_due_ntd']), 1)
    assert rows(
        "SELECT 1 AS posted FROM client_ledger_entries WHERE case_no=%s AND entry_type='receipt'",
        (case,),
    ) == [{'posted': 1}]
    complete(case)
    # Positive subsidy with no confirmed routing: neither a self-pay default
    # nor a verified advance plan may decide B's outgoing bank here.
    obligations = {
        row['staff_id']: (row['obligation_identity'], int(row['amount_due_ntd']))
        for row in rows(
            "SELECT staff_id,obligation_identity,amount_due_ntd FROM staff_obligations "
            "WHERE case_no=%s AND status<>'cancelled' "
            "AND obligation_kind='service_pay' AND direction='payable_to_staff'",
            (case,),
        )
    }
    assert set(obligations) == {staff_a, staff_b}
    obligation_a, amount_a = obligations[staff_a]
    obligation_b, amount_b = obligations[staff_b]
    assert amount_a > 0 and amount_b > 0
    assert not rows(
        "SELECT funding_kind FROM staff_obligation_installments WHERE obligation_identity IN (%s,%s)",
        (obligation_a, obligation_b),
    )
    bank_row, _ = stage(case, amount_a, 15, account=h['staff_account'](staff_a), sinopac_staff_payout=True)
    owner_apply(
        '/api/v1/staff-payables/payout',
        {'finance_import_row_ids': [bank_row], 'obligation_identities': [obligation_a]},
        case=case, key=f'{case}:pay-only-caregiver-a',
        versions={'staff_payables': 'staff_payables_version', 'bank_facts': 'bank_facts_version'},
    )

    with mysql_adapter.get_connection() as connection:
        batch = get_monthly_accounting_query(build_accounting_workspace(connection))
        assert batch.monthly_cases_batch is not None
        assert batch.monthly_case_query is not None
        assert batch.advance_route is not None
        assert batch.advance_route_batch is not None
        case_view = batch.monthly_cases_batch((case,))[case]
        assert (case_view.subsidy_ntd or 0) > 0 and not case_view.full_subsidy
        assert case_view.scheme != 'direct'
        assert all(not item.funding_portions for item in case_view.staff_items)
        assert batch.advance_route_batch((case,)) == {case: False}
        payout_transactions = [
            (entry.item_identity, entry.bank, entry.amount_ntd)
            for entry in case_view.transactions
            if isinstance(entry, StaffAccountingTransaction) and entry.kind == 'payout'
        ]
        assert payout_transactions == [(obligation_a, 'sinopac', amount_a)]

        single = MonthlyAccountingQuery(
            batch.source, batch.case_query,
            monthly_case_query=batch.monthly_case_query, advance_route=batch.advance_route,
        )
        today = date(2026, 12, 31)
        actual = batch.query('2026-10', '2026-12', 'all', today=today)
        expected = single.query('2026-10', '2026-12', 'all', today=today)
        assert actual == expected
        payables = {
            item.identity: (item.actual_ntd, item.remaining_ntd, item.payout_account)
            for month in actual.rows for item in month.items
            if item.case_no == case and item.direction == 'payable' and item.staff_id is not None
        }
        assert payables == {
            obligation_a: (amount_a, 0, 'sinopac'),
            obligation_b: (0, amount_b, None),
        }


def test_roc_116_eligible_new_case_auto_defaults_to_advance_and_allows_direct_switch():
    from infrastructure.mysql.automatic_client_accounting import ensure_default_advance_subsidy_plan
    from infrastructure.mysql.order_terms_read_model import load_calculable_client_finance_facts, select_order

    assert http is not None
    policy_id = 9980
    _record_funding_policy(policy_id, citizen_daily_cap=8)

    # 1. Eligible ROC 116 case -> auto-seeded to advance (version=1)
    c116, _ = new_case(case_no='116000001', identity='一般市民', days=30, hours=8, pricing_policy_id=policy_id)
    acc116 = checked(http.get(f'/api/v1/finance-import/cases/{c116}/accounting'))
    assert acc116['scheme'] == 'advance'
    assert acc116['subsidy_plan']['version'] == 1
    assert acc116['subsidy_plan']['events'][0]['scheme'] == 'advance'
    assert acc116['subsidy_plan']['events'][0]['actor'] == 'system_default'
    assert acc116['subsidy_plan']['events'][0]['source'] == 'manual'

    # Idempotent replay does not insert duplicate subsidy_plan events.
    with mysql_adapter.get_connection() as connection:
        with connection.cursor() as cursor:
            order = select_order(cursor, c116, lock=True)
            facts, _ = load_calculable_client_finance_facts(cursor, order, lock=True)
            assert ensure_default_advance_subsidy_plan(cursor, c116, facts=facts) is False
        connection.commit()
    assert checked(http.get(f'/api/v1/finance-import/cases/{c116}/accounting/subsidy-plan'))['version'] == 1

    # Admin can still manually switch from default advance (version=1) to direct (version=2).
    plan_url = f'/api/v1/finance-import/cases/{c116}/accounting/subsidy-plan'
    direct_cmd = {'scheme': 'direct', 'expected_version': 1}
    preview = checked(http.post(plan_url + '/preview', json=direct_cmd))
    assert not preview['blocker'], preview
    applied = checked(
        http.post(
            plan_url,
            json={**direct_cmd, 'preview_fingerprint': preview['preview_fingerprint']},
            headers={'Idempotency-Key': f'{c116}:switch-direct'},
        )
    )
    assert applied['applied_version'] == 2
    assert checked(http.get(f'/api/v1/finance-import/cases/{c116}/accounting'))['scheme'] == 'direct'

    # 2. ROC 116 full-subsidy case -> NOT seeded with advance
    c116_full, _ = new_case(case_no='116000002', identity='補助市民', days=10, hours=8, pricing_policy_id=policy_id)
    assert checked(http.get(f'/api/v1/finance-import/cases/{c116_full}/accounting/subsidy-plan'))['version'] == 0

    # 3. ROC 116 non-citizen (A116001) -> NOT seeded with advance
    c116_nc, _ = new_case(case_no='A116001', identity='非市民', days=10, hours=8, pricing_policy_id=policy_id)
    assert checked(http.get(f'/api/v1/finance-import/cases/{c116_nc}/accounting/subsidy-plan'))['version'] == 0

    # 4. ROC 115 eligible case -> preserves original unconfirmed behavior
    c115, _ = new_case(case_no='115000999', identity='一般市民', days=30, hours=8, pricing_policy_id=policy_id)
    assert checked(http.get(f'/api/v1/finance-import/cases/{c115}/accounting/subsidy-plan'))['version'] == 0
