"""Synthetic localhost evidence through real HTTP, writers and MySQL transactions."""

from argparse import Namespace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import os
import json
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pymysql
import pytest

from api.dependencies.admin_auth import require_system_admin
from api.routes.accounting_pricing import router as pricing_router
from api.routes.case_architecture_bootstrap import router as bootstrap_router
from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.pricing_configuration_repository import bind_initial_pricing, CASE_PRICING_FACTS_SQL
from infrastructure.mysql.case_category_query import CASE_CATEGORY_SQL
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from subsystems.access.authentication_session import AdminPrincipal

pytestmark = pytest.mark.skipif(os.getenv("PRICING_MYSQL") != "1", reason="explicit disposable localhost pricing qualification")


@pytest.fixture(scope="module")
def database():
    config = mysql_adapter._database_config_from_environment()
    assert config["host"] in {"127.0.0.1", "localhost"}
    assert os.getenv("APP_ENV", "development") == "development"
    name = "lu_test_pricing_" + uuid4().hex[:12]
    bootstrap(Namespace(**{key: config[key] for key in ("host", "port", "user", "password")}, database=name, confirm_database=name))
    old = mysql_adapter.DB_CONFIG.copy()
    mysql_adapter.DB_CONFIG.update({**config, "database": name})
    try:
        yield name
    finally:
        mysql_adapter.DB_CONFIG.clear()
        mysql_adapter.DB_CONFIG.update(old)
        assert name.startswith("lu_test_pricing_")
        server = {key: value for key, value in config.items() if key != "database"}
        connection = pymysql.connect(**server)
        with connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE `{name}`")
        connection.close()


def test_historical_accounting_all_months_reporting_bound_under_strict_mysql(database):
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource
    from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery

    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION sql_mode = 'STRICT_TRANS_TABLES,NO_ZERO_DATE,NO_ZERO_IN_DATE'")
        source = MySqlMonthlyAccountingSource(connection)
        query = MonthlyAccountingQuery(source, lambda _: ())
        query.receivables(None, "all")
        with connection.cursor() as cursor:
            cursor.execute("SHOW WARNINGS")
            assert cursor.fetchall() == ()
    finally:
        connection.close()


@pytest.fixture(scope="module")
def client(database):
    app = FastAPI()
    app.include_router(pricing_router)
    app.include_router(bootstrap_router)
    from api.dependencies.admin_auth import require_admin
    from api.routes.finance_statement_workspace import router as statement_router
    from api.routes.historical_service_accounting import router as historical_router

    app.include_router(statement_router, prefix="/api/v1/finance-import")
    app.include_router(historical_router)
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(
        id=None, username="pricing-test", display_name="Synthetic pricing test", role="system_admin",
    )
    app.dependency_overrides[require_system_admin] = lambda: AdminPrincipal(id=None, username="pricing-test", display_name="Synthetic pricing test", role="system_admin")
    with TestClient(app) as client:
        yield client


def post(client, path, body, key):
    response = client.post(path, json=body, headers={"Idempotency-Key": key, "X-Correlation-ID": key})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def policy():
    def identity(name, rule, cap, rate, excess=None):
        return {"identity_name": name, "rule": rule, "subsidy_hours": cap,
            "client": {"covered": rate, "excess": excess or rate}, "payroll": {"covered": rate, "excess": excess or rate}}
    return {"effective_on": (date.today() - timedelta(days=1)).isoformat(),
        "identities": [identity("一般市民", "citizen", 40, 300), identity("補助市民", "social", 120, 350, 300), identity("非市民", "non_citizen", 0, 320), identity("新增補助市民身分", "social", 100, 340, 290)],
        "twins_client": {"covered": 450, "excess": 400}, "twins_payroll": {"covered": 450, "excess": 410}}


def seed_case(case_no, identity="補助市民"):
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type,created_at) VALUES(%s,'Synthetic Pricing Client',%s,'連續服務','2026-10-01')", (case_no, identity))
            client_id = cursor.lastrowid
            cursor.execute("INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,service_days,service_hours_per_day,floor_fee,requires_cooking,service_start_time,service_end_time,service_end_day_offset) VALUES(%s,%s,'洽談中',0,'2026-10-01',20,8,0,0,'09:00:00','17:00:00',0)", (case_no, client_id))
            cursor.execute("INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) VALUES(%s,'admin_manual',%s)", (case_no, '{"特殊計費:胎數":"單胞胎"}'))
            bind_initial_pricing(cursor, case_no)
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize(('survey_count', 'corrections', 'hourly_rate'), [
    (None, {}, 300),
    (None, {'multi_birth_count': None}, 300),
    ('雙胞胎', {'multi_birth_count': ' \t '}, 450),
    ('單胞胎', {'multi_birth_count': '雙胞胎'}, 450),
], ids=['missing', 'null', 'blank-inherits-twins', 'explicit-twins'])
def test_historical_accounting_terms_pricing_with_unrecorded_birth_count(
    client, survey_count, corrections, hourly_rate,
):
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing
    from infrastructure.mysql.order_terms_read_model import select_order
    from tests.domains.orders.subsystems.orders.integration.test_order_terms_empty_service_time_disposable_mysql import (
        _client,
        _seed,
    )

    revision = client.get('/api/v1/accounting-pricing').json()['data']['revision']
    case_no = 'terms-birth-' + uuid4().hex[:12]
    bound = post(client, '/api/v1/accounting-pricing/policies', {
        'policy': policy(), 'expected_revision': revision,
    }, case_no + ':policy')['revision']
    survey = {} if survey_count is None else {'特殊計費:胎數': survey_count}
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        _seed(connection, empty_service_time=False, case_no=case_no)
        cursor.execute("UPDATE clients SET service_type='連續服務' WHERE case_no=%s", (case_no,))
        cursor.execute('UPDATE orders SET pricing_policy_id=%s WHERE case_no=%s', (bound, case_no))
        cursor.execute(
            "INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) VALUES(%s,'admin_manual',%s)",
            (case_no, json.dumps(survey)),
        )
        if corrections:
            cursor.execute(
                "INSERT INTO beclass_record_correction_states "
                "(beclass_record_id,aggregate_version,effective_values_json,updated_by) VALUES(%s,1,%s,'synthetic')",
                (cursor.lastrowid, json.dumps(corrections)),
            )
        connection.commit()

    with mysql_adapter.get_connection() as connection, _client(connection) as terms_client:
        path = f'/api/v1/orders/{case_no}/terms'
        queried = terms_client.get(path)
        assert queried.status_code == 200, queried.text
        query = queried.json()['data']
        proposed = {
            **query['terms'],
            'service_time': {'start_time': '09:30:00', 'end_time': '17:30:00', 'end_day_offset': 0},
        }
        preview = post(terms_client, path + '/preview', {'proposed_terms': proposed}, case_no + ':preview')
        receipt = post(terms_client, path + '/apply', {
            'proposed_terms': proposed,
            'expected_order_version': query['order_version'],
            'expected_scheduling_version': query['scheduling_version'],
            'expected_client_finance_version': preview['client_finance_version'],
            'expected_payroll_version': preview['payroll_version'],
            'preview_fingerprint': preview['preview_fingerprint'],
            'requires_formal_apply': preview['requires_formal_apply'],
            'reason': 'Change the service time without recording a birth count',
        }, case_no + ':apply')
        assert receipt['order_version'] == query['order_version'] + 1
        assert terms_client.get(path).json()['data']['terms'] == proposed
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        terms = load_case_pricing(cursor, select_order(cursor, case_no, lock=False))
        assert terms.client.covered == terms.payroll.covered == hourly_rate
        cursor.execute(
            "SELECT b.survey_details,s.effective_values_json FROM beclass_records b "
            "LEFT JOIN beclass_record_correction_states s ON s.beclass_record_id=b.id WHERE b.bound_case_no=%s",
            (case_no,),
        )
        row = cursor.fetchone()
        assert json.loads(row['survey_details']) == survey
        stored = row['effective_values_json']
        assert (json.loads(stored) if stored else {}) == corrections


def seed_historical_accounting_case(case_no, identity, hours, cap, *, with_staff=False):
    """Synthetic adopted history with no client obligations, payments or general terms."""
    seed_case(case_no, identity)
    connection = mysql_adapter.get_connection()
    staff_assignment = None
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET status='歷史訂單－服務完成',service_days=%s,"
                "actual_end_date='2026-10-20',end_date='2026-10-20',lifecycle_version=1,"
                "pricing_policy_id=NULL,pricing_override_event_id=NULL "
                "WHERE case_no=%s", (hours // 8, case_no),
            )
            cursor.execute('INSERT INTO client_finance_accounts(case_no) VALUES(%s)', (case_no,))
            if with_staff:
                cursor.execute("INSERT INTO staff(name) VALUES('Synthetic Historical Staff')")
                staff_id = cursor.lastrowid
                cursor.execute("INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,assigned_start_date,"
                               "assigned_end_date,status) VALUES(%s,%s,1,'2026-10-01','2026-10-20','completed')", (case_no, staff_id))
                staff_assignment = (staff_id, cursor.lastrowid)
            cursor.execute(
                "INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,"
                "actor,business_date,expected_version,idempotency_key,facts_snapshot) "
                "VALUES(%s,'historical_order_adoption','洽談中','歷史訂單－服務完成',"
                "'synthetic','2026-10-20',0,%s,'{}')", (case_no, case_no + ':lifecycle'),
            )
            lifecycle_event = cursor.lastrowid
            cursor.execute(
                "INSERT INTO historical_order_adoption_receipts(idempotency_key,command_fingerprint,"
                "source_event_identity,source_fingerprint,preview_fingerprint,case_no,outcome,"
                "expected_version,resulting_version,lifecycle_event_id,assignment_count,result_snapshot,"
                "actor,reason,correlation_id) VALUES(%s,%s,%s,%s,%s,%s,'adopted',0,1,%s,%s,'{}',"
                "'synthetic','historical accounting query fixture',%s)",
                (case_no + ':adopt', 'a' * 64, case_no + ':source', 'b' * 64, 'c' * 64,
                 case_no, lifecycle_event, int(with_staff), case_no + ':correlation'),
            )
            if staff_assignment is not None:
                staff_id, assignment_id = staff_assignment
                cursor.execute("INSERT INTO historical_order_pairing_evidence(receipt_id,caregiver_ordinal,staff_name,staff_id,"
                               "resolution,source_start_date,source_end_date,assignment_id,issue_codes) "
                               "VALUES(%s,1,'Synthetic Historical Staff',%s,'assignment_candidate','2026-10-01','2026-10-20',%s,'[]')",
                               (cursor.lastrowid, staff_id, assignment_id))
            if cap is not None:
                payload = {'identity_name': identity, 'rule': 'social' if identity == '補助市民' else 'citizen',
                           'subsidy_hours': cap, 'client': {'covered': 350, 'excess': 300},
                           'payroll': {'covered': 350, 'excess': 300}}
                cursor.execute(
                    "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                    "VALUES(%s,1,%s,'synthetic','bound historical limit',UTC_TIMESTAMP(6))",
                    (case_no, json.dumps(payload)),
                )
                cursor.execute('UPDATE orders SET pricing_override_event_id=%s,pricing_revision=1 WHERE case_no=%s',
                               (cursor.lastrowid, case_no))
        connection.commit()
    finally:
        connection.close()
    return staff_assignment


@pytest.mark.parametrize('floor,paid', [(7500, True), (0, True), (0, False)])
def test_historical_accounting_advance_recovery_and_full_coverage_guard(database, floor, paid):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace, query_subsidy_payable_handoff
    from infrastructure.mysql.accounts_payable_export_sources import MySqlClientRefundExportSource
    from subsystems.finance_import.accounting_workspace import ArrangementNotReady

    case = 'hist-advance-' + uuid4().hex[:12]
    seed_historical_accounting_case(case, '補助市民', 40, 120)
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET floor_fee=%s WHERE case_no=%s", (floor, case))
        cursor.execute(
            "UPDATE case_pricing_events SET pricing_json=JSON_SET(pricing_json,"
            "'$.client.covered',300,'$.payroll.covered',300) WHERE case_no=%s", (case,),
        )
        if paid:
            for stage, amount in (('deposit', floor), ('first', 12000)):
                if not amount:
                    continue
                identity = f'{case}:{stage}'
                cursor.execute(
                    "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,"
                    "event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,"
                    "expected_account_version,idempotency_key,actor,reason) "
                    "VALUES(%s,%s,%s,'receivable_from_client','established',0,%s,'2026-10-20',%s,0,%s,'test','fixture')",
                    (identity, case, stage, amount, identity + ':source', identity + ':event'),
                )
                cursor.execute(
                    "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,"
                    "amount_due_ntd,due_date,status,current_event_id,projection_version) "
                    "VALUES(%s,%s,%s,'receivable_from_client',0,'2026-10-20','settled',%s,0)",
                    (identity, case, stage, cursor.lastrowid),
                )
                cursor.execute(
                    "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
                    "reconciliation_reference,idempotency_key,actor,reason) "
                    "VALUES(%s,'receipt',%s,'2026-10-20',%s,%s,'test','fixture')",
                    (case, amount, identity + ':receipt', identity + ':receipt'),
                )
                cursor.execute(
                    'INSERT INTO client_ledger_obligation_allocations'
                    '(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,1)',
                    (cursor.lastrowid, identity, amount),
                )
        connection.commit()
        workspace = build_accounting_workspace(connection)
        before = workspace.query(case)
        if not paid:
            assert before.full_subsidy_eligibility is True
            assert workspace.preview_subsidy_plan(case, 'advance', 0).blocker == 'full_subsidy_advance_not_allowed'
            with pytest.raises(ArrangementNotReady):
                workspace.save_subsidy_plan(case, 'advance', 0, case + ':blocked', 'test')
            return
        if floor:
            assert before.full_subsidy_eligibility is False
            assert 'historical_client_cash_requires_review' not in before.accounting_pending_reasons
        assert before.scheme_case_total_ntd == floor + 12000
        assert before.subsidy_ntd == 12000
        workspace.state.append_subsidy_plan(case, 1, 'advance', 'test', case + ':legacy-choice')
        connection.commit()
        preview = workspace.preview_subsidy_plan(case, 'advance', 1)
        assert preview.blocker is None and len(preview.payables) == 1, preview
        workspace.save_subsidy_plan(case, 'advance', 1, case + ':restore', 'test', preview.fingerprint.value)
        assert not workspace.preview_subsidy_plan(case, 'advance', 2).payables
        after = workspace.query(case)
        assert 'historical_client_cash_requires_review' not in after.accounting_pending_reasons
        refund, = [item for item in after.client_items if item.obligation_type == 'subsidy_return']
        assert refund.expected_ntd == refund.remaining_ntd == 12000
        cursor.execute(
            "INSERT INTO client_refund_recipient_snapshots"
            "(refund_obligation_identity,case_no,bank_code,bank_account,source_kind) "
            "VALUES(%s,%s,'0040000','00000000123456','synthetic-acceptance')",
            (refund.identity, case),
        )
        source = MySqlClientRefundExportSource(connection, case_query=lambda no: query_subsidy_payable_handoff(connection, no))
        exported, = [item for item in source.load(date(2026, 12, 15)) if item.case_no == case]
        assert exported.refund_type == 'subsidy_return' and exported.amount.amount == 12000 and exported.payable


def save_historical_accounting_contract(key, envelope):
    destination = os.getenv('HISTORICAL_ACCOUNTING_CONTRACT_PATH')
    if not destination:
        return
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    payload[key] = envelope
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')


@pytest.mark.parametrize('identity,hours,cap,eligibility', [
    ('補助市民', 80, 120, True), ('原住民', 80, 80, True),
    ('補助市民', 128, 120, False), ('補助市民', 80, None, True),
    ('補助市民', 128, None, False), ('原住民', 80, None, True),
    ('一般市民', 80, 120, False),
])
def test_historical_accounting_query_http_reads_real_eligibility_without_writing(database, identity, hours, cap, eligibility):
    from api.dependencies.admin_auth import require_admin
    from api.dependencies.finance_import import get_accounting_workspace
    from api.routes.finance_statement_workspace import router as accounting_router
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

    case_no = 'history-read-' + uuid4().hex[:12]
    seed_historical_accounting_case(case_no, identity, hours, cap)
    connection = mysql_adapter.get_connection()
    try:
        def snapshot():
            with connection.cursor() as cursor:
                result = {}
                for table in ('client_obligations', 'client_ledger_entries', 'client_obligation_events',
                              'staff_obligations', 'staff_obligation_events', 'order_lifecycle_state_events',
                              'historical_order_adoption_receipts', 'client_payment_terms', 'orders'):
                    cursor.execute(f'SELECT * FROM {table} WHERE case_no=%s', (case_no,))
                    result[table] = cursor.fetchall()
                for table in ('staff_payout_events', 'staff_payout_obligation_links', 'client_ledger_obligation_allocations',
                              'line_notification_source_events', 'line_notification_decisions', 'line_notification_intents'):
                    cursor.execute(f'SELECT * FROM {table}')
                    result[table] = cursor.fetchall()
                return result

        before = snapshot()
        terms = query_case_payment_terms(connection, case_no)
        assert terms.full_subsidy_eligibility is eligibility
        assert terms.historical_stages and not terms.zero_stages
        app = FastAPI()
        app.include_router(accounting_router)
        app.dependency_overrides[require_admin] = lambda: object()
        app.dependency_overrides[get_accounting_workspace] = lambda: build_accounting_workspace(connection)
        with TestClient(app) as http:
            response = http.get(f'/cases/{case_no}/accounting')
        assert response.status_code == 200, response.text
        data = response.json()['data']
        assert data['historical_stages'] is True
        assert data['full_subsidy_eligibility'] is eligibility
        priced_full_subsidy = eligibility is True and cap is not None
        assert data['full_subsidy'] is priced_full_subsidy
        assert data['client_items'] == [] and data['zero_stages'] == []
        assert data['staff_items'] == [] and data['staff_receivable_ntd'] is None
        assert data['customer_amount_ntd'] == (0 if priced_full_subsidy else None)
        assert data['receivable_ntd'] is None and data['payable_ntd'] is None
        if cap is None:
            assert terms.funding is None and data['subsidy_ntd'] is None
            assert 'historical_subsidy_limit_missing' not in data['accounting_pending_reasons']
        if priced_full_subsidy:
            save_historical_accounting_contract('main_case' if identity == '補助市民' else 'exact_cap', response.json())
        assert snapshot() == before
    finally:
        connection.close()


@pytest.mark.parametrize('source', ['unknown_period', 'same_period_multiple', 'unallocated', 'partial_reversal', 'manual_subsidy'])
def test_historical_accounting_conflicts_preserve_original_identity_cash_dates_and_balances(database, source):
    from api.dependencies.admin_auth import require_admin
    from api.dependencies.finance_import import get_accounting_workspace
    from api.routes.finance_statement_workspace import router as accounting_router
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    case_no = 'history-money-' + uuid4().hex[:12]
    seed_historical_accounting_case(case_no, '補助市民', 80, 120)
    connection = mysql_adapter.get_connection()
    identities = []
    try:
        with connection.cursor() as cursor:
            if source == 'manual_subsidy':
                cursor.execute("INSERT INTO government_subsidy_amount_controls(case_no,period_year,amount_mode,computed_ntd,effective_ntd) "
                               "VALUES(%s,2026,'manual',28000,27000)", (case_no,))
            elif source != 'unallocated':
                for ordinal in range(2 if source == 'same_period_multiple' else 1):
                    identity = f'{case_no}:original:{ordinal}'
                    identities.append(identity)
                    stage = 'first' if source == 'same_period_multiple' else 'adjustment'
                    cursor.execute(
                        "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
                        "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
                        "idempotency_key,actor,reason) VALUES(%s,%s,%s,'receivable_from_client','established',0,1000,"
                        "'2025-12-31',%s,0,%s,'synthetic','original historical amount')",
                        (identity, case_no, stage, identity + ':source', identity + ':establish'),
                    )
                    event = cursor.lastrowid
                    cursor.execute(
                        "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
                        "due_date,status,current_event_id,projection_version) VALUES(%s,%s,%s,'receivable_from_client',"
                        "1000,'2025-12-31','open',%s,0)", (identity, case_no, stage, event),
                    )
            if source in {'unallocated', 'partial_reversal'}:
                cursor.execute(
                    "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
                    "idempotency_key,actor,reason) VALUES(%s,'receipt',400,'2025-12-20',%s,%s,'synthetic','original receipt')",
                    (case_no, case_no + ':receipt', case_no + ':receipt'),
                )
                entry = cursor.lastrowid
                if source == 'partial_reversal':
                    cursor.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) '
                                   'VALUES(%s,%s,400,1)', (entry, identities[0]))
                    cursor.execute(
                        "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
                        "idempotency_key,actor,reason,reversal_of_entry_id) VALUES(%s,'reversal',100,'2025-12-21',"
                        "%s,%s,'synthetic','partial receipt reversal',%s)",
                        (case_no, case_no + ':reverse', case_no + ':reverse', entry),
                    )
                    cursor.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) '
                                   'VALUES(%s,%s,100,1)', (cursor.lastrowid, identities[0]))
                    cursor.execute('UPDATE client_obligations SET amount_due_ntd=700 WHERE obligation_identity=%s', (identities[0],))
        connection.commit()

        def snapshot():
            with connection.cursor() as cursor:
                result = {}
                for table in ('client_obligations', 'client_obligation_events', 'client_ledger_entries', 'staff_obligations',
                              'order_lifecycle_state_events', 'government_subsidy_amount_controls', 'orders'):
                    cursor.execute(f'SELECT * FROM {table} WHERE case_no=%s', (case_no,))
                    result[table] = cursor.fetchall()
                cursor.execute('SELECT x.* FROM client_ledger_obligation_allocations x JOIN client_ledger_entries l '
                               'ON l.id=x.ledger_entry_id WHERE l.case_no=%s ORDER BY l.id,x.allocation_ordinal', (case_no,))
                result['allocations'] = cursor.fetchall()
                for table in ('staff_payout_events', 'staff_payout_obligation_links', 'line_notification_source_events',
                              'line_notification_decisions', 'line_notification_intents'):
                    cursor.execute(f'SELECT * FROM {table}')
                    result[table] = cursor.fetchall()
                return result

        before = snapshot()
        app = FastAPI()
        app.include_router(accounting_router)
        app.dependency_overrides[require_admin] = lambda: object()
        app.dependency_overrides[get_accounting_workspace] = lambda: build_accounting_workspace(connection)
        with TestClient(app) as http:
            response = http.get(f'/cases/{case_no}/accounting')
        assert response.status_code == 200, response.text
        data = response.json()['data']
        assert data['full_subsidy_eligibility'] is True
        assert data['full_subsidy'] is False and data['scheme_conflict'] is True
        assert data['scheme'] == 'unknown' and data['accounting_pending_reasons']
        assert [item['identity'] for item in data['client_items']] == identities
        for item in data['client_items']:
            assert item['due_date'] == '2025-12-31'
            assert item['expected_ntd'] == 1000
            assert item['source_event_identity'] == item['identity'] + ':source'
        if source == 'same_period_multiple':
            assert [item['payment_stage'] for item in data['client_items']] == ['first', 'first']
            assert data['customer_amount_ntd'] == 2000
        elif source == 'unknown_period':
            assert data['client_items'][0]['payment_stage'] is None
        elif source == 'unallocated':
            assert data['client_items'] == []
            assert data['transactions'][0]['item_identity'] == 'unallocated'
            assert data['transactions'][0]['amount_ntd'] == 400
            assert data['transactions'][0]['occurred_on'] == '2025-12-20'
        elif source == 'partial_reversal':
            assert data['client_items'][0]['actual_ntd'] == 300
            assert data['client_items'][0]['remaining_ntd'] == 700
            assert [row['amount_ntd'] for row in data['transactions']] == [400, -100]
        else:
            assert data['subsidy_ntd'] == 27000
        if source == 'partial_reversal':
            save_historical_accounting_contract('conflict', response.json())
        assert snapshot() == before
    finally:
        connection.close()


def _historical_original_obligation(cursor, case_no, identity, *, payable=False, amount=1000, version=0, status='open',
                                   original_amount=1000, obligation_type=None):
    kind = obligation_type or ('refund' if payable else 'adjustment')
    direction = 'payable_to_client' if payable else 'receivable_from_client'
    cursor.execute(
        "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
        "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
        "idempotency_key,actor,reason) VALUES(%s,%s,%s,%s,'established',0,%s,'2025-12-31',%s,0,%s,'synthetic','original source')",
        (identity, case_no, kind, direction, original_amount, identity + ':source', identity + ':establish'),
    )
    event = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
        "due_date,status,current_event_id,projection_version) VALUES(%s,%s,%s,%s,%s,'2025-12-31',%s,%s,%s)",
        (identity, case_no, kind, direction, amount, status, event, version),
    )


@pytest.mark.parametrize('reversed_receipt', [False, True])
def test_historical_accounting_does_not_reclassify_formal_receipt_overage_as_unallocated(database, reversed_receipt):
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting

    case_no = 'history-surplus-' + uuid4().hex[:12]
    seed_historical_accounting_case(case_no, '補助市民', 80, 120)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            original, refund = case_no + ':original', case_no + ':refund'
            _historical_original_obligation(cursor, case_no, original, amount=0, status='settled')
            _historical_original_obligation(cursor, case_no, refund, payable=True, amount=200)
            cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,direction,bank_references,warnings,raw_payload,classification_type) VALUES(%s,'sinopac','2025-12-20',1200,'incoming','{}','[]','{}','client_receipt')", (uuid4().hex + uuid4().hex,))
            bank_id = cursor.lastrowid
            cursor.execute("INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,%s,'receipt',1200,'2025-12-20',%s,%s,'synthetic','original receipt')", (case_no, bank_id, case_no + ':receipt', case_no + ':receipt'))
            receipt_id = cursor.lastrowid
            cursor.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,1000,1)', (receipt_id, original))
            cursor.execute("INSERT INTO client_receipt_overage_dispositions(case_no,finance_import_row_id,receipt_ledger_entry_id,receivable_obligation_identity,refund_obligation_identity,overage_amount_ntd,settlement_identity,idempotency_key,actor,reason) VALUES(%s,%s,%s,%s,%s,200,%s,%s,'synthetic','formal surplus refund')", (case_no, bank_id, receipt_id, original, refund, 'd' * 64, case_no + ':overage'))
            if reversed_receipt:
                cursor.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason,reversal_of_entry_id) VALUES(%s,'reversal',1200,'2025-12-21',%s,%s,'synthetic','receipt reversed',%s)", (case_no, case_no + ':reverse', case_no + ':reverse', receipt_id))
                cursor.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,1000,1)', (cursor.lastrowid, original))
        connection.commit()
        items, transactions = query_case_accounting(connection, case_no)
        unallocated = [row for row in transactions if row.item_identity == 'unallocated']
        if reversed_receipt:
            assert [row.amount_ntd for row in unallocated] == [200, -200]
            assert next(item for item in items if item.identity == original).actual_ntd == 0
        else:
            assert unallocated == []
            assert next(item for item in items if item.identity == original).actual_ntd == 1200
    finally:
        connection.close()


@pytest.mark.parametrize('allocated', [False, True])
def test_historical_accounting_preserves_refund_and_refund_reversal_kinds(database, allocated):
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting

    case_no = 'history-refund-' + uuid4().hex[:12]
    seed_historical_accounting_case(case_no, '補助市民', 80, 120)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            identity = case_no + ':refund'
            if allocated:
                _historical_original_obligation(cursor, case_no, identity, payable=True, amount=700)
            cursor.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,'refund',400,'2025-12-20',%s,%s,'synthetic','original refund')", (case_no, case_no + ':refund', case_no + ':refund'))
            refund_id = cursor.lastrowid
            if allocated:
                cursor.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,400,1)', (refund_id, identity))
            cursor.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason,reversal_of_entry_id) VALUES(%s,'refund_reversal',100,'2025-12-21',%s,%s,'synthetic','refund returned',%s)", (case_no, case_no + ':return', case_no + ':return', refund_id))
            if allocated:
                cursor.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,100,1)', (cursor.lastrowid, identity))
        connection.commit()
        items, transactions = query_case_accounting(connection, case_no)
        assert [(row.kind, row.amount_ntd) for row in transactions] == [('refund', 400), ('refund_reversal', -100)]
        assert all(row.item_identity == (identity if allocated else 'unallocated') for row in transactions)
        if allocated:
            assert items[0].actual_ntd == 300 and items[0].remaining_ntd == 700
    finally:
        connection.close()


def test_historical_accounting_monthly_cash_counts_customer_refund_return_through_mysql(database):
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource
    from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery

    case_no = "history-refund-bank-return-" + uuid4().hex[:12]
    seed_historical_accounting_case(case_no, "補助市民", 80, 120)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            # Persist the same source/lineage shape as the refund-return and generic reversal writers.
            def bank_row(direction, credit, debit, day):
                cursor.execute(
                    "INSERT INTO finance_import_rows"
                    "(dedup_fingerprint,format_id,transaction_date,credit,debit,direction,bank_references,warnings,raw_payload,reconciliation_status) "
                    "VALUES(%s,'sinopac',%s,%s,%s,%s,'{}','[]','{}','reconciled')",
                    (uuid4().hex + uuid4().hex, day, credit, debit, direction),
                )
                return cursor.lastrowid

            def entry(entry_type, amount, day, bank_id, target=None):
                key = case_no + ":" + day
                cursor.execute(
                    "INSERT INTO client_ledger_entries"
                    "(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason,reversal_of_entry_id) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,'synthetic','monthly refund return case',%s)",
                    (case_no, bank_id, entry_type, amount, day, key, key, target),
                )
                return cursor.lastrowid

            refund_bank = bank_row("outgoing", 0, 400, "2032-02-01")
            return_bank = bank_row("incoming", 400, 0, "2032-02-02")
            refund = entry("refund", 400, "2032-02-01", refund_bank)
            entry("refund_reversal", 400, "2032-02-02", return_bank, refund)
            ledger_only = entry("refund", 900, "2032-02-03", None)
            entry("refund_reversal", 900, "2032-02-04", None, ledger_only)
        connection.commit()

        source = MySqlMonthlyAccountingSource(connection)

        class ThisCaseSource(MySqlMonthlyAccountingSource):
            def case_categories(self):
                return {case_no: "subsidy"}

            def reporting_cases(self, start, end):
                return ()

            def prior_receivable_cases(self, before):
                return ()

        query = MonthlyAccountingQuery(ThisCaseSource(connection), lambda _: pytest.fail("no due rows in this case"))
        monthly = query.query("2032-02", "2032-02", "subsidy", today=date(2032, 2, 28)).rows[0]
        assert monthly.cash_in_ntd == monthly.cash_out_ntd == 400
        assert monthly.cash_by_flow is not None and monthly.cash_by_flow["RS"] == 0
        assert {fact.identity for fact in monthly.bank_facts} == {f"bank:{refund_bank}", f"bank:{return_bank}"}
        assert {fact.identity: fact.cash_flow for fact in source.case_bank_facts(case_no)} == {
            f"bank:{refund_bank}": "RS", f"bank:{return_bank}": None,
        }
    finally:
        connection.close()


def test_historical_accounting_keeps_over_refund_and_recovery_collection_in_their_formal_grains(database):
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting

    case_no = 'history-recovery-' + uuid4().hex[:12]
    seed_historical_accounting_case(case_no, '補助市民', 80, 120)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            original, recovery = case_no + ':refund', case_no + ':recovery'
            _historical_original_obligation(cursor, case_no, original, payable=True, amount=0, status='settled')
            cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,bank_references,warnings,raw_payload,classification_type) VALUES(%s,'sinopac','2025-12-20',1200,'outgoing','{}','[]','{}','client_refund')", (uuid4().hex + uuid4().hex,))
            bank_id = cursor.lastrowid
            cursor.execute("INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,%s,'refund',1200,'2025-12-20',%s,%s,'synthetic','formal refund')", (case_no, bank_id, case_no + ':refund', case_no + ':refund'))
            refund_id = cursor.lastrowid
            cursor.execute('INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,1000,1)', (refund_id, original))
            cursor.execute("INSERT INTO client_over_refund_recoveries(recovery_identity,case_no,finance_import_row_id,refund_ledger_entry_id,refund_obligation_identity,amount_due_ntd,status,idempotency_key,actor,reason,projection_version) VALUES(%s,%s,%s,%s,%s,50,'open',%s,'synthetic','formal recovery',1)", (recovery, case_no, bank_id, refund_id, original, recovery + ':establish'))
            cursor.execute("INSERT INTO client_over_refund_recovery_events(recovery_identity,event_type,before_amount_ntd,after_amount_ntd,idempotency_key,actor,reason) VALUES(%s,'established',0,200,%s,'synthetic','original recovery')", (recovery, recovery + ':establish'))
            cursor.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,'receipt',150,'2025-12-22',%s,%s,'synthetic','formal recovery collection')", (case_no, recovery + ':collect', recovery + ':collect'))
            collection_id = cursor.lastrowid
            cursor.execute("INSERT INTO client_over_refund_recovery_events(recovery_identity,event_type,receipt_ledger_entry_id,before_amount_ntd,after_amount_ntd,idempotency_key,actor,reason) VALUES(%s,'collected',%s,200,50,%s,'synthetic','formal collection')", (recovery, collection_id, recovery + ':collect'))
        connection.commit()
        items, transactions = query_case_accounting(connection, case_no)
        assert not [row for row in transactions if row.item_identity == 'unallocated']
        assert next(item for item in items if item.identity == original).actual_ntd == 1200
        recovered = next(item for item in items if item.identity == recovery)
        assert recovered.actual_ntd == 150 and recovered.remaining_ntd == 50
        assert [row.amount_ntd for row in transactions if row.item_identity == recovery] == [150]
    finally:
        connection.close()


@pytest.mark.parametrize('status', ['settled', 'cancelled'])
def test_historical_accounting_preserves_stale_payment_evidence_after_zero_correction(database, status):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

    case_no = 'history-evidence-' + uuid4().hex[:12]
    seed_historical_accounting_case(case_no, '補助市民', 80, 120)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            identity = case_no + ':original'
            _historical_original_obligation(cursor, case_no, identity, amount=0, version=1, status=status)
            cursor.execute("INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,source_event_identity,expected_account_version,idempotency_key,actor,reason) VALUES(%s,%s,'adjustment','receivable_from_client','recalculated',1000,0,%s,0,%s,'synthetic','formal zero correction')", (identity, case_no, identity + ':zero-correction', identity + ':zero-correction'))
            cursor.execute('UPDATE client_obligations SET current_event_id=%s WHERE obligation_identity=%s', (cursor.lastrowid, identity))
            cursor.execute('SELECT id FROM historical_order_adoption_receipts WHERE case_no=%s', (case_no,))
            adoption = cursor.fetchone()['id']
            cursor.execute("INSERT INTO historical_client_payment_events(event_identity,case_no,direction,confirmation_kind,payer_role,payee_role,payment_date,source_availability,historical_adoption_receipt_id,expected_account_version,resulting_account_version,idempotency_key,actor_id,reason,correlation_id) VALUES(%s,%s,'receivable_from_client','paid','client','union','2025-12-20','missing',%s,0,1,%s,'synthetic','original paid evidence',%s)", (case_no + ':paid', case_no, adoption, case_no + ':paid', case_no + ':correlation'))
            event = cursor.lastrowid
            cursor.execute("INSERT INTO historical_client_payment_obligation_links(event_id,obligation_identity,amount_snapshot_ntd,obligation_type,obligation_direction,obligation_projection_version,link_ordinal) VALUES(%s,%s,1000,'adjustment','receivable_from_client',0,1)", (event, identity))
            cursor.execute("INSERT INTO historical_client_payment_projections(obligation_identity,case_no,current_event_id,confirmation_kind,amount_snapshot_ntd,obligation_projection_version,account_version) VALUES(%s,%s,%s,'paid',1000,0,1)", (identity, case_no, event))
        connection.commit()
        terms = query_case_payment_terms(connection, case_no)
        assert 'historical_client_payment_evidence_stale' in terms.pending_reasons
        assert terms.stale_payment_evidence_identities == (identity,)
        result = build_accounting_workspace(connection).query(case_no)
        assert result.full_subsidy is False and result.scheme_conflict is True
        assert all(item.payment_evidence is None and item.actual_ntd == 0 for item in result.client_items)
    finally:
        connection.close()


def test_historical_accounting_keeps_pending_bank_candidate_without_calling_it_received(database):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

    case_no = 'history-bank-' + uuid4().hex[:12]
    seed_historical_accounting_case(case_no, '補助市民', 80, 120)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) VALUES('sinopac','synthetic-history',1,1)")
            batch = cursor.lastrowid
            cursor.execute("INSERT INTO finance_import_rows(batch_id,dedup_fingerprint,format_id,transaction_date,credit,direction,bank_references,warnings,raw_payload,classification_type,reconciliation_status) VALUES(%s,%s,'sinopac','2025-12-20',400,'incoming','{}','[]','{}','client_receipt','pending')", (batch, uuid4().hex + uuid4().hex))
            bank_id = cursor.lastrowid
            cursor.execute("INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,evidence,available_actions,actor,reason) VALUES(%s,%s,1,1,'client_receipt','manual_review',%s,%s,'[]','[]','synthetic','confirmed historical case')", (batch, bank_id, 'a' * 64, json.dumps([case_no])))
        connection.commit()
        terms = query_case_payment_terms(connection, case_no)
        assert 'historical_client_bank_reconciliation_required' in terms.pending_reasons
        assert terms.pending_bank_row_identities == (str(bank_id),)
        result = build_accounting_workspace(connection).query(case_no)
        assert result.full_subsidy is False and result.scheme_conflict is False
        assert result.customer_amount_ntd is None
        assert 'historical_client_bank_reconciliation_required' in result.accounting_pending_reasons
        assert result.pending_bank_row_identities == (str(bank_id),)
        assert result.client_items == () and result.received_ntd is None
        with connection.cursor() as cursor:
            cursor.execute('SELECT reconciliation_status FROM finance_import_rows WHERE id=%s', (bank_id,))
            assert cursor.fetchone()['reconciliation_status'] == 'pending'
            cursor.execute('SELECT COUNT(*) AS n FROM client_ledger_entries WHERE case_no=%s', (case_no,))
            assert cursor.fetchone()['n'] == 0
    finally:
        connection.close()


@pytest.mark.parametrize('target_scope', ['explicit_case', 'client_only'])
def test_historical_accounting_bank_candidates_preserve_exact_case_precedence(database, target_scope):
    from api.dependencies.admin_auth import require_admin
    from api.dependencies.finance_import import get_accounting_workspace
    from api.routes.finance_statement_workspace import router as accounting_router
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.historical_client_payment_repository import MySqlHistoricalClientPaymentRepository

    suffix = uuid4().hex[:10]
    case_a, case_b = 'history-shared-a-' + suffix, 'history-shared-b-' + suffix
    for case_no in (case_a, case_b):
        seed_historical_accounting_case(case_no, '補助市民', 80, 120)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT client_id FROM orders WHERE case_no=%s', (case_a,))
            client_id = cursor.fetchone()['client_id']
            cursor.execute('UPDATE orders SET client_id=%s WHERE case_no=%s', (client_id, case_b))
            targets = [f'client:{client_id}', case_a] if target_scope == 'explicit_case' else [f'client:{client_id}']
            cursor.execute("INSERT INTO finance_import_batches(format_id,sheet_name,header_row,row_count) VALUES('sinopac','synthetic-shared-client',1,1)")
            batch_id = cursor.lastrowid
            cursor.execute("INSERT INTO finance_import_rows(batch_id,dedup_fingerprint,format_id,transaction_date,credit,direction,bank_references,warnings,raw_payload,classification_type,reconciliation_status) VALUES(%s,%s,'sinopac','2025-12-20',400,'incoming','{}','[]','{}','client_receipt','pending')", (batch_id, uuid4().hex + uuid4().hex))
            bank_id = cursor.lastrowid
            cursor.execute("INSERT INTO finance_import_classification_events(batch_id,finance_import_row_id,classification_version,canonical_fact_version,classification_type,disposition,decision_facts_fingerprint,target_identities,evidence,available_actions,actor,reason) VALUES(%s,%s,1,1,'client_receipt','manual_review',%s,%s,'[]','[]','synthetic','shared client attribution regression')", (batch_id, bank_id, 'a' * 64, json.dumps(targets)))
        connection.commit()

        def snapshot():
            with connection.cursor() as cursor:
                cursor.execute('SELECT * FROM finance_import_rows WHERE id=%s', (bank_id,))
                bank = cursor.fetchall()
                cursor.execute('SELECT * FROM finance_import_classification_events WHERE finance_import_row_id=%s', (bank_id,))
                classification = cursor.fetchall()
                cursor.execute('SELECT * FROM client_ledger_entries WHERE case_no IN (%s,%s)', (case_a, case_b))
                ledger = cursor.fetchall()
                cursor.execute('SELECT * FROM client_obligations WHERE case_no IN (%s,%s)', (case_a, case_b))
                return bank, classification, ledger, cursor.fetchall()

        before = snapshot()
        app = FastAPI()
        app.include_router(accounting_router)
        app.dependency_overrides[require_admin] = lambda: object()
        app.dependency_overrides[get_accounting_workspace] = lambda: build_accounting_workspace(connection)
        with TestClient(app) as http:
            response_a = http.get(f'/cases/{case_a}/accounting')
            response_b = http.get(f'/cases/{case_b}/accounting')
        assert response_a.status_code == response_b.status_code == 200
        data_a, data_b = response_a.json()['data'], response_b.json()['data']
        assert data_a['pending_bank_row_identities'] == ([str(bank_id)] if target_scope == 'explicit_case' else [])
        assert data_a['full_subsidy'] is (target_scope == 'client_only')
        assert data_a['customer_amount_ntd'] == (0 if target_scope == 'client_only' else None)
        assert data_b['pending_bank_row_identities'] == []
        assert data_b['full_subsidy'] is True and data_b['customer_amount_ntd'] == 0
        assert 'historical_client_bank_reconciliation_required' not in data_b['accounting_pending_reasons']
        for data in (data_a, data_b):
            assert data['received_ntd'] is None and data['paid_ntd'] is None
            assert data['client_items'] == [] and data['transactions'] == [] and data['zero_stages'] == []
        manual = MySqlHistoricalClientPaymentRepository(connection)
        for case_no in (case_a, case_b):
            assert str(bank_id) in manual.load(case_no, for_update=False).normal_bank_candidate_identities
        assert snapshot() == before
        assert before[0][0]['reconciliation_status'] == 'pending'
        assert not before[2] and not before[3]
    finally:
        connection.close()


@pytest.mark.parametrize('ambiguous_end_source', [True, False])
def test_historical_accounting_requires_unique_assignment_end_for_missing_installment_date(database, ambiguous_end_source):
    from api.dependencies.admin_auth import require_admin
    from api.dependencies.finance_import import get_accounting_workspace
    from api.routes.finance_statement_workspace import router as accounting_router
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    case_no = 'history-end-source-' + uuid4().hex[:10]
    staff_id, assignment_id = seed_historical_accounting_case(case_no, '一般市民', 80, 40, with_staff=True)
    connection = mysql_adapter.get_connection()
    identity = case_no + ':formal-staff'
    try:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET actual_end_date='2027-02-28',staff_payment_due_date='2027-04-07' WHERE case_no=%s", (case_no,))
            if ambiguous_end_source:
                cursor.execute("SELECT id FROM historical_order_adoption_receipts WHERE case_no=%s AND outcome='adopted' ORDER BY id DESC LIMIT 1", (case_no,))
                receipt_id = cursor.fetchone()['id']
                cursor.execute("INSERT INTO historical_order_pairing_evidence(receipt_id,caregiver_ordinal,staff_name,staff_id,resolution,source_start_date,source_end_date,assignment_id,issue_codes) VALUES(%s,2,'Synthetic Historical Staff',%s,'assignment_candidate','2026-11-01','2026-11-30',%s,'[]')", (receipt_id, staff_id, assignment_id))
            cursor.execute('INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES(%s,1)', (case_no,))
            cursor.execute("INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,28000,'2026-11-05',%s,0,1,%s,'synthetic','original dated amount')", (identity, assignment_id, case_no, staff_id, 'd' * 64, identity + ':event'))
            event_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,amount_due_ntd,due_date,status,current_event_id,payroll_version) VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',28000,'2026-11-05','open',%s,1)", (identity, assignment_id, case_no, staff_id, event_id))
            cursor.execute("INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) VALUES(%s,'client',14000,'2026-11-03'),(%s,'subsidy',14000,NULL)", (identity, identity))
        connection.commit()

        def snapshot():
            with connection.cursor() as cursor:
                result = {}
                for table in ('orders', 'staff_obligations', 'staff_obligation_events', 'client_ledger_entries'):
                    cursor.execute(f'SELECT * FROM {table} WHERE case_no=%s', (case_no,))
                    result[table] = cursor.fetchall()
                cursor.execute('SELECT * FROM staff_obligation_installments WHERE obligation_identity=%s ORDER BY funding_kind', (identity,))
                result['installments'] = cursor.fetchall()
                cursor.execute('SELECT evidence.* FROM historical_order_pairing_evidence evidence JOIN historical_order_adoption_receipts receipt ON receipt.id=evidence.receipt_id WHERE receipt.case_no=%s ORDER BY evidence.caregiver_ordinal', (case_no,))
                result['end_sources'] = cursor.fetchall()
                return result

        before = snapshot()
        app = FastAPI()
        app.include_router(accounting_router)
        app.dependency_overrides[require_admin] = lambda: object()
        app.dependency_overrides[get_accounting_workspace] = lambda: build_accounting_workspace(connection)
        with TestClient(app) as http:
            response = http.get(f'/cases/{case_no}/accounting')
        assert response.status_code == 200, response.text
        data = response.json()['data']
        assert len(data['staff_items']) == len(data['staff_accounting_availability']) == 1
        formal = data['staff_items'][0]
        available = data['staff_accounting_availability'][0]
        assert formal['identity'] == identity and formal['expected_ntd'] == 28000
        assert formal['due_date'] == '2026-11-05'
        assert [(part['funding_kind'], part['amount_ntd'], part['due_date']) for part in formal['funding_portions']] == [
            ('client', 14000, '2026-11-03'), ('subsidy', 14000, None),
        ]
        assert available['obligation_identities'] == [identity] and available['status'] == 'formal'
        assert available['estimated_self_pay_date'] is None
        assert available['estimated_subsidy_date'] == (None if ambiguous_end_source else '2026-12-15')
        assert ('historical_payroll_assignment_source_ambiguous' in available['pending_reasons']) is ambiguous_end_source
        assert snapshot() == before
        assert before['orders'][0]['staff_payment_due_date'] == date(2027, 4, 7)
        save_historical_accounting_contract('date_ambiguous' if ambiguous_end_source else 'date_unique', response.json())
    finally:
        connection.close()


@pytest.mark.parametrize('arrangement', ['split', 'split-with-existing-return', 'unconfirmed'])
def test_historical_accounting_estimates_unique_formal_single_subsidy_payment_without_writes(database, arrangement):
    from infrastructure.mysql.accounting_workspace_repository import (
        build_accounting_workspace, query_subsidy_payable_handoff,
    )

    case_no = 'history-single-date-' + uuid4().hex[:10]
    staff_id, assignment_id = seed_historical_accounting_case(case_no, '補助市民', 80, 120, with_staff=True)
    connection = mysql_adapter.get_connection()
    identity = case_no + ':formal-staff'
    try:
        with connection.cursor() as cursor:
            if arrangement != 'unconfirmed':
                cursor.execute(
                    "INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) "
                    "VALUES(%s,1,'split','synthetic',%s)", (case_no, case_no + ':split'),
                )
            if arrangement == 'split-with-existing-return':
                refund = case_no + ':existing-subsidy-return'
                cursor.execute(
                    "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
                    "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
                    "idempotency_key,actor,reason) VALUES(%s,%s,'subsidy_return','payable_to_client','established',0,28000,"
                    "'2026-12-15',%s,0,%s,'synthetic','existing subsidy return conflicts with the saved split plan')",
                    (refund, case_no, refund, refund),
                )
                cursor.execute(
                    "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
                    "due_date,status,current_event_id,projection_version) VALUES(%s,%s,'subsidy_return','payable_to_client',"
                    "28000,'2026-12-15','open',%s,0)", (refund, case_no, cursor.lastrowid),
                )
            cursor.execute('INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES(%s,1)', (case_no,))
            cursor.execute("INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,"
                           "obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,"
                           "expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) "
                           "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,28000,NULL,%s,0,1,%s,'synthetic','original unpaid amount')",
                           (identity, assignment_id, case_no, staff_id, 'd' * 64, identity + ':event'))
            event_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
                           "direction,amount_due_ntd,due_date,status,current_event_id,payroll_version) "
                           "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',28000,NULL,'open',%s,1)",
                           (identity, assignment_id, case_no, staff_id, event_id))
        connection.commit()

        def snapshot():
            with connection.cursor() as cursor:
                cursor.execute('SELECT * FROM staff_obligations WHERE case_no=%s', (case_no,))
                obligations = cursor.fetchall()
                cursor.execute('SELECT * FROM staff_obligation_installments WHERE obligation_identity=%s', (identity,))
                installments = cursor.fetchall()
                cursor.execute('SELECT * FROM client_ledger_entries WHERE case_no=%s', (case_no,))
                ledger = cursor.fetchall()
                cursor.execute('SELECT * FROM client_obligations WHERE case_no=%s', (case_no,))
                return obligations, installments, ledger, cursor.fetchall()

        before = snapshot()
        result = build_accounting_workspace(connection).query(case_no)
        handoff = query_subsidy_payable_handoff(connection, case_no)
        funding_known = arrangement == 'split'
        assert handoff.full_subsidy
        assert (handoff.staff_subsidy_reason is None) is funding_known
        assert result.full_subsidy is (arrangement != 'split-with-existing-return')
        assert result.staff_receivable_ntd == 28000
        assert len(result.staff_accounting_availability) == 1
        available = result.staff_accounting_availability[0]
        assert available.obligation_identities == (identity,)
        estimated_due = '2026-12-15' if funding_known else None
        assert available.estimated_subsidy_date == estimated_due
        assert available.estimated_self_pay_date is None and available.recorded_due_date is None
        reasons = ('historical_payroll_due_date_missing',)
        if not funding_known:
            reasons += ('historical_payroll_funding_source_missing',)
        assert available.pending_reasons == reasons
        # The ordinary master payable date is independent of the funding estimate.
        assert result.staff_items[0].due_date == '2026-12-15'
        assert snapshot() == before
        assert not before[1] and not before[2]
    finally:
        connection.close()


def bootstrap_case(client, case_no):
    status = client.get(f"/api/v1/cases/{case_no}/architecture-bootstrap/status")
    assert status.status_code == 200, status.text
    data = status.json()["data"]
    # The canonical bootstrap recommendation is intentionally obtained from its owner.
    intent = data["recommendation"]
    preview = post(client, f"/api/v1/cases/{case_no}/architecture-bootstrap/preview", intent, f"{case_no}-preview")
    body = {**intent, "expected_order_version": preview["order_version"], "preview_fingerprint": preview["preview_fingerprint"], "reason": "synthetic pricing fixture"}
    post(client, f"/api/v1/cases/{case_no}/architecture-bootstrap/apply", body, f"{case_no}-bootstrap")


def test_policy_replay_conflict_case_binding_and_manual_http_flow(client):
    seed_case("pricing-legacy")
    seed_case("opaque-legacy-case", identity="非市民")
    body = {"policy": policy(), "expected_revision": 0}
    assert post(client, "/api/v1/accounting-pricing/policies", body, "pricing-policy-one")["revision"] == 1
    assert client.get('/api/v1/accounting-pricing').json()['data']['versions'][0]['reason'] == ''
    assert post(client, "/api/v1/accounting-pricing/policies", body, "pricing-policy-one")["revision"] == 1
    stale = client.post("/api/v1/accounting-pricing/policies", json=body, headers={"Idempotency-Key": "pricing-policy-stale"})
    assert stale.status_code == 409
    seed_case("pricing-new")
    seed_case("pricing-general", identity="一般市民")
    bootstrap_case(client, "pricing-new")
    value = client.get("/api/v1/accounting-pricing/cases/pricing-new")
    assert value.status_code == 200, value.text
    current = value.json()["data"]
    assert current["source"] == "policy"
    assert current["impact"]["client_amount"] == 12000
    assert current["impact"]["staff_total_amount"] == 54000
    terms = {**current["terms"], "client": {"covered": 360, "excess": 280}, "payroll": {"covered": 360, "excess": 310}}
    request = {"terms": terms, "expected_revision": 0}
    preview = post(client, "/api/v1/accounting-pricing/cases/pricing-new/preview", request, "pricing-preview")
    assert preview["after"]["client_amount"] == 11200
    assert preview["after"]["subsidy_amount"] == 43200
    apply = {**request, "preview_fingerprint": preview["preview_fingerprint"], "reason": "synthetic per-case correction"}
    assert post(client, "/api/v1/accounting-pricing/cases/pricing-new/apply", apply, "pricing-case-one")["revision"] == 1
    assert post(client, "/api/v1/accounting-pricing/cases/pricing-new/apply", apply, "pricing-case-one")["revision"] == 1
    after = client.get("/api/v1/accounting-pricing/cases/pricing-new").json()["data"]
    assert after["source"] == "manual" and after["terms"] == terms
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT case_no,pricing_rule,pricing_subsidy_hours FROM ({CASE_PRICING_FACTS_SQL}) pricing WHERE case_no IN ('pricing-new','pricing-general')")
            assert {row['case_no']: (row['pricing_rule'], int(Decimal(str(row['pricing_subsidy_hours'])))) for row in cursor.fetchall()} == {
                'pricing-new': ('social', 120), 'pricing-general': ('citizen', 40),
            }
            cursor.execute("SELECT pricing_policy_id FROM orders WHERE case_no='pricing-legacy'")
            assert cursor.fetchone()["pricing_policy_id"] is None
            cursor.execute("SELECT COUNT(*) AS n FROM case_pricing_events WHERE case_no='pricing-new'")
            assert cursor.fetchone()["n"] == 1
            cursor.execute(f"SELECT o.case_no,{CASE_CATEGORY_SQL} AS category FROM orders o "
                "JOIN clients c ON c.id=o.client_id WHERE o.case_no IN ('pricing-new','opaque-legacy-case')")
            assert {row['case_no']: row['category'] for row in cursor.fetchall()} == {
                'pricing-new': 'subsidy', 'opaque-legacy-case': 'non_citizen',
            }
            # Simulate an immutable historical binding; rollback this fixture-only snapshot.
            legacy = policy()
            legacy['identities'][0]['identity_name'] = '補助市民'
            legacy['identities'][1]['identity_name'] = '社福'
            cursor.execute("INSERT INTO accounting_pricing_policies(id,effective_on,policy_json,actor,reason,created_at_utc) VALUES(999,'2026-01-01',%s,'synthetic','legacy fixture',UTC_TIMESTAMP(6))", (json.dumps(legacy),))
            cursor.execute("UPDATE orders SET pricing_policy_id=999 WHERE case_no='pricing-general'")
            cursor.execute("UPDATE clients SET identity_status='補助市民' WHERE case_no='pricing-general'")
            from infrastructure.mysql.subsidy_return_query_repository import MySqlSubsidyReturnQueryRepository
            from subsystems.client_finance.subsidy_return_query import query_subsidy_returns
            repository = MySqlSubsidyReturnQueryRepository(connection)
            fact, = repository.query_facts(after_case_no=None, case_no='pricing-general', search=None, limit=2)
            assert fact.pricing.rule.value == 'citizen' and fact.pricing.subsidy_hours == 40
            refund, = query_subsidy_returns(repository, case_no='pricing-general').rows
            assert refund.amount_ntd == 12000
            assert not query_subsidy_returns(repository, case_no='pricing-new').rows
    finally:
        connection.rollback()
        connection.close()


def test_direct_case_save_without_preview_or_reason_commits_once(client):
    case_no = 'pricing-direct-save'
    seed_case(case_no)
    bootstrap_case(client, case_no)
    current = client.get(f'/api/v1/accounting-pricing/cases/{case_no}').json()['data']
    candidate = {**current['terms'], 'client': {**current['terms']['client'], 'excess': 285}}
    body = {'terms': candidate, 'expected_revision': current['revision']}
    path = f'/api/v1/accounting-pricing/cases/{case_no}/apply'
    assert post(client, path, body, 'direct-save-blank')['revision'] == current['revision'] + 1
    assert post(client, path, body, 'direct-save-blank')['revision'] == current['revision'] + 1
    after = client.get(f'/api/v1/accounting-pricing/cases/{case_no}').json()['data']
    assert after['terms'] == candidate and after['source'] == 'manual'
    stale = client.post(path, json=body, headers={'Idempotency-Key': 'direct-save-stale'})
    assert stale.status_code == 409
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT reason FROM case_pricing_events WHERE case_no=%s', (case_no,))
            assert cursor.fetchall() == [{'reason': ''}]
    finally:
        connection.close()


def seed_assignment(case_no, *, service_days=20):
    """Fixture-only official service facts; salary still goes through its owner writer."""
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic Pricing Staff')")
            staff_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff_bank_accounts(staff_id,bank_code,account_no,is_primary) VALUES(%s,'012',%s,1)", (staff_id, f'{staff_id:012d}'))
            cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,status,effective_marker,created_by,change_reason) VALUES(%s,1,1,'effective',1,'pricing-test','synthetic fixture')", (case_no,))
            generation_id = cursor.lastrowid
            cursor.execute("UPDATE scheduling_aggregates SET aggregate_version=1,generation_counter=1,effective_generation_id=%s WHERE case_no=%s", (generation_id, case_no))
            cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,staff_id,assignment_sequence,assigned_start_date,assigned_end_date,status) VALUES(%s,%s,%s,1,'2026-10-01',%s,'active')", (case_no, generation_id, staff_id, date(2026, 10, service_days)))
            assignment_id = cursor.lastrowid
            cursor.execute("INSERT INTO assignment_payroll_rate_snapshots(assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) SELECT %s,policy_version,policy_kind,hourly_rate_ntd,source_identity_status FROM case_payroll_rate_policy_snapshots WHERE case_no=%s", (assignment_id, case_no))
            cursor.executemany("INSERT INTO staff_schedule(case_no,generation_id,assignment_id,staff_id,work_date,is_work_day,effective_marker) VALUES(%s,%s,%s,%s,%s,1,1)", [(case_no,generation_id,assignment_id,staff_id,date(2026,10,day)) for day in range(1, service_days + 1)])
            cursor.execute("UPDATE orders SET actual_end_date=%s WHERE case_no=%s", (date(2026, 10, service_days), case_no))
        connection.commit()
    finally:
        connection.close()
    return staff_id


def test_real_salary_writer_installments_export_and_repricing(client):
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from infrastructure.mysql.accounts_payable_export_sources import MySqlStaffPayableExportSource
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow
    from shared_kernel.identities import ActorContext, IdempotencyKey, CorrelationId

    seed_case('pricing-scheduled')
    bootstrap_case(client, 'pricing-scheduled')
    staff_id = seed_assignment('pricing-scheduled')
    connection = mysql_adapter.get_connection()
    try:
        repository = MySqlPayrollRebuildRepository(connection)
        with MySqlUnitOfWork(connection) as unit:
            PayrollRebuildWorkflow(repository, None).synchronize_in_unit_of_work('pricing-scheduled', actor=ActorContext('pricing-test'), key=IdempotencyKey('pricing-salary'), correlation_id=CorrelationId('pricing-salary'))
            unit.commit()
        source = MySqlStaffPayableExportSource(connection)
        assert [item.amount.amount for item in source.load(date(2026,11,15)) if item.staff_id == staff_id] == [12000]
        assert [item.amount.amount for item in source.load(date(2026,12,15)) if item.staff_id == staff_id] == [42000]
        assert repository.query_staff_month(staff_id,2026,11).payable_total.amount == 12000
        assert repository.query_staff_month(staff_id,2026,12).payable_total.amount == 42000
        audit = source.load_case('pricing-scheduled',date(2026,11,15))
        assert len(audit) == 2
        assert sum(item.amount_due.amount for item in audit) == 54000
        connection.rollback()

        current = client.get('/api/v1/accounting-pricing/cases/pricing-scheduled').json()['data']
        terms = {**current['terms'], 'client': {**current['terms']['client'], 'covered':360}, 'payroll': {'covered':360,'excess':310}}
        request = {'terms':terms,'expected_revision':current['revision']}
        preview = post(client,'/api/v1/accounting-pricing/cases/pricing-scheduled/preview',request,'scheduled-preview')
        apply = {**request,'preview_fingerprint':preview['preview_fingerprint'],'reason':'synthetic scheduled repricing'}
        post(client,'/api/v1/accounting-pricing/cases/pricing-scheduled/apply',apply,'scheduled-apply')
        assert [item.amount.amount for item in source.load(date(2026,11,15)) if item.staff_id == staff_id] == [12400]
        assert [item.amount.amount for item in source.load(date(2026,12,15)) if item.staff_id == staff_id] == [43200]
        from infrastructure.mysql.staff_payout_repository import _query_obligation_rows
        with connection.cursor() as cursor:
            assert _query_obligation_rows(cursor,staff_id)[0]['due_date'] == '2026-11-15'
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM staff_obligations WHERE case_no='pricing-scheduled' AND obligation_kind='service_pay' AND status<>'cancelled'")
            assert cursor.fetchone()['n'] == 1
            cursor.execute("SELECT obligation_identity FROM staff_obligations WHERE case_no='pricing-scheduled' AND obligation_kind='service_pay' AND status<>'cancelled'")
            identity = cursor.fetchone()['obligation_identity']
            cursor.execute("INSERT INTO staff_payable_accounts(staff_id,aggregate_version) VALUES(%s,1) ON DUPLICATE KEY UPDATE aggregate_version=1",(staff_id,))
            cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,bank_references,warnings,raw_payload,classification_type) VALUES(%s,'sinopac','2026-11-15',12400,'outgoing','{}','[]','{}','staff_payout')",(uuid4().hex + uuid4().hex,))
            bank_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff_payout_events(staff_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason,finance_import_row_id) VALUES(%s,'payout',12400,'2026-11-15',%s,'pricing-synthetic-paid','pricing-synthetic-paid','pricing-test','immutable synthetic payout fixture',%s)",(staff_id,'a'*64,bank_id))
            payout_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,12400,1)",(payout_id,identity))
            from infrastructure.mysql.staff_payout_repository import _projection_rows, _upsert_projection
            _upsert_projection(cursor,_projection_rows(cursor,(identity,))[0],1)
        connection.commit()
        assert not [item for item in source.load(date(2026,11,15)) if item.staff_id == staff_id]
        assert [item.amount.amount for item in source.load(date(2026,12,15)) if item.staff_id == staff_id] == [43200]
        with connection.cursor() as cursor:
            assert _query_obligation_rows(cursor,staff_id)[0]['due_date'] == '2026-12-15'
        connection.rollback()
        current = client.get('/api/v1/accounting-pricing/cases/pricing-scheduled').json()['data']
        request = {'terms':{**current['terms'],'client':{**current['terms']['client'],'covered':340},'payroll':{'covered':340,'excess':300}},'expected_revision':current['revision']}
        preview = post(client,'/api/v1/accounting-pricing/cases/pricing-scheduled/preview',request,'paid-preview')
        apply = {**request,'preview_fingerprint':preview['preview_fingerprint'],'reason':'synthetic paid correction'}
        post(client,'/api/v1/accounting-pricing/cases/pricing-scheduled/apply',apply,'paid-apply')
        # 自備款已超付，不能從未來補助款扣抵，兩個來源均須先核對。
        for payment_date in (date(2026,11,15), date(2026,12,15)):
            items = [item for item in source.load(payment_date) if item.staff_id == staff_id]
            assert [item.status.value for item in items] == ['anomaly']
        with connection.cursor() as cursor:
            cursor.execute('SELECT funding_kind,amount_ntd FROM staff_obligation_installments '
                           'WHERE obligation_identity=%s', (identity,))
            assert {row['funding_kind']: row['amount_ntd'] for row in cursor.fetchall()} == {
                'client': 12000, 'subsidy': 40800,
            }
            cursor.execute('SELECT amount_ntd FROM staff_payout_events WHERE id=%s',(payout_id,))
            assert cursor.fetchone()['amount_ntd'] == 12400
            cursor.execute('SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity=%s',(identity,))
            assert cursor.fetchone()['amount_due_ntd'] == 55600
    finally:
        connection.close()


def test_new_identity_inherits_existing_give_and_deposit_rules(client):
    seed_case('pricing-new-identity','新增補助市民身分')
    bootstrap_case(client,'pricing-new-identity')
    response = client.get('/api/v1/accounting-pricing/cases/pricing-new-identity')
    assert response.status_code == 200, response.text
    current = response.json()['data']
    assert current['terms']['rule'] == 'social'
    assert current['impact']['client_amount'] == 60 * 290
    assert current['impact']['staff_total_amount'] == 100 * 340 + 60 * 290


def test_owner_failure_rolls_back_every_repricing_write_and_original_key_can_retry(client,monkeypatch):
    import infrastructure.mysql.payroll_terms_writer as payroll_writer
    case_no = 'pricing-scheduled'
    current = client.get(f'/api/v1/accounting-pricing/cases/{case_no}').json()['data']
    request = {'terms':{**current['terms'],'client':{**current['terms']['client'],'excess':290}},'expected_revision':current['revision']}
    preview = post(client,f'/api/v1/accounting-pricing/cases/{case_no}/preview',request,'rollback-preview')
    apply = {**request,'preview_fingerprint':preview['preview_fingerprint'],'reason':'synthetic atomic rollback'}
    def fail_after_finance(*args):
        raise ValueError('synthetic_owner_failure')
    with monkeypatch.context() as patch:
        patch.setattr(payroll_writer,'persist_payroll_terms_impact',fail_after_finance)
        response = client.post(f'/api/v1/accounting-pricing/cases/{case_no}/apply',json=apply,headers={'Idempotency-Key':'rollback-apply'})
        assert response.status_code == 422, response.text
    after = client.get(f'/api/v1/accounting-pricing/cases/{case_no}').json()['data']
    assert after == current
    post(client,f'/api/v1/accounting-pricing/cases/{case_no}/apply',apply,'rollback-apply')


def test_settled_subsidy_is_a_typed_zero_write_blocker(client):
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,direction,bank_references,warnings,raw_payload) VALUES(%s,'taishin','incoming','{}','[]','{}')",('b'*64,))
            bank_id = cursor.lastrowid
            cursor.execute("INSERT INTO government_subsidy_period_entries(period_unit,period_year,period_index,period_start,period_end,finance_import_row_id,amount_ntd,paid_on,idempotency_key,actor) VALUES('month',2026,10,'2026-10-01','2026-11-01',%s,40800,'2026-12-15','pricing-subsidy-fixture','pricing-test')",(bank_id,))
            cursor.execute("INSERT INTO government_subsidy_period_members(receipt_id,case_no,service_end_date,amount_ntd) VALUES(%s,'pricing-scheduled','2026-10-20',40800)",(cursor.lastrowid,))
        connection.commit()
    finally:
        connection.close()
    current = client.get('/api/v1/accounting-pricing/cases/pricing-scheduled').json()['data']
    request = {'terms':{**current['terms'],'client':{**current['terms']['client'],'covered':341},'payroll':{'covered':341,'excess':300}},'expected_revision':current['revision']}
    preview = post(client,'/api/v1/accounting-pricing/cases/pricing-scheduled/preview',request,'settled-preview')
    apply = {**request,'preview_fingerprint':preview['preview_fingerprint'],'reason':'must block settled subsidy'}
    response = client.post('/api/v1/accounting-pricing/cases/pricing-scheduled/apply',json=apply,headers={'Idempotency-Key':'settled-apply'})
    assert response.status_code == 409, response.text
    assert 'case_pricing_settled_subsidy_correction_required' in response.text
    assert client.get('/api/v1/accounting-pricing/cases/pricing-scheduled').json()['data'] == current


def test_effective_day_taiwan_midnight_and_pending_case_keeps_first_binding(client,monkeypatch):
    from datetime import datetime, timezone
    import infrastructure.mysql.pricing_configuration_repository as pricing_repository
    catalog = client.get('/api/v1/accounting-pricing').json()['data']
    future = policy()
    future['effective_on'] = '2030-01-02'
    future['identities'][1]['subsidy_hours'] = 130
    post(client,'/api/v1/accounting-pricing/policies',{'policy':future,'expected_revision':catalog['revision'],'reason':'synthetic effective boundary'},'future-policy')
    class Clock(datetime):
        instant = datetime(2030,1,1,15,59,59,tzinfo=timezone.utc)
        @classmethod
        def now(cls,tz=None): return cls.instant
    monkeypatch.setattr(pricing_repository,'datetime',Clock)
    seed_case('pricing-pending-before')
    Clock.instant = datetime(2030,1,1,16,0,0,tzinfo=timezone.utc)
    seed_case('pricing-at-midnight')
    bootstrap_case(client,'pricing-pending-before')
    bootstrap_case(client,'pricing-at-midnight')
    before = client.get('/api/v1/accounting-pricing/cases/pricing-pending-before').json()['data']
    at = client.get('/api/v1/accounting-pricing/cases/pricing-at-midnight').json()['data']
    assert before['terms']['subsidy_hours'] == 120
    assert at['terms']['subsidy_hours'] == 130


def test_contract_estimate_and_government_projection_use_current_case_tiers(client):
    from infrastructure.mysql.contract_full_preview_repository import _extend_precontract_staff_payroll
    from infrastructure.mysql.order_government_subsidy_projection_repository import MySqlOrderGovernmentSubsidyProjectionRepository
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM staff WHERE name='Synthetic Pricing Staff'")
            staff_id = cursor.fetchone()['id']
        segment = {'id':1,'staff_id':staff_id}
        plan = {'segments':(segment,), 'allocations':tuple((segment,date(2026,10,day)) for day in range(1,21))}
        facts = {'identity_status':'新增補助市民身分','service_days':20,'service_hours_per_day':8,
            'total_hours':160,'floor_fee':0,'total_employer_self_pay_payable':17400}
        owners = {}
        _extend_precontract_staff_payroll(connection,'pricing-new-identity',facts,owners,plan,1)
        assert facts['staff_payable_total'] == 51400
        assert facts['service_unit_price'] == '補助內 340 元／時；用盡後 290 元／時'
        assert '17,400 元：2026-11-15' in facts['staff_payable_due_date']
        assert '34,000 元：2026-12-15' in facts['staff_payable_due_date']
        projected = MySqlOrderGovernmentSubsidyProjectionRepository(connection).query_order_projection_facts(('pricing-scheduled',))
        assert projected[0].estimated_subsidy_amount_ntd == 40800
    finally:
        connection.close()


def test_unequal_subsidy_case_and_policy_commands_are_zero_write_422(client):
    from copy import deepcopy
    case_no = 'pricing-subsidy-guard'
    seed_case(case_no)
    bootstrap_case(client, case_no)
    path = f'/api/v1/accounting-pricing/cases/{case_no}'
    current = client.get(path).json()['data']
    invalid = deepcopy(current['terms'])
    invalid['client']['covered'] += 1
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT (SELECT COUNT(*) FROM case_pricing_events) AS events,(SELECT COUNT(*) FROM accounting_pricing_receipts) AS receipts')
            before = cursor.fetchone()
        for suffix in ('preview', 'apply'):
            response = client.post(path + '/' + suffix, json={'terms': invalid, 'expected_revision': current['revision']}, headers={'Idempotency-Key': 'invalid-' + suffix})
            assert response.status_code == 422 and 'pricing_covered_rates_must_match' in response.text, response.text
        assert client.get(path).json()['data'] == current
        catalog = client.get('/api/v1/accounting-pricing').json()['data']
        for twin in (False, True):
            invalid_policy = policy()
            if twin:
                invalid_policy['twins_payroll']['covered'] += 1
            else:
                invalid_policy['identities'][0]['payroll']['covered'] += 1
            response = client.post('/api/v1/accounting-pricing/policies', json={'policy': invalid_policy, 'expected_revision': catalog['revision']}, headers={'Idempotency-Key': 'invalid-policy-' + str(twin)})
            assert response.status_code == 422 and 'pricing_covered_rates_must_match' in response.text, response.text
        assert client.get('/api/v1/accounting-pricing').json()['data'] == catalog
        connection.rollback()
        with connection.cursor() as cursor:
            cursor.execute('SELECT (SELECT COUNT(*) FROM case_pricing_events) AS events,(SELECT COUNT(*) FROM accounting_pricing_receipts) AS receipts')
            assert cursor.fetchone() == before
    finally:
        connection.close()


def test_non_citizen_zero_subsidy_and_independent_self_pay_through_real_writers(client):
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow
    from shared_kernel.identities import ActorContext, IdempotencyKey, CorrelationId
    case_no = 'pricing-non-citizen-zero'
    seed_case(case_no, identity='非市民')
    bootstrap_case(client, case_no)
    staff_id = seed_assignment(case_no)
    connection = mysql_adapter.get_connection()
    try:
        repository = MySqlPayrollRebuildRepository(connection)
        with MySqlUnitOfWork(connection) as unit:
            PayrollRebuildWorkflow(repository, None).synchronize_in_unit_of_work(case_no, actor=ActorContext('pricing-test'), key=IdempotencyKey('nc-initial'), correlation_id=CorrelationId('nc-initial'))
            unit.commit()
        path = f'/api/v1/accounting-pricing/cases/{case_no}'
        current = client.get(path).json()['data']
        assert current['terms']['subsidy_hours'] == current['terms']['client']['covered'] == current['terms']['payroll']['covered'] == 0
        candidate = {**current['terms'], 'client': {'covered': 0, 'excess': 330}, 'payroll': {'covered': 0, 'excess': 310}}
        post(client, path + '/apply', {'terms': candidate, 'expected_revision': current['revision']}, 'nc-direct-save')
        after = client.get(path).json()['data']
        assert after['terms'] == candidate
        assert all(after['impact'][key] == 0 for key in ('covered_hours', 'staff_covered_amount', 'subsidy_amount', 'subsidy_return_amount'))
        assert (after['impact']['client_amount'], after['impact']['staff_total_amount']) == (52800, 49600)
        assert repository.query_staff_month(staff_id, 2026, 11).payable_total.amount == 49600
        assert repository.query_staff_month(staff_id, 2026, 12).payable_total.amount == 0
    finally:
        connection.close()


def test_deposit_policy_round_trips_and_binds_new_hcm_cases(client):
    from api.dependencies.case_import import build_case_import_application
    from infrastructure.mysql.pricing_configuration_repository import initial_identity_rule
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.case_import.case_import_workflow import ApplyCaseImport
    from subsystems.case_import.hcm_adapter import build_hcm_case_import_intent

    def publish(days, *, legacy=False):
        draft = policy()
        draft["identities"].append({
            **draft["identities"][1], "identity_name": "原住民", "subsidy_hours": 80,
            "client": {"covered": 350, "excess": 350},
        })
        if legacy:
            draft["indigenous_deposit_service_days"] = days
        else:
            draft["identities"][-1]["deposit_service_days"] = days
            draft["identities"][0]["deposit_service_days"] = 2
        before = client.get("/api/v1/accounting-pricing").json()["data"]["revision"]
        saved = post(client, "/api/v1/accounting-pricing/policies",
                     {"policy": draft, "expected_revision": before}, f"indigenous-policy-{days}")
        current = client.get("/api/v1/accounting-pricing").json()["data"]["versions"][0]
        assert current["revision"] == saved["revision"]
        if legacy:
            assert current["policy"]["indigenous_deposit_service_days"] == days
        else:
            assert current["policy"]["identities"][-1]["deposit_service_days"] == days
            assert current["policy"]["identities"][0]["deposit_service_days"] == 2
        return saved["revision"]

    start = date(2026, 11, 16)

    def import_case(case_no, service_days, identity="原住民"):
        connection = mysql_adapter.get_connection()
        try:
            with connection.cursor() as cursor:
                rule = initial_identity_rule(cursor, identity, case_no)
            intent = build_hcm_case_import_intent({
                "case_no": case_no, "name": f"Synthetic {case_no}", "identity_status": identity,
                "created_at": datetime(2026, 11, 1), "service_start_date": start,
                "service_days": service_days, "service_time": "8小時 09:00-17:00",
                "service_type": "連續服務",
            }, start + timedelta(days=service_days - 1), pricing_identity_rule=rule)
            workflow = build_case_import_application(connection)
            correlation = CorrelationId(f"indigenous-import:{case_no}")
            preview = workflow.preview(intent, correlation)
            workflow.apply(ApplyCaseImport(intent, ExpectedVersion(0), preview.fingerprint,
                IdempotencyKey(correlation.value), ActorContext("pricing-test"), "synthetic deposit fixture", correlation))
        finally:
            connection.close()

    zero_policy = publish(0, legacy=True)
    import_case("115009911", 20)
    five_policy = publish(5)
    import_case("115009912", 31)
    import_case("115009913", 10)
    import_case("115009914", 20, "一般市民")
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            for case_no, revision, days, amounts in (
                ("115009911", zero_policy, 0, {"first": 28000}),
                ("115009912", five_policy, 5, {"deposit": 14000, "first": 42000, "second": 2800}),
                ("115009913", five_policy, 5, {}),
                ("115009914", five_policy, 2, {"deposit": 4800, "first": 36000, "second": 7200}),
            ):
                cursor.execute("SELECT o.pricing_policy_id,t.deposit_service_days,t.second_payment_due_date "
                    "FROM orders o JOIN client_payment_terms t ON t.case_no=o.case_no WHERE o.case_no=%s", (case_no,))
                terms = cursor.fetchone()
                assert (terms["pricing_policy_id"], terms["deposit_service_days"]) == (revision, days)
                assert terms["second_payment_due_date"] == (start + timedelta(days=15) if "second" in amounts else None)
                cursor.execute("SELECT obligation_type,amount_due_ntd FROM client_obligations WHERE case_no=%s", (case_no,))
                assert {row["obligation_type"]: row["amount_due_ntd"] for row in cursor.fetchall()} == amounts
    finally:
        connection.close()


def test_subsidy_hours_change_updates_open_accounts_and_fresh_contract_preview(client):
    from infrastructure.mysql.contract_full_preview_repository import MySqlFullContractProjectionRepository
    from infrastructure.mysql.order_government_subsidy_projection_repository import MySqlOrderGovernmentSubsidyProjectionRepository
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.contract_signing.full_contract_preview import FullContractPreviewApplication
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow

    catalog = client.get('/api/v1/accounting-pricing').json()['data']
    post(client, '/api/v1/accounting-pricing/policies',
         {'policy': policy(), 'expected_revision': catalog['revision']}, 'subsidy-contract-policy')
    case_no = 'pricing-subsidy-contract'
    seed_case(case_no, identity='一般市民')
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET service_hours_per_day=9,service_end_time='18:00:00',"
                           "end_date='2026-10-20' WHERE case_no=%s", (case_no,))
        connection.commit()
    finally:
        connection.close()
    bootstrap_case(client, case_no)
    seed_assignment(case_no)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT planned_hours FROM case_staff_assignments WHERE case_no=%s AND status='active'", (case_no,))
            assert cursor.fetchall() == [{'planned_hours': None}]
        with MySqlUnitOfWork(connection) as unit:
            PayrollRebuildWorkflow(MySqlPayrollRebuildRepository(connection), None).synchronize_in_unit_of_work(
                case_no, actor=ActorContext('pricing-test'), key=IdempotencyKey('subsidy-contract-salary'),
                correlation_id=CorrelationId('subsidy-contract-salary'))
            unit.commit()
    finally:
        connection.close()

    path = f'/api/v1/accounting-pricing/cases/{case_no}'
    current = client.get(path).json()['data']
    terms = {**current['terms'], 'client': {'covered': 300, 'excess': 320},
             'payroll': {'covered': 300, 'excess': 310}}
    post(client, path + '/apply', {'terms': terms, 'expected_revision': current['revision']},
         'subsidy-contract-rate-setup')

    def snapshot():
        connection = mysql_adapter.get_connection()
        try:
            preview = FullContractPreviewApplication(MySqlFullContractProjectionRepository(connection)).preview_client(case_no)
            government, = MySqlOrderGovernmentSubsidyProjectionRepository(connection).query_order_projection_facts((case_no,))
            with connection.cursor() as cursor:
                cursor.execute("SELECT obligation_type,amount_due_ntd FROM client_obligations "
                               "WHERE case_no=%s AND status<>'cancelled' AND direction='receivable_from_client' "
                               "ORDER BY obligation_identity", (case_no,))
                client_amounts = tuple(cursor.fetchall())
                cursor.execute("SELECT amount_due_ntd FROM staff_obligations WHERE case_no=%s "
                               "AND status<>'cancelled' AND obligation_kind='service_pay'", (case_no,))
                staff_amounts = tuple(row['amount_due_ntd'] for row in cursor.fetchall())
                cursor.execute('SELECT * FROM client_ledger_entries WHERE case_no=%s ORDER BY id', (case_no,))
                ledger = tuple(cursor.fetchall())
                cursor.execute('SELECT COUNT(*) AS n FROM case_pricing_events WHERE case_no=%s', (case_no,))
                events = cursor.fetchone()['n']
            return preview, client_amounts, staff_amounts, ledger, events, government.estimated_subsidy_amount_ntd
        finally:
            connection.close()

    before, before_client, before_staff, before_ledger, before_events, before_government = snapshot()
    assert before.field_values['F25'] == 180
    assert before.field_values['projected.subsidy_hours'] == 40
    assert before.field_values['projected.projected_subsidy_amount'] == 12000
    assert before_government == 12000
    assert before.field_values['B38'] == sum(row['amount_due_ntd'] for row in before_client) == 56800
    assert before.field_values['projected.staff_payable_total'] == sum(before_staff) == 55400

    current = client.get(path).json()['data']
    candidate = {**current['terms'], 'subsidy_hours': 80}
    request = {'terms': candidate, 'expected_revision': current['revision']}
    planned = post(client, path + '/preview', request, 'subsidy-contract-preview')
    assert planned['after']['covered_hours'] == 80
    assert planned['after']['client_amount'] == 56000
    assert planned['after']['staff_total_amount'] == 55000
    assert planned['after']['subsidy_amount'] == 24000
    command = {**request, 'preview_fingerprint': planned['preview_fingerprint'], 'reason': 'synthetic subsidy hours correction'}
    saved = post(client, path + '/apply', command, 'subsidy-contract-save')
    after = client.get(path).json()['data']
    assert after['revision'] == saved['revision'] == current['revision'] + 1
    assert after['terms']['subsidy_hours'] == 80
    assert after['impact'] == planned['after']

    updated, client_amounts, staff_amounts, ledger, events, government = snapshot()
    assert updated.field_values['F25'] == 180
    assert updated.field_values['projected.subsidy_hours'] == 80
    assert updated.field_values['projected.projected_subsidy_amount'] == 24000
    assert government == 24000
    assert updated.field_values['B38'] == sum(row['amount_due_ntd'] for row in client_amounts) == 56000
    assert updated.field_values['projected.staff_payable_total'] == sum(staff_amounts) == 55000
    assert updated.preview_fingerprint != before.preview_fingerprint
    assert ledger == before_ledger
    assert events == before_events + 1

    assert post(client, path + '/apply', command, 'subsidy-contract-save') == saved
    stale = client.post(path + '/apply', json=command, headers={'Idempotency-Key': 'subsidy-contract-stale'})
    assert stale.status_code == 409 and 'case_pricing_stale' in stale.text
    repeated, repeated_client, repeated_staff, repeated_ledger, repeated_events, repeated_government = snapshot()
    assert repeated.preview_fingerprint == updated.preview_fingerprint
    assert (repeated_client, repeated_staff, repeated_ledger, repeated_events, repeated_government) == (client_amounts, staff_amounts, ledger, events, government)


@pytest.mark.parametrize("cash", ["none", "partial_client", "full_client", "staff_first", "during_reprice", "client_noncash", "child_payout"])
def test_holiday_toggle_reprices_both_or_preserves_both_real_mysql(client, cash, monkeypatch):
    from infrastructure.mysql.holiday_repricing import MySqlHolidayRepricing
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.holiday_maintenance import HolidayCommand, HolidayMaintenanceApplication

    case_no = "holiday-cash-" + cash
    seed_case(case_no, identity="非市民")
    bootstrap_case(client, case_no)
    staff_id = seed_assignment(case_no)
    path = f"/api/v1/accounting-pricing/cases/{case_no}"
    current = client.get(path).json()["data"]
    terms = {**current["terms"], "client": {"covered": 0, "excess": 350},
             "payroll": {"covered": 0, "excess": 320}}
    post(client, path + "/apply", {"terms": terms, "expected_revision": current["revision"]}, case_no + ":rates")
    connection = mysql_adapter.get_connection()
    def snapshot():
        with connection.cursor() as cursor:
            cursor.execute("SELECT e.after_amount_ntd FROM client_obligations o JOIN client_obligation_events e "
                "ON e.id=o.current_event_id WHERE o.case_no=%s AND o.obligation_type IN ('deposit','first','second') "
                "ORDER BY o.obligation_identity", (case_no,))
            customer = tuple(int(row["after_amount_ntd"]) for row in cursor.fetchall())
            cursor.execute("SELECT e.after_amount_ntd FROM staff_obligations o JOIN staff_obligation_events e "
                "ON e.id=o.current_event_id WHERE o.case_no=%s AND o.obligation_kind IN ('service_pay','adjustment') "
                "AND o.status<>'cancelled' ORDER BY o.obligation_identity", (case_no,))
            staff = tuple(int(row["after_amount_ntd"]) for row in cursor.fetchall())
            cursor.execute("SELECT * FROM client_ledger_entries WHERE case_no=%s ORDER BY id", (case_no,))
            ledger = tuple(cursor.fetchall())
        return customer, staff, ledger
    try:
        with MySqlUnitOfWork(connection) as unit:
            MySqlHolidayRepricing(connection).reprice_case(case_no, case_no + ":initial", "pricing-test")
            unit.commit()
        if cash == "client_noncash":
            with connection.cursor() as cursor:
                cursor.execute("SELECT obligation_identity,amount_due_ntd FROM client_obligations "
                    "WHERE case_no=%s AND obligation_type='deposit'", (case_no,))
                obligation = cursor.fetchone()
                original = int(obligation["amount_due_ntd"])
                cursor.execute("INSERT INTO client_finance_noncash_events(case_no,target_identity,target_kind,action,"
                    "original_ntd,amount_ntd,before_remaining_ntd,after_remaining_ntd,operation_key,command_digest,"
                    "actor,reason,confirmed_on) VALUES(%s,%s,'obligation','loss',%s,1,%s,%s,%s,%s,"
                    "'pricing-test','synthetic formal noncash','2026-10-01')",
                    (case_no, obligation["obligation_identity"], original, original, original - 1, case_no, "a" * 64))
            connection.commit()
        if cash not in ("none", "during_reprice", "client_noncash"):
            with connection.cursor() as cursor:
                amount = 1 if cash in ("partial_client", "child_payout") else 56000 if cash == "full_client" else 51200
                incoming = cash not in ("staff_first", "child_payout")
                cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,debit,"
                    "direction,bank_references,warnings,raw_payload,classification_type) "
                    "VALUES(%s,'sinopac','2026-10-01',%s,%s,%s,'{}','[]','{}',%s)",
                    (uuid4().hex + uuid4().hex, amount if incoming else 0, 0 if incoming else amount,
                     "incoming" if incoming else "outgoing", "client_receipt" if incoming else "staff_payout"))
                bank_id = cursor.lastrowid
                if incoming:
                    cursor.execute("INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,"
                        "occurred_on,reconciliation_reference,idempotency_key,actor,reason) "
                        "VALUES(%s,%s,'receipt',%s,'2026-10-01',%s,%s,'pricing-test','synthetic immutable receipt')",
                        (case_no, bank_id, amount, case_no, case_no))
                    ledger_id = cursor.lastrowid
                    cursor.execute("SELECT obligation_identity,amount_due_ntd FROM client_obligations "
                        "WHERE case_no=%s AND obligation_type IN ('deposit','first','second') "
                        "AND amount_due_ntd>0 ORDER BY obligation_identity", (case_no,))
                    remaining = amount
                    for ordinal, obligation in enumerate(cursor.fetchall(), start=1):
                        allocated = min(remaining, int(obligation["amount_due_ntd"]))
                        if allocated:
                            cursor.execute("INSERT INTO client_ledger_obligation_allocations "
                                "(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,%s)",
                                (ledger_id, obligation["obligation_identity"], allocated, ordinal))
                            remaining -= allocated
                    assert remaining == 0
                else:
                    cursor.execute("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s "
                        "AND obligation_kind='service_pay' AND status<>'cancelled'", (case_no,))
                    identity = cursor.fetchone()["obligation_identity"]
                    if cash == "child_payout":
                        child_identity = case_no + ":child"
                        cursor.execute("INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,"
                            "obligation_kind,direction,source_obligation_identity,event_type,before_amount_ntd,after_amount_ntd,"
                            "due_date,payroll_fingerprint,expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) "
                            "SELECT %s,assignment_id,case_no,staff_id,'adjustment','payable_to_staff',obligation_identity,"
                            "'adjustment',0,1,due_date,%s,payroll_version,payroll_version+1,%s,'pricing-test','synthetic child' "
                            "FROM staff_obligations WHERE obligation_identity=%s", (child_identity, "a" * 64, child_identity, identity))
                        event_id = cursor.lastrowid
                        cursor.execute("INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,"
                            "obligation_kind,direction,source_obligation_identity,amount_due_ntd,due_date,status,current_event_id,payroll_version) "
                            "SELECT %s,assignment_id,case_no,staff_id,'adjustment','payable_to_staff',obligation_identity,"
                            "1,due_date,'open',%s,payroll_version+1 FROM staff_obligations WHERE obligation_identity=%s",
                            (child_identity, event_id, identity))
                        cursor.execute("UPDATE payroll_case_accounts SET aggregate_version=aggregate_version+1 WHERE case_no=%s", (case_no,))
                        identity = child_identity
                        amount = 1
                    cursor.execute("INSERT INTO staff_payout_events(staff_id,event_type,amount_ntd,occurred_on,"
                        "bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason,finance_import_row_id) "
                        "VALUES(%s,'payout',%s,'2026-10-01',%s,%s,%s,'pricing-test','synthetic immutable payout',%s)",
                        (staff_id, amount, "a" * 64, case_no, case_no, bank_id))
                    cursor.execute("INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,"
                        "allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,1)",
                        (cursor.lastrowid, identity, amount))
            connection.commit()
        before = snapshot()
        assert (sum(before[0]), sum(before[1])) == (56000, 51201 if cash == "child_payout" else 51200)
        repricing = MySqlHolidayRepricing(connection)
        application = HolidayMaintenanceApplication(MySqlSchedulingHolidayQuery(connection),
            lambda: MySqlUnitOfWork(connection), lambda: None, repricing, repricing.prepare)
        day = date(2026, 10, 3)
        command = HolidayCommand("upsert", day, "Synthetic holiday", True, day, day)
        preview = application.preview(command)
        if cash == "during_reprice":
            from concurrent.futures import ThreadPoolExecutor
            from threading import Event
            from infrastructure.mysql import holiday_repricing
            reached_guard = Event()
            original_guard = holiday_repricing.select_order
            def observe_guard(cursor, target_case, *, lock=False):
                if target_case == case_no and lock:
                    reached_guard.set()
                return original_guard(cursor, target_case, lock=lock)
            monkeypatch.setattr(holiday_repricing, "select_order", observe_guard)
            connection.rollback()
            with connection.cursor() as cursor:
                cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
                cursor.fetchone()
                cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
                cursor.fetchone()
            def apply_in_parallel():
                other = mysql_adapter.get_connection()
                try:
                    reprice = MySqlHolidayRepricing(other)
                    app = HolidayMaintenanceApplication(MySqlSchedulingHolidayQuery(other),
                        lambda: MySqlUnitOfWork(other), lambda: None, reprice, reprice.prepare)
                    return app.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
                        case_no + ":enable", "pricing-test", "synthetic holiday")
                finally:
                    other.close()
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(apply_in_parallel)
                assert reached_guard.wait(15), "holiday reprice did not reach fresh cash guard"
                with connection.cursor() as cursor:
                    cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,"
                        "direction,bank_references,warnings,raw_payload,classification_type) "
                        "VALUES(%s,'sinopac','2026-10-01',1,'incoming','{}','[]','{}','client_receipt')",
                        (uuid4().hex + uuid4().hex,))
                    bank_id = cursor.lastrowid
                    cursor.execute("INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,"
                        "occurred_on,reconciliation_reference,idempotency_key,actor,reason) "
                        "VALUES(%s,%s,'receipt',1,'2026-10-01',%s,%s,'pricing-test','synthetic concurrent receipt')",
                        (case_no, bank_id, case_no, case_no))
                connection.commit()
                receipt = future.result(timeout=30)
            connection.rollback()
            before = snapshot()
        else:
            receipt = application.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
                case_no + ":enable", "pricing-test", "synthetic holiday")
        assert receipt.changed
        after = snapshot()
        if cash == "none":
            assert (sum(after[0]), sum(after[1])) == (58800, 53760)
            assert sum(after[0]) - sum(after[1]) == 5040
        else:
            assert after == before
        application.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
            case_no + ":enable", "pricing-test", "synthetic holiday")
        assert snapshot() == after
        off = HolidayCommand("upsert", day, "Synthetic holiday", False, day, day)
        preview_off = application.preview(off)
        application.apply(off, preview_off.calendar.holiday_version, preview_off.preview_fingerprint,
            case_no + ":disable", "pricing-test", "synthetic holiday")
        assert snapshot() == before
    finally:
        connection.close()


def test_historical_accounting_current_split_workdays_preserve_case_amount_and_zero_stage(client):
    from domains.client_finance.reconciliation import PaymentStage
    from domains.scheduling.service_date_adjustment import AdjustmentTarget
    from infrastructure.mysql.client_payments_query_repository import (
        query_case_payment_terms, query_case_payment_terms_batch,
    )
    from infrastructure.mysql.pricing_configuration_repository import (
        query_case_pricing_total, query_case_pricing_total_batch,
    )
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.payroll.rebuild_workflow import PayrollRebuildWorkflow
    from infrastructure.mysql.service_date_adjustment_repository import MySqlServiceDateAdjustmentRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.service_date_adjustment import ServiceDateAdjustmentIntent, ServiceDateAdjustmentWorkflow

    case_no = "current-split-preserves-client-zero-stage"
    seed_case(case_no, identity="非市民")
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET service_days=15 WHERE case_no=%s", (case_no,))
        connection.commit()
        bootstrap_case(client, case_no)
        staff_id = seed_assignment(case_no, service_days=15)
        with MySqlUnitOfWork(connection) as unit:
            PayrollRebuildWorkflow(MySqlPayrollRebuildRepository(connection), None).synchronize_in_unit_of_work(
                case_no, actor=ActorContext("pricing-test"), key=IdempotencyKey(f"{case_no}:salary"),
                correlation_id=CorrelationId(f"{case_no}:salary"),
            )
            unit.commit()
        path = f"/api/v1/accounting-pricing/cases/{case_no}"
        current = client.get(path).json()["data"]
        terms = {**current["terms"],
                 "client": {"covered": 0, "excess": 300}, "payroll": {"covered": 0, "excess": 270}}
        post(client, path + "/apply", {"terms": terms, "expected_revision": current["revision"]}, case_no + ":rates")
        connection.commit()

        def snapshot():
            connection.rollback()
            with connection.cursor() as cursor:
                cursor.execute("SELECT obligation_identity,obligation_type,amount_due_ntd,due_date FROM client_obligations "
                               "WHERE case_no=%s AND status<>'cancelled' ORDER BY obligation_identity", (case_no,))
                client_rows = tuple(cursor.fetchall())
                cursor.execute("SELECT obligation_identity,amount_due_ntd,due_date FROM staff_obligations "
                               "WHERE case_no=%s AND status<>'cancelled' ORDER BY obligation_identity", (case_no,))
                staff_rows = tuple(cursor.fetchall())
            return client_rows, staff_rows

        before = snapshot()
        assert sorted(row["amount_due_ntd"] for row in before[0]) == [12_000, 24_000]
        assert [row["amount_due_ntd"] for row in before[1]] == [32_400]
        assert PaymentStage.SECOND in query_case_payment_terms(connection, case_no).zero_stages
        connection.rollback()

        workflow = ServiceDateAdjustmentWorkflow(MySqlServiceDateAdjustmentRepository(connection), lambda: MySqlUnitOfWork(connection))
        for original, first, second in ((14, 14, 16), (15, 15, 17)):
            targets = tuple(AdjustmentTarget(date(2026, 10, day), staff_id) for day in (first, second))
            intent = ServiceDateAdjustmentIntent((date(2026, 10, original),), targets)
            preview = workflow.preview(case_no, intent)
            connection.rollback()
            workflow.apply(case_no, intent, versions=preview.facts.versions, preview_fingerprint=preview.fingerprint,
                           key=f"{case_no}:split:{original}", actor="pricing-test")

        assert snapshot() == before
        assert client.get(path).json()["data"]["impact"]["case_total_amount"] == 36_000
        assert query_case_pricing_total(connection, case_no) == 36_000
        assert query_case_pricing_total_batch(connection, (case_no,))[case_no] == (36_000, 36_000)
        single_payment = query_case_payment_terms(connection, case_no)
        assert single_payment == query_case_payment_terms_batch(connection, (case_no,))[case_no]
        assert single_payment.funding is not None
        assert single_payment.funding.service_hours == Decimal(120)
        assert single_payment.zero_stages == frozenset({PaymentStage.SECOND})
        accounting = client.get(f"/api/v1/finance-import/cases/{case_no}/accounting")
        assert accounting.status_code == 200, accounting.text
        data = accounting.json()["data"]
        assert data["unallocated_service_difference_ntd"] in (None, 0)
    finally:
        connection.close()


@pytest.mark.parametrize("cash", [False, True])
def test_holiday_merge_and_restore_use_effective_eight_hours_and_preserve_paid_total(client, cash):
    from domains.scheduling.service_date_adjustment import AdjustmentTarget
    from infrastructure.mysql.holiday_repricing import MySqlHolidayRepricing
    from infrastructure.mysql.service_date_adjustment_repository import MySqlServiceDateAdjustmentRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.service_date_adjustment import ServiceDateAdjustmentWorkflow, ServiceDateAdjustmentIntent
    case_no = "holiday-merge-" + str(cash)
    seed_case(case_no, identity="非市民")
    bootstrap_case(client, case_no)
    staff_id = seed_assignment(case_no)
    connection = mysql_adapter.get_connection()
    path = f"/api/v1/accounting-pricing/cases/{case_no}"

    def service_start_and_payment_dates() -> tuple[date | None, date, date | None]:
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.actual_start_date,t.first_payment_due_date,t.second_payment_due_date "
                "FROM orders o JOIN client_payment_terms t ON t.case_no=o.case_no WHERE o.case_no=%s",
                (case_no,),
            )
            row = cursor.fetchone()
            return row["actual_start_date"], row["first_payment_due_date"], row["second_payment_due_date"]

    try:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET service_hours_per_day=4,service_end_time='13:00:00' WHERE case_no=%s", (case_no,))
            cursor.execute("INSERT INTO holidays(holiday_date,holiday_name,is_double_pay_default) VALUES('2026-10-25','Synthetic merge holiday',1) "
                "ON DUPLICATE KEY UPDATE is_double_pay_default=1")
        connection.commit()
        current = client.get(path).json()["data"]
        terms = {**current["terms"], "client": {"covered": 0, "excess": 350}, "payroll": {"covered": 0, "excess": 320}}
        post(client, path + "/apply", {"terms": terms, "expected_revision": current["revision"]}, case_no + ":rates")
        with MySqlUnitOfWork(connection) as unit:
            MySqlHolidayRepricing(connection).reprice_case(case_no, case_no + ":initial", "pricing-test")
            unit.commit()
        if cash:
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,direction,"
                    "bank_references,warnings,raw_payload,classification_type) VALUES(%s,'sinopac','2026-10-01',1,'incoming','{}','[]','{}','client_receipt')",
                    (uuid4().hex + uuid4().hex,))
                bank_id = cursor.lastrowid
                cursor.execute("INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,"
                    "reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,%s,'receipt',1,'2026-10-01',%s,%s,'pricing-test','synthetic receipt')",
                    (case_no, bank_id, case_no, case_no))
            connection.commit()
        workflow = ServiceDateAdjustmentWorkflow(MySqlServiceDateAdjustmentRepository(connection), lambda: MySqlUnitOfWork(connection))
        _, first_payment, second_payment = service_start_and_payment_dates()
        intent = ServiceDateAdjustmentIntent((date(2026, 10, 1), date(2026, 10, 2)), (AdjustmentTarget(date(2026, 10, 25), staff_id),))
        preview = workflow.preview(case_no, intent)
        connection.rollback()
        receipt = workflow.apply(case_no, intent, versions=preview.facts.versions, preview_fingerprint=preview.fingerprint, key=case_no + ":merge", actor="pricing-test")
        assert service_start_and_payment_dates() == (date(2026, 10, 3), first_payment, second_payment)
        impact = client.get(path).json()["data"]["impact"]
        assert (impact["case_total_amount"], impact["client_amount"], impact["staff_total_amount"], impact["union_income_amount"]) == ((28000, 28000, 25600, 2400) if cash else (30800, 30800, 28160, 2640))
        with MySqlUnitOfWork(connection) as unit:
            repriced = MySqlHolidayRepricing(connection).reprice_case(case_no, case_no + ":after-merge", "pricing-test")
            assert repriced.outcome == ("preserved_cash_history" if cash else "unchanged")
            unit.commit()
        assert service_start_and_payment_dates() == (date(2026, 10, 3), first_payment, second_payment)
        reverse = ServiceDateAdjustmentIntent((date(2026, 10, 25),), (), reverse_receipt_id=receipt.receipt_id)
        preview = workflow.preview(case_no, reverse)
        connection.rollback()
        workflow.apply(case_no, reverse, versions=preview.facts.versions, preview_fingerprint=preview.fingerprint, key=case_no + ":restore", actor="pricing-test")
        assert service_start_and_payment_dates() == (date(2026, 10, 1), first_payment, second_payment)
        impact = client.get(path).json()["data"]["impact"]
        assert (impact["case_total_amount"], impact["client_amount"], impact["staff_total_amount"], impact["union_income_amount"]) == (28000, 28000, 25600, 2400)
    finally:
        connection.close()


@pytest.mark.parametrize("profile", ["citizen", "historical", "full_subsidy"])
def test_holiday_identity_scope_and_pending_funding_preserve_real_ledgers(client, profile, monkeypatch):
    from infrastructure.mysql.holiday_repricing import MySqlHolidayRepricing
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.holiday_maintenance import HolidayCommand, HolidayMaintenanceApplication
    identity = "一般市民" if profile == "citizen" else "補助市民" if profile == "full_subsidy" else "非市民"
    case_no = "holiday-scope-" + profile
    if profile == "full_subsidy":
        from subsystems.bootstrap.case_architecture_workflow import CaseArchitectureBootstrapWorkflow
        import traceback
        original_ensure = CaseArchitectureBootstrapWorkflow.ensure
        def observed_ensure(workflow, command):
            try:
                return original_ensure(workflow, command)
            except Exception:
                traceback.print_exc()
                raise
        monkeypatch.setattr(CaseArchitectureBootstrapWorkflow, "ensure", observed_ensure)
        catalog = client.get("/api/v1/accounting-pricing").json()["data"]
        configured = {**policy(), "effective_on": "2026-01-01"}
        configured["identities"] = [dict(item, subsidy_hours=160) if item["identity_name"] == "補助市民" else item
                                    for item in configured["identities"]]
        post(client, "/api/v1/accounting-pricing/policies",
             {"policy": configured, "expected_revision": catalog["revision"]}, case_no + ":policy")
    seed_case(case_no, identity=identity)
    bootstrap_case(client, case_no)
    seed_assignment(case_no)
    connection = mysql_adapter.get_connection()
    day = date(2026, 10, 19)
    def amounts():
        with connection.cursor() as cursor:
            cursor.execute("SELECT COALESCE(SUM(e.after_amount_ntd),0) AS total FROM client_obligations o "
                "JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.case_no=%s "
                "AND o.obligation_type IN ('deposit','first','second')", (case_no,))
            client_total = int(cursor.fetchone()["total"])
            cursor.execute("SELECT COALESCE(SUM(e.after_amount_ntd),0) AS total FROM staff_obligations o "
                "JOIN staff_obligation_events e ON e.id=o.current_event_id WHERE o.case_no=%s "
                "AND o.obligation_kind='service_pay' AND o.status<>'cancelled'", (case_no,))
            return client_total, int(cursor.fetchone()["total"])
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO holidays(holiday_date,holiday_name,is_double_pay_default) VALUES(%s,'Synthetic scope',0) "
                "ON DUPLICATE KEY UPDATE is_double_pay_default=0", (day,))
        connection.commit()
        with MySqlUnitOfWork(connection) as unit:
            MySqlHolidayRepricing(connection).reprice_case(case_no, case_no + ":initial", "pricing-test")
            unit.commit()
        if profile == "historical":
            with connection.cursor() as cursor:
                cursor.execute("UPDATE orders SET status='歷史訂單－服務中' WHERE case_no=%s", (case_no,))
            connection.commit()
        current = client.get(f"/api/v1/accounting-pricing/cases/{case_no}").json()["data"] if profile == "citizen" else None
        before = amounts()
        if profile == "full_subsidy":
            assert before == (0, 56000)
        reprice = MySqlHolidayRepricing(connection)
        application = HolidayMaintenanceApplication(MySqlSchedulingHolidayQuery(connection),
            lambda: MySqlUnitOfWork(connection), lambda: None, reprice, reprice.prepare)
        command = HolidayCommand("upsert", day, "Synthetic scope", True, day, day)
        preview = application.preview(command)
        receipt = application.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
            case_no + ":enable", "pricing-test", "synthetic scope")
        outcome = next(result.outcome for result in receipt.case_results if result.case_no == case_no)
        if profile == "citizen":
            after = amounts()
            assert after == (before[0] + 8 * current["terms"]["client"]["excess"],
                             before[1] + 8 * current["terms"]["payroll"]["excess"])
            assert after[0] == after[1]
            assert outcome == "repriced"
        elif profile == "full_subsidy":
            assert amounts() == (0, 58800)
            assert outcome == "repriced_funding_pending"
            result = next(item for item in receipt.case_results if item.case_no == case_no)
            assert (result.case_total_amount, result.client_receivable_amount, result.staff_payable_amount,
                    result.subsidy_amount, result.unallocated_amount) == (58800, 0, 58800, 56000, 2800)
            impact = client.get(f"/api/v1/accounting-pricing/cases/{case_no}").json()["data"]["impact"]
            assert (impact["case_total_amount"], impact["client_amount"], impact["staff_total_amount"],
                    impact["union_income_amount"]) == (58800, 0, 58800, None)
            from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
            accounting = build_accounting_workspace(connection).query(case_no)
            assert accounting.staff_receivable_ntd == 58800
            assert accounting.customer_burden_ntd == 0
            assert accounting.unallocated_service_difference_ntd == 2800
            with connection.cursor() as cursor:
                cursor.execute("SELECT funding_kind,SUM(amount_ntd) AS amount FROM staff_obligation_installments i "
                    "JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s "
                    "GROUP BY funding_kind", (case_no,))
                portions = {row["funding_kind"]: int(row["amount"]) for row in cursor.fetchall()}
            assert portions.get("subsidy") == 56000
            assert portions.get("client", 0) == 0
        else:
            assert amounts() == before
            assert outcome == "historical_excluded"
        off = HolidayCommand("upsert", day, "Synthetic scope", False, day, day)
        preview = application.preview(off)
        application.apply(off, preview.calendar.holiday_version, preview.preview_fingerprint,
            case_no + ":disable", "pricing-test", "synthetic scope")
        assert amounts() == before
    finally:
        connection.close()


def _holiday_ledger_totals(connection, case_no):
    with connection.cursor() as cursor:
        cursor.execute("SELECT COALESCE(SUM(e.after_amount_ntd),0) AS total FROM client_obligations o "
            "JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.case_no=%s "
            "AND o.obligation_type IN ('deposit','first','second')", (case_no,))
        client_total = int(cursor.fetchone()["total"])
        cursor.execute("SELECT o.staff_id,SUM(e.after_amount_ntd) AS total FROM staff_obligations o "
            "JOIN staff_obligation_events e ON e.id=o.current_event_id WHERE o.case_no=%s "
            "AND o.obligation_kind='service_pay' AND o.status<>'cancelled' GROUP BY o.staff_id", (case_no,))
        staff = {int(row["staff_id"]): int(row["total"]) for row in cursor.fetchall()}
        return client_total, staff


def _holiday_seed_ready(client, case_no):
    seed_case(case_no, identity="非市民")
    bootstrap_case(client, case_no)
    staff_id = seed_assignment(case_no)
    path = f"/api/v1/accounting-pricing/cases/{case_no}"
    current = client.get(path).json()["data"]
    terms = {**current["terms"], "client": {"covered": 0, "excess": 350},
             "payroll": {"covered": 0, "excess": 320}}
    post(client, path + "/apply", {"terms": terms, "expected_revision": current["revision"]}, case_no + ":rates")
    return staff_id


def _holiday_formal_client_receipt(connection, case_no):
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,direction,"
            "bank_references,warnings,raw_payload,classification_type) VALUES(%s,'sinopac','2026-10-01',1,'incoming','{}','[]','{}','client_receipt')", (uuid4().hex + uuid4().hex,))
        bank_id = cursor.lastrowid
        cursor.execute("INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,"
            "reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,%s,'receipt',1,'2026-10-01',%s,%s,'pricing-test','synthetic receipt')",
            (case_no, bank_id, case_no, case_no))
        ledger_id = cursor.lastrowid
        cursor.execute("SELECT obligation_identity FROM client_obligations WHERE case_no=%s AND obligation_type='deposit' "
            "AND amount_due_ntd>0", (case_no,))
        identity = cursor.fetchone()["obligation_identity"]
        cursor.execute("INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
            "VALUES(%s,%s,1,1)", (ledger_id, identity))
    connection.commit()


def test_holiday_batch_keeps_setting_and_distinguishes_atomic_case_failures(client, monkeypatch):
    from infrastructure.mysql import holiday_repricing
    from infrastructure.mysql.holiday_repricing import MySqlHolidayRepricing
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.holiday_maintenance import HolidayCommand, HolidayMaintenanceApplication
    cases = {kind: "holiday-batch-" + kind for kind in ("ready", "paid", "failed")}
    for case_no in cases.values():
        _holiday_seed_ready(client, case_no)
    connection = mysql_adapter.get_connection()
    day = date(2026, 10, 7)
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO holidays(holiday_date,holiday_name,is_double_pay_default) VALUES(%s,'Synthetic batch',0) "
                "ON DUPLICATE KEY UPDATE is_double_pay_default=0", (day,))
        connection.commit()
        _holiday_formal_client_receipt(connection, cases["paid"])
        before = {kind: _holiday_ledger_totals(connection, case_no) for kind, case_no in cases.items()}
        original = holiday_repricing.persist_client_finance_terms_impact
        failed_calls = []
        def fail_after_first_owner(cursor, command, **options):
            original(cursor, command, **options)
            if command.candidate.case_no == cases["failed"]:
                failed_calls.append(command.candidate.case_no)
                raise ValueError("synthetic_reprice_failure")
        monkeypatch.setattr(holiday_repricing, "persist_client_finance_terms_impact", fail_after_first_owner)
        repricing = MySqlHolidayRepricing(connection)
        app = HolidayMaintenanceApplication(MySqlSchedulingHolidayQuery(connection), lambda: MySqlUnitOfWork(connection),
            lambda: None, repricing, repricing.prepare)
        command = HolidayCommand("upsert", day, "Synthetic batch", True, day, day)
        preview = app.preview(command)
        receipt = app.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
            "holiday-batch-enable", "pricing-test", "synthetic mixed batch")
        results = {item.case_no: item for item in receipt.case_results}
        assert results[cases["ready"]].outcome == "repriced"
        assert results[cases["paid"]].outcome == "preserved_cash_history"
        assert results[cases["failed"]].outcome == "failed"
        assert results[cases["failed"]].reason_code == "synthetic_reprice_failure"
        assert _holiday_ledger_totals(connection, cases["failed"]) == before["failed"]
        assert _holiday_ledger_totals(connection, cases["paid"]) == before["paid"]
        after = _holiday_ledger_totals(connection, cases["ready"])
        assert after[0] == before["ready"][0] + 2800
        assert sum(after[1].values()) == sum(before["ready"][1].values()) + 2560
        replay = app.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
            "holiday-batch-enable", "pricing-test", "synthetic mixed batch")
        assert replay == receipt
        assert failed_calls == [cases["failed"]]
        fresh = app.preview(command)
        no_op = app.apply(command, fresh.calendar.holiday_version, fresh.preview_fingerprint,
            "holiday-batch-no-op", "pricing-test", "synthetic no-op")
        assert no_op.case_results == ()
        from infrastructure.mysql.holiday_accounting_results import query_holiday_accounting_results
        observed = query_holiday_accounting_results(connection, day, day)
        assert next(item for item in observed if item.holiday_date == day).case_results == receipt.case_results
        with connection.cursor() as cursor:
            cursor.execute("SELECT is_double_pay_default FROM holidays WHERE holiday_date=%s", (day,))
            assert cursor.fetchone()["is_double_pay_default"] == 1
    finally:
        connection.close()


@pytest.mark.parametrize("mode", ["plain", "enabled", "ambiguous", "paid_ambiguous", "failed"])
def test_holiday_cross_assignment_merge_keeps_both_original_payees(client, mode, monkeypatch):
    from domains.scheduling.service_date_adjustment import AdjustmentTarget
    from infrastructure.mysql.holiday_repricing import MySqlHolidayRepricing
    from infrastructure.mysql.service_date_adjustment_repository import MySqlServiceDateAdjustmentRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.service_date_adjustment import ServiceDateAdjustmentWorkflow, ServiceDateAdjustmentIntent
    enabled = mode in {"enabled", "failed"}
    case_no = "holiday-cross-owner-" + mode
    first_staff = _holiday_seed_ready(client, case_no)
    connection = mysql_adapter.get_connection()
    target = date(2026, 10, 25)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT effective_generation_id FROM scheduling_aggregates WHERE case_no=%s", (case_no,))
            generation = cursor.fetchone()["effective_generation_id"]
            cursor.execute("SELECT id FROM case_staff_assignments WHERE case_no=%s", (case_no,))
            first_assignment = cursor.fetchone()["id"]
            cursor.execute("UPDATE orders SET service_days=2,service_hours_per_day=4,service_end_time='13:00:00' "
                "WHERE case_no=%s", (case_no,))
            cursor.execute("DELETE FROM staff_schedule WHERE case_no=%s AND work_date>'2026-10-02'", (case_no,))
            cursor.execute("UPDATE case_staff_assignments SET assigned_end_date='2026-10-01' WHERE id=%s", (first_assignment,))
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic second financial owner')")
            second_staff = cursor.lastrowid
            cursor.execute("INSERT INTO staff_bank_accounts(staff_id,bank_code,account_no,is_primary) VALUES(%s,'012',%s,1)",
                (second_staff, f"{second_staff:012d}"))
            cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,staff_id,assignment_sequence,"
                "assigned_start_date,assigned_end_date,status) VALUES(%s,%s,%s,2,'2026-10-02','2026-10-02','active')",
                (case_no, generation, second_staff))
            second_assignment = cursor.lastrowid
            cursor.execute("INSERT INTO assignment_payroll_rate_snapshots(assignment_id,policy_version,policy_kind,hourly_rate_ntd,"
                "source_identity_status) SELECT %s,policy_version,policy_kind,hourly_rate_ntd,source_identity_status "
                "FROM assignment_payroll_rate_snapshots WHERE assignment_id=%s", (second_assignment, first_assignment))
            cursor.execute("UPDATE staff_schedule SET assignment_id=%s,staff_id=%s WHERE case_no=%s AND work_date='2026-10-02'",
                (second_assignment, second_staff, case_no))
            cursor.execute("INSERT INTO holidays(holiday_date,holiday_name,is_double_pay_default) VALUES(%s,'Synthetic cross merge',%s) "
                "ON DUPLICATE KEY UPDATE is_double_pay_default=VALUES(is_double_pay_default)", (target, enabled))
        connection.commit()
        with MySqlUnitOfWork(connection) as unit:
            initial = MySqlHolidayRepricing(connection).reprice_case(case_no, case_no + ":initial", "pricing-test")
            assert initial.outcome in {"repriced", "unchanged"}
            unit.commit()
        assert _holiday_ledger_totals(connection, case_no) == (2800, {first_staff: 1280, second_staff: 1280})
        workflow = ServiceDateAdjustmentWorkflow(MySqlServiceDateAdjustmentRepository(connection), lambda: MySqlUnitOfWork(connection))
        intent = ServiceDateAdjustmentIntent((date(2026, 10, 1), date(2026, 10, 2)),
            (AdjustmentTarget(target, first_staff),))
        preview = workflow.preview(case_no, intent)
        connection.rollback()
        if mode == "failed":
            from infrastructure.mysql import holiday_repricing
            original = holiday_repricing.persist_client_finance_terms_impact
            def fail_after_client_write(cursor, command, **options):
                original(cursor, command, **options)
                if command.candidate.case_no == case_no:
                    raise ValueError("synthetic_date_reprice_failure")
            monkeypatch.setattr(holiday_repricing, "persist_client_finance_terms_impact", fail_after_client_write)
        receipt = workflow.apply(case_no, intent, versions=preview.facts.versions,
            preview_fingerprint=preview.fingerprint, key=case_no + ":merge", actor="pricing-test")
        expected = (5600, {first_staff: 2560, second_staff: 2560}) if enabled and mode != "failed" else (2800, {first_staff: 1280, second_staff: 1280})
        assert _holiday_ledger_totals(connection, case_no) == expected
        result = receipt.case_result
        assert result.outcome in ({"failed"} if mode == "failed" else {"repriced", "unchanged"})
        if mode == "failed":
            assert result.reason_code == "synthetic_date_reprice_failure"
            with connection.cursor() as cursor:
                cursor.execute("SELECT result_snapshot FROM service_date_adjustment_receipts WHERE id=%s", (receipt.receipt_id,))
                recorded = cursor.fetchone()["result_snapshot"]
                recorded = json.loads(recorded) if isinstance(recorded, str) else recorded
                assert recorded["case_result"]["reason_code"] == "synthetic_date_reprice_failure"
        if enabled and mode != "failed":
            assert (result.case_total_amount, result.client_receivable_amount, result.staff_payable_amount,
                    result.case_total_amount - result.staff_payable_amount) == (5600, 5600, 5120, 480)
        replay = workflow.apply(case_no, intent, versions=preview.facts.versions,
            preview_fingerprint=preview.fingerprint, key=case_no + ":merge", actor="pricing-test")
        assert replay == receipt
        assert _holiday_ledger_totals(connection, case_no) == expected
        path = f"/api/v1/accounting-pricing/cases/{case_no}"
        impact = client.get(path).json()["data"]["impact"]
        if mode != "failed":
            assert (impact["case_total_amount"], impact["staff_total_amount"], impact["union_income_amount"]) == (
                (5600, 5120, 480) if enabled else (2800, 2560, 240))
        if mode in {"ambiguous", "paid_ambiguous"}:
            from subsystems.scheduling.holiday_maintenance import HolidayCommand, HolidayMaintenanceApplication
            from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
            if mode == "paid_ambiguous":
                _holiday_formal_client_receipt(connection, case_no)
            with connection.cursor() as cursor:
                cursor.execute("UPDATE service_date_adjustment_receipts SET result_snapshot=JSON_SET(result_snapshot,"
                    "'$.removed[1].staff_id',CAST('null' AS JSON)) WHERE id=%s", (receipt.receipt_id,))
            connection.commit()
            repricing = MySqlHolidayRepricing(connection)
            app = HolidayMaintenanceApplication(MySqlSchedulingHolidayQuery(connection), lambda: MySqlUnitOfWork(connection),
                lambda: None, repricing, repricing.prepare)
            command = HolidayCommand("upsert", target, "Synthetic cross merge", True, target, target)
            preview = app.preview(command)
            applied = app.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
                case_no + ":ambiguous-enable", "pricing-test", "synthetic missing source binding")
            failure = next(item for item in applied.case_results if item.case_no == case_no)
            if mode == "paid_ambiguous":
                assert failure.outcome == "preserved_cash_history"
                assert failure.reason_code == "formal_cash_history_exists"
                assert (failure.client_receivable_amount, failure.staff_payable_amount) == (2800, 2560)
                # The successful adjustment already recorded the valid plain-day total.
                # Preparation can still price those disabled holiday facts before toggling.
                with connection.cursor() as cursor:
                    cursor.execute("SELECT result_snapshot FROM service_date_adjustment_receipts WHERE id=%s", (receipt.receipt_id,))
                    saved = cursor.fetchone()["result_snapshot"]
                    saved = json.loads(saved) if isinstance(saved, str) else saved
                    assert saved["case_result"]["case_total_amount"] == 2800
                assert failure.case_total_amount == 2800
                replay = app.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
                    case_no + ":ambiguous-enable", "pricing-test", "synthetic missing source binding")
                assert replay == applied
                with connection.cursor() as cursor:
                    cursor.execute("SELECT COUNT(*) AS total FROM client_ledger_entries WHERE case_no=%s", (case_no,))
                    assert cursor.fetchone()["total"] == 1
            else:
                assert failure.outcome == "failed"
                assert failure.reason_code == "holiday_service_attribution_ambiguous"
            if mode == "ambiguous":
                assert "receipt_staff_binding" in failure.missing_mapping
            else:
                assert failure.missing_mapping == ()
            assert _holiday_ledger_totals(connection, case_no) == expected
    finally:
        connection.close()


@pytest.mark.parametrize("settlement", ["partial_client", "full_client", "staff_first"])
def test_holiday_full_subsidy_existing_settlement_preserves_both_accounts(client, settlement):
    """Legacy account fixture, not an acceptance of changing identity after settlement."""
    from zoneinfo import ZoneInfo
    from infrastructure.mysql.holiday_repricing import MySqlHolidayRepricing
    from infrastructure.mysql.order_terms_read_model import load_calculable_client_finance_facts, select_order
    from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.scheduling.holiday_maintenance import HolidayCommand, HolidayMaintenanceApplication

    case_no = "holiday-full-paid-" + settlement
    configured = {**policy(), "effective_on": datetime.now(ZoneInfo("Asia/Taipei")).date().isoformat()}
    configured["identities"] = [
        {**item, "subsidy_hours": 160 if item["identity_name"] == "補助市民" else item["subsidy_hours"],
         "client": {"covered": 350, "excess": 350}, "payroll": {"covered": 350, "excess": 350}}
        if item["identity_name"] in {"一般市民", "補助市民"} else item
        for item in configured["identities"]
    ]
    catalog = client.get("/api/v1/accounting-pricing").json()["data"]
    post(client, "/api/v1/accounting-pricing/policies",
         {"policy": configured, "expected_revision": catalog["revision"]}, case_no + ":policy")
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE holidays SET is_double_pay_default=0 "
                           "WHERE holiday_date BETWEEN '2026-10-01' AND '2026-10-20'")
        connection.commit()
        seed_case(case_no, identity="一般市民")
        bootstrap_case(client, case_no)
        staff_id = seed_assignment(case_no)
        with MySqlUnitOfWork(connection) as unit:
            result = MySqlHolidayRepricing(connection).reprice_case(case_no, case_no + ":initial", "pricing-test")
            assert result.outcome in {"repriced", "unchanged"}
            unit.commit()
        assert _holiday_ledger_totals(connection, case_no) == (56000, {staff_id: 56000})

        amount = 1 if settlement == "partial_client" else 56000
        incoming = settlement != "staff_first"
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,debit,"
                "direction,bank_references,warnings,raw_payload,classification_type) "
                "VALUES(%s,'sinopac','2026-10-01',%s,%s,%s,'{}','[]','{}',%s)",
                (uuid4().hex + uuid4().hex, amount if incoming else 0, 0 if incoming else amount,
                 "incoming" if incoming else "outgoing", "client_receipt" if incoming else "staff_payout"))
            bank_id = cursor.lastrowid
            if incoming:
                cursor.execute("INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,"
                    "occurred_on,reconciliation_reference,idempotency_key,actor,reason) "
                    "VALUES(%s,%s,'receipt',%s,'2026-10-01',%s,%s,'pricing-test','synthetic existing receipt')",
                    (case_no, bank_id, amount, case_no, case_no + ":receipt"))
                ledger_id = cursor.lastrowid
                cursor.execute("SELECT obligation_identity,amount_due_ntd FROM client_obligations WHERE case_no=%s "
                    "AND obligation_type IN ('deposit','first','second') AND amount_due_ntd>0 ORDER BY obligation_identity",
                    (case_no,))
                remaining = amount
                for ordinal, obligation in enumerate(cursor.fetchall(), start=1):
                    allocated = min(remaining, int(obligation["amount_due_ntd"]))
                    if allocated:
                        cursor.execute("INSERT INTO client_ledger_obligation_allocations "
                            "(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,%s)",
                            (ledger_id, obligation["obligation_identity"], allocated, ordinal))
                        remaining -= allocated
                assert remaining == 0
            else:
                cursor.execute("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s "
                    "AND obligation_kind='service_pay' AND status<>'cancelled'", (case_no,))
                obligation = cursor.fetchone()["obligation_identity"]
                cursor.execute("INSERT INTO staff_payout_events(staff_id,event_type,amount_ntd,occurred_on,"
                    "bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason,finance_import_row_id) "
                    "VALUES(%s,'payout',%s,'2026-10-01',%s,%s,%s,'pricing-test','synthetic existing payout',%s)",
                    (staff_id, amount, "a" * 64, case_no, case_no + ":payout", bank_id))
                cursor.execute("INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,"
                    "allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,1)",
                    (cursor.lastrowid, obligation, amount))
            # Represent an imported old account under its current eligibility. The test does not
            # claim that the normal identity-correction writer permits this transition after cash.
            cursor.execute("UPDATE clients SET identity_status='補助市民' WHERE case_no=%s", (case_no,))
        connection.commit()
        with connection.cursor() as cursor:
            order = select_order(cursor, case_no, lock=False)
            facts, _ = load_calculable_client_finance_facts(cursor, order, lock=False, allow_planned=False)
            assert facts is not None and facts.pricing is not None
            assert facts.identity_status == "補助市民"
            assert facts.pricing.subsidy_hours == 160
            assert facts.pricing.is_full_subsidy(Decimal(160)) is True
            cursor.execute("SELECT COALESCE(SUM(amount_ntd),0) AS amount FROM client_ledger_entries WHERE case_no=%s", (case_no,))
            assert int(cursor.fetchone()["amount"]) == (amount if incoming else 0)
            cursor.execute("SELECT COALESCE(SUM(allocated_amount_ntd),0) AS amount FROM staff_payout_obligation_links l "
                "JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity WHERE o.case_no=%s", (case_no,))
            assert int(cursor.fetchone()["amount"]) == (0 if incoming else amount)

        def snapshot():
            queries = (
                ("SELECT * FROM client_obligations WHERE case_no=%s ORDER BY obligation_identity", (case_no,)),
                ("SELECT * FROM client_obligation_events WHERE case_no=%s ORDER BY id", (case_no,)),
                ("SELECT * FROM client_ledger_entries WHERE case_no=%s ORDER BY id", (case_no,)),
                ("SELECT a.* FROM client_ledger_obligation_allocations a JOIN client_ledger_entries e "
                 "ON e.id=a.ledger_entry_id WHERE e.case_no=%s ORDER BY a.id", (case_no,)),
                ("SELECT * FROM staff_obligations WHERE case_no=%s ORDER BY obligation_identity", (case_no,)),
                ("SELECT * FROM staff_obligation_events WHERE case_no=%s ORDER BY id", (case_no,)),
                ("SELECT * FROM staff_payout_events WHERE staff_id=%s ORDER BY id", (staff_id,)),
                ("SELECT l.* FROM staff_payout_obligation_links l JOIN staff_obligations o "
                 "ON o.obligation_identity=l.obligation_identity WHERE o.case_no=%s ORDER BY l.id", (case_no,)),
                ("SELECT i.* FROM staff_obligation_installments i JOIN staff_obligations o "
                 "ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s ORDER BY i.obligation_identity,i.funding_kind", (case_no,)),
                ("SELECT * FROM finance_import_rows WHERE id=%s", (bank_id,)),
                ("SELECT * FROM client_finance_accounts WHERE case_no=%s", (case_no,)),
                ("SELECT * FROM payroll_case_accounts WHERE case_no=%s", (case_no,)),
            )
            with connection.cursor() as cursor:
                values = []
                for sql, args in queries:
                    cursor.execute(sql, args)
                    values.append(tuple(cursor.fetchall()))
            return tuple(values)

        before = snapshot()
        reprice = MySqlHolidayRepricing(connection)
        application = HolidayMaintenanceApplication(MySqlSchedulingHolidayQuery(connection),
            lambda: MySqlUnitOfWork(connection), lambda: None, reprice, reprice.prepare)
        day = date(2026, 10, 9)
        for enabled in (True, False):
            command = HolidayCommand("upsert", day, "Synthetic full paid", enabled, day, day)
            preview = application.preview(command)
            key = case_no + (":enable" if enabled else ":disable")
            receipt = application.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
                key, "pricing-test", "synthetic old full-subsidy account protection")
            result = next(item for item in receipt.case_results if item.case_no == case_no)
            assert result.outcome == "preserved_cash_history"
            assert (result.case_total_amount, result.client_receivable_amount, result.staff_payable_amount) == (56000, 56000, 56000)
            impact = client.get(f"/api/v1/accounting-pricing/cases/{case_no}").json()["data"]["impact"]
            assert (impact["case_total_amount"], impact["client_amount"], impact["staff_total_amount"],
                    impact["union_income_amount"]) == (56000, 56000, 56000, 0)
            assert snapshot() == before
            assert application.apply(command, preview.calendar.holiday_version, preview.preview_fingerprint,
                key, "pricing-test", "synthetic old full-subsidy account protection") == receipt
            assert snapshot() == before
            assert _holiday_ledger_totals(connection, case_no) == (56000, {staff_id: 56000})
    finally:
        connection.close()


def seed_historical_completed_pricing_people(case_no, *, mixed_legacy_rates=False, confirm_days=True):
    """Two evidenced five-day assignments, original payables and immutable snapshots."""
    from domains.orders.historical_service_accounting import HistoricalActualServiceDaysInput
    from infrastructure.mysql.historical_service_accounting_repository import MySqlHistoricalServiceAccountingRepository
    from infrastructure.mysql.payroll_rebuild_repository import _EVENT_INSERT_SQL
    from infrastructure.mysql.staff_payable_refresh_writer import _OPEN_STAFF_OBLIGATION_INSERT_SQL as _PROJECTION_INSERT_SQL
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.orders.historical_service_accounting_workflow import (
        HistoricalServiceAccountingWorkflow, ConfirmHistoricalServiceDaysIntent, ApplyHistoricalServiceAccounting,
    )
    first_staff, first_assignment = seed_historical_accounting_case(
        case_no, '補助市民', 80, None if mixed_legacy_rates else 120, with_staff=True)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic Second Historical Staff')")
            second_staff = int(cursor.lastrowid)
            cursor.execute("INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,assigned_start_date,assigned_end_date,status) "
                           "VALUES(%s,%s,2,'2026-10-06','2026-10-10','completed')", (case_no, second_staff))
            second_assignment = int(cursor.lastrowid)
            cursor.execute("SELECT id FROM historical_order_adoption_receipts WHERE case_no=%s", (case_no,))
            receipt = int(cursor.fetchone()['id'])
            cursor.execute("INSERT INTO historical_order_pairing_evidence(receipt_id,caregiver_ordinal,staff_name,staff_id,resolution,"
                           "source_start_date,source_end_date,assignment_id,issue_codes) VALUES(%s,2,'Synthetic Second Historical Staff',"
                           "%s,'assignment_candidate','2026-10-06','2026-10-10',%s,'[]')", (receipt, second_staff, second_assignment))
            cursor.execute('INSERT INTO payroll_case_accounts(case_no) VALUES(%s)', (case_no,))
            cursor.execute("INSERT INTO order_service_data_locks(case_no,lifecycle_event_id,client_settlement_fingerprint,created_by) SELECT case_no,lifecycle_event_id,%s,'synthetic' FROM historical_order_adoption_receipts WHERE case_no=%s", ('e' * 64, case_no))
            cursor.execute("UPDATE orders SET actual_start_date='2026-10-01',staff_payment_due_date='2026-12-15' WHERE case_no=%s", (case_no,))
            if mixed_legacy_rates:
                terms_source = case_no + ':client-terms'
                cursor.execute(
                    "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
                    "deposit_service_days,deposit_due_date,first_payment_due_date,expected_account_version,"
                    "source_event_identity,idempotency_key,actor,reason) "
                    "VALUES(%s,'historical-fixture-v1',350,0,'2026-09-29','2026-09-30',0,%s,%s,"
                    "'synthetic','original client payment terms')",
                    (case_no, terms_source, terms_source),
                )
                cursor.execute(
                    "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,"
                    "deposit_service_days,deposit_due_date,first_payment_due_date,current_event_id) "
                    "VALUES(%s,'historical-fixture-v1',350,0,'2026-09-29','2026-09-30',%s)",
                    (case_no, cursor.lastrowid),
                )
            for staff in (first_staff, second_staff):
                cursor.execute('INSERT INTO staff_payable_accounts(staff_id) VALUES(%s)', (staff,))
            for index, assignment in enumerate((first_assignment, second_assignment)):
                kind = 'citizen' if mixed_legacy_rates and index == 0 else 'subsidized_citizen'
                cursor.execute("INSERT INTO assignment_payroll_rate_snapshots(assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) "
                               "SELECT %s,policy_version,policy_kind,hourly_rate_ntd,'補助市民' FROM payroll_rate_policies "
                               "WHERE policy_version='approved-rates-v1' AND policy_kind=%s", (assignment, kind))
                assert cursor.rowcount == 1
                if mixed_legacy_rates:
                    adjustment = (150, 200)[index]
                    identity = f'{case_no}:adjustment:{index}'
                    cursor.execute('INSERT INTO payroll_adjustment_events(case_no,adjustment_identity,amount_ntd,'
                        'source_event_identity,actor,reason,idempotency_key) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                        (case_no, identity, adjustment, identity, 'synthetic', 'original adjustment', identity))
                    cursor.execute('INSERT INTO payroll_adjustment_allocations(adjustment_event_id,assignment_id,'
                        'amount_ntd,allocation_ordinal) VALUES(%s,%s,%s,1)', (cursor.lastrowid, assignment, adjustment))
        connection.commit()
        people = ((first_staff, first_assignment), (second_staff, second_assignment))
        repository = MySqlHistoricalServiceAccountingRepository(connection)
        workflow = HistoricalServiceAccountingWorkflow(repository, lambda: MySqlUnitOfWork(connection))
        if confirm_days:
            intent = ConfirmHistoricalServiceDaysIntent(case_no, tuple(HistoricalActualServiceDaysInput(
                f'assignment:{assignment}', staff, (3, 2)[index] if mixed_legacy_rates else 5)
                for index, (staff, assignment) in enumerate(people)))
            candidate = workflow.preview(intent)
            facts = candidate.facts
            workflow.apply(ApplyHistoricalServiceAccounting(intent, facts.lifecycle_version, facts.historical_day_revision,
                facts.client_finance_version, facts.payroll_version, candidate.fingerprint, IdempotencyKey(case_no + ':days'),
                ActorContext('synthetic'), 'confirmed original five-day volumes', CorrelationId(case_no + ':days')))
        with connection.cursor() as cursor:
            cursor.execute('SELECT aggregate_version FROM payroll_case_accounts WHERE case_no=%s FOR UPDATE', (case_no,))
            expected_payroll_version = int(cursor.fetchone()['aggregate_version'])
            resulting_payroll_version = expected_payroll_version + 1
            for index, (staff, assignment) in enumerate(people):
                identity = f'{case_no}:original:{assignment}'
                amount = (7350, 5800)[index] if mixed_legacy_rates else 14000
                cursor.execute(_EVENT_INSERT_SQL, (identity, assignment, case_no, staff, 'service_pay', 'payable_to_staff',
                    None, 'established', 0, amount, date(2026, 12, 15), 'd' * 64, expected_payroll_version,
                    resulting_payroll_version, identity, 'synthetic', 'original payable'))
                event = int(cursor.lastrowid)
                cursor.execute(_PROJECTION_INSERT_SQL, (identity, assignment, case_no, staff, 'service_pay',
                    'payable_to_staff', None, amount, date(2026, 12, 15), event, resulting_payroll_version))
            cursor.execute('UPDATE payroll_case_accounts SET aggregate_version=%s WHERE case_no=%s AND aggregate_version=%s',
                           (resulting_payroll_version, case_no, expected_payroll_version))
            assert cursor.rowcount == 1
        connection.commit()
        return people
    finally:
        connection.close()


def historical_completed_immutable_snapshot(case_no):
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            result = {}
            cursor.execute('SELECT status,actual_start_date,actual_end_date,service_days,service_hours_per_day,'
                           'service_start_time,service_end_time,service_end_day_offset FROM orders WHERE case_no=%s', (case_no,))
            result['order'] = cursor.fetchone()
            for table in ('staff_schedule', 'client_ledger_entries', 'order_lifecycle_state_events',
                          'historical_order_adoption_receipts', 'client_obligations'):
                cursor.execute(f'SELECT * FROM {table} WHERE case_no=%s', (case_no,))
                result[table] = cursor.fetchall()
            cursor.execute('SELECT r.* FROM assignment_payroll_rate_snapshots r JOIN case_staff_assignments a '
                           'ON a.id=r.assignment_id WHERE a.case_no=%s ORDER BY r.assignment_id', (case_no,))
            result['rates'] = cursor.fetchall()
            cursor.execute('SELECT * FROM beclass_records WHERE bound_case_no=%s', (case_no,))
            result['beclass'] = cursor.fetchall()
            cursor.execute('SELECT * FROM clients WHERE case_no=%s', (case_no,))
            result['client'] = cursor.fetchall()
            for table in ('order_service_data_locks', 'historical_order_adoption_receipts', 'staff_schedule', 'client_ledger_entries'):
                cursor.execute(f'SELECT * FROM {table} WHERE case_no=%s', (case_no,))
                result[table] = cursor.fetchall()
            cursor.execute('SELECT p.*,l.obligation_identity,l.allocated_amount_ntd,l.allocation_ordinal FROM staff_payout_events p '
                           'JOIN staff_payout_obligation_links l ON l.payout_event_id=p.id '
                           'JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity '
                           'WHERE o.case_no=%s ORDER BY p.id,l.allocation_ordinal', (case_no,))
            result['payouts'] = cursor.fetchall()
            cursor.execute('SELECT a.* FROM client_ledger_obligation_allocations a JOIN client_ledger_entries l ON l.id=a.ledger_entry_id '
                           'WHERE l.case_no=%s ORDER BY l.id,a.allocation_ordinal', (case_no,))
            result['client_allocations'] = cursor.fetchall()
            cursor.execute("SELECT * FROM staff_obligation_events WHERE case_no=%s AND event_type='established' AND source_obligation_identity IS NULL ORDER BY id", (case_no,))
            result['original_staff_events'] = cursor.fetchall()
            return result
    finally:
        connection.close()


def historical_completed_pricing_body(http_client, case_no, **changes):
    current = http_client.get(f'/api/v1/accounting-pricing/cases/{case_no}')
    assert current.status_code == 200, current.text
    terms = current.json()['data']['terms']
    terms.update(changes)
    return {'terms': terms, 'expected_revision': current.json()['data']['revision']}


@pytest.mark.parametrize('missing_original', [False, True])
def test_historical_accounting_completed_pricing_exempt_people_partial_and_receipt_replay(client, missing_original):
    case_no = 'hist-price-' + uuid4().hex[:12]
    people = seed_historical_completed_pricing_people(case_no)
    if missing_original:
        connection = mysql_adapter.get_connection()
        try:
            with connection.cursor() as cursor:
                cursor.execute("UPDATE staff_obligations SET status='cancelled',amount_due_ntd=0 WHERE case_no=%s AND assignment_id=%s",
                               (case_no, people[1][1]))
            connection.commit()
        finally:
            connection.close()
    immutable = historical_completed_immutable_snapshot(case_no)
    body = historical_completed_pricing_body(client, case_no, client={'covered': 360, 'excess': 300}, payroll={'covered': 360, 'excess': 300})
    path = f'/api/v1/accounting-pricing/cases/{case_no}'
    preview = post(client, path + '/preview', body, case_no + ':preview')
    assert historical_completed_immutable_snapshot(case_no) == immutable
    plan = preview['historical_plan']
    assert plan['client_exempt'] is True and plan['client_updates'] == []
    assert plan['persons'][0]['before_amount'] == 14000 and plan['persons'][0]['after_amount'] == 14400
    expected_pending = [f'historical_pricing_original_payable_required:assignment:{people[1][1]}'] if missing_original else []
    assert plan['pending'] == expected_pending
    apply = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'confirmed per-person price correction'}
    receipt = post(client, path + '/apply', apply, case_no + ':apply')
    assert receipt['accounting_pending'] == expected_pending
    assert client.get(path).json()['data']['accounting_pending'] == expected_pending
    assert historical_completed_immutable_snapshot(case_no) == immutable
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT computed_ntd,effective_ntd FROM payroll_amount_controls WHERE case_no=%s ORDER BY obligation_identity', (case_no,))
            assert [(row['computed_ntd'], row['effective_ntd']) for row in cursor.fetchall()] == [(14400, 14400)] * (1 if missing_original else 2)
            cursor.execute('SELECT COUNT(*) n FROM staff_obligation_events WHERE case_no=%s', (case_no,))
            count = cursor.fetchone()['n']
            # An acknowledged command must replay before parsing later broken source data.
            cursor.execute('UPDATE case_pricing_events SET pricing_json=%s WHERE case_no=%s AND resulting_revision=%s',
                           ('{}', case_no, receipt['revision']))
        connection.commit()
        assert post(client, path + '/apply', apply, case_no + ':apply') == receipt
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) n FROM staff_obligation_events WHERE case_no=%s', (case_no,))
            assert cursor.fetchone()['n'] == count
    finally:
        connection.close()


def test_historical_accounting_completed_pricing_stale_source_and_atomic_owner_failure(client, monkeypatch):
    from infrastructure.mysql import payroll_amount_correction_repository as payroll_writer
    case_no = 'hist-atomic-' + uuid4().hex[:12]
    people = seed_historical_completed_pricing_people(case_no)
    path = f'/api/v1/accounting-pricing/cases/{case_no}'
    body = historical_completed_pricing_body(client, case_no, client={'covered': 360, 'excess': 300}, payroll={'covered': 360, 'excess': 300})
    preview = post(client, path + '/preview', body, case_no + ':preview')
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('UPDATE staff_obligations SET status=%s,amount_due_ntd=0 WHERE case_no=%s AND assignment_id=%s', ('settled', case_no, people[0][1]))
        connection.commit()
        apply = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'atomic correction'}
        response = client.post(path + '/apply', json=apply, headers={'Idempotency-Key': case_no + ':stale'})
        assert response.status_code == 409 and response.json()['detail']['error']['code'] == 'case_pricing_preview_stale'
        with connection.cursor() as cursor:
            cursor.execute("UPDATE staff_obligations SET status='open',amount_due_ntd=14000 WHERE case_no=%s", (case_no,))
        connection.commit()
        preview = post(client, path + '/preview', body, case_no + ':fresh')
        apply['preview_fingerprint'] = preview['preview_fingerprint']
        original = payroll_writer.persist_historical_source_amounts
        def fail_after_owner_write(*args, **kwargs):
            original(*args, **kwargs)
            raise ValueError('synthetic_second_owner_failure')
        monkeypatch.setattr(payroll_writer, 'persist_historical_source_amounts', fail_after_owner_write)
        response = client.post(path + '/apply', json=apply, headers={'Idempotency-Key': case_no + ':retry'})
        assert response.status_code == 422, response.text
        with connection.cursor() as cursor:
            cursor.execute('SELECT pricing_revision FROM orders WHERE case_no=%s', (case_no,))
            assert cursor.fetchone()['pricing_revision'] == body['expected_revision']
            for table in ('payroll_amount_controls', 'accounting_pricing_receipts'):
                if table == 'accounting_pricing_receipts':
                    cursor.execute('SELECT COUNT(*) n FROM accounting_pricing_receipts WHERE idempotency_key=%s', (case_no + ':retry',))
                else:
                    cursor.execute(f'SELECT COUNT(*) n FROM {table} WHERE case_no=%s', (case_no,))
                assert cursor.fetchone()['n'] == 0
        connection.rollback()
        monkeypatch.setattr(payroll_writer, 'persist_historical_source_amounts', original)
        assert post(client, path + '/apply', apply, case_no + ':retry')['revision'] == body['expected_revision'] + 1
    finally:
        connection.close()


def test_historical_accounting_completed_service_fact_after_pricing_shares_one_case_cap(client):
    case_no = 'hist-service-' + uuid4().hex[:12]
    people = seed_historical_completed_pricing_people(case_no)
    immutable = historical_completed_immutable_snapshot(case_no)
    path = f'/api/v1/accounting-pricing/cases/{case_no}'
    body = historical_completed_pricing_body(client, case_no, subsidy_hours=60,
        client={'covered': 360, 'excess': 300}, payroll={'covered': 360, 'excess': 300})
    preview = post(client, path + '/preview', body, case_no + ':prices-preview')
    assert [person['after_amount'] for person in preview['historical_plan']['persons']] == [14400, 13200]
    post(client, path + '/apply', {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'confirmed case rates'}, case_no + ':prices')
    service_path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
    service_body = {'caregivers': [{'staff_id': staff, 'actual_service_days': 5} for staff, _ in people],
        'evidence': 'confirmed first caregiver six hours each day', 'service_facts': [{
            'assignment_identity': f'assignment:{people[0][1]}', 'staff_id': people[0][0],
            'actual_start_date': '2026-10-01', 'actual_end_date': '2026-10-05',
            'service_start_time': '09:00:00', 'service_end_time': '15:00:00',
            'service_hours_per_day': '6', 'service_end_day_offset': 0}]}
    service_preview = post(client, service_path + '/preview', service_body, case_no + ':hours-preview')
    assert historical_completed_immutable_snapshot(case_no) == immutable
    service_apply = {**service_body, 'preview_fingerprint': service_preview['preview_fingerprint'], 'reason': 'confirmed historical actual hours'}
    receipt = post(client, service_path + '/apply', service_apply, case_no + ':hours')
    assert post(client, service_path + '/apply', service_apply, case_no + ':hours')['replayed'] is True
    assert receipt['accounting_pending']
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT o.assignment_id,c.computed_ntd FROM staff_obligations o JOIN payroll_amount_controls c '
                           'ON c.obligation_identity=o.obligation_identity WHERE o.case_no=%s ORDER BY o.assignment_id', (case_no,))
            assert [(row['assignment_id'], row['computed_ntd']) for row in cursor.fetchall()] == [(people[0][1], 10800), (people[1][1], 13800)]
            cursor.execute('SELECT assignment_id,actual_service_hours FROM historical_service_day_items WHERE event_id='
                           '(SELECT current_event_id FROM historical_service_day_projections WHERE case_no=%s) ORDER BY assignment_id', (case_no,))
            assert [Decimal(str(row['actual_service_hours'])) for row in cursor.fetchall()] == [Decimal(30), Decimal(40)]
    finally:
        connection.close()
    assert historical_completed_immutable_snapshot(case_no) == immutable


def test_historical_accounting_legacy_mixed_rates_birth_repricing_and_explicit_case_apply(client):
    from infrastructure.mysql.beclass_correction_repository import MySqlBeClassCorrectionRepository
    from infrastructure.mysql.beclass_financial_sync import MySqlBeClassFinancialSync
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.case_import.beclass_correction_workflow import BeClassCorrectionWorkflow
    case_no = 'hist-legacy-mixed-' + uuid4().hex[:10]
    people = seed_historical_completed_pricing_people(case_no, mixed_legacy_rates=True)
    first_identity = f'{case_no}:original:{people[0][1]}'
    second_identity = f'{case_no}:original:{people[1][1]}'
    original_amounts = [(first_identity, people[0][1], 7350), (second_identity, people[1][1], 5800)]
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO payroll_amount_controls(obligation_identity,case_no,amount_mode,"
                "computed_ntd,effective_ntd,settlement_base_ntd) VALUES(%s,%s,'automatic',5800,5800,5800)",
                (second_identity, case_no))
            cursor.execute('SELECT * FROM payroll_amount_controls WHERE obligation_identity=%s', (second_identity,))
            second_control = cursor.fetchone()
            cursor.execute('SELECT * FROM staff_obligations WHERE obligation_identity=%s', (second_identity,))
            second_obligation = cursor.fetchone()
            cursor.execute('SELECT current_event_id FROM historical_service_day_projections WHERE case_no=%s', (case_no,))
            original_day_event = cursor.fetchone()['current_event_id']
            cursor.execute('SELECT * FROM historical_service_day_items WHERE event_id=%s ORDER BY item_ordinal', (original_day_event,))
            original_items = cursor.fetchall()
            cursor.execute('SELECT COUNT(*) n FROM case_payroll_rate_policy_snapshots WHERE case_no=%s', (case_no,))
            assert cursor.fetchone()['n'] == 0
        connection.commit()
        immutable = historical_completed_immutable_snapshot(case_no)
        pricing_path = f'/api/v1/accounting-pricing/cases/{case_no}'
        current = client.get(pricing_path).json()['data']
        assert current['source'] == 'legacy'
        assert current['impact']['staff_total_amount'] == 13150
        service_path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
        body = {'caregivers': [{'staff_id': people[0][0], 'actual_service_days': 3}],
            'evidence': 'confirmed first caregiver three ten-hour days', 'service_facts': [{
                'assignment_identity': f'assignment:{people[0][1]}', 'staff_id': people[0][0],
                'actual_start_date': '2026-10-01', 'actual_end_date': '2026-10-03',
                'service_start_time': '09:00:00', 'service_end_time': '19:00:00',
                'service_hours_per_day': '10', 'service_end_day_offset': 0}]}
        preview = post(client, service_path + '/preview', body, case_no + ':service-preview')
        assert [(person['previous_entitlement_ntd'], person['entitlement_ntd'], person['delta_ntd'])
            for person in preview['caregivers']] == [(7350, 9150, 1800), (5800, 5800, 0)]
        assert historical_completed_immutable_snapshot(case_no) == immutable
        apply = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'confirmed first caregiver hours'}
        post(client, service_path + '/apply', apply, case_no + ':service-apply')
        assert post(client, service_path + '/apply', apply, case_no + ':service-apply')['replayed'] is True
        with connection.cursor() as cursor:
            cursor.execute('SELECT * FROM payroll_amount_controls WHERE obligation_identity=%s', (second_identity,))
            assert cursor.fetchone() == second_control
            cursor.execute('SELECT * FROM staff_obligations WHERE obligation_identity=%s', (second_identity,))
            assert cursor.fetchone() == second_obligation
            cursor.execute('SELECT * FROM historical_service_day_items WHERE event_id=%s ORDER BY item_ordinal', (original_day_event,))
            assert cursor.fetchall() == original_items
            cursor.execute('SELECT i.assignment_id,i.actual_service_days,i.actual_service_hours FROM historical_service_day_items i '
                'JOIN historical_service_day_projections p ON p.current_event_id=i.event_id WHERE p.case_no=%s ORDER BY i.item_ordinal', (case_no,))
            assert [(row['assignment_id'], row['actual_service_days'], Decimal(str(row['actual_service_hours'])))
                for row in cursor.fetchall()] == [(people[0][1], 3, Decimal(30)), (people[1][1], 2, Decimal(16))]
        connection.rollback()
        assert historical_completed_immutable_snapshot(case_no) == immutable
        assert client.get(pricing_path).json()['data']['impact']['staff_total_amount'] == 14950
        birth_repository = MySqlBeClassCorrectionRepository(connection)
        birth_workflow = BeClassCorrectionWorkflow(birth_repository, lambda: MySqlUnitOfWork(connection),
            MySqlBeClassFinancialSync(connection))
        changes = {'multi_birth_count': '雙胞胎'}
        birth = birth_workflow.preview(case_no, changes, ExpectedVersion(0))
        blocker = 'historical_pricing_birth_bound_policy_required'
        assert blocker not in birth.historical_pricing.impact.pending
        assert [(person.hours, person.snapshot_hourly_rate, person.effective_hourly_rate, person.after_amount, person.delta)
            for person in birth.historical_pricing.impact.persons] == [
                (Decimal(30), 300, 450, 13650, 4500), (Decimal(16), 350, 450, 7400, 1600)]
        assert historical_completed_immutable_snapshot(case_no) == immutable
        command = (case_no, changes, ExpectedVersion(0), birth.preview_fingerprint,
            IdempotencyKey(case_no + ':birth'), ActorContext('synthetic'), 'confirmed historical twins',
            CorrelationId(case_no + ':birth'))
        receipt = birth_workflow.apply(*command)
        replay = birth_workflow.apply(*command)
        assert replay.replayed and replay.resulting_version == receipt.resulting_version
        assert birth_repository.load(case_no, for_update=False)['corrections']['multi_birth_count'] == '雙胞胎'
        connection.rollback()
        current = client.get(pricing_path).json()['data']
        assert current['source'] == 'legacy'
        assert current['impact']['staff_total_amount'] == 21050
        assert blocker not in current['accounting_pending']
        assert [person['delta'] for person in current['historical_payroll']] == [4500, 1600]
        with connection.cursor() as cursor:
            cursor.execute(f'SELECT * FROM ({CASE_PRICING_FACTS_SQL}) pricing WHERE case_no=%s', (case_no,))
            assert cursor.fetchone() is None
            cursor.execute('SELECT o.obligation_identity,o.assignment_id,o.amount_due_ntd,c.computed_ntd,c.effective_ntd '
                'FROM staff_obligations o LEFT JOIN payroll_amount_controls c ON c.obligation_identity=o.obligation_identity '
                'WHERE o.case_no=%s AND o.source_obligation_identity IS NULL ORDER BY o.assignment_id', (case_no,))
            rows = cursor.fetchall()
            assert [(row['obligation_identity'], row['assignment_id'], row['amount_due_ntd'])
                for row in rows] == original_amounts
            assert [(row['obligation_identity'], row['computed_ntd'], row['effective_ntd']) for row in rows] == [
                (first_identity, 13650, 13650), (second_identity, 7400, 7400)]
            cursor.execute('SELECT source_obligation_identity,direction,amount_due_ntd FROM staff_obligations '
                'WHERE case_no=%s AND source_obligation_identity IS NOT NULL ORDER BY current_event_id', (case_no,))
            assert tuple(cursor.fetchall()) == ({
                'source_obligation_identity': second_identity, 'direction': 'payable_to_staff', 'amount_due_ntd': 1600},)
        connection.rollback()
        candidate = historical_completed_pricing_body(client, case_no, payroll={'covered': 350, 'excess': 350})
        explicit = post(client, pricing_path + '/preview', candidate, case_no + ':price-preview')
        assert explicit['before']['staff_total_amount'] == 21050
        assert explicit['after']['staff_total_amount'] == 16450
        assert [person['after_amount'] for person in explicit['historical_plan']['persons']] == [10650, 5800]
        assert blocker not in explicit['historical_plan']['pending']
        post(client, pricing_path + '/apply', {**candidate, 'preview_fingerprint': explicit['preview_fingerprint'],
            'reason': 'explicitly apply one case-wide candidate rate'}, case_no + ':price-apply')
        with connection.cursor() as cursor:
            cursor.execute('SELECT o.obligation_identity,o.assignment_id,o.amount_due_ntd,c.computed_ntd,c.effective_ntd '
                'FROM staff_obligations o LEFT JOIN payroll_amount_controls c ON c.obligation_identity=o.obligation_identity '
                'WHERE o.case_no=%s AND o.source_obligation_identity IS NULL ORDER BY o.assignment_id', (case_no,))
            rows = cursor.fetchall()
            assert [(row['obligation_identity'], row['assignment_id'], row['amount_due_ntd'])
                for row in rows] == original_amounts
            assert [(row['obligation_identity'], row['computed_ntd'], row['effective_ntd']) for row in rows] == [
                (first_identity, 10650, 10650), (second_identity, 5800, 5800)]
            cursor.execute('SELECT source_obligation_identity,direction,amount_due_ntd FROM staff_obligations '
                'WHERE case_no=%s AND source_obligation_identity IS NOT NULL ORDER BY current_event_id', (case_no,))
            assert tuple(cursor.fetchall()) == (
                {'source_obligation_identity': second_identity, 'direction': 'payable_to_staff', 'amount_due_ntd': 1600},
                {'source_obligation_identity': second_identity, 'direction': 'receivable_from_staff', 'amount_due_ntd': 1600})
        connection.rollback()
        current = client.get(pricing_path).json()['data']
        assert current['impact']['staff_total_amount'] == 16450
        assert blocker not in current['accounting_pending']
        assert historical_completed_immutable_snapshot(case_no) == immutable
    finally:
        connection.close()


@pytest.mark.parametrize(('already_twins', 'has_original', 'paid'), [
    (False, True, False), (True, True, False), (False, False, False), (False, True, True)],
    ids=['320-hours', 'same-twins-repair', 'missing-original', 'paid-original'])
def test_historical_accounting_standard_twins_payroll_readback(client, already_twins, has_original, paid):
    from infrastructure.mysql.beclass_correction_repository import MySqlBeClassCorrectionRepository
    from infrastructure.mysql.beclass_financial_sync import MySqlBeClassFinancialSync
    from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting
    from infrastructure.mysql.payroll_rebuild_repository import _EVENT_INSERT_SQL
    from infrastructure.mysql.staff_payable_refresh_writer import _OPEN_STAFF_OBLIGATION_INSERT_SQL as _PROJECTION_INSERT_SQL
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.case_import.beclass_correction_workflow import BeClassCorrectionWorkflow

    case_no = 'hist-standard-twins-' + uuid4().hex[:12]
    staff, assignment = seed_historical_accounting_case(case_no, '一般市民', 320, None, with_staff=True)
    source = case_no + ':original'
    twins = '雙胞胎'
    prior_version = int(already_twins)
    due_on = date(2026, 12, 15)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET actual_end_date='2026-11-09',end_date='2026-11-09',"
                           "staff_payment_due_date=%s WHERE case_no=%s", (due_on, case_no))
            cursor.execute("UPDATE case_staff_assignments SET assigned_end_date='2026-11-09' WHERE id=%s", (assignment,))
            cursor.execute('INSERT INTO payroll_case_accounts(case_no) VALUES(%s)', (case_no,))
            cursor.execute('INSERT INTO staff_payable_accounts(staff_id) VALUES(%s)', (staff,))
            cursor.execute("INSERT INTO assignment_payroll_rate_snapshots(assignment_id,policy_version,policy_kind,"
                           "hourly_rate_ntd,source_identity_status) VALUES(%s,'approved-rates-v1','citizen',300,%s)",
                           (assignment, '一般市民'))
            terms_key = case_no + ':terms'
            cursor.execute(
                "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
                "deposit_service_days,deposit_due_date,first_payment_due_date,expected_account_version,"
                "source_event_identity,idempotency_key,actor,reason) "
                "VALUES(%s,'historical-fixture-v1',300,0,'2026-09-29','2026-09-30',0,%s,%s,"
                "'synthetic','original client payment terms')", (case_no, terms_key, terms_key))
            cursor.execute(
                "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,"
                "deposit_service_days,deposit_due_date,first_payment_due_date,current_event_id) "
                "VALUES(%s,'historical-fixture-v1',300,0,'2026-09-29','2026-09-30',%s)", (case_no, cursor.lastrowid))
            if already_twins:
                cursor.execute("INSERT INTO beclass_record_correction_states"
                    "(beclass_record_id,aggregate_version,effective_values_json,updated_by) "
                    "SELECT id,1,%s,'synthetic' FROM beclass_records WHERE bound_case_no=%s",
                    (json.dumps({'multi_birth_count': twins}), case_no))
                identity_key = f'assignment:{assignment}'
                blocker = 'historical_pricing_birth_bound_policy_required'
                legacy_event = {
                    'historical_accounting': {
                        'rate_authority': 'legacy', 'pending': [blocker],
                        'carry': [{'component': 'payroll', 'identity': identity_key, 'basis_amount': None,
                                   'pending': [blocker], 'financial_sources_digest': 'old-pricing'}],
                    },
                }
                cursor.execute("INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,"
                    "created_at_utc) VALUES(%s,1,%s,'synthetic','old birth correction',UTC_TIMESTAMP(6))",
                    (case_no, json.dumps(legacy_event)))
                cursor.execute('UPDATE orders SET pricing_override_event_id=%s,pricing_revision=1 WHERE case_no=%s',
                    (cursor.lastrowid, case_no))
            if has_original:
                cursor.execute(_EVENT_INSERT_SQL, (source, assignment, case_no, staff, 'service_pay', 'payable_to_staff',
                    None, 'established', 0, 96000, due_on, 'd' * 64, 0, 1, source, 'synthetic', 'original payable'))
                cursor.execute(_PROJECTION_INSERT_SQL, (source, assignment, case_no, staff, 'service_pay', 'payable_to_staff',
                    None, 96000, due_on, cursor.lastrowid, 1))
                cursor.execute('UPDATE payroll_case_accounts SET aggregate_version=1 WHERE case_no=%s', (case_no,))
            if paid:
                from infrastructure.mysql.staff_payout_repository import _projection_rows, _upsert_projection

                cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,"
                    "direction,currency,classification_type,bank_references,warnings,raw_payload) "
                    "VALUES(%s,'taishin','2026-12-15',96000,'outgoing','TWD','staff_payout','{}','[]','{}')",
                    (uuid4().hex * 2,))
                bank_id = cursor.lastrowid
                cursor.execute("INSERT INTO staff_payout_events(staff_id,finance_import_row_id,event_type,amount_ntd,"
                    "occurred_on,bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason) "
                    "VALUES(%s,%s,'payout',96000,%s,%s,%s,%s,'synthetic','original payout')",
                    (staff, bank_id, due_on, 'a' * 64, case_no + ':paid', case_no + ':paid'))
                cursor.execute('INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,'
                    'allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,96000,1)', (cursor.lastrowid, source))
                _upsert_projection(cursor, _projection_rows(cursor, (source,))[0], 1)
                cursor.execute('UPDATE staff_payable_accounts SET aggregate_version=1 WHERE staff_id=%s', (staff,))
                cursor.execute('UPDATE staff_obligations SET payout_history_exists=1 WHERE obligation_identity=%s', (source,))
        connection.commit()
        repository = MySqlBeClassCorrectionRepository(connection)
        workflow = BeClassCorrectionWorkflow(repository, lambda: MySqlUnitOfWork(connection),
            MySqlBeClassFinancialSync(connection))
        pricing_path = f'/api/v1/accounting-pricing/cases/{case_no}'
        if already_twins:
            before = client.get(pricing_path).json()['data']['historical_payroll'][0]
            assert (before['after_amount'], before['delta']) == (96000, None)

        changes = {'multi_birth_count': twins}
        immutable = historical_completed_immutable_snapshot(case_no)
        prior = repository.load(case_no, for_update=False)
        original_payroll = query_case_staff_accounting(connection, case_no)
        preview = workflow.preview(case_no, changes, ExpectedVersion(prior_version))
        person, = preview.historical_pricing.impact.persons
        assert (person.hours, person.snapshot_hourly_rate, person.effective_hourly_rate, person.calculated_amount) == (
            Decimal(320), 300, 450, 144000)
        assert (person.before_amount, person.after_amount, person.delta) == (
            (96000, 144000, 48000) if has_original else (None, None, None))
        missing = f'historical_pricing_original_payable_required:assignment:{assignment}'
        assert (missing in preview.historical_pricing.impact.pending) is (not has_original)
        connection.rollback()
        assert repository.load(case_no, for_update=False) == prior
        assert query_case_staff_accounting(connection, case_no) == original_payroll
        assert historical_completed_immutable_snapshot(case_no) == immutable
        connection.rollback()

        key = IdempotencyKey(case_no + ':birth')
        command = (case_no, changes, ExpectedVersion(prior_version), preview.preview_fingerprint,
            key, ActorContext('synthetic'), 'confirmed historical twins', CorrelationId(key.value))
        receipt = workflow.apply(*command)
        replay = workflow.apply(*command)
        assert replay.replayed and replay.resulting_version == receipt.resulting_version == prior_version + 1
        assert (missing in receipt.accounting_pending) is (not has_original)

        reopened = client.get(pricing_path).json()['data']
        person, = reopened['historical_payroll']
        assert reopened['source'] == 'legacy'
        assert (person['hours'], person['snapshot_hourly_rate'], person['effective_hourly_rate'],
                person['calculated_amount']) == (320, 300, 450, 144000)
        assert (person['after_amount'], person['delta']) == ((144000, 48000) if has_original else (None, None))
        assert reopened['impact']['staff_total_amount'] == (144000 if has_original else None)
        assert (missing in reopened['accounting_pending']) is (not has_original)
        assert historical_completed_immutable_snapshot(case_no) == immutable
        connection.rollback()
        assert repository.load(case_no, for_update=False)['corrections']['multi_birth_count'] == twins
        items, transactions = query_case_staff_accounting(connection, case_no)
        assert sum(item.expected_ntd for item in items) == (144000 if has_original else 0)
        assert transactions == original_payroll[1]
        with connection.cursor() as cursor:
            cursor.execute('SELECT a.action,a.before_ntd,a.after_ntd FROM payroll_amount_changes a '
                'JOIN staff_obligations o ON o.obligation_identity=a.obligation_identity WHERE o.case_no=%s', (case_no,))
            assert tuple(cursor.fetchall()) == (
                ({'action': 'source_update', 'before_ntd': 96000, 'after_ntd': 144000},) if has_original else ())
            if paid:
                cursor.execute('SELECT obligation_amount_ntd,net_paid_ntd,balance_ntd FROM staff_payable_projections '
                    'WHERE obligation_identity=%s', (source,))
                assert cursor.fetchone() == {'obligation_amount_ntd': 96000, 'net_paid_ntd': 96000, 'balance_ntd': 0}
                cursor.execute('SELECT source_obligation_identity,amount_due_ntd,due_date FROM staff_obligations '
                    'WHERE source_obligation_identity=%s', (source,))
                assert tuple(cursor.fetchall()) == ({
                    'source_obligation_identity': source, 'amount_due_ntd': 48000, 'due_date': due_on},)
    finally:
        connection.close()


@pytest.mark.parametrize('service_first', [False, True])
@pytest.mark.parametrize('later_day_event', [False, True])
def test_historical_accounting_pending_client_difference_resumes_across_pricing_and_service(client, service_first, later_day_event):
    case_no = 'hist-carry-' + uuid4().hex[:12]
    people = seed_historical_completed_pricing_people(case_no)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT e.id,e.pricing_json FROM case_pricing_events e JOIN orders o '
                'ON o.pricing_override_event_id=e.id WHERE o.case_no=%s', (case_no,))
            event = cursor.fetchone()
            initial = json.loads(event['pricing_json'])
            initial.update(subsidy_hours=0)
            cursor.execute('UPDATE case_pricing_events SET pricing_json=%s WHERE id=%s', (json.dumps(initial), event['id']))
            for suffix, amount in (('original', 24000), ('ambiguous', 24000)):
                identity = case_no + ':' + suffix
                _historical_original_obligation(cursor, case_no, identity, amount=amount,
                                               original_amount=amount, obligation_type='first')
        connection.commit()
        path = f'/api/v1/accounting-pricing/cases/{case_no}'
        service_path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
        def change_price(key):
            body = historical_completed_pricing_body(client, case_no, client={'covered': 350, 'excess': 400})
            preview = post(client, path + '/preview', body, key + ':preview')
            receipt = post(client, path + '/apply', {**body,
                'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'confirmed rate evidence'}, key)
            assert 'historical_pricing_original_installments_ambiguous' in receipt['accounting_pending']
            return preview
        def change_service():
            body = {'caregivers': [{'staff_id': staff, 'actual_service_days': 5} for staff, _ in people],
                'evidence': 'confirmed first caregiver six hours daily', 'service_facts': [{
                    'assignment_identity': f'assignment:{people[0][1]}', 'staff_id': people[0][0],
                    'actual_start_date': '2026-10-01', 'actual_end_date': '2026-10-05',
                    'service_start_time': '09:00:00', 'service_end_time': '15:00:00',
                    'service_hours_per_day': '6', 'service_end_day_offset': 0}]}
            preview = post(client, service_path + '/preview', body, case_no + ':service-preview')
            receipt = post(client, service_path + '/apply', {**body,
                'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'confirmed service evidence'}, case_no + ':service')
            assert 'historical_pricing_original_installments_ambiguous' in receipt['accounting_pending']
        if service_first:
            change_service()
            change_price(case_no + ':price')
        else:
            change_price(case_no + ':price')
            change_service()
        if later_day_event:
            day_body = {'caregivers': [{'staff_id': staff, 'actual_service_days': 5} for staff, _ in people],
                        'evidence': 'reconfirmed original per-person day counts'}
            day_preview = post(client, service_path + '/preview', day_body, case_no + ':days-preview')
            post(client, service_path + '/apply', {**day_body,
                'preview_fingerprint': day_preview['preview_fingerprint'], 'reason': 'confirmed day counts'}, case_no + ':later-days')
            with connection.cursor() as cursor:
                cursor.execute('SELECT e.result_snapshot FROM historical_service_day_projections p '
                    'JOIN historical_service_day_events e ON e.id=p.current_event_id WHERE p.case_no=%s', (case_no,))
                assert 'financial_correction' not in json.loads(cursor.fetchone()['result_snapshot'])
            connection.rollback()
        noop = change_price(case_no + ':noop')
        assert noop['historical_plan']['client_delta'] == 4000
        with connection.cursor() as cursor:
            cursor.execute("UPDATE client_obligations SET status='cancelled',amount_due_ntd=0 WHERE obligation_identity=%s", (case_no + ':ambiguous',))
        connection.commit()
        body = historical_completed_pricing_body(client, case_no)
        preview = post(client, path + '/preview', body, case_no + ':resolved-preview')
        assert preview['historical_plan']['client_delta'] == 4000
        apply = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'confirmed original installment evidence'}
        receipt = post(client, path + '/apply', apply, case_no + ':resolved')
        assert receipt['accounting_pending'] == []
        assert post(client, path + '/apply', apply, case_no + ':resolved') == receipt
        assert client.get(path).json()['data']['accounting_pending'] == []
        resolved_body = historical_completed_pricing_body(client, case_no)
        resolved_preview = post(client, path + '/preview', resolved_body, case_no + ':resolved-noop')
        assert resolved_preview['historical_plan']['client_delta'] == 0
        assert resolved_preview['historical_plan']['pending'] == []
        with connection.cursor() as cursor:
            cursor.execute('SELECT computed_ntd FROM client_finance_amount_controls WHERE obligation_identity=%s', (case_no + ':original',))
            assert cursor.fetchone()['computed_ntd'] == 28000
            cursor.execute("SELECT after_amount_ntd FROM client_obligation_events WHERE obligation_identity=%s AND event_type='established'", (case_no + ':original',))
            assert cursor.fetchone()['after_amount_ntd'] == 24000
    finally:
        connection.close()
def test_historical_accounting_partial_service_facts_insert_adjusted_immutable_items(client: TestClient) -> None:
    from infrastructure.mysql.historical_service_accounting_repository import MySqlHistoricalServiceAccountingRepository

    case_no = 'hist-partial-' + uuid4().hex[:12]
    people = seed_historical_completed_pricing_people(case_no)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic Unconfirmed Historical Staff')")
            unknown_staff = int(cursor.lastrowid)
            cursor.execute("INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,assigned_start_date,assigned_end_date,status) "
                           "VALUES(%s,%s,3,'2026-10-01','2026-10-10','completed')", (case_no, unknown_staff))
            unknown_assignment = int(cursor.lastrowid)
            cursor.execute("INSERT INTO historical_order_pairing_evidence(receipt_id,caregiver_ordinal,staff_name,staff_id,resolution,"
                           "source_start_date,source_end_date,assignment_id,issue_codes) SELECT id,3,'Synthetic Unconfirmed Historical Staff',"
                           "%s,'assignment_candidate','2026-10-01','2026-10-10',%s,'[]' FROM historical_order_adoption_receipts WHERE case_no=%s",
                           (unknown_staff, unknown_assignment, case_no))
            cursor.execute('SELECT current_event_id FROM historical_service_day_projections WHERE case_no=%s', (case_no,))
            baseline_event = int(cursor.fetchone()['current_event_id'])
            cursor.execute('SELECT * FROM historical_service_day_items WHERE event_id=%s ORDER BY item_ordinal', (baseline_event,))
            baseline_items = cursor.fetchall()
            cursor.execute('SELECT * FROM historical_service_day_events WHERE id=%s', (baseline_event,))
            baseline_record = cursor.fetchone()
        connection.commit()
        immutable = historical_completed_immutable_snapshot(case_no)
        path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
        body = {'caregivers': [{'staff_id': people[0][0], 'actual_service_days': 5}],
            'evidence': 'confirmed first caregiver hours, third caregiver volume unconfirmed', 'service_facts': [{
                'assignment_identity': f'assignment:{people[0][1]}', 'staff_id': people[0][0],
                'actual_start_date': '2026-10-01', 'actual_end_date': '2026-10-05',
                'service_start_time': '09:00:00', 'service_end_time': '15:00:00',
                'service_hours_per_day': '6', 'service_end_day_offset': 0}]}
        preview = post(client, path + '/preview', body, case_no + ':preview')
        pending = f'historical_completed_service_volume_unresolved:assignment:{unknown_assignment}'
        assert pending in preview['accounting_pending']
        assert historical_completed_immutable_snapshot(case_no) == immutable
        apply = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'confirmed partial service evidence'}
        receipt = post(client, path + '/apply', apply, case_no + ':apply')
        assert pending in receipt['accounting_pending']
        assert post(client, path + '/apply', apply, case_no + ':apply')['replayed'] is True
        facts = MySqlHistoricalServiceAccountingRepository(connection).load(case_no, for_update=False)
        unknown = next(item for item in facts.assignments if item.staff_id == unknown_staff)
        assert unknown.actual_service_days is None and unknown.actual_service_hours is None
        assert facts.service_baseline is not None
        assert facts.service_baseline.total_actual_service_hours == Decimal(80)
        with connection.cursor() as cursor:
            cursor.execute('SELECT * FROM historical_service_day_items WHERE event_id=%s ORDER BY item_ordinal', (baseline_event,))
            assert cursor.fetchall() == baseline_items
            cursor.execute('SELECT * FROM historical_service_day_events WHERE id=%s', (baseline_event,))
            assert cursor.fetchone() == baseline_record
            cursor.execute('SELECT assignment_id,actual_service_days,actual_service_hours FROM historical_service_day_items '
                           'WHERE event_id=%s ORDER BY item_ordinal', (facts.service_baseline.event_id,))
            items = cursor.fetchall()
            assert [(row['assignment_id'], row['actual_service_days'], Decimal(str(row['actual_service_hours'])))
                    for row in items] == [(people[0][1], 5, Decimal(30)), (people[1][1], 5, Decimal(40))]
        connection.rollback()
        assert historical_completed_immutable_snapshot(case_no) == immutable
    finally:
        connection.close()


def test_historical_accounting_saves_initial_partial_service_facts_without_inventing_totals(client: TestClient) -> None:
    from infrastructure.mysql.historical_service_accounting_repository import MySqlHistoricalServiceAccountingRepository

    case_no = 'hist-partial-initial-' + uuid4().hex[:12]
    people = seed_historical_completed_pricing_people(case_no, confirm_days=False)
    immutable = historical_completed_immutable_snapshot(case_no)
    path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
    staff_id, assignment_id = people[0]
    period = {
        'assignment_identity': f'assignment:{assignment_id}', 'staff_id': staff_id,
        'actual_start_date': '2026-10-01', 'actual_end_date': '2026-10-05',
        'service_start_time': '09:00:00', 'service_end_time': '15:00:00',
        'service_hours_per_day': '6', 'service_end_day_offset': 0,
    }
    body = {'caregivers': [], 'evidence': 'confirmed first caregiver period', 'service_facts': [period]}
    preview = post(client, path + '/preview', body, case_no + ':preview')
    other = {**body, 'service_facts': [{**period, 'actual_end_date': '2026-10-04'}]}
    other_preview = post(client, path + '/preview', other, case_no + ':other-preview')
    assert preview['client_delta_ntd'] is None
    apply = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'confirmed service period'}
    key = case_no + ':apply'
    receipt = post(client, path + '/apply', apply, key)
    assert receipt['resulting_historical_day_revision'] == 0
    assert receipt['total_actual_service_days'] is None
    assert receipt['client_obligation_amount_ntd'] is None and receipt['staff_obligation_amount_ntd'] is None
    assert post(client, path + '/apply', apply, key)['replayed'] is True
    stale = client.post(path + '/apply', json={
        **other, 'preview_fingerprint': other_preview['preview_fingerprint'], 'reason': 'stale service period',
    }, headers={'Idempotency-Key': case_no + ':stale', 'X-Correlation-ID': case_no + ':stale'})
    assert stale.status_code == 409
    assert stale.json()['detail']['error']['code'] == 'historical_attribution_preview_stale'
    connection = mysql_adapter.get_connection()
    try:
        facts = MySqlHistoricalServiceAccountingRepository(connection).load(case_no, for_update=False)
        assert facts.service_baseline is None
        assert facts.accounting_pending == tuple(receipt['accounting_pending'])
        by_staff = {item.staff_id: item for item in facts.assignments}
        selected, untouched = by_staff[staff_id], by_staff[people[1][0]]
        assert selected.service_fact is not None
        assert selected.service_fact.actual_start_date == date(2026, 10, 1)
        assert selected.service_fact.actual_end_date == date(2026, 10, 5)
        assert selected.service_fact.service_hours_per_day == Decimal('6')
        assert untouched.service_fact is None
        assert all(item.actual_service_days is None and item.actual_service_hours is None for item in facts.assignments)
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) AS n FROM historical_service_day_events WHERE case_no=%s', (case_no,))
            assert cursor.fetchone()['n'] == 0
            cursor.execute('SELECT COUNT(*) AS n FROM admin_command_receipts WHERE idempotency_key=%s', (key,))
            assert cursor.fetchone()['n'] == 1
        assert historical_completed_immutable_snapshot(case_no) == immutable
    finally:
        connection.close()


def _seed_single_historical_accounting_correction(
    case_no: str, *, original_hours_per_day: int, identity: str = '一般市民', subsidy_cap: int | None = None,
    client_hourly_rate: int = 200,
) -> tuple[int, int]:
    person = seed_historical_accounting_case(case_no, identity, 96, subsidy_cap, with_staff=True)
    assert person is not None
    staff_id, assignment_id = map(int, person)
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        _seed_historical_total_original_rate(cursor, case_no, hourly_rate=client_hourly_rate)
        cursor.execute(
            "UPDATE orders SET actual_start_date='2026-10-01',service_hours_per_day=%s,"
            "service_end_time=%s WHERE case_no=%s",
            (original_hours_per_day, f'{9 + original_hours_per_day:02}:00:00', case_no),
        )
        cursor.execute('INSERT INTO staff_payable_accounts(staff_id) VALUES(%s)', (staff_id,))
        cursor.execute(
            "INSERT INTO case_architecture_bootstrap_events(case_no,order_version,client_payment_terms_event_id,"
            "client_policy_version,client_hourly_rate_ntd,payroll_policy_version,payroll_policy_kind,"
            "payroll_hourly_rate_ntd,source_identity_status,candidate_fingerprint,idempotency_key,actor,reason,"
            "correlation_id) SELECT case_no,0,current_event_id,policy_version,client_hourly_rate_ntd,"
            "'approved-rates-v1','citizen',300,'一般市民',%s,%s,'test','fixture',%s "
            "FROM client_payment_terms WHERE case_no=%s",
            ('a' * 64, f'{case_no}-bootstrap', f'{case_no}-bootstrap-correlation', case_no),
        )
        cursor.execute(
            "INSERT INTO case_payroll_rate_policy_snapshots(case_no,policy_version,policy_kind,"
            "hourly_rate_ntd,source_identity_status,source_event_id) "
            "VALUES(%s,'approved-rates-v1','citizen',300,'一般市民',%s)",
            (case_no, cursor.lastrowid),
        )
        cursor.execute(
            "INSERT INTO assignment_payroll_rate_snapshots(assignment_id,policy_version,policy_kind,"
            "hourly_rate_ntd,source_identity_status) VALUES(%s,'approved-rates-v1','citizen',300,'一般市民')",
            (assignment_id,),
        )
        connection.commit()
    return staff_id, assignment_id


def _mark_single_historical_closed(cursor, case_no: str) -> None:
    cursor.execute(
        "INSERT INTO finance_case_accounting_markers"
        "(case_no,reason,actor,source_versions,operation_key,accounting_snapshot) "
        "VALUES(%s,'Historical accounting closed','test',JSON_OBJECT(),%s,JSON_OBJECT())",
        (case_no, f'{case_no}-closed'),
    )


def test_historical_accounting_single_service_facts_can_establish_first_payable_mysql(client: TestClient) -> None:
    from subsystems.payroll.historical_baseline_obligation_sync import synchronize_historical_payroll

    case_no = 'hist-service-single-' + uuid4().hex[:12]
    staff_id, assignment_id = _seed_single_historical_accounting_correction(case_no, original_hours_per_day=8)
    path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
    body = {
        'caregivers': [], 'evidence': 'Twelve historical days; original daily hours and end date corrected',
        'service_facts': [{
            'assignment_identity': f'assignment:{assignment_id}', 'staff_id': staff_id,
            'actual_start_date': '2026-10-26', 'actual_end_date': '2026-11-06',
            'service_start_time': '09:00:00', 'service_end_time': '13:00:00',
            'service_hours_per_day': '4', 'service_end_day_offset': 0,
        }],
    }
    preview = post(client, path + '/preview', body, case_no + ':preview')
    receipt = post(client, path + '/apply', {
        **body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'Confirmed original hours and dates',
    }, case_no + ':apply')
    assert receipt['accounting_pending']
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT e.id,JSON_CONTAINS_PATH(e.result_snapshot,'one','$.service_attribution_evidence') AS attribution,"
            "i.actual_service_days,i.actual_service_hours FROM historical_service_day_projections p "
            "JOIN historical_service_day_events e ON e.id=p.current_event_id "
            "JOIN historical_service_day_items i ON i.event_id=e.id WHERE p.case_no=%s", (case_no,),
        )
        persisted = cursor.fetchone()
        assert persisted is not None
        assert (persisted['attribution'], persisted['actual_service_days'], persisted['actual_service_hours']) == (1, 12, 48)
        payable_sql = ('SELECT assignment_id,staff_id,amount_due_ntd,due_date FROM staff_obligations '
                       'WHERE case_no=%s ORDER BY obligation_identity')
        cursor.execute(payable_sql, (case_no,))
        assert not cursor.fetchall()
        _mark_single_historical_closed(cursor, case_no)
        assert synchronize_historical_payroll(connection, case_no)['action'] != 'created'
        cursor.execute(payable_sql, (case_no,))
        assert not cursor.fetchall()
        connection.rollback()
        sync = synchronize_historical_payroll(connection, case_no)
        assert sync['action'] == 'created', sync
        connection.commit()
        cursor.execute(payable_sql, (case_no,))
        assert tuple(cursor.fetchall()) == ({
            'assignment_id': assignment_id, 'staff_id': staff_id, 'amount_due_ntd': 14400,
            'due_date': date(2026, 12, 15),
        },)
        replay = synchronize_historical_payroll(connection, case_no)
        assert replay['action'] != 'created', replay
        cursor.execute(payable_sql, (case_no,))
        assert len(cursor.fetchall()) == 1
        connection.rollback()


@pytest.mark.parametrize('scenario', ['confirmed-split', 'source-end', 'missing-end', 'root-closed'])
def test_historical_accounting_counts_creates_first_bound_payables_mysql(
    client: TestClient, scenario: str,
) -> None:
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState

    case_no = 'hist-counts-initial-' + uuid4().hex[:12]
    staff_id, _ = _seed_single_historical_accounting_correction(
        case_no, original_hours_per_day=8, identity='補助市民', subsidy_cap=120,
    )
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute("INSERT INTO staff(name) VALUES('Synthetic counts caregiver')")
        substitute_id = int(cursor.lastrowid)
        cursor.execute('INSERT INTO staff_payable_accounts(staff_id) VALUES(%s)', (substitute_id,))
        cursor.execute('SELECT obligation_identity FROM staff_obligations WHERE case_no=%s', (case_no,))
        assert not cursor.fetchall()
        MySqlAccountingWorkspaceState(connection).append_subsidy_plan(case_no, 1, 'split', 'test', case_no + ':split')
        if scenario == 'missing-end':
            cursor.execute('UPDATE orders SET actual_end_date=NULL,end_date=NULL WHERE case_no=%s', (case_no,))
        elif scenario == 'source-end':
            cursor.execute('UPDATE orders SET actual_end_date=NULL WHERE case_no=%s', (case_no,))
        elif scenario == 'root-closed':
            _mark_single_historical_closed(cursor, case_no)
        connection.commit()

    path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
    body = {
        'caregivers': [
            {'staff_id': staff_id, 'actual_service_days': 8},
            {'staff_id': substitute_id, 'actual_service_days': 4},
        ],
        'evidence': 'Original historical day counts by caregiver',
    }
    if scenario in ('missing-end', 'root-closed'):
        preview = client.post(path + '/preview', json=body)
        expected_status = 409 if scenario == 'missing-end' else 422
        assert preview.status_code == expected_status, preview.text
        assert preview.json()['detail']['error']['code'] == (
            'historical_accounting_already_marked' if scenario == 'root-closed'
            else 'historical_attribution_funding_review_required'
        )
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT obligation_identity FROM staff_obligations WHERE case_no=%s', (case_no,))
            assert not cursor.fetchall()
        return

    preview = post(client, path + '/preview', body, case_no + ':preview')
    assert not preview['accounting_pending'], preview
    assert [(item['staff_id'], item['entitlement_ntd']) for item in preview['caregivers']] == [
        (staff_id, 22400), (substitute_id, 11200),
    ]
    command = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'Adopt verified day counts'}
    if scenario == 'confirmed-split':
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET actual_end_date='2026-10-21' WHERE case_no=%s", (case_no,))
            connection.commit()
        stale = client.post(path + '/apply', json=command, headers={
            'Idempotency-Key': case_no + ':stale', 'X-Correlation-ID': case_no + ':stale',
        })
        assert stale.status_code == 409, stale.text
        assert stale.json()['detail']['error']['code'] == 'historical_attribution_preview_stale'
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT obligation_identity FROM staff_obligations WHERE case_no=%s', (case_no,))
            assert not cursor.fetchall()
        new_preview = post(client, path + '/preview', body, case_no + ':fresh-preview')
        command['preview_fingerprint'] = new_preview['preview_fingerprint']

    receipt = post(client, path + '/apply', command, case_no + ':apply')
    assert receipt['staff_obligation_amount_ntd'] == 33600
    assert not receipt['accounting_pending'], receipt
    assert post(client, path + '/apply', command, case_no + ':apply')['replayed'] is True
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            'SELECT staff_id,amount_due_ntd FROM staff_obligations WHERE case_no=%s ORDER BY staff_id', (case_no,),
        )
        assert [(row['staff_id'], row['amount_due_ntd']) for row in cursor.fetchall()] == [
            (staff_id, 22400), (substitute_id, 11200),
        ]
        cursor.execute(
            'SELECT o.staff_id,i.funding_kind,i.amount_ntd,i.due_date FROM staff_obligation_installments i '
            'JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity '
            'WHERE o.case_no=%s ORDER BY o.staff_id,i.funding_kind', (case_no,),
        )
        assert [(row['staff_id'], row['funding_kind'], row['amount_ntd'], row['due_date'])
                for row in cursor.fetchall()] == [
            (staff_id, 'client', 0, date(2026, 12, 15)),
            (staff_id, 'subsidy', 22400, date(2026, 12, 15)),
            (substitute_id, 'client', 0, date(2026, 12, 15)),
            (substitute_id, 'subsidy', 11200, date(2026, 12, 15)),
        ]
        cursor.execute('SELECT id FROM staff_schedule WHERE case_no=%s', (case_no,))
        assert not cursor.fetchall()


@pytest.mark.parametrize('closed', [False, True], ids=['first-payable', 'root-closed'])
def test_historical_accounting_single_calendar_creates_schedule_and_payable_mysql(
    client: TestClient, closed: bool,
) -> None:
    case_no = 'hist-calendar-single-' + uuid4().hex[:12]
    staff_id, _ = _seed_single_historical_accounting_correction(case_no, original_hours_per_day=4)
    path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
    dates = [date(2026, 9, 30)] + [date(2026, 10, 1) + timedelta(days=offset) for offset in range(10)] + [date(2026, 10, 26)]
    selections = [{'staff_id': staff_id, 'service_dates': [day.isoformat() for day in dates]}]
    body = {
        'caregivers': [{'staff_id': staff_id, 'actual_service_days': 12}],
        'service_dates_by_staff': selections, 'evidence': 'Confirmed all twelve actual service dates',
    }
    if closed:
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            _mark_single_historical_closed(cursor, case_no)
            connection.commit()
        rejected = client.post(path + '/preview', json=body)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()['detail']['error']['code'] == 'historical_accounting_already_marked'
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT staff_id FROM staff_obligations WHERE case_no=%s', (case_no,))
            assert not cursor.fetchall()
        return
    preview = post(client, path + '/preview', body, case_no + ':preview')
    assert preview['official_service_dates'] == selections
    assert not preview['accounting_pending'], preview
    apply = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'Save confirmed historical schedule'}
    receipt = post(client, path + '/apply', apply, case_no + ':apply')
    assert receipt['staff_obligation_amount_ntd'] == 14400
    assert post(client, path + '/apply', apply, case_no + ':apply')['replayed'] is True
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            'SELECT s.staff_id,s.work_date FROM staff_schedule s JOIN scheduling_aggregates a '
            'ON a.case_no=s.case_no AND a.effective_generation_id=s.generation_id '
            'WHERE s.case_no=%s AND s.is_work_day=1 AND s.effective_marker=1 ORDER BY s.work_date', (case_no,),
        )
        assert [(item['staff_id'], item['work_date']) for item in cursor.fetchall()] == [(staff_id, day) for day in dates]
        cursor.execute('SELECT actual_start_date,actual_end_date FROM orders WHERE case_no=%s', (case_no,))
        assert cursor.fetchone() == {'actual_start_date': dates[0], 'actual_end_date': dates[-1]}
        cursor.execute('SELECT staff_id,amount_due_ntd FROM staff_obligations WHERE case_no=%s', (case_no,))
        assert tuple(cursor.fetchall()) == ({'staff_id': staff_id, 'amount_due_ntd': 14400},)


@pytest.mark.parametrize(('legacy_pending', 'existing_payable', 'prior_history', 'fixed_scheme'),
                         [(False, True, False, False), (True, True, False, False), (False, False, False, False),
                          (False, False, True, False), (False, False, False, True)],
                         ids=['first-save', 'repair-old-save', 'first-payables', 'preserve-history', 'conflicting-split'])
def test_historical_accounting_multi_calendar_rebuilds_unpaid_baseline_before_funding_is_confirmed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, legacy_pending: bool, existing_payable: bool,
    prior_history: bool, fixed_scheme: bool,
) -> None:
    from infrastructure.mysql.unsettled_accounting_adjustment import MySqlUnsettledAccountingAdjustment
    from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff
    from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting_availability
    from subsystems.payroll.historical_baseline_obligation_sync import synchronize_historical_payroll

    case_no = 'hist-calendar-three-' + uuid4().hex[:12]
    original_staff, _ = _seed_single_historical_accounting_correction(case_no, original_hours_per_day=8)
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET service_days=30,actual_end_date='2026-10-30' WHERE case_no=%s", (case_no,))
        extra_staff = []
        for name in ('Synthetic cover A', 'Synthetic cover B'):
            cursor.execute('INSERT INTO staff(name) VALUES(%s)', (name,))
            staff_id = int(cursor.lastrowid)
            cursor.execute('INSERT INTO staff_payable_accounts(staff_id) VALUES(%s)', (staff_id,))
            extra_staff.append(staff_id)
        if existing_payable or prior_history:
            before = synchronize_historical_payroll(connection, case_no)
            assert before['action'] == 'created' and before['amount_ntd'] == 72000, before
            handoff = query_subsidy_payable_handoff(connection, case_no)
            assert handoff.scheme == 'unknown' and handoff.subsidy_ntd is not None and handoff.subsidy_ntd > 0
            if prior_history:
                cursor.execute("UPDATE staff_obligations SET status='cancelled',amount_due_ntd=0 WHERE case_no=%s", (case_no,))
        else:
            cursor.execute('SELECT obligation_identity FROM staff_obligations WHERE case_no=%s', (case_no,))
            assert not cursor.fetchall()
        if fixed_scheme:
            from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState

            MySqlAccountingWorkspaceState(connection).append_subsidy_plan(case_no, 1, 'split', 'test', case_no + ':split')
        connection.commit()

    path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
    dates = {
        original_staff: [f'2026-10-{day:02d}' for day in range(1, 29)],
        extra_staff[0]: ['2026-10-31'],
        extra_staff[1]: ['2026-11-02'],
    }
    body = {
        'caregivers': [{'staff_id': staff, 'actual_service_days': len(days)} for staff, days in dates.items()],
        'service_dates_by_staff': [{'staff_id': staff, 'service_dates': days} for staff, days in dates.items()],
        'evidence': 'Verified original and two substitute shifts',
    }
    if legacy_pending:
        from infrastructure.mysql.nas_mutations import ensure_nas_procedures

        with mysql_adapter.get_connection() as connection:
            ensure_nas_procedures(connection)
        with monkeypatch.context() as legacy:
            legacy.setattr(MySqlUnsettledAccountingAdjustment, 'apply_formal_historical_in_transaction', lambda *_args, **_kwargs: None)
            old_preview = post(client, path + '/preview', body, case_no + ':old-preview')
            old_receipt = post(client, path + '/apply', {
                **body, 'preview_fingerprint': old_preview['preview_fingerprint'], 'reason': 'Saved under old rule',
            }, case_no + ':old-apply')
            assert old_receipt['resulting_historical_day_revision'] > 0, old_receipt
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT staff_id,amount_due_ntd FROM staff_obligations WHERE case_no=%s AND status='open'",
                (case_no,),
            )
            assert tuple(cursor.fetchall()) == ({'staff_id': original_staff, 'amount_due_ntd': 72000},)
            cursor.execute(
                'SELECT s.staff_id,s.work_date FROM staff_schedule s JOIN scheduling_aggregates a '
                'ON a.case_no=s.case_no AND a.effective_generation_id=s.generation_id '
                'WHERE s.case_no=%s AND s.is_work_day=1 AND s.effective_marker=1',
                (case_no,),
            )
            assert {(row['staff_id'], row['work_date'].isoformat()) for row in cursor.fetchall()} == {
                (staff_id, day) for staff_id, days in dates.items() for day in days
            }
    preview = post(client, path + '/preview', body, case_no + ':preview')
    command = {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'Confirmed actual dates'}
    if prior_history:
        applied = post(client, path + '/apply', command, case_no + ':apply')
        assert applied['accounting_pending'] == ['payroll_backfill_original_obligation_conflict'], applied
        assert post(client, path + '/apply', command, case_no + ':apply')['replayed'] is True
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT staff_id,status,amount_due_ntd FROM staff_obligations WHERE case_no=%s", (case_no,))
            rows = tuple(cursor.fetchall())
            assert len(rows) == 3
            assert {row['staff_id']: (row['status'], row['amount_due_ntd']) for row in rows} == {
                original_staff: ('cancelled', 0), extra_staff[0]: ('open', 2400), extra_staff[1]: ('open', 2400),
            }
        return
    assert not preview['accounting_pending'], preview
    applied = post(client, path + '/apply', command, case_no + ':apply')
    assert not applied['accounting_pending'], applied
    assert post(client, path + '/apply', command, case_no + ':apply')['replayed'] is True
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT staff_id,amount_due_ntd FROM staff_obligations WHERE case_no=%s AND status='open'",
            (case_no,),
        )
        rows = tuple(cursor.fetchall())
        assert len(rows) == 3
        assert {row['staff_id']: row['amount_due_ntd'] for row in rows} == {
            original_staff: 67200, extra_staff[0]: 2400, extra_staff[1]: 2400,
        }
        if fixed_scheme:
            cursor.execute(
                "SELECT o.staff_id,i.amount_ntd,i.funding_kind "
                "FROM staff_obligations o JOIN staff_obligation_installments i USING(obligation_identity) "
                "WHERE o.case_no=%s AND o.status='open'", (case_no,),
            )
            portions = tuple(cursor.fetchall())
            assert {part['staff_id'] for part in portions} == {original_staff, *extra_staff}
            assert sum(part['amount_ntd'] for part in portions) == 72000
            assert sum(part['amount_ntd'] for part in portions if part['funding_kind'] == 'subsidy') == (
                query_subsidy_payable_handoff(connection, case_no).subsidy_ntd
            )
        if not existing_payable and not fixed_scheme:
            cursor.execute(
                "SELECT due_date FROM staff_obligations WHERE case_no=%s AND status='open'", (case_no,),
            )
            assert [item['due_date'] for item in cursor.fetchall()] == [date(2026, 12, 15)] * 3
            assert query_subsidy_payable_handoff(connection, case_no).scheme == 'unknown'
            cursor.execute(
                "SELECT o.staff_id,i.funding_kind,i.amount_ntd FROM staff_obligation_installments i "
                "JOIN staff_obligations o ON o.obligation_identity=i.obligation_identity WHERE o.case_no=%s",
                (case_no,),
            )
            assert not cursor.fetchall()
        statuses = query_case_staff_accounting_availability(connection, case_no)
        for row in statuses:
            assert 'historical_payroll_assignment_source_missing' not in row.pending_reasons, row
        assert {row.staff_id for row in statuses if row.status == 'formal'} == set(dates)
        cursor.execute(
            "SELECT a.id,a.staff_id,r.hourly_rate_ntd,r.source_identity_status "
            "FROM scheduling_aggregates agg JOIN case_staff_assignments a "
            "ON a.case_no=agg.case_no AND a.generation_id=agg.effective_generation_id "
            "LEFT JOIN assignment_payroll_rate_snapshots r ON r.assignment_id=a.id "
            "WHERE agg.case_no=%s AND a.status IN ('planned','active','completed')",
            (case_no,),
        )
        effective_assignments = {row['staff_id']: row for row in cursor.fetchall()}
        assert set(effective_assignments) == set(dates)
        assert all(row['hourly_rate_ntd'] == 300 for row in effective_assignments.values())
        assert all(row['source_identity_status'].startswith('carried-from:') for row in effective_assignments.values())
        assert {row.assignment_id: row.service_days for row in statuses if row.status == 'formal'} == {
            row['id']: len(dates[staff_id]) for staff_id, row in effective_assignments.items()
        }


@pytest.mark.parametrize('scenario', ['first-save', 'recover-saved-calendar', 'manual-override', 'root-closed', 'paid'])
def test_historical_accounting_confirmed_split_rebuilds_unpaid_unsplit_payable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    from infrastructure.mysql.unsettled_accounting_adjustment import MySqlUnsettledAccountingAdjustment
    from infrastructure.mysql.accounting_workspace_repository import (
        MySqlAccountingWorkspaceState, query_subsidy_payable_handoff,
    )
    from infrastructure.mysql.nas_mutations import ensure_nas_procedures
    from subsystems.payroll.historical_baseline_obligation_sync import synchronize_historical_payroll

    case_no = 'hist-split-rebuild-' + uuid4().hex[:12]
    original_staff, _ = _seed_single_historical_accounting_correction(
        case_no, original_hours_per_day=8, client_hourly_rate=300,
    )
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        ensure_nas_procedures(connection)
        cursor.execute("UPDATE orders SET service_days=30,actual_end_date='2026-10-30' WHERE case_no=%s", (case_no,))
        cursor.execute("INSERT INTO staff(name) VALUES('Historical substitute')")
        substitute = int(cursor.lastrowid)
        cursor.execute('INSERT INTO staff_payable_accounts(staff_id) VALUES(%s)', (substitute,))
        baseline = synchronize_historical_payroll(connection, case_no)
        assert baseline['action'] == 'created' and baseline['amount_ntd'] == 72000, baseline
        cursor.execute("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s AND status='open'", (case_no,))
        old_identity = cursor.fetchone()['obligation_identity']
        cursor.execute('SELECT 1 FROM staff_obligation_installments WHERE obligation_identity=%s', (old_identity,))
        assert not cursor.fetchall()
        _historical_original_obligation(
            cursor, case_no, case_no + ':gross-first', obligation_type='first',
            amount=72000, original_amount=72000,
        )
        MySqlAccountingWorkspaceState(connection).append_subsidy_plan(case_no, 1, 'split', 'test', case_no + ':split')
        handoff = query_subsidy_payable_handoff(connection, case_no)
        subsidy = handoff.subsidy_ntd
        assert handoff.scheme == 'split' and handoff.staff_subsidy_reason is None and subsidy and 0 < subsidy < 72000
        connection.commit()
        if scenario == 'root-closed':
            _mark_single_historical_closed(cursor, case_no)
            connection.commit()
        elif scenario == 'manual-override':
            cursor.execute(
                "INSERT INTO payroll_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
                "VALUES(%s,%s,'manual',72000,72100)", (old_identity, case_no),
            )
            connection.commit()
        elif scenario == 'paid':
            from domains.staff_payables.historical_payout import (
                HistoricalStaffConfirmationKind, HistoricalStaffPayoutIntent, HistoricalStaffSourceAvailability,
            )
            from infrastructure.mysql.historical_staff_payout_repository import (
                HistoricalStaffPayoutMySqlUnitOfWork, MySqlHistoricalStaffPayoutRepository,
            )
            from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
            from subsystems.staff_payables.historical_payment_settlement import (
                ApplyHistoricalStaffPayout, HistoricalStaffPayoutWorkflow,
            )

            repository = MySqlHistoricalStaffPayoutRepository(connection)
            workflow = HistoricalStaffPayoutWorkflow(repository, lambda: HistoricalStaffPayoutMySqlUnitOfWork(connection))
            intent = HistoricalStaffPayoutIntent(
                case_no, original_staff, HistoricalStaffConfirmationKind.PAID, (old_identity,), date(2026, 11, 15), None,
                HistoricalStaffSourceAvailability.UNRECOVERABLE, case_no + ':historical-evidence',
            )
            candidate = workflow.preview(intent).candidate
            assert candidate.can_apply and candidate.adoption_receipt_id is not None
            key = case_no + ':historical-payout'
            workflow.apply(ApplyHistoricalStaffPayout(
                intent, ExpectedVersion(candidate.staff_payables_version), candidate.adoption_receipt_id,
                candidate.fingerprint, IdempotencyKey(key), ActorContext('synthetic'),
                'Keep the original historical payout', CorrelationId(key),
            ))

    path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
    body = {
        'caregivers': [{'staff_id': staff, 'actual_service_days': 15} for staff in (original_staff, substitute)],
        'service_dates_by_staff': [
            {'staff_id': staff, 'service_dates': [f'2026-10-{day:02d}' for day in days]}
            for staff, days in ((original_staff, range(1, 16)), (substitute, range(16, 31)))
        ],
        'evidence': 'Historical shift records confirm 15 days per caregiver',
    }

    def apply(preview, key):
        return post(client, path + '/apply', {
            **body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'Confirmed the historical calendar',
        }, key)

    if scenario == 'root-closed':
        rejected = client.post(path + '/preview', json=body)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()['detail']['error']['code'] == 'historical_accounting_already_marked'
        return
    if scenario == 'manual-override':
        preview = post(client, path + '/preview', body, case_no + ':manual-preview')
        assert preview['accounting_pending'] == ['payroll_frozen_difference_requires_review'], preview
        assert apply(preview, case_no + ':manual-apply')['accounting_pending'] == preview['accounting_pending']
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.obligation_identity,c.effective_ntd FROM staff_obligations o "
                "JOIN payroll_amount_controls c USING(obligation_identity) "
                "WHERE o.case_no=%s AND o.status='open'", (case_no,),
            )
            assert tuple(cursor.fetchall()) == ({'obligation_identity': old_identity, 'effective_ntd': 72100},)
            cursor.execute('SELECT 1 FROM staff_obligation_installments WHERE obligation_identity=%s', (old_identity,))
            assert not cursor.fetchall()
            cursor.execute("SELECT staff_id,amount_due_ntd FROM staff_obligations WHERE case_no=%s", (case_no,))
            rows = tuple(cursor.fetchall())
            assert len(rows) == 2
            assert {row['staff_id']: row['amount_due_ntd'] for row in rows} == {
                original_staff: 72000, substitute: 36000,
            }
        return

    if scenario == 'paid':
        preview = post(client, path + '/preview', body, case_no + ':paid-preview')
        assert preview['accounting_pending'] == ['payroll_frozen_difference_requires_review'], preview
        assert apply(preview, case_no + ':paid-apply')['accounting_pending'] == preview['accounting_pending']
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT staff_id,obligation_identity,amount_due_ntd FROM staff_obligations WHERE case_no=%s", (case_no,),
            )
            rows = tuple(cursor.fetchall())
            assert len(rows) == 2
            by_staff = {row['staff_id']: row for row in rows}
            assert (by_staff[original_staff]['obligation_identity'], by_staff[original_staff]['amount_due_ntd']) == (
                old_identity, 72000,
            )
            assert by_staff[substitute]['amount_due_ntd'] == 36000
            cursor.execute('SELECT 1 FROM staff_obligation_installments WHERE obligation_identity=%s', (old_identity,))
            assert not cursor.fetchall()
            cursor.execute('SELECT 1 FROM historical_staff_payout_events WHERE case_no=%s', (case_no,))
            assert len(cursor.fetchall()) == 1
        return

    if scenario == 'recover-saved-calendar':
        with monkeypatch.context() as old_rule:
            old_rule.setattr(MySqlUnsettledAccountingAdjustment, 'apply_formal_historical_in_transaction', lambda *_args, **_kwargs: None)
            prior = post(client, path + '/preview', body, case_no + ':old-preview')
            assert apply(prior, case_no + ':old-apply')['resulting_historical_day_revision'] > 0
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s AND status='open'", (case_no,))
            assert tuple(cursor.fetchall()) == ({'obligation_identity': old_identity},)

    preview = post(client, path + '/preview', body, case_no + ':preview')
    assert preview['accounting_pending'] == [], preview
    receipt = apply(preview, case_no + ':apply')
    assert receipt['accounting_pending'] == [], receipt
    assert apply(preview, case_no + ':apply')['replayed'] is True
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT status FROM staff_obligations WHERE obligation_identity=%s", (old_identity,))
        assert cursor.fetchone()['status'] == 'open'
        cursor.execute(
            "SELECT o.staff_id,o.amount_due_ntd,i.funding_kind,i.amount_ntd "
            "FROM staff_obligations o JOIN staff_obligation_installments i USING(obligation_identity) "
            "WHERE o.case_no=%s AND o.status='open' ORDER BY o.staff_id,i.funding_kind", (case_no,),
        )
        # Both caregivers served the same hours and days; the lower staff ID
        # is the deterministic owner of the entire new partial subsidy.
        expected = []
        primary = min(original_staff, substitute)
        for staff in sorted((original_staff, substitute)):
            share = subsidy if staff == primary else 0
            expected.extend([
                {'staff_id': staff, 'amount_due_ntd': 36000, 'funding_kind': 'client', 'amount_ntd': 36000 - share},
                {'staff_id': staff, 'amount_due_ntd': 36000, 'funding_kind': 'subsidy', 'amount_ntd': share},
            ])
        assert list(cursor.fetchall()) == expected
    readback = client.get(f'/api/v1/finance-import/cases/{case_no}/accounting')
    assert readback.status_code == 200, readback.text
    case = readback.json()['data']
    payables = [item for item in case['staff_items'] if item['summary_included'] and item['direction'] == 'payable']
    assert [item['expected_ntd'] for item in payables] == [36000, 36000]
    assert sum(item['remaining_ntd'] for item in payables) == 72000


def test_historical_accounting_multi_calendar_preserves_payout_without_bank_evidence_mysql(client: TestClient) -> None:
    from domains.staff_payables.historical_payout import (
        HistoricalStaffConfirmationKind, HistoricalStaffPayoutIntent, HistoricalStaffSourceAvailability,
    )
    from infrastructure.mysql.historical_staff_payout_repository import (
        HistoricalStaffPayoutMySqlUnitOfWork, MySqlHistoricalStaffPayoutRepository,
    )
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.staff_payables.historical_payment_settlement import (
        ApplyHistoricalStaffPayout, HistoricalStaffPayoutWorkflow,
    )

    case_no = 'hist-calendar-payout-' + uuid4().hex[:12]
    people = seed_historical_completed_pricing_people(case_no)
    staff_id, assignment_id = people[0]
    original = f'{case_no}:original:{assignment_id}'
    with mysql_adapter.get_connection() as connection:
        repository = MySqlHistoricalStaffPayoutRepository(connection)
        workflow = HistoricalStaffPayoutWorkflow(repository, lambda: HistoricalStaffPayoutMySqlUnitOfWork(connection))
        intent = HistoricalStaffPayoutIntent(
            case_no, staff_id, HistoricalStaffConfirmationKind.PAID, (original,), date(2026, 11, 15), None,
            HistoricalStaffSourceAvailability.UNRECOVERABLE, case_no + ':historical-evidence',
        )
        candidate = workflow.preview(intent).candidate
        assert candidate.can_apply and candidate.adoption_receipt_id is not None
        key = case_no + ':historical-payout'
        workflow.apply(ApplyHistoricalStaffPayout(
            intent, ExpectedVersion(candidate.staff_payables_version), candidate.adoption_receipt_id,
            candidate.fingerprint, IdempotencyKey(key), ActorContext('synthetic'),
            'Historical payout confirmed without a recoverable bank entry', CorrelationId(key),
        ))

    def payment_snapshot() -> tuple[tuple[object, ...], ...]:
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            results: list[tuple[object, ...]] = []
            for sql in (
                'SELECT * FROM staff_obligations WHERE case_no=%s ORDER BY obligation_identity',
                'SELECT * FROM staff_obligation_events WHERE case_no=%s ORDER BY id',
                'SELECT * FROM historical_staff_payout_events WHERE case_no=%s ORDER BY id',
                'SELECT * FROM historical_staff_payout_projections WHERE case_no=%s ORDER BY obligation_identity',
                'SELECT l.* FROM staff_payout_obligation_links l JOIN staff_obligations o '
                'ON o.obligation_identity=l.obligation_identity WHERE o.case_no=%s ORDER BY l.id',
            ):
                cursor.execute(sql, (case_no,))
                results.append(tuple(cursor.fetchall()))
        return tuple(results)

    before = payment_snapshot()
    assert len(before[0]) == 2 and len(before[2]) == len(before[3]) == 1 and not before[4]
    path = f'/api/v1/orders/{case_no}/historical-service-accounting/attribution'
    body = {
        'caregivers': [{'staff_id': staff, 'actual_service_days': 5} for staff, _ in people],
        'service_dates_by_staff': [
            {'staff_id': staff, 'service_dates': [
                (date(2026, 10, 1) + timedelta(days=index * 5 + offset)).isoformat() for offset in range(5)
            ]}
            for index, (staff, _) in enumerate(people)
        ],
        'evidence': 'Confirmed dates; legacy payout lacks its bank evidence',
    }
    preview = post(client, path + '/preview', body, case_no + ':preview')
    assert preview['accounting_pending'] == []
    assert payment_snapshot() == before
    command = {
        **body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'Keep the original payout',
    }
    receipt = post(client, path + '/apply', command, case_no + ':apply')
    assert receipt['accounting_pending'] == []
    assert post(client, path + '/apply', command, case_no + ':apply')['replayed'] is True
    assert payment_snapshot() == before


def test_historical_accounting_completed_pricing_settled_subsidy_is_pending_without_blocking_payroll(client):
    case_no = 'hist-subsidy-' + uuid4().hex[:12]
    seed_historical_completed_pricing_people(case_no)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,direction,bank_references,warnings,raw_payload) "
                           "VALUES(%s,'taishin','incoming','{}','[]','{}')", (uuid4().hex * 2,))
            cursor.execute("INSERT INTO government_subsidy_period_entries(period_unit,period_year,period_index,period_start,period_end,"
                           "finance_import_row_id,amount_ntd,paid_on,idempotency_key,actor) "
                           "VALUES('month',2026,10,'2026-10-01','2026-11-01',%s,28000,'2026-12-15',%s,'synthetic')",
                           (cursor.lastrowid, case_no + ':subsidy'))
            period = int(cursor.lastrowid)
            cursor.execute("INSERT INTO government_subsidy_period_members(receipt_id,case_no,service_end_date,amount_ntd) "
                           "VALUES(%s,%s,'2026-10-20',28000)", (period, case_no))
        connection.commit()
        path = f'/api/v1/accounting-pricing/cases/{case_no}'
        body = historical_completed_pricing_body(client, case_no,
            client={'covered': 360, 'excess': 300}, payroll={'covered': 360, 'excess': 300})
        preview = post(client, path + '/preview', body, case_no + ':preview')
        assert preview['historical_plan']['pending'] == ['case_pricing_settled_subsidy_correction_required']
        assert len(preview['historical_plan']['staff_updates']) == 2
        receipt = post(client, path + '/apply', {**body, 'preview_fingerprint': preview['preview_fingerprint'], 'reason': 'save confirmed payroll and pending subsidy'}, case_no + ':apply')
        assert receipt['accounting_pending'] == ['case_pricing_settled_subsidy_correction_required']
        with connection.cursor() as cursor:
            cursor.execute('SELECT amount_ntd,paid_on FROM government_subsidy_period_entries WHERE id=%s', (period,))
            assert cursor.fetchone() == {'amount_ntd': 28000, 'paid_on': date(2026, 12, 15)}
            cursor.execute('SELECT computed_ntd FROM payroll_amount_controls WHERE case_no=%s', (case_no,))
            assert [row['computed_ntd'] for row in cursor.fetchall()] == [14400, 14400]
    finally:
        connection.close()


@pytest.mark.parametrize(('explicit_manual', 'bound_policy', 'before_missing'), [
    (False, True, False), (True, True, False), (True, False, False), (False, True, True),
])
def test_historical_accounting_completed_birth_forward_reverse_uses_bound_policy_and_preserves_sources(
    client, explicit_manual, bound_policy, before_missing,
):
    from infrastructure.mysql.beclass_correction_repository import MySqlBeClassCorrectionRepository
    from infrastructure.mysql.beclass_financial_sync import MySqlBeClassFinancialSync
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.case_import.beclass_correction_workflow import BeClassCorrectionWorkflow
    revision = client.get('/api/v1/accounting-pricing').json()['data']['revision']
    bound = post(client, '/api/v1/accounting-pricing/policies', {'policy': policy(), 'expected_revision': revision}, 'hist-birth-policy-' + uuid4().hex)['revision']
    case_no = 'hist-birth-' + uuid4().hex[:12]
    people = seed_historical_completed_pricing_people(case_no)
    original_identities = tuple(f'{case_no}:original:{assignment}' for _, assignment in people)
    paid_staff, paid_assignment = people[0]
    paid_identity = original_identities[0]
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('UPDATE orders SET pricing_policy_id=%s WHERE case_no=%s', (bound if bound_policy else None, case_no))
            if not explicit_manual:
                cursor.execute('UPDATE orders SET pricing_override_event_id=NULL WHERE case_no=%s', (case_no,))
            if before_missing:
                cursor.execute("UPDATE beclass_records SET survey_details='{}' WHERE bound_case_no=%s", (case_no,))
            cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,"
                           "currency,classification_type,bank_references,warnings,raw_payload) "
                           "VALUES(%s,'taishin','2026-11-15',14000,'outgoing','TWD','staff_payout','{}','[]','{}')", (uuid4().hex * 2,))
            bank_id = cursor.lastrowid
            cursor.execute("INSERT INTO staff_payout_events(staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,"
                           "reconciliation_reference,idempotency_key,actor,reason) VALUES(%s,%s,'payout',14000,'2026-11-15',%s,%s,%s,'synthetic','original immutable payment')",
                           (paid_staff, bank_id, 'a' * 64, case_no + ':paid', case_no + ':paid'))
            cursor.execute('INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,allocated_amount_ntd,allocation_ordinal) VALUES(%s,%s,14000,1)',
                           (cursor.lastrowid, paid_identity))
            from infrastructure.mysql.staff_payout_repository import _projection_rows, _upsert_projection
            cursor.execute('SELECT aggregate_version FROM staff_payable_accounts WHERE staff_id=%s FOR UPDATE', (paid_staff,))
            payable_version = int(cursor.fetchone()['aggregate_version']) + 1
            _upsert_projection(cursor, _projection_rows(cursor, (paid_identity,))[0], payable_version)
            cursor.execute('UPDATE staff_payable_accounts SET aggregate_version=%s WHERE staff_id=%s',
                           (payable_version, paid_staff))
            cursor.execute('UPDATE staff_obligations SET payout_history_exists=1 WHERE obligation_identity=%s',
                           (paid_identity,))
            cursor.execute("INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,idempotency_key,actor,reason) "
                           "VALUES(%s,'receipt',1000,'2026-10-01',%s,%s,'synthetic','original unallocated receipt')", (case_no, case_no + ':cash', case_no + ':cash'))
        connection.commit()
        immutable = historical_completed_immutable_snapshot(case_no)
        repository = MySqlBeClassCorrectionRepository(connection)
        workflow = BeClassCorrectionWorkflow(repository, lambda: MySqlUnitOfWork(connection), MySqlBeClassFinancialSync(connection))
        for version, birth_count, amount in ((0, '雙胞胎', 14000 if explicit_manual else 18000), (1, '單胞胎', 14000)):
            changes = {'multi_birth_count': birth_count}
            preview = workflow.preview(case_no, changes, ExpectedVersion(version))
            if before_missing and version == 0:
                assert preview.before['multi_birth_count'] is None
                assert 'historical_pricing_birth_original_value_required' not in preview.historical_pricing.impact.pending
            assert [person.after_amount for person in preview.historical_pricing.impact.persons] == [amount, amount]
            assert historical_completed_immutable_snapshot(case_no) == immutable
            key = IdempotencyKey(case_no + ':birth:' + str(version))
            receipt = workflow.apply(case_no, changes, ExpectedVersion(version), preview.preview_fingerprint, key,
                ActorContext('synthetic'), 'confirmed historical birth count', CorrelationId(key.value))
            replay = workflow.apply(case_no, changes, ExpectedVersion(version), preview.preview_fingerprint, key,
                ActorContext('synthetic'), 'confirmed historical birth count', CorrelationId(key.value))
            assert replay.replayed is True and replay.resulting_version == receipt.resulting_version
            assert repository.load(case_no, for_update=False)['corrections']['multi_birth_count'] == birth_count
            connection.rollback()
            with connection.cursor() as cursor:
                cursor.execute('SELECT o.obligation_identity,COALESCE(c.computed_ntd,e.after_amount_ntd) computed_ntd,'
                    'COALESCE(c.effective_ntd,e.after_amount_ntd) effective_ntd FROM staff_obligations o '
                    'JOIN staff_obligation_events e ON e.id=o.current_event_id '
                    'LEFT JOIN payroll_amount_controls c ON c.obligation_identity=o.obligation_identity '
                    'WHERE o.case_no=%s AND o.obligation_identity IN (%s,%s)', (case_no, *original_identities))
                assert {row['obligation_identity']: (row['computed_ntd'], row['effective_ntd'])
                        for row in cursor.fetchall()} == dict.fromkeys(original_identities, (amount, amount))
                cursor.execute(
                    'SELECT obligation_amount_ntd,net_paid_ntd,balance_ntd FROM staff_payable_projections '
                    'WHERE obligation_identity=%s', (paid_identity,),
                )
                assert cursor.fetchone() == {'obligation_amount_ntd': 14000, 'net_paid_ntd': 14000, 'balance_ntd': 0}
                cursor.execute(
                    'SELECT e.source_obligation_identity,e.staff_id,e.assignment_id,e.event_type,e.direction,'
                    'e.before_amount_ntd,e.after_amount_ntd,o.amount_due_ntd '
                    'FROM staff_obligation_events e LEFT JOIN staff_obligations o '
                    'ON o.current_event_id=e.id AND o.obligation_identity=e.obligation_identity '
                    'AND o.case_no=e.case_no AND o.staff_id=e.staff_id AND o.assignment_id=e.assignment_id '
                    'AND o.source_obligation_identity=e.source_obligation_identity '
                    'AND o.obligation_kind=e.obligation_kind AND o.direction=e.direction '
                    'WHERE e.case_no=%s AND e.obligation_identity NOT IN (%s,%s) ORDER BY e.id',
                    (case_no, *original_identities),
                )
                corrections = [
                    (row['source_obligation_identity'], row['staff_id'], row['assignment_id'], row['event_type'],
                     row['direction'], row['before_amount_ntd'], row['after_amount_ntd'], row['amount_due_ntd'])
                    for row in cursor.fetchall()
                ]
                expected_corrections = []
                if not explicit_manual:
                    expected_corrections.append((paid_identity, paid_staff, paid_assignment, 'adjustment', 'payable_to_staff', 0, 4000, 4000))
                    if version == 1:
                        expected_corrections.append((paid_identity, paid_staff, paid_assignment, 'reversal', 'receivable_from_staff', 0, 4000, 4000))
                assert corrections == expected_corrections
            connection.rollback()
            current = client.get(f'/api/v1/accounting-pricing/cases/{case_no}').json()['data']
            assert current['source'] == ('manual' if explicit_manual else 'policy')
            assert current['impact']['staff_total_amount'] == amount * 2
            assert historical_completed_immutable_snapshot(case_no) == immutable
    finally:
        connection.close()


def _seed_historical_total_original_rate(cursor, case_no, *, hourly_rate=200):
    source = case_no + ':original-terms'
    cursor.execute(
        "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
        "deposit_service_days,deposit_due_date,first_payment_due_date,expected_account_version,"
        "source_event_identity,idempotency_key,actor,reason) "
        "VALUES(%s,'historical-total-fixture',%s,0,'2026-09-29','2026-09-30',0,%s,%s,"
        "'synthetic','historical T parity')", (case_no, hourly_rate, source, source))
    cursor.execute(
        "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,"
        "deposit_service_days,deposit_due_date,first_payment_due_date,current_event_id) "
        "VALUES(%s,'historical-total-fixture',%s,0,'2026-09-29','2026-09-30',%s)",
        (case_no, hourly_rate, cursor.lastrowid))


def _seed_current_financial_generation(
    cursor, case_no: str, number: int, staff_ids: tuple[int, ...],
    rows: tuple[tuple[int, date, int | None, bool], ...], *, effective: bool = True,
) -> None:
    cursor.execute(
        'INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,'
        'status,effective_marker,created_by,change_reason,cancelled_at) '
        "VALUES(%s,%s,%s,%s,%s,'synthetic','financial day parity',%s)",
        (case_no, number, number, 'effective' if effective else 'cancelled',
         1 if effective else None, None if effective else datetime(2037, 1, 1)),
    )
    generation = int(cursor.lastrowid)
    assignments = []
    for ordinal, staff in enumerate(staff_ids, 1):
        cursor.execute(
            'INSERT INTO case_staff_assignments(case_no,generation_id,staff_id,assignment_sequence,'
            'assigned_start_date,assigned_end_date,status) '
            "VALUES(%s,%s,%s,%s,'2040-01-01','2049-12-31','active')",
            (case_no, generation, staff, ordinal),
        )
        assignments.append(int(cursor.lastrowid))
    cursor.executemany(
        'INSERT INTO staff_schedule(case_no,generation_id,assignment_id,staff_id,work_date,'
        'is_work_day,effective_marker,service_hours_override) VALUES(%s,%s,%s,%s,%s,1,%s,%s)',
        [(case_no, generation, assignments[owner], staff_ids[owner], day, 1 if current else None, hours)
         for owner, day, hours, current in rows],
    )
    if effective:
        cursor.execute(
            'INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id) '
            'VALUES(%s,%s,%s,%s)', (case_no, number, number, generation),
        )



def test_historical_accounting_case_list_route_paginates_past_first_page_real_mysql(database: str) -> None:
    from api.dependencies.admin_auth import require_admin
    from api.routes.finance_import import router as finance_router

    prefix = 'list466-' + uuid4().hex[:8]
    early, late = prefix + '-01', prefix + '-02'
    for case_no in (early, late):
        seed_historical_accounting_case(case_no, '一般市民', 80, 40)

    app = FastAPI()
    app.include_router(finance_router)
    def principal():
        return AdminPrincipal(
            id=None, username='list-test', display_name='Synthetic finance list', role='system_admin',
        )

    app.dependency_overrides[require_system_admin] = principal
    app.dependency_overrides[require_admin] = principal
    path = '/api/v1/finance-import/accounting/case-list'
    with TestClient(app) as http:
        def get_page(**params):
            response = http.get(path, params={'sub_tab': 'all', 'page_size': 1, **params})
            assert response.status_code == 200, response.text
            return response.json()['data']

        first = get_page(query_text=prefix)
        assert first['total_count'] == 2
        assert first['next_cursor'] == early
        assert [row['order']['case_no'] for row in first['items']] == [early]

        second = get_page(query_text=prefix, after_case_no=first['next_cursor'])
        assert second['total_count'] == 2
        assert second['next_cursor'] is None
        assert [row['order']['case_no'] for row in second['items']] == [late]

        matched = get_page(query_text=late)
        assert matched['total_count'] == 1
        assert matched['items'] == second['items']
        assert matched['unknown_timeline_count'] == matched['unresolved_accounting_count'] == 0

        detail = http.get(f'/api/v1/finance-import/cases/{late}/accounting')
        assert detail.status_code == 200, detail.text
        item = matched['items'][0]['accounting']
        assert item is not None
        original = detail.json()['data']
        assert item['case_total_ntd'] == original['case_total_ntd']
        assert item['collection_progress'] == original['collection_progress']
        assert item['ongoing_completed'] == original['ongoing_completed']


def test_historical_accounting_case_list_current_route_returns_client_gross_not_staff_mysql(database: str) -> None:
    from api.dependencies.admin_auth import require_admin
    from api.routes.finance_import import router as finance_router

    case_no = 'list466-current-' + uuid4().hex[:8]
    seed_case(case_no, '非市民')
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('INSERT INTO client_finance_accounts(case_no) VALUES(%s)', (case_no,))
            _seed_historical_total_original_rate(cursor, case_no)
            cursor.execute(
                "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                "VALUES(%s,1,%s,'synthetic','current case list T parity',UTC_TIMESTAMP(6))",
                (case_no, json.dumps({'identity_name': '非市民', 'rule': 'non_citizen', 'subsidy_hours': 0,
                                      'client': {'covered': 0, 'excess': 355},
                                      'payroll': {'covered': 0, 'excess': 337}})),
            )
            cursor.execute(
                "UPDATE orders SET status='服務中',start_date='2048-02-01',actual_start_date='2048-02-01',"
                "pricing_policy_id=NULL,pricing_override_event_id=%s,pricing_revision=1 WHERE case_no=%s",
                (cursor.lastrowid, case_no),
            )
            cursor.execute("INSERT INTO staff(name,union_no) VALUES('Synthetic Effective Schedule Staff',%s)", (case_no + "-S",))
            scheduled_staff = int(cursor.lastrowid)
            _seed_current_financial_generation(cursor, case_no, 1, (scheduled_staff,), tuple(
                (0, date(2048, 2, 1) + timedelta(days=day), None, True) for day in range(20)
            ))
            cursor.execute("INSERT INTO staff(name,union_no) VALUES('Synthetic Formal Payee',%s)", (case_no + "-P",))
            formal_staff = int(cursor.lastrowid)
            cursor.execute(
                "INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,status) "
                "VALUES(%s,%s,2,'completed')", (case_no, formal_staff),
            )
            assignment_id = cursor.lastrowid
            identity = f'{case_no}:formal-payable'
            cursor.execute(
                "INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,"
                "obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,payroll_fingerprint,"
                "expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) "
                "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,54000,%s,0,1,%s,'synthetic','formal payee')",
                (identity, assignment_id, case_no, formal_staff, 'd' * 64, identity + ':event'),
            )
            cursor.execute(
                "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,"
                "obligation_kind,direction,amount_due_ntd,status,current_event_id,payroll_version) "
                "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',54000,'open',%s,1)",
                (identity, assignment_id, case_no, formal_staff, cursor.lastrowid),
            )
        connection.commit()
    finally:
        connection.close()

    app = FastAPI()
    app.include_router(finance_router)
    def principal():
        return AdminPrincipal(id=None, username='list-test', display_name='Synthetic finance list', role='system_admin')

    app.dependency_overrides[require_system_admin] = principal
    app.dependency_overrides[require_admin] = principal
    with TestClient(app) as http:
        listing = http.get('/api/v1/finance-import/accounting/case-list',
                           params={'sub_tab': 'all', 'query_text': case_no})
        details = http.get(f'/api/v1/finance-import/cases/{case_no}/accounting')
        assert listing.status_code == details.status_code == 200, (listing.text, details.text)
        page = listing.json()['data']
        assert page['total_count'] == 1
        assert page['items'][0]['order']['case_no'] == case_no
        # 20 days × 8 hours × 355 client rate, not the formal payroll amount.
        assert page['items'][0]['accounting']['case_total_ntd'] == 56800
        original = details.json()['data']
        assert original['case_total_ntd'] == 56800
        payee, = (item for item in original['staff_items'] if item['direction'] == 'payable')
        assert (payee['party'], payee['expected_ntd']) == ('Synthetic Formal Payee', 54000)
        assert (payee['staff_id'], payee['staff_union_no']) == (formal_staff, case_no + '-P')
        # The case list names all related caregivers, even when the newer
        # scheduled caregiver does not yet have a formal payroll obligation.
        assert set(page['items'][0]['order']['staff_display_label'].split('、')) == {
            f'{case_no}-P Synthetic Formal Payee', f'{case_no}-S Synthetic Effective Schedule Staff',
        }
        for staff_search in (case_no + '-P', case_no + '-S', 'Synthetic Effective Schedule Staff'):
            matching = http.get('/api/v1/finance-import/accounting/case-list',
                                params={'sub_tab': 'all', 'query_text': staff_search})
            assert matching.status_code == 200, matching.text
            assert case_no in {item['order']['case_no'] for item in matching.json()['data']['items']}


def test_historical_accounting_subsidy_coverage_receipts_keep_exact_lineage_and_outer_rollback(database):
    from dataclasses import replace

    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
        CoverageReceiptLineage,
        CoverageReceiptPayload,
        CoverageReceiptReversal,
        CoverageReceiptTarget,
        CoverageTargetProof,
        _fingerprint,
        _key,
        _snapshot,
        MySqlClientSubsidyCoverageReceipts,
        SubsidyCoverageReceiptConflict,
    )

    case_no = "COVER-" + uuid4().hex[:12]
    other_case = "COVER-" + uuid4().hex[:12]
    for case in (case_no, other_case):
        seed_case(case)

    connection = mysql_adapter.get_connection()
    with connection.cursor() as cursor:
        proofs = []
        for stage in ("first", "second"):
            identity = f"{case_no}:fixture:{stage}"
            _historical_original_obligation(cursor, case_no, identity, amount=12000,
                                            original_amount=48000, obligation_type=stage)
            cursor.execute("SELECT current_event_id FROM client_obligations WHERE obligation_identity=%s", (identity,))
            proofs.append(CoverageTargetProof(identity, cursor.fetchone()["current_event_id"]))
        cash_ids = []
        for n, case in enumerate((case_no, case_no, other_case)):
            cursor.execute(
                "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
                "reconciliation_reference,idempotency_key,actor,reason) "
                "VALUES(%s,'receipt',1000,'2025-12-20',%s,%s,'fixture','ordinary cash')",
                (case, case + f":ref:{n}", case + f":cash:{n}"),
            )
            cash_ids.append(cursor.lastrowid)
    lineage = CoverageReceiptLineage(case_no, tuple(cash_ids[:2]), "b" * 64, tuple(proofs))
    payload = CoverageReceiptPayload(
        case_no=case_no,
        payout_allocation_id=123,
        government_period_receipt_id=456,
        targets=(CoverageReceiptTarget(proofs[1].obligation_identity, 2000),
                 CoverageReceiptTarget(proofs[0].obligation_identity, 10000)),
        actor="fixture-operator",
        reason="fixture verified exact owner allocation",
        lineage=lineage,
    )
    metadata = {"preview_fingerprint": "a" * 64, "resulting_account_version": 1}
    try:
        adapter = MySqlClientSubsidyCoverageReceipts(connection)
        assert adapter.load(case_no, 123) is None
        original = adapter.record(payload, **metadata)
        assert adapter.load(case_no, 123) == original
        assert adapter.record(replace(
            payload, targets=payload.targets[::-1],
            lineage=replace(lineage, customer_receipt_ids=lineage.customer_receipt_ids[::-1],
                            target_proofs=lineage.target_proofs[::-1]),
        ), **metadata) == original
        with pytest.raises(SubsidyCoverageReceiptConflict, match="invalid_subsidy_coverage_source_lineage"):
            replace(lineage, customer_receipt_ids=(cash_ids[0], cash_ids[0]))
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_customer_receipt_scope_mismatch"):
            adapter.record(replace(payload, payout_allocation_id=127,
                                   lineage=replace(lineage, customer_receipt_ids=(cash_ids[2],))), **metadata)
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_target_proof_scope_mismatch"):
            adapter.record(replace(payload, payout_allocation_id=127, lineage=replace(lineage, target_proofs=(
                replace(proofs[0], original_event_id=proofs[1].original_event_id + 999999), proofs[1],
            ))), **metadata)
        legacy = replace(payload, payout_allocation_id=125, lineage=None)
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_source_lineage_required"):
            adapter.record(legacy, **metadata)
        with connection.cursor() as cursor:
            old_snapshot = _snapshot(legacy)
            assert "lineage" not in old_snapshot and "subsidy_coverage_apply.v1" in old_snapshot
            cursor.execute(
                "INSERT INTO client_finance_apply_receipts "
                "(idempotency_key, command_fingerprint, preview_fingerprint, case_no, "
                "resulting_account_version, result_snapshot) VALUES (%s,%s,%s,%s,1,%s)",
                (_key(case_no, 125, False), _fingerprint(old_snapshot), "a" * 64, case_no, old_snapshot),
            )
        old = adapter.load(case_no, 125)
        assert old is not None and old.payload.lineage is None
        assert adapter.record(legacy, **metadata) == old
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_source_lineage_required"):
            adapter.record(
                replace(legacy, reversal=CoverageReceiptReversal(old.id, "fixture:legacy:reversal")),
                **metadata,
            )
        assert adapter.load(other_case, 123) is None
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_receipt_conflict"):
            adapter.record(replace(payload, government_period_receipt_id=457), **metadata)
        reversal = replace(
            payload, reversal=CoverageReceiptReversal(original.id, "fixture:staff-reversal:7"),
            reason="fixture original payout reversed",
        )
        reverse_meta = {**metadata, "resulting_account_version": 2}
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_reversal_lineage_mismatch"):
            adapter.record(replace(reversal, case_no=other_case,
                                   lineage=replace(lineage, case_no=other_case)), **reverse_meta)
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_reversal_lineage_mismatch"):
            adapter.record(replace(reversal, targets=(CoverageReceiptTarget(proofs[0].obligation_identity, 10000),),
                                   lineage=replace(lineage, target_proofs=(proofs[0],))), **reverse_meta)
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_reversal_lineage_mismatch"):
            adapter.record(replace(reversal, lineage=None), **reverse_meta)
        reverse = adapter.record(reversal, **reverse_meta)
        assert adapter.load(case_no, 123, reversal=True) == reverse
        assert adapter.record(reversal, **reverse_meta) == reverse
        first_page = adapter.list_for_case(case_no, limit=1)
        assert first_page.receipts == (original,) and first_page.next_key == original.idempotency_key
        assert adapter.list_for_case(case_no, after_key=first_page.next_key).receipts == (reverse, old)
        assert adapter.list_for_case(other_case).receipts == ()
        with pytest.raises(SubsidyCoverageReceiptConflict, match="invalid_subsidy_coverage_page"):
            adapter.list_for_case(other_case, after_key=first_page.next_key)
        with connection.cursor() as cursor:
            cursor.execute(
                "EXPLAIN SELECT idempotency_key FROM client_finance_apply_receipts "
                "FORCE INDEX (uq_client_finance_receipt_key) "
                "WHERE idempotency_key LIKE %s AND idempotency_key>%s "
                "ORDER BY idempotency_key LIMIT 2",
                (original.idempotency_key.rsplit(":", 2)[0] + ":%", original.idempotency_key),
            )
            plan = cursor.fetchone()
            assert plan["key"] == "uq_client_finance_receipt_key" and plan["type"] == "range"
            cursor.execute(
                "INSERT INTO client_finance_apply_receipts "
                "(idempotency_key, command_fingerprint, preview_fingerprint, case_no, "
                "resulting_account_version, result_snapshot) VALUES (%s,%s,%s,%s,1,%s)",
                (original.idempotency_key.replace(":123:", ":124:"), "b" * 64, "a" * 64, other_case, "{}"),
            )
        with pytest.raises(SubsidyCoverageReceiptConflict, match="invalid_subsidy_coverage_receipt"):
            adapter.load(case_no, 124)
        with pytest.raises(SubsidyCoverageReceiptConflict, match="invalid_subsidy_coverage_receipt"):
            adapter.list_for_case(case_no)
        connection.rollback()
    finally:
        connection.close()

    second_connection = mysql_adapter.get_connection()
    try:
        assert MySqlClientSubsidyCoverageReceipts(second_connection).list_for_case(case_no).receipts == ()
    finally:
        second_connection.close()


@pytest.mark.parametrize("reversal_source", ["staff_allocation", "government_receipt", "customer_receipt"])
def test_historical_accounting_subsidy_coverage_automates_exact_balance_and_compensation(database, reversal_source, monkeypatch):
    from dataclasses import replace

    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
        CoverageReceiptLineage,
        CoverageReceiptPayload,
        CoverageReceiptReversal,
        CoverageReceiptTarget,
        CoverageTargetProof,
        MySqlClientSubsidyCoverageReceipts,
        SubsidyCoverageReceiptConflict,
    )
    from infrastructure.mysql.client_subsidy_obligation_writer import (
        PreparedCoverageTarget,
        PreparedCoverageWrite,
        VerifiedCoverageSource,
        apply_subsidy_obligation_balance,
        reverse_subsidy_coverage_for_source,
    )
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork

    case_no = "coverage-balance-" + uuid4().hex[:12]
    staff_assignment = seed_historical_accounting_case(
        case_no, "補助市民", 160, 40, with_staff=reversal_source == "staff_allocation",
    )
    identity = case_no + ":coverage:first"
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            _historical_original_obligation(cursor, case_no, identity, amount=12000,
                                           original_amount=48000, obligation_type="first")
            cursor.execute("SELECT current_event_id FROM client_obligations WHERE obligation_identity=%s", (identity,))
            event_id = cursor.fetchone()["current_event_id"]
            cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,"
                           "direction,bank_references,warnings,raw_payload,classification_type) "
                           "VALUES(%s,'sinopac','2025-12-20',36000,'incoming','{}','[]','{}','client_receipt')",
                           (uuid4().hex + uuid4().hex,))
            bank = cursor.lastrowid
            cursor.execute("INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,"
                           "occurred_on,reconciliation_reference,idempotency_key,actor,reason) "
                           "VALUES(%s,%s,'receipt',36000,'2025-12-20',%s,%s,'synthetic','original receipt')",
                           (case_no, bank, case_no + ":ref", case_no + ":cash"))
            cash_id = cursor.lastrowid
            cursor.execute("INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,"
                           "amount_ntd,allocation_ordinal) VALUES(%s,%s,36000,1)", (cash_id, identity))
            staff_allocation_id = 123
            staff_payout_event_id = None
            staff_obligation_identity = None
            if reversal_source == "staff_allocation":
                staff_id, assignment_id = staff_assignment
                staff_obligation_identity = case_no + ":coverage:staff"
                cursor.execute(
                    "INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,"
                    "obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,due_date,"
                    "payroll_fingerprint,expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) "
                    "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,48000,'2025-12-15',%s,0,1,%s,'synthetic','original staff payable')",
                    (staff_obligation_identity, assignment_id, case_no, staff_id, "d" * 64,
                     staff_obligation_identity + ":event"),
                )
                staff_event_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
                    "direction,amount_due_ntd,due_date,status,current_event_id,payroll_version,payout_history_exists) "
                    "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',48000,'2025-12-15','open',%s,1,1)",
                    (staff_obligation_identity, assignment_id, case_no, staff_id, staff_event_id),
                )
                cursor.execute(
                    "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,"
                    "bank_references,warnings,raw_payload,classification_type) "
                    "VALUES(%s,'taishin','2025-12-20',12000,'outgoing','{}','[]','{}','staff_payout')",
                    (uuid4().hex + uuid4().hex,),
                )
                staff_bank_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO staff_payout_events(staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,"
                    "bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason) "
                    "VALUES(%s,%s,'payout',12000,'2025-12-20',%s,%s,%s,'synthetic','original Taishin payout')",
                    (staff_id, staff_bank_id, "a" * 64, case_no + ":staff-payout", case_no + ":staff-payout"),
                )
                staff_payout_event_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,allocated_amount_ntd,"
                    "allocation_ordinal) VALUES(%s,%s,12000,1)",
                    (staff_payout_event_id, staff_obligation_identity),
                )
                staff_allocation_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO staff_payable_projections(obligation_identity,staff_id,obligation_amount_ntd,net_paid_ntd,"
                    "balance_ntd,status,aggregate_version,current_event_id) VALUES(%s,%s,48000,12000,36000,'partially_paid',1,%s)",
                    (staff_obligation_identity, staff_id, staff_payout_event_id),
                )
                cursor.execute(
                    "INSERT INTO staff_payable_accounts(staff_id,aggregate_version) VALUES(%s,1) "
                    "ON DUPLICATE KEY UPDATE aggregate_version=1", (staff_id,),
                )
        government_id = 456
        government_reversal_row = 0
        if reversal_source == "government_receipt":
            from infrastructure.mysql.government_period_difference_repository import initialize_balance
            from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository
            from subsystems.government_subsidy.period_reconciliation import SubsidyPeriod

            government = MySqlGovernmentSubsidyPeriodRepository(connection)
            period = SubsidyPeriod("month", 2025, 12)
            with connection.cursor() as cursor:
                cursor.execute("INSERT IGNORE INTO government_subsidy_period_years(period_year) VALUES (%s)", (period.year,))
                for direction, credit, debit in (("incoming", 12000, 0), ("outgoing", 0, 12000)):
                    cursor.execute(
                        "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,direction,credit,debit,"
                        "currency,bank_references,warnings,raw_payload,classification_type) "
                        "VALUES(%s,'legacy','2025-12-20',%s,%s,%s,'TWD','{}','[]','{}','government_subsidy')",
                        (uuid4().hex + uuid4().hex, direction, credit, debit),
                    )
                    if direction == "incoming":
                        government_id = government._insert(
                            cursor, period, cursor.lastrowid, credit, None, case_no + ":gov-source", "synthetic",
                        )
                        cursor.execute(
                            "INSERT INTO government_subsidy_period_members(receipt_id,case_no,service_end_date,amount_ntd) "
                            "VALUES(%s,%s,'2025-12-10',%s)", (government_id, case_no, credit),
                        )
                        initialize_balance(cursor, government_id, credit, credit)
                    else:
                        government_reversal_row = cursor.lastrowid
        connection.commit()

        def snapshot():
            observed = mysql_adapter.get_connection()
            try:
                with observed.cursor() as cursor:
                    def select(sql):
                        cursor.execute(sql, (case_no,))
                        return cursor.fetchall()

                    return (
                        select("SELECT amount_due_ntd,status,due_date,current_event_id,projection_version "
                               "FROM client_obligations WHERE case_no=%s AND obligation_type='first'")[0],
                        select("SELECT id,entry_type,amount_ntd,occurred_on FROM client_ledger_entries "
                               "WHERE case_no=%s ORDER BY id"),
                        select("SELECT id,after_amount_ntd,after_due_date FROM client_obligation_events "
                               "WHERE case_no=%s ORDER BY id"),
                        select("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s")[0],
                        MySqlClientSubsidyCoverageReceipts(observed).list_for_case(case_no).receipts,
                        select("SELECT a.* FROM staff_transfer_allocations a JOIN staff_monthly_settlement_details d ON d.id=a.settlement_detail_id WHERE d.case_no=%s ORDER BY a.id"),
                    )
            finally:
                observed.close()

        source = VerifiedCoverageSource(case_no, staff_allocation_id, 12000, "gross",
                                        government_period_receipt_id=government_id)
        payload = CoverageReceiptPayload(case_no, staff_allocation_id, (CoverageReceiptTarget(identity, 12000),),
                                         "synthetic", "verified exact test allocation",
                                         government_period_receipt_id=government_id,
                                         lineage=CoverageReceiptLineage(case_no, (cash_id,), "c" * 64,
                                                                        (CoverageTargetProof(identity, event_id),)))
        target = PreparedCoverageTarget(identity, 48000, 36000, 0, 12000, event_id)
        command = PreparedCoverageWrite(payload, source, 0, "a" * 64, (target,))
        original = snapshot()

        invalids = [
            (replace(command, expected_account_version=1), "subsidy_coverage_account_stale"),
            (replace(command, source=replace(source, case_no="other")), "subsidy_coverage_source_mismatch"),
            (replace(command, targets=(replace(target, nominal_ntd=12000),)),
             "subsidy_coverage_obligation_facts_changed"),
            (replace(command,
                     receipt=replace(payload, targets=(CoverageReceiptTarget(identity, 12001),)),
                     source=replace(source, covered_ntd=12001)), "subsidy_coverage_exceeds_balance"),
        ]
        for invalid, error in invalids:
            with pytest.raises(SubsidyCoverageReceiptConflict, match=error), MySqlUnitOfWork(connection):
                apply_subsidy_obligation_balance(connection, invalid)
            assert snapshot() == original

        with pytest.raises(RuntimeError, match="injected_after_balance_write"), MySqlUnitOfWork(connection):
            apply_subsidy_obligation_balance(connection, command)
            with connection.cursor() as cursor:
                cursor.execute("SELECT amount_due_ntd FROM client_obligations WHERE obligation_identity=%s", (identity,))
                assert cursor.fetchone()["amount_due_ntd"] == 0
            assert MySqlClientSubsidyCoverageReceipts(connection).load(case_no, staff_allocation_id) is not None
            raise RuntimeError("injected_after_balance_write")
        assert snapshot() == original

        with MySqlUnitOfWork(connection) as uow:
            applied = apply_subsidy_obligation_balance(connection, command)
            uow.commit()
        applied_state = snapshot()
        assert applied_state[0] == {**original[0], "amount_due_ntd": 0, "status": "settled", "projection_version": 1}
        assert [row["amount_ntd"] for row in applied_state[1]] == [36000]
        assert next(row for row in applied_state[2] if row["id"] == event_id)["after_amount_ntd"] == 48000
        assert applied_state[3]["aggregate_version"] == 1
        assert applied_state[4] == (applied,)
        assert applied_state[5] == original[5]

        reversal_id = "synthetic:staff-payout-reversal:1"
        reversal = replace(payload, reversal=CoverageReceiptReversal(applied.id, reversal_id),
                           reason="verified reversal")
        undo = PreparedCoverageWrite(reversal, replace(source, reversal_event_identity=reversal_id),
                                    1, "b" * 64, (replace(target, remaining_ntd=0),))
        wrong_undo = replace(undo, receipt=replace(reversal, reversal=CoverageReceiptReversal(applied.id + 1, reversal_id)))
        with pytest.raises(SubsidyCoverageReceiptConflict, match="subsidy_coverage_reversal_lineage_mismatch"), MySqlUnitOfWork(connection):
            apply_subsidy_obligation_balance(connection, wrong_undo)
        assert snapshot() == applied_state
        def compensate(kind, source_id):
            return reverse_subsidy_coverage_for_source(
                connection, case_no=case_no, source_kind=kind, source_id=source_id,
                source_event_identity=reversal_id, actor="synthetic", reason="verified reversal",
            )

        source_id = {"staff_allocation": staff_allocation_id, "government_receipt": government_id, "customer_receipt": cash_id}[reversal_source]
        with MySqlUnitOfWork(connection) as uow:
            assert compensate(reversal_source, source_id + 1) == ()
            uow.commit()
        assert snapshot() == applied_state

        with pytest.raises(RuntimeError, match="injected_after_source_compensation"), MySqlUnitOfWork(connection):
            assert len(compensate(reversal_source, source_id)) == 1
            raise RuntimeError("injected_after_source_compensation")
        assert snapshot() == applied_state

        if reversal_source == "government_receipt":
            from infrastructure.mysql.government_subsidy_period_repository import MySqlGovernmentSubsidyPeriodRepository
            from subsystems.government_subsidy.period_reconciliation import PeriodReconciliationApplication

            government_app = PeriodReconciliationApplication(
                MySqlGovernmentSubsidyPeriodRepository(connection), lambda: MySqlUnitOfWork(connection),
            )
            key = case_no + ":government-reversal"

            from infrastructure.mysql import client_subsidy_obligation_writer

            def fail_after_compensation(*args, **kwargs):
                reverse_subsidy_coverage_for_source(*args, **kwargs)
                raise RuntimeError("injected_after_government_compensation")

            with monkeypatch.context() as patch:
                patch.setattr(client_subsidy_obligation_writer, "reverse_subsidy_coverage_for_source", fail_after_compensation)
                with pytest.raises(RuntimeError, match="injected_after_government_compensation"):
                    government_app.reverse(government_id, government_reversal_row, key, "synthetic")
            assert snapshot() == applied_state
            with connection.cursor() as cursor:
                cursor.execute("SELECT id FROM government_subsidy_period_entries WHERE reversal_of_id=%s", (government_id,))
                assert cursor.fetchone() is None
            connection.rollback()
            government_reversal = government_app.reverse(government_id, government_reversal_row, key, "synthetic")
            assert government_app.reverse(government_id, government_reversal_row, key, "synthetic") == government_reversal
            compensated = MySqlClientSubsidyCoverageReceipts(connection).load(case_no, staff_allocation_id, reversal=True)
            assert compensated is not None and compensated.payload.reversal is not None
            assert compensated.payload.reversal.source_event_identity == f"government-period:{government_reversal}"
        elif reversal_source == "customer_receipt":
            from api.dependencies.client_refund_reversal import ClientRefundReversalApplication
            from domains.client_finance.client_refund_reversal import ClientFinanceCorrectionType
            from infrastructure.mysql.client_refund_reversal_repository import (
                ClientRefundReversalMySqlUnitOfWork, MySqlClientRefundReversalRepository,
            )
            from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
            from subsystems.client_finance.client_refund_reversal_workflow import (
                ClientRefundReversalApplyRequest, ClientRefundReversalSelection, ClientRefundReversalWorkflow,
            )

            repository = MySqlClientRefundReversalRepository(connection)
            application = ClientRefundReversalApplication(
                repository, ClientRefundReversalWorkflow(repository, lambda: ClientRefundReversalMySqlUnitOfWork(connection)),
            )
            selection = ClientRefundReversalSelection(
                case_no, ClientFinanceCorrectionType.REVERSAL, reversal_target_identities=(str(cash_id),),
                reversal_occurred_on="2025-12-21",
            )
            correlation = CorrelationId(case_no + ":client-reversal")
            preview = application.preview(selection, correlation)
            request = ClientRefundReversalApplyRequest(
                selection, ExpectedVersion(preview.account_version), preview.fingerprint,
                IdempotencyKey(case_no + ":client-reversal"), ActorContext("synthetic"),
                "Reverse original customer receipt", correlation,
            )
            receipt = application.apply(request)
            assert application.apply(request) == receipt
            assert receipt.account_version == 2
            compensated = MySqlClientSubsidyCoverageReceipts(connection).load(case_no, staff_allocation_id, reversal=True)
            assert compensated is not None and compensated.payload.reversal is not None
            assert compensated.payload.reversal.source_event_identity.startswith("client-ledger:")
        elif reversal_source == "staff_allocation":
            from api.dependencies.staff_payout import build_staff_payout_application
            from domains.staff_payables.reconciliation import StaffPayoutEventType
            from infrastructure.mysql import client_subsidy_obligation_writer
            from infrastructure.mysql.staff_payout_repository import build_reversal_reopen_identity
            from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
            from subsystems.staff_payables.payout_reconciliation import (
                StaffPayoutApplyRequest, StaffPayoutReconciliationError, StaffPayoutSelection,
            )

            staff_app = build_staff_payout_application(connection)
            selection = StaffPayoutSelection(
                StaffPayoutEventType.REVERSAL, (), (staff_obligation_identity,),
                reopen_fact_identity=build_reversal_reopen_identity(staff_payout_event_id, date(2025, 12, 21)),
            )
            correlation = CorrelationId(case_no + ":staff-reversal")
            preview = staff_app.preview(selection, correlation)
            request = StaffPayoutApplyRequest(
                selection, ExpectedVersion(preview.staff_payables_version),
                ExpectedVersion(preview.bank_facts_version), preview.fingerprint,
                IdempotencyKey(case_no + ":staff-reversal"), ActorContext("synthetic"),
                "Reverse original Taishin payout", correlation,
            )

            def fail_after_staff_compensation(*args, **kwargs):
                reverse_subsidy_coverage_for_source(*args, **kwargs)
                raise RuntimeError("injected_after_staff_compensation")

            with monkeypatch.context() as patch:
                patch.setattr(
                    client_subsidy_obligation_writer, "reverse_subsidy_coverage_for_source",
                    fail_after_staff_compensation,
                )
                with pytest.raises(StaffPayoutReconciliationError, match="transaction_failed"):
                    staff_app.apply(request)
            assert snapshot() == applied_state
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM staff_payout_events WHERE reversal_of_event_id=%s", (staff_payout_event_id,),
                )
                assert cursor.fetchone() is None
            connection.rollback()
            reversed_staff = staff_app.apply(request)
            assert reversed_staff.event_type is StaffPayoutEventType.REVERSAL
            assert staff_app.apply(request) == reversed_staff
            compensated = MySqlClientSubsidyCoverageReceipts(connection).load(
                case_no, staff_allocation_id, reversal=True,
            )
            assert compensated is not None and compensated.payload.reversal is not None
            assert compensated.payload.reversal.source_event_identity.startswith("staff-payout-event:")
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT amount_ntd FROM staff_payout_events WHERE reversal_of_event_id=%s", (staff_payout_event_id,),
                )
                assert [row["amount_ntd"] for row in cursor.fetchall()] == [12000]
                cursor.execute(
                    "SELECT net_paid_ntd,balance_ntd,status FROM staff_payable_projections WHERE obligation_identity=%s",
                    (staff_obligation_identity,),
                )
                assert cursor.fetchone() == {"net_paid_ntd": 0, "balance_ntd": 48000, "status": "payable"}
        else:
            with MySqlUnitOfWork(connection) as uow:
                (compensated,) = compensate(reversal_source, source_id)
                uow.commit()
        compensated_state = snapshot()
        if reversal_source == "customer_receipt":
            assert compensated_state[0] == {**original[0], "amount_due_ntd": 48000, "projection_version": 2}
            assert [(row["entry_type"], row["amount_ntd"]) for row in compensated_state[1]] == [
                ("receipt", 36000), ("reversal", 36000),
            ]
            assert compensated_state[2] == original[2]
        else:
            assert compensated_state[0] == {**original[0], "projection_version": 2}
            assert compensated_state[1:3] == original[1:3]
        assert compensated_state[3]["aggregate_version"] == 2
        assert compensated_state[4] == (applied, compensated)
        assert compensated_state[5] == original[5]

        with MySqlUnitOfWork(connection) as uow:
            assert apply_subsidy_obligation_balance(connection, command) == applied
            assert compensate(reversal_source, source_id) == ()
            uow.commit()
        assert snapshot() == compensated_state
    finally:
        connection.close()


def _seed_applied_staff_coverage_case():
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
        CoverageReceiptLineage,
        CoverageReceiptPayload,
        CoverageReceiptTarget,
        CoverageTargetProof,
    )
    from infrastructure.mysql.client_subsidy_obligation_writer import (
        PreparedCoverageTarget,
        PreparedCoverageWrite,
        VerifiedCoverageSource,
        apply_subsidy_obligation_balance,
    )
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork

    case_no = "coverage-lock-" + uuid4().hex[:12]
    staff_id, assignment_id = seed_historical_accounting_case(case_no, "補助市民", 160, 40, with_staff=True)
    identity = case_no + ":coverage:first"
    staff_obligation_identity = case_no + ":coverage:staff"
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            _historical_original_obligation(
                cursor, case_no, identity, amount=12000, original_amount=48000, obligation_type="first",
            )
            cursor.execute("SELECT current_event_id FROM client_obligations WHERE obligation_identity=%s", (identity,))
            event_id = cursor.fetchone()["current_event_id"]
            cursor.execute(
                "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,credit,"
                "direction,bank_references,warnings,raw_payload,classification_type) "
                "VALUES(%s,'sinopac','2025-12-20',36000,'incoming','{}','[]','{}','client_receipt')",
                (uuid4().hex + uuid4().hex,),
            )
            bank_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,"
                "occurred_on,reconciliation_reference,idempotency_key,actor,reason) "
                "VALUES(%s,%s,'receipt',36000,'2025-12-20',%s,%s,'synthetic','original receipt')",
                (case_no, bank_id, case_no + ":ref", case_no + ":cash"),
            )
            cash_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,"
                "amount_ntd,allocation_ordinal) VALUES(%s,%s,36000,1)",
                (cash_id, identity),
            )
            cursor.execute(
                "INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,"
                "obligation_kind,direction,event_type,before_amount_ntd,after_amount_ntd,due_date,"
                "payroll_fingerprint,expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) "
                "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',0,48000,'2025-12-15',%s,0,1,%s,'synthetic','original staff payable')",
                (staff_obligation_identity, assignment_id, case_no, staff_id, "d" * 64,
                 staff_obligation_identity + ":event"),
            )
            staff_event_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
                "direction,amount_due_ntd,due_date,status,current_event_id,payroll_version,payout_history_exists) "
                "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',48000,'2025-12-15','open',%s,1,1)",
                (staff_obligation_identity, assignment_id, case_no, staff_id, staff_event_id),
            )
            cursor.execute(
                "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,transaction_date,debit,direction,"
                "bank_references,warnings,raw_payload,classification_type) "
                "VALUES(%s,'taishin','2025-12-20',12000,'outgoing','{}','[]','{}','staff_payout')",
                (uuid4().hex + uuid4().hex,),
            )
            staff_bank_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO staff_payout_events(staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,"
                "bank_account_identity_hash,reconciliation_reference,idempotency_key,actor,reason) "
                "VALUES(%s,%s,'payout',12000,'2025-12-20',%s,%s,%s,'synthetic','original Taishin payout')",
                (staff_id, staff_bank_id, "a" * 64, case_no + ":staff-payout", case_no + ":staff-payout"),
            )
            staff_payout_event_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO staff_payout_obligation_links(payout_event_id,obligation_identity,allocated_amount_ntd,"
                "allocation_ordinal) VALUES(%s,%s,12000,1)",
                (staff_payout_event_id, staff_obligation_identity),
            )
            staff_allocation_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO staff_payable_projections(obligation_identity,staff_id,obligation_amount_ntd,net_paid_ntd,"
                "balance_ntd,status,aggregate_version,current_event_id) VALUES(%s,%s,48000,12000,36000,'partially_paid',1,%s)",
                (staff_obligation_identity, staff_id, staff_payout_event_id),
            )
            cursor.execute(
                "INSERT INTO staff_payable_accounts(staff_id,aggregate_version) VALUES(%s,1) "
                "ON DUPLICATE KEY UPDATE aggregate_version=1",
                (staff_id,),
            )
        connection.commit()
        payload = CoverageReceiptPayload(
            case_no, staff_allocation_id, (CoverageReceiptTarget(identity, 12000),),
            "synthetic", "verified exact test allocation", government_period_receipt_id=456,
            lineage=CoverageReceiptLineage(case_no, (cash_id,), "c" * 64, (CoverageTargetProof(identity, event_id),)),
        )
        command = PreparedCoverageWrite(
            payload,
            VerifiedCoverageSource(case_no, staff_allocation_id, 12000, "gross", government_period_receipt_id=456),
            0,
            "a" * 64,
            (PreparedCoverageTarget(identity, 48000, 36000, 0, 12000, event_id),),
        )
        with MySqlUnitOfWork(connection) as uow:
            apply_subsidy_obligation_balance(connection, command)
            uow.commit()
    finally:
        connection.close()
    return {
        "case_no": case_no,
        "identity": identity,
        "staff_id": staff_id,
        "staff_obligation_identity": staff_obligation_identity,
        "staff_payout_event_id": staff_payout_event_id,
        "staff_allocation_id": staff_allocation_id,
    }


def _staff_coverage_snapshot(seeded):
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts

    observed = mysql_adapter.get_connection()
    try:
        with observed.cursor() as cursor:
            cursor.execute(
                "SELECT amount_due_ntd,status,projection_version FROM client_obligations "
                "WHERE case_no=%s AND obligation_type='first'",
                (seeded["case_no"],),
            )
            client_obligation = cursor.fetchone()
            cursor.execute(
                "SELECT entry_type,amount_ntd FROM client_ledger_entries WHERE case_no=%s ORDER BY id",
                (seeded["case_no"],),
            )
            ledger = tuple(cursor.fetchall())
            cursor.execute(
                "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s",
                (seeded["case_no"],),
            )
            client_version = cursor.fetchone()["aggregate_version"]
            cursor.execute(
                "SELECT net_paid_ntd,balance_ntd,status FROM staff_payable_projections "
                "WHERE obligation_identity=%s",
                (seeded["staff_obligation_identity"],),
            )
            staff_projection = cursor.fetchone()
            cursor.execute(
                "SELECT COUNT(*) AS reversal_count FROM staff_payout_events WHERE reversal_of_event_id=%s",
                (seeded["staff_payout_event_id"],),
            )
            reversal_count = cursor.fetchone()["reversal_count"]
        return {
            "client_obligation": client_obligation,
            "ledger": ledger,
            "client_version": client_version,
            "receipts": MySqlClientSubsidyCoverageReceipts(observed).list_for_case(seeded["case_no"]).receipts,
            "staff_projection": staff_projection,
            "reversal_count": reversal_count,
        }
    finally:
        observed.close()


def _staff_reversal_request(seeded, connection):
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from infrastructure.mysql.staff_payout_repository import build_reversal_reopen_identity
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutApplyRequest, StaffPayoutSelection

    selection = StaffPayoutSelection(
        StaffPayoutEventType.REVERSAL,
        (),
        (seeded["staff_obligation_identity"],),
        reopen_fact_identity=build_reversal_reopen_identity(seeded["staff_payout_event_id"], date(2025, 12, 21)),
    )
    correlation = CorrelationId(seeded["case_no"] + ":staff-reversal")
    preview = build_staff_payout_application(connection).preview(selection, correlation)
    return StaffPayoutApplyRequest(
        selection,
        ExpectedVersion(preview.staff_payables_version),
        ExpectedVersion(preview.bank_facts_version),
        preview.fingerprint,
        IdempotencyKey(seeded["case_no"] + ":staff-reversal"),
        ActorContext("synthetic"),
        "Reverse original Taishin payout",
        correlation,
    )


def test_staff_coverage_reversal_backfill_lock_fails_closed_then_retries(database, monkeypatch):
    """Lock-order scope only: SQL holds the Staff-first lock used by payroll-backfill resolve.

    This is not an end-to-end payroll-backfill Finance Import entry test.
    """
    import threading

    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from infrastructure.mysql import staff_payout_repository
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutReconciliationError

    seeded = _seed_applied_staff_coverage_case()
    applied_state = _staff_coverage_snapshot(seeded)
    connection = mysql_adapter.get_connection()
    batch_locked = threading.Event()
    reversal_at_staff_lock = threading.Event()
    batch_orders_acquired = threading.Event()
    release_batch = threading.Event()
    batch_errors = []
    reversal_outcome = {}

    original_load_obligation_rows = staff_payout_repository._load_obligation_rows

    def signal_staff_lock(cursor, identities, *, lock, nowait=False):
        if lock and tuple(identities) == (seeded["staff_obligation_identity"],):
            reversal_at_staff_lock.set()
        return original_load_obligation_rows(cursor, identities, lock=lock, nowait=nowait)

    monkeypatch.setattr(staff_payout_repository, "_load_obligation_rows", signal_staff_lock)

    def batch():
        batch_connection = mysql_adapter.get_connection()
        try:
            with batch_connection.cursor() as cursor:
                cursor.execute(
                    "SELECT obligation_identity FROM staff_obligations WHERE obligation_identity=%s FOR UPDATE",
                    (seeded["staff_obligation_identity"],),
                )
                assert cursor.fetchone() is not None
                batch_locked.set()
                assert reversal_at_staff_lock.wait(10)
                cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (seeded["case_no"],))
                assert cursor.fetchone() is not None
                batch_orders_acquired.set()
                release_batch.wait(10)
            batch_connection.rollback()
        except BaseException as error:
            batch_errors.append(error)
            batch_locked.set()
            batch_orders_acquired.set()
        finally:
            batch_connection.close()

    def reversal():
        reversal_connection = mysql_adapter.get_connection()
        try:
            assert batch_locked.wait(10)
            reversal_outcome["receipt"] = build_staff_payout_application(reversal_connection).apply(request)
        except BaseException as error:
            reversal_outcome["error"] = error
        finally:
            reversal_connection.close()

    try:
        request = _staff_reversal_request(seeded, connection)
        batch_thread = threading.Thread(target=batch)
        reversal_thread = threading.Thread(target=reversal)
        batch_thread.start()
        reversal_thread.start()
        reversal_thread.join(10)
        assert not reversal_thread.is_alive()
        assert batch_orders_acquired.wait(10)
        assert isinstance(reversal_outcome.get("error"), StaffPayoutReconciliationError)
        assert "receipt" not in reversal_outcome
        assert _staff_coverage_snapshot(seeded) == applied_state
        release_batch.set()
        batch_thread.join(10)
        assert not batch_thread.is_alive()
        assert batch_errors == []

        connection.rollback()
        receipt = build_staff_payout_application(connection).apply(request)
        assert receipt.event_type is StaffPayoutEventType.REVERSAL
        compensated_state = _staff_coverage_snapshot(seeded)
        assert compensated_state["client_obligation"] == {
            "amount_due_ntd": 12000,
            "status": "open",
            "projection_version": 2,
        }
        assert compensated_state["ledger"] == ({"entry_type": "receipt", "amount_ntd": 36000},)
        assert compensated_state["client_version"] == 2
        assert len(compensated_state["receipts"]) == 2
        assert compensated_state["staff_projection"] == {
            "net_paid_ntd": 0,
            "balance_ntd": 48000,
            "status": "payable",
        }
        assert compensated_state["reversal_count"] == 1
    finally:
        release_batch.set()
        connection.close()


def test_staff_coverage_reversal_orders_lock_serializes_then_succeeds(database):
    """Lock-order scope only: SQL holds Orders/Client in owner order before reversal.

    This is not an end-to-end Finance Import batch entry test.
    """
    import threading

    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutEventType

    seeded = _seed_applied_staff_coverage_case()
    applied_state = _staff_coverage_snapshot(seeded)
    connection = mysql_adapter.get_connection()
    holder_locked = threading.Event()
    release_holder = threading.Event()
    holder_errors = []
    reversal_outcome = {}

    def holder():
        holder_connection = mysql_adapter.get_connection()
        try:
            with holder_connection.cursor() as cursor:
                cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (seeded["case_no"],))
                assert cursor.fetchone() is not None
                cursor.execute(
                    "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE",
                    (seeded["case_no"],),
                )
                assert cursor.fetchone() is not None
                holder_locked.set()
                release_holder.wait(10)
            holder_connection.rollback()
        except BaseException as error:
            holder_errors.append(error)
            holder_locked.set()
        finally:
            holder_connection.close()

    def reversal():
        reversal_connection = mysql_adapter.get_connection()
        try:
            reversal_outcome["receipt"] = build_staff_payout_application(reversal_connection).apply(request)
        except BaseException as error:
            reversal_outcome["error"] = error
        finally:
            reversal_connection.close()

    try:
        request = _staff_reversal_request(seeded, connection)
        holder_thread = threading.Thread(target=holder)
        holder_thread.start()
        assert holder_locked.wait(10)
        reversal_thread = threading.Thread(target=reversal)
        reversal_thread.start()
        reversal_thread.join(0.5)
        assert reversal_thread.is_alive()
        assert _staff_coverage_snapshot(seeded) == applied_state
        release_holder.set()
        reversal_thread.join(10)
        assert not reversal_thread.is_alive()
        holder_thread.join(10)
        assert not holder_thread.is_alive()
        assert holder_errors == []
        assert reversal_outcome["receipt"].event_type is StaffPayoutEventType.REVERSAL
        compensated_state = _staff_coverage_snapshot(seeded)
        assert compensated_state["client_obligation"]["amount_due_ntd"] == 12000
        assert compensated_state["ledger"] == ({"entry_type": "receipt", "amount_ntd": 36000},)
        assert compensated_state["client_version"] == 2
        assert len(compensated_state["receipts"]) == 2
        assert compensated_state["reversal_count"] == 1
    finally:
        release_holder.set()
        connection.close()


def test_staff_coverage_reversal_staff_account_lock_fails_closed_then_retries(database):
    """Lock-order scope only: SQL holds the Staff account lock before Taishin reversal.

    This checks the pre-obligation Staff account gate; it is not a Finance Import entry test.
    """
    from api.dependencies.staff_payout import build_staff_payout_application
    from domains.staff_payables.reconciliation import StaffPayoutEventType
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutReconciliationError

    seeded = _seed_applied_staff_coverage_case()
    applied_state = _staff_coverage_snapshot(seeded)
    connection = mysql_adapter.get_connection()
    holder = mysql_adapter.get_connection()
    try:
        request = _staff_reversal_request(seeded, connection)
        with holder.cursor() as cursor:
            cursor.execute(
                "SELECT aggregate_version FROM staff_payable_accounts WHERE staff_id=%s FOR UPDATE",
                (seeded["staff_id"],),
            )
            assert cursor.fetchone() is not None
        with pytest.raises(StaffPayoutReconciliationError, match="transaction_failed"):
            build_staff_payout_application(connection).apply(request)
        assert _staff_coverage_snapshot(seeded) == applied_state
        holder.rollback()
        connection.rollback()
        receipt = build_staff_payout_application(connection).apply(request)
        assert receipt.event_type is StaffPayoutEventType.REVERSAL
        compensated_state = _staff_coverage_snapshot(seeded)
        assert compensated_state["client_obligation"]["amount_due_ntd"] == 12000
        assert compensated_state["ledger"] == ({"entry_type": "receipt", "amount_ntd": 36000},)
        assert compensated_state["client_version"] == 2
        assert len(compensated_state["receipts"]) == 2
        assert compensated_state["reversal_count"] == 1
    finally:
        holder.rollback()
        holder.close()
        connection.close()


def test_historical_accounting_payout_preserves_unpaid_only_installment_guard(client: TestClient) -> None:
    from domains.payroll.installments import PayrollInstallment
    from domains.staff_payables.historical_payout import (
        HistoricalStaffConfirmationKind, HistoricalStaffPayoutIntent, HistoricalStaffSourceAvailability,
    )
    from infrastructure.mysql.accounting_freeze import is_subsidy_plan_accounting_frozen
    from infrastructure.mysql.historical_staff_payout_repository import (
        HistoricalStaffPayoutMySqlUnitOfWork, MySqlHistoricalStaffPayoutRepository,
    )
    from infrastructure.mysql.payroll_installments import (
        establish_confirmed_subsidy_installments, is_unpaid_client_only_installment,
        sync_unpaid_installments_for_amount,
    )
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.payroll.historical_baseline_obligation_sync import synchronize_historical_payroll
    from subsystems.staff_payables.historical_payment_settlement import (
        ApplyHistoricalStaffPayout, HistoricalStaffPayoutWorkflow,
    )

    case_no = 'hist-installment-guard-' + uuid4().hex[:12]
    staff_id, _ = _seed_single_historical_accounting_correction(
        case_no, original_hours_per_day=8, client_hourly_rate=300,
    )
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        baseline = synchronize_historical_payroll(connection, case_no)
        assert baseline['action'] == 'created', baseline
        cursor.execute(
            "SELECT obligation_identity,amount_due_ntd FROM staff_obligations "
            "WHERE case_no=%s AND obligation_kind='service_pay' AND status='open'",
            (case_no,),
        )
        root = cursor.fetchone()
        identity, amount = root['obligation_identity'], int(root['amount_due_ntd'])
        # The fixture has no formed installment; create its legitimate client funding through the owner.
        establish_confirmed_subsidy_installments(cursor, identity, (PayrollInstallment('client', amount, None),))
        assert is_unpaid_client_only_installment(cursor, identity, amount, for_update=True)
        assert not is_subsidy_plan_accounting_frozen(cursor, case_no, lock=True)
        connection.commit()

        workflow = HistoricalStaffPayoutWorkflow(
            MySqlHistoricalStaffPayoutRepository(connection),
            lambda: HistoricalStaffPayoutMySqlUnitOfWork(connection),
        )
        intent = HistoricalStaffPayoutIntent(
            case_no, staff_id, HistoricalStaffConfirmationKind.PAID, (identity,), date(2026, 11, 15), None,
            HistoricalStaffSourceAvailability.UNRECOVERABLE, case_no + ':source',
        )
        candidate = workflow.preview(intent).candidate
        assert candidate.can_apply and candidate.adoption_receipt_id is not None, candidate.blockers
        key = case_no + ':paid'
        receipt = workflow.apply(ApplyHistoricalStaffPayout(
            intent, ExpectedVersion(candidate.staff_payables_version), candidate.adoption_receipt_id,
            candidate.fingerprint, IdempotencyKey(key), ActorContext('synthetic'),
            'Confirm historical payment evidence', CorrelationId(key),
        ))
        assert receipt.obligation_identities == (identity,)
        assert any(p.obligation_identity == identity for p in workflow.readback(case_no, staff_id).projections)
        cursor.execute("SELECT status,payout_history_exists FROM staff_obligations WHERE obligation_identity=%s", (identity,))
        assert cursor.fetchone() == {'status': 'open', 'payout_history_exists': 0}
        assert is_subsidy_plan_accounting_frozen(cursor, case_no, lock=True)
        assert not is_unpaid_client_only_installment(cursor, identity, amount, for_update=True)
        assert not sync_unpaid_installments_for_amount(cursor, identity, amount, amount + 100)
        cursor.execute("SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments WHERE obligation_identity=%s", (identity,))
        assert cursor.fetchall() == [{'funding_kind': 'client', 'amount_ntd': amount, 'due_date': None}]


def test_general_citizen_identity_upgrade_real_registry_apply_persists_accounting_and_guards(client):
    """Real registry HTTP + disposable MySQL, including replay and competing settlement."""
    from api.dependencies.admin_auth import require_registry_writer
    from api.routes.client_registry import router as registry_router

    prefix = "identity-upgrade-" + uuid4().hex[:10]
    configured = policy()
    configured["effective_on"] = date.today().isoformat()
    catalog = client.get("/api/v1/accounting-pricing").json()["data"]
    post(client, "/api/v1/accounting-pricing/policies",
         {"policy": configured, "expected_revision": catalog["revision"]}, prefix + ":policy")

    def prepare_case(case_no, assigned=False):
        seed_case(case_no, identity="一般市民")
        bootstrap_case(client, case_no)
        if assigned:
            seed_assignment(case_no)
            with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
                # The helper plants a service end for its other tests; this test is pre-service.
                cursor.execute("UPDATE orders SET actual_end_date=NULL WHERE case_no=%s", (case_no,))
                connection.commit()

    def snapshot(case_no):
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT c.id,c.identity_status,c.client_profile_version,o.pricing_revision,"
                           "o.pricing_override_event_id FROM clients c JOIN orders o ON o.client_id=c.id "
                           "WHERE o.case_no=%s", (case_no,))
            root = cursor.fetchone()
            cursor.execute("SELECT COUNT(*) AS n FROM client_profile_admin_change_events WHERE client_id=%s", (root["id"],))
            profile_events = cursor.fetchone()["n"]
            cursor.execute("SELECT COUNT(*) AS n FROM case_pricing_events WHERE case_no=%s", (case_no,))
            pricing_events = cursor.fetchone()["n"]
            cursor.execute("SELECT t.deposit_service_days,t.client_hourly_rate_ntd,t.current_event_id,"
                           "e.id AS latest_event_id,e.client_hourly_rate_ntd AS latest_event_rate_ntd "
                           "FROM client_payment_terms t JOIN client_payment_terms_events e "
                           "ON e.case_no=t.case_no AND e.id=(SELECT MAX(id) FROM client_payment_terms_events "
                           "WHERE case_no=t.case_no) WHERE t.case_no=%s", (case_no,))
            payment_terms = cursor.fetchone()
            cursor.execute("SELECT o.obligation_identity,o.current_event_id,e.after_amount_ntd "
                           "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
                           "WHERE o.case_no=%s AND o.obligation_type IN ('deposit','first','second') "
                           "ORDER BY o.obligation_identity", (case_no,))
            client_obligations = cursor.fetchall()
            cursor.execute("SELECT o.obligation_identity,o.current_event_id,e.after_amount_ntd "
                           "FROM staff_obligations o JOIN staff_obligation_events e ON e.id=o.current_event_id "
                           "WHERE o.case_no=%s AND o.obligation_kind='service_pay' AND o.status<>'cancelled' "
                           "ORDER BY o.obligation_identity", (case_no,))
            staff_obligations = cursor.fetchall()
            return root, profile_events, pricing_events, payment_terms, client_obligations, staff_obligations

    app = FastAPI()
    app.include_router(registry_router)
    app.dependency_overrides[require_registry_writer] = lambda: AdminPrincipal(
        id=None, username="identity-upgrade-test", display_name="Synthetic admin", role="system_admin")
    with TestClient(app) as registry:
        case_no = prefix + "-valid"
        prepare_case(case_no, assigned=True)
        path = f"/api/v1/admin/registries/clients/{case_no}/profile"
        before = snapshot(case_no)
        body = {"changes": {"identity_status": "補助市民"}, "expected_version": before[0]["client_profile_version"]}
        preview = post(registry, path + "/preview", body, case_no + ":preview")
        assert snapshot(case_no) == before
        amounts = preview["identity_pricing_impact"]["after"]
        assert amounts["client_amount"] < preview["identity_pricing_impact"]["before"]["client_amount"]
        assert amounts["subsidy_amount"] > preview["identity_pricing_impact"]["before"]["subsidy_amount"]
        apply_body = {**body, "preview_fingerprint": preview["preview_fingerprint"],
                      "reason": "Synthetic manager confirms subsidy eligibility"}
        receipt = post(registry, path + "/apply", apply_body, case_no + ":apply")
        assert receipt["readback"]["identity_status"] == "補助市民"
        after = snapshot(case_no)
        assert after[0]["identity_status"] == "補助市民"
        assert after[0]["client_profile_version"] == before[0]["client_profile_version"] + 1
        assert after[0]["pricing_revision"] == before[0]["pricing_revision"] + 1
        assert after[1:3] == (before[1] + 1, before[2] + 1)
        assert after[3]["deposit_service_days"] == 0
        assert sum(int(row["after_amount_ntd"]) for row in after[4]) == amounts["client_amount"]
        assert after[5] and sum(int(row["after_amount_ntd"]) for row in after[5]) == amounts["staff_total_amount"]
        pricing = client.get(f"/api/v1/accounting-pricing/cases/{case_no}").json()["data"]
        assert pricing["terms"]["identity_name"] == "補助市民"
        assert pricing["terms"]["rule"] == "social"
        target_rates = pricing["terms"]["client"]
        expected_rate = target_rates["covered"] if target_rates["covered"] > 0 else target_rates["excess"]
        assert expected_rate > 0
        assert before[3]["client_hourly_rate_ntd"] != expected_rate
        assert after[3]["client_hourly_rate_ntd"] == after[3]["latest_event_rate_ntd"] == expected_rate
        assert after[3]["current_event_id"] == after[3]["latest_event_id"] != before[3]["current_event_id"]
        assert pricing["impact"]["subsidy_amount"] == amounts["subsidy_amount"]
        assert post(registry, path + "/apply", apply_body, case_no + ":apply")["replayed"]
        assert snapshot(case_no) == after

        # Exercise the existing reverse conversion through the same real registry
        # endpoint, with a different covered rate and an immutable event readback.
        reverse_body = {"changes": {"identity_status": "一般市民"},
                        "expected_version": after[0]["client_profile_version"]}
        reverse_preview = post(registry, path + "/preview", reverse_body, case_no + ":reverse-preview")
        assert snapshot(case_no) == after
        reverse_apply = {**reverse_body, "preview_fingerprint": reverse_preview["preview_fingerprint"],
                         "reason": "Synthetic manager confirms general citizen eligibility"}
        reverse_receipt = post(registry, path + "/apply", reverse_apply, case_no + ":reverse-apply")
        assert reverse_receipt["readback"]["identity_status"] == "一般市民"
        reversed_state = snapshot(case_no)
        reverse_pricing = client.get(f"/api/v1/accounting-pricing/cases/{case_no}").json()["data"]
        reverse_rates = reverse_pricing["terms"]["client"]
        reverse_rate = reverse_rates["covered"] if reverse_rates["covered"] > 0 else reverse_rates["excess"]
        assert reverse_rate > 0 and reverse_rate != expected_rate
        assert reversed_state[3]["client_hourly_rate_ntd"] == reversed_state[3]["latest_event_rate_ntd"] == reverse_rate
        assert reversed_state[3]["current_event_id"] == reversed_state[3]["latest_event_id"] != after[3]["current_event_id"]
        assert reversed_state[3]["deposit_service_days"] == 5
        assert post(registry, path + "/apply", reverse_apply, case_no + ":reverse-apply")["replayed"]
        assert snapshot(case_no) == reversed_state

        for blocker in ("settled", "historical"):
            case_no = prefix + "-" + blocker
            prepare_case(case_no)
            path = f"/api/v1/admin/registries/clients/{case_no}/profile"
            prospective = snapshot(case_no)
            body = {"changes": {"identity_status": "補助市民"}, "expected_version": prospective[0]["client_profile_version"]}
            preview = post(registry, path + "/preview", body, case_no + ":preview")
            with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
                if blocker == "settled":
                    cursor.execute("INSERT INTO finance_import_rows(dedup_fingerprint,format_id,direction,bank_references,warnings,raw_payload) "
                                   "VALUES(%s,'taishin','incoming','{}','[]','{}')", (uuid4().hex + uuid4().hex,))
                    cursor.execute("INSERT INTO government_subsidy_period_entries(period_unit,period_year,period_index,"
                                   "period_start,period_end,finance_import_row_id,amount_ntd,paid_on,idempotency_key,actor) "
                                   "VALUES('month',2026,10,'2026-10-01','2026-11-01',%s,12000,'2026-12-15',%s,'synthetic')",
                                   (cursor.lastrowid, case_no + ":settled"))
                    cursor.execute("INSERT INTO government_subsidy_period_members(receipt_id,case_no,service_end_date,amount_ntd) "
                                   "VALUES(%s,%s,'2026-10-20',12000)", (cursor.lastrowid, case_no))
                else:
                    cursor.execute("UPDATE orders SET status='歷史訂單－帳務完成' WHERE case_no=%s", (case_no,))
                connection.commit()
            before_denial = snapshot(case_no)
            response = registry.post(path + "/apply", json={**body, "preview_fingerprint": preview["preview_fingerprint"]},
                headers={"Idempotency-Key": case_no + ":deny", "X-Correlation-ID": case_no + ":deny"})
            assert response.status_code == 409, response.text
            assert ("case_pricing_settled_subsidy_correction_required" if blocker == "settled"
                    else "profile_identity_change_unavailable") in response.text
            assert snapshot(case_no) == before_denial


@pytest.mark.parametrize("terms_apply", [False, True])
def test_ordered_plan_snapshot_persists_through_existing_pricing_event_pointer(database, terms_apply):
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.pricing_configuration_repository import (
        _append_case_pricing_event, load_case_ordered_service_plans, load_case_pricing,
        ordered_plans_payload,
    )
    case_no = "SYNTH-ORDERED-PLANS-" + uuid4().hex[:8]
    seed_case(case_no)
    connection = mysql_adapter.get_connection()
    try:
        entitlement = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                                      HourlyRates(300, 350), HourlyRates(300, 320),
                                      daily_subsidy_hours=Decimal(8))
        self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                                    HourlyRates(0, 350), HourlyRates(0, 320))
        plans = (ServicePricingPlan(3, Decimal(24), self_pay),
                 ServicePricingPlan(17, Decimal(8), entitlement))
        with connection.cursor() as cursor:
            cursor.execute("SELECT case_no,pricing_policy_id,pricing_override_event_id,pricing_revision,lifecycle_version,"
                           "'補助市民' AS client_identity_status FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
            row = cursor.fetchone()
            assert load_case_ordered_service_plans(cursor, row) == ()
            event_id = _append_case_pricing_event(
                cursor, case_no, row["pricing_revision"], ordered_plans_payload(entitlement, plans),
                "synthetic-test", "ordered snapshot qualification",
                terms_order_version=row["lifecycle_version"] if terms_apply else None,
            )
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute("SELECT case_no,pricing_policy_id,pricing_override_event_id,pricing_revision,lifecycle_version,"
                           "'補助市民' AS client_identity_status FROM orders WHERE case_no=%s", (case_no,))
            saved = cursor.fetchone()
            assert saved["pricing_override_event_id"] == event_id
            assert saved["pricing_revision"] == row["pricing_revision"] + 1
            assert saved["lifecycle_version"] == row["lifecycle_version"] + (0 if terms_apply else 1)
            assert load_case_ordered_service_plans(cursor, saved) == plans
            assert load_case_pricing(cursor, saved).identity_name == entitlement.identity_name
            from infrastructure.mysql.order_terms_read_model import load_order_facts
            order = load_order_facts(cursor, case_no, for_update=False)
            assert order.terms.service_day_quotas == tuple(plan.quota for plan in plans)
            assert order.terms.agreed_service_hours == 208
    finally:
        connection.close()


@pytest.mark.parametrize("reverse", [False, True], ids=["self-pay-first", "subsidy-first"])
def test_ordered_plans_real_terms_preview_apply_readback_and_replay(client, reverse):
    """Exercise the original HTTP mutation and its transaction, not a direct event insert."""
    from infrastructure.mysql.order_terms_read_model import load_order_facts, select_order
    from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans
    from tests.domains.orders.subsystems.orders.integration.test_order_terms_empty_service_time_disposable_mysql import (
        _client, _seed,
    )

    case_no = "SYNTH-TERMS-PLANS-" + uuid4().hex[:12]
    revision = client.get("/api/v1/accounting-pricing").json()["data"]["revision"]
    bound = post(client, "/api/v1/accounting-pricing/policies", {
        "policy": policy(), "expected_revision": revision,
    }, case_no + ":policy")["revision"]
    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        _seed(connection, service_days=7, empty_service_time=False, case_no=case_no)
        cursor.execute("UPDATE clients SET identity_status='補助市民',service_type='連續服務' WHERE case_no=%s", (case_no,))
        cursor.execute("UPDATE orders SET pricing_policy_id=%s WHERE case_no=%s", (bound, case_no))
        cursor.execute(
            "INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) VALUES(%s,'admin_manual',%s)",
            (case_no, json.dumps({"特殊計費:胎數": "單胞胎"})),
        )
        connection.commit()
        before = select_order(cursor, case_no, lock=False)
        before_revision = int(before["pricing_revision"])
        cursor.execute("SELECT COUNT(*) AS total FROM case_pricing_events WHERE case_no=%s", (case_no,))
        before_event_count = int(cursor.fetchone()["total"])

    with mysql_adapter.get_connection() as connection, _client(connection) as terms_client:
        path = f"/api/v1/orders/{case_no}/terms"
        response = terms_client.get(path)
        assert response.status_code == 200, response.text
        query = response.json()["data"]
        assert query["service_mode"] == "連續服務"
        assert {option["identity_name"] for option in query["ordered_pricing_options"]} == {"非市民", "補助市民"}
        choices = [
            {"identity_name": "非市民", "service_days": 3, "daily_hours": "24",
             "client": {"covered": 350, "excess": 350}, "payroll": {"covered": 320, "excess": 320}},
            {"identity_name": "補助市民", "service_days": 4, "daily_hours": "8"},
        ]
        if reverse:
            choices.reverse()
        first_hours = int(choices[0]["daily_hours"])
        proposed = {
            **query["terms"], "service_days": 7, "service_hours_per_day": first_hours,
            "service_time": {"start_time": "09:00:00", "end_time": ("09:00:00" if first_hours == 24 else "17:00:00"),
                             "end_day_offset": 1 if first_hours == 24 else 0},
            "ordered_pricing_choices": choices,
        }
        preview = post(terms_client, path + "/preview", {"proposed_terms": proposed}, case_no + ":preview")
        assert preview["requires_formal_apply"] is True
        command = {
            "proposed_terms": proposed,
            "expected_order_version": query["order_version"],
            "expected_scheduling_version": query["scheduling_version"],
            "expected_client_finance_version": preview["client_finance_version"],
            "expected_payroll_version": preview["payroll_version"],
            "preview_fingerprint": preview["preview_fingerprint"],
            "requires_formal_apply": True,
            "reason": "Synthetic ordered plans transaction",
        }
        receipt = post(terms_client, path + "/apply", command, case_no + ":apply")
        assert receipt["order_version"] == query["order_version"] + 1
        assert post(terms_client, path + "/apply", command, case_no + ":apply") == receipt
        readback = terms_client.get(path).json()["data"]
        assert readback["order_version"] == receipt["order_version"]
        assert [(c["identity_name"], c["service_days"], Decimal(str(c["daily_hours"])))
                for c in readback["terms"]["ordered_pricing_choices"]] == [
                    (c["identity_name"], c["service_days"], Decimal(c["daily_hours"])) for c in choices
                ]

    with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
        saved = select_order(cursor, case_no, lock=False)
        assert int(saved["pricing_revision"]) == before_revision + 1
        plans = load_case_ordered_service_plans(cursor, saved)
        order = load_order_facts(cursor, case_no, for_update=False)
        assert order.terms.agreed_service_hours == 104
        assert order.terms.service_day_quotas == tuple(plan.quota for plan in plans)
        assert [p.terms.identity_name for p in plans] == [c["identity_name"] for c in choices]
        cursor.execute("SELECT COUNT(*) AS total FROM case_pricing_events WHERE case_no=%s", (case_no,))
        assert int(cursor.fetchone()["total"]) == before_event_count + 1


@pytest.mark.parametrize("source,target", [("一般市民", "補助市民"), ("補助市民", "一般市民")])
def test_identity_conversion_real_registry_checks_ordered_plan_and_candidate_history(client, source, target):
    from api.dependencies.admin_auth import require_registry_writer
    from api.routes.client_registry import router as registry_router
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from infrastructure.mysql.order_terms_read_model import select_order
    from infrastructure.mysql.pricing_configuration_repository import (
        _append_case_pricing_event, load_ordered_plan_options, ordered_plans_payload,
    )

    case_no = "SYNTH-IDENTITY-PLAN-" + uuid4().hex[:12]
    configured = policy()
    configured["effective_on"] = date.today().isoformat()
    current = client.get("/api/v1/accounting-pricing").json()["data"]
    post(client, "/api/v1/accounting-pricing/policies",
         {"policy": configured, "expected_revision": current["revision"]}, case_no + ":policy")
    seed_case(case_no, identity=source)
    bootstrap_case(client, case_no)
    app = FastAPI()
    app.include_router(registry_router)
    app.dependency_overrides[require_registry_writer] = lambda: AdminPrincipal(
        id=None, username="synthetic-identity-guard", display_name="Synthetic admin", role="system_admin")

    def snapshot():
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT c.identity_status,c.client_profile_version,o.pricing_override_event_id,o.pricing_revision "
                           "FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s", (case_no,))
            root = cursor.fetchone()
            cursor.execute("SELECT COUNT(*) AS n FROM case_pricing_events WHERE case_no=%s", (case_no,))
            events = cursor.fetchone()
            cursor.execute("SELECT e.id,e.status,e.active_marker,e.service_start_date,e.service_end_date "
                           "FROM caregiver_candidate_contact_pools p JOIN caregiver_candidate_contact_entries e ON e.pool_id=p.id "
                           "WHERE p.case_no=%s", (case_no,))
            contacts = cursor.fetchall()
            return root, events, contacts

    with TestClient(app) as registry:
        path = f"/api/v1/admin/registries/clients/{case_no}/profile"
        body = {"changes": {"identity_status": target}, "expected_version": snapshot()[0]["client_profile_version"]}
        preview = post(registry, path + "/preview", body, case_no + ":before")
        assert not preview["candidate_recontact_required"]
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic candidate')")
            staff_id = cursor.lastrowid
            cursor.execute("INSERT INTO caregiver_candidate_contact_pools(case_no,created_by) VALUES(%s,'synthetic')", (case_no,))
            pool_id = cursor.lastrowid
            cursor.execute("INSERT INTO caregiver_candidate_contact_entries(pool_id,staff_id,service_start_date,service_end_date,coverage_fingerprint,status,active_marker) "
                           "VALUES(%s,%s,'2026-10-01','2026-10-20',%s,'active',1)", (pool_id, staff_id, "a" * 64))
            connection.commit()
        before = snapshot()
        response = registry.post(path + "/apply", json={**body, "preview_fingerprint": preview["preview_fingerprint"]},
            headers={"Idempotency-Key": case_no + ":late-contact", "X-Correlation-ID": case_no + ":late-contact"})
        assert response.status_code == 409 and "profile_preview_fingerprint_mismatch" in response.text
        assert snapshot() == before
        preview = post(registry, path + "/preview", body, case_no + ":warn")
        assert preview["candidate_recontact_required"]
        assert snapshot() == before

        # Plant a competing, committed explicit plan snapshot after preview,
        # using the production event writer and the case's bound policy options.
        with mysql_adapter.get_connection() as connection, connection.cursor() as cursor:
            row = select_order(cursor, case_no, lock=True)
            options = load_ordered_plan_options(cursor, row, lock=True)
            self_pay = next(option for option in options if option.identity_name == "非市民")
            entitlement = next(option for option in options if option.identity_name == source)
            plans = (ServicePricingPlan(3, Decimal(24), self_pay),
                     ServicePricingPlan(17, Decimal(8), entitlement))
            _append_case_pricing_event(cursor, case_no, row["pricing_revision"], ordered_plans_payload(entitlement, plans),
                                       "synthetic", "concurrent ordered plan fixture")
            connection.commit()
        before = snapshot()
        response = registry.post(path + "/preview", json=body)
        assert response.status_code == 409 and "profile_identity_segmented_plans_require_update" in response.text
        response = registry.post(path + "/apply", json={**body, "preview_fingerprint": preview["preview_fingerprint"]},
            headers={"Idempotency-Key": case_no + ":late-plans", "X-Correlation-ID": case_no + ":late-plans"})
        assert response.status_code == 409 and "profile_identity_segmented_plans_require_update" in response.text
        assert snapshot() == before
