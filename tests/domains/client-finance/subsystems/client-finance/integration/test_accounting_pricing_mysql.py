"""Synthetic localhost evidence through real HTTP, writers and MySQL transactions."""

from argparse import Namespace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import os
import json
import re
from uuid import uuid4
from typing import Any
from dataclasses import dataclass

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


@pytest.fixture(scope="module")
def client(database):
    app = FastAPI()
    app.include_router(pricing_router)
    app.include_router(bootstrap_router)
    from api.routes.historical_service_accounting import router as historical_router
    app.include_router(historical_router)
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


def test_historical_accounting_subsidy_evidence_batch_matches_single_case_reads_real_mysql(database):
    from infrastructure.mysql.accounting_workspace_repository import (
        query_reconciled_subsidy_evidence,
        query_reconciled_subsidy_evidence_batch,
    )

    bank_case = '466EVIDBANK01'
    allocation_case = '466EVIDALLOC01'
    seed_case(bank_case)
    seed_case(allocation_case)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            receipt_before = {}
            bank_fingerprint = 'e' * 63 + '1'
            for case_no, with_bank in ((bank_case, True), (allocation_case, False)):
                if with_bank:
                    cursor.execute(
                        "INSERT INTO finance_import_rows(dedup_fingerprint,format_id,direction,bank_references,warnings,raw_payload) "
                        "VALUES(%s,'taishin','incoming',JSON_ARRAY(),JSON_ARRAY(),JSON_OBJECT())",
                        (bank_fingerprint,),
                    )
                    bank_row_id = cursor.lastrowid
                else:
                    bank_row_id = None
                cursor.execute(
                    "INSERT INTO client_ledger_entries(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,"
                    "reconciliation_reference,idempotency_key,actor,reason) "
                    "VALUES(%s,%s,'receipt',100,'2026-10-20',%s,%s,'synthetic','batch parity fixture')",
                    (case_no, bank_row_id, case_no + ':reference', case_no + ':receipt'),
                )
                receipt_before[case_no] = cursor.lastrowid
                if not with_bank:
                    entry_id = cursor.lastrowid
                    obligation_identity = case_no + ':obligation'
                    cursor.execute(
                        "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
                        "before_amount_ntd,after_amount_ntd,source_event_identity,expected_account_version,idempotency_key,actor,reason) "
                        "VALUES(%s,%s,'first','receivable_from_client','established',0,100,%s,0,%s,'synthetic','batch parity fixture')",
                        (obligation_identity, case_no, obligation_identity + ':source', obligation_identity + ':event'),
                    )
                    event_id = cursor.lastrowid
                    cursor.execute(
                        "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
                        "due_date,status,current_event_id,projection_version) "
                        "VALUES(%s,%s,'first','receivable_from_client',100,'2026-10-20','open',%s,0)",
                        (obligation_identity, case_no, event_id),
                    )
                    cursor.execute(
                        "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
                        "VALUES(%s,%s,100,1)", (entry_id, obligation_identity),
                    )
        connection.commit()

        def touched_rows():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT e.case_no,e.id,e.amount_ntd,e.finance_import_row_id,e.entry_type,e.reconciliation_reference,e.idempotency_key "
                    "FROM client_ledger_entries e WHERE e.id IN (%s,%s) ORDER BY e.case_no,e.id",
                    (receipt_before[bank_case], receipt_before[allocation_case]),
                )
                receipts = tuple(cursor.fetchall())
                cursor.execute("SELECT id,dedup_fingerprint,direction FROM finance_import_rows WHERE dedup_fingerprint=%s",
                               (bank_fingerprint,))
                banks = tuple(cursor.fetchall())
                cursor.execute("SELECT obligation_identity,case_no,amount_due_ntd,status FROM client_obligations "
                               "WHERE obligation_identity=%s", (allocation_case + ':obligation',))
                obligations = tuple(cursor.fetchall())
                cursor.execute("SELECT obligation_identity,case_no,event_type,before_amount_ntd,after_amount_ntd "
                               "FROM client_obligation_events WHERE obligation_identity=%s",
                               (allocation_case + ':obligation',))
                events = tuple(cursor.fetchall())
                cursor.execute("SELECT ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal "
                               "FROM client_ledger_obligation_allocations WHERE ledger_entry_id=%s",
                               (receipt_before[allocation_case],))
                allocations = tuple(cursor.fetchall())
            return receipts, banks, obligations, events, allocations

        before = touched_rows()
        cases = (bank_case, allocation_case)
        single = {case_no: query_reconciled_subsidy_evidence(connection, case_no) for case_no in cases}
        batch = query_reconciled_subsidy_evidence_batch(connection, list(cases))
        assert batch == single
        assert batch[bank_case].receipts == ((f'client:{receipt_before[bank_case]}', 100),)
        assert batch[allocation_case].receipts == ((f'client:{receipt_before[allocation_case]}', 100),)
        assert batch[bank_case].ambiguous is False
        assert batch[allocation_case].ambiguous is False
        assert touched_rows() == before
    finally:
        connection.close()


def test_historical_accounting_recorded_stage_batch_matches_canonical_mysql_query(database):
    from infrastructure.mysql.client_payments_query_repository import (
        query_case_accounting,
        query_recorded_collection_stage_items_batch,
    )

    case_no = '466STAGEBATCH01'
    empty_case_no = '466STAGEEMPTY01'
    seed_case(case_no)
    seed_case(empty_case_no)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute('INSERT INTO client_finance_accounts(case_no) VALUES(%s)', (case_no,))
            identities = {
                'first': case_no + ':first',
                'second': case_no + ':second',
            }
            # Insert in reverse identity order; both readers must return canonical identity order.
            for stage, amount, due_date in (
                ('second', 2500, '2026-10-19'),
                ('first', 1000, '2026-10-12'),
            ):
                identity = identities[stage]
                cursor.execute(
                    "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
                    "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
                    "idempotency_key,actor,reason) VALUES(%s,%s,%s,'receivable_from_client','established',0,%s,%s,%s,0,%s,"
                    "'synthetic','recorded stage batch parity')",
                    (identity, case_no, stage, amount, due_date, identity + ':source', identity + ':event'),
                )
                event_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
                    "due_date,status,current_event_id,projection_version) "
                    "VALUES(%s,%s,%s,'receivable_from_client',%s,%s,'open',%s,0)",
                    (identity, case_no, stage, amount, due_date, event_id),
                )

            cursor.execute(
                "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
                "idempotency_key,actor,reason) VALUES(%s,'receipt',400,'2026-10-20',%s,%s,'synthetic','batch parity receipt')",
                (case_no, case_no + ':receipt', case_no + ':receipt'),
            )
            receipt_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
                "VALUES(%s,%s,400,1)", (receipt_id, identities['first']),
            )
            cursor.execute(
                "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
                "reversal_of_entry_id,idempotency_key,actor,reason) "
                "VALUES(%s,'reversal',100,'2026-10-21',%s,%s,%s,'synthetic','batch parity reversal')",
                (case_no, case_no + ':reversal', receipt_id, case_no + ':reversal'),
            )
            reversal_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
                "VALUES(%s,%s,100,1)", (reversal_id, identities['first']),
            )
        connection.commit()

        def touched_rows():
            with connection.cursor() as cursor:
                rows = {}
                cursor.execute('SELECT * FROM orders WHERE case_no IN (%s,%s) ORDER BY case_no', (case_no, empty_case_no))
                rows['orders'] = tuple(cursor.fetchall())
                cursor.execute(
                    'SELECT c.* FROM clients c JOIN orders o ON o.client_id=c.id '
                    'WHERE o.case_no IN (%s,%s) ORDER BY o.case_no', (case_no, empty_case_no),
                )
                rows['clients'] = tuple(cursor.fetchall())
                for table in ('client_finance_accounts', 'client_obligation_events', 'client_obligations', 'client_ledger_entries'):
                    cursor.execute(f'SELECT * FROM {table} WHERE case_no=%s ORDER BY 1', (case_no,))
                    rows[table] = tuple(cursor.fetchall())
                cursor.execute(
                    'SELECT a.* FROM client_ledger_obligation_allocations a '
                    'JOIN client_ledger_entries l ON l.id=a.ledger_entry_id WHERE l.case_no=%s ORDER BY a.id',
                    (case_no,),
                )
                rows['client_ledger_obligation_allocations'] = tuple(cursor.fetchall())
                return rows

        before = touched_rows()
        canonical = query_case_accounting(connection, case_no)[0]
        batch = query_recorded_collection_stage_items_batch(connection, (case_no, empty_case_no))

        assert batch[case_no] == canonical
        assert batch[empty_case_no] == ()
        assert [item.identity for item in batch[case_no]] == [identities['first'], identities['second']]
        first, second = batch[case_no]
        assert (first.label, first.expected_ntd, first.actual_ntd, first.has_payment, first.due_date,
                first.payment_stage, first.source_event_identity) == (
            '第一期', 1300, 300, True, '2026-10-12', 'first', identities['first'] + ':source',
        )
        assert (second.label, second.expected_ntd, second.actual_ntd, second.has_payment, second.due_date,
                second.payment_stage, second.source_event_identity) == (
            '第二期', 2500, 0, False, '2026-10-19', 'second', identities['second'] + ':source',
        )
        assert touched_rows() == before
    finally:
        connection.close()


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
    ('補助市民', 128, 120, False), ('補助市民', 80, None, None),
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
        assert data['full_subsidy'] is (eligibility is True)
        assert data['client_items'] == [] and data['zero_stages'] == []
        assert data['staff_items'] == [] and data['staff_receivable_ntd'] is None
        assert data['customer_amount_ntd'] == (0 if eligibility is True else None)
        assert data['receivable_ntd'] is None and data['payable_ntd'] is None
        if cap is None:
            assert 'historical_subsidy_limit_missing' in data['accounting_pending_reasons']
        if eligibility is True:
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


def test_historical_accounting_keeps_over_refund_and_recovery_collection_in_their_formal_grains(database):
    from infrastructure.mysql.client_payments_query_repository import (
        query_case_accounting,
        query_case_accounting_receivable_items_batch,
    )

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

        def read_recovery_rows():
            with connection.cursor() as cursor:
                cursor.execute(
                    'SELECT * FROM client_over_refund_recoveries WHERE recovery_identity=%s',
                    (recovery,),
                )
                projection = tuple(cursor.fetchall())
                cursor.execute(
                    'SELECT * FROM client_over_refund_recovery_events WHERE recovery_identity=%s ORDER BY id',
                    (recovery,),
                )
                return projection, tuple(cursor.fetchall())

        before = read_recovery_rows()
        absent = case_no + '-absent'
        assert query_case_accounting_receivable_items_batch(connection, (case_no, absent)) == {
            case_no: (recovered,),
            absent: (),
        }
        assert read_recovery_rows() == before
    finally:
        connection.close()


@pytest.mark.parametrize('status', ['settled', 'cancelled'])
def test_historical_accounting_preserves_stale_payment_evidence_after_zero_correction(database, status):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_payments_query_repository import (
        query_case_payment_terms,
        query_historical_client_payment_evidence_batch,
        query_historical_collection_terms_batch,
    )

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
        with connection.cursor() as cursor:
            batch = query_historical_client_payment_evidence_batch(cursor, (case_no, 'no-evidence-case'))
        evidence = batch[case_no]
        assert batch['no-evidence-case'] is None
        assert evidence is not None and evidence.account_exists and not evidence.has_current_evidence
        assert evidence.stale_identities == (identity,) and evidence.pending_bank_ids == ()
        terms = query_case_payment_terms(connection, case_no)
        assert query_historical_collection_terms_batch(connection, (case_no,))[case_no] == terms
        assert not terms.zero_stages
        assert 'historical_client_payment_evidence_stale' in terms.pending_reasons
        assert terms.stale_payment_evidence_identities == (identity,)
        result = build_accounting_workspace(connection).query(case_no)
        assert result.full_subsidy is False and result.scheme_conflict is True
        assert all(item.payment_evidence is None and item.actual_ntd == 0 for item in result.client_items)
    finally:
        connection.close()


def test_historical_accounting_keeps_pending_bank_candidate_without_calling_it_received(database):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_payments_query_repository import (
        query_case_payment_terms,
        query_historical_client_payment_evidence_batch,
        query_historical_collection_terms_batch,
    )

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
        donor = case_no + '-donor'
        seed_historical_accounting_case(donor, '補助市民', 80, 120)
        with connection.cursor() as cursor:
            batch = query_historical_client_payment_evidence_batch(cursor, (donor, case_no))
        evidence = batch[case_no]
        unrelated = batch[donor]
        assert evidence is not None and evidence.pending_bank_ids == (str(bank_id),)
        assert unrelated is not None and unrelated.pending_bank_ids == ()
        assert not evidence.has_cash_entries
        terms = query_case_payment_terms(connection, case_no)
        assert query_historical_collection_terms_batch(connection, (case_no,))[case_no] == terms
        assert not terms.zero_stages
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


def test_historical_accounting_estimates_unique_formal_single_subsidy_payment_without_writes(database):
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    case_no = 'history-single-date-' + uuid4().hex[:10]
    staff_id, assignment_id = seed_historical_accounting_case(case_no, '補助市民', 80, 120, with_staff=True)
    connection = mysql_adapter.get_connection()
    identity = case_no + ':formal-staff'
    try:
        with connection.cursor() as cursor:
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
                return obligations, installments, cursor.fetchall()

        before = snapshot()
        result = build_accounting_workspace(connection).query(case_no)

        assert result.full_subsidy and result.staff_receivable_ntd == 28000
        assert len(result.staff_accounting_availability) == 1
        available = result.staff_accounting_availability[0]
        assert available.obligation_identities == (identity,)
        assert available.estimated_subsidy_date == '2026-12-15'
        assert available.estimated_self_pay_date is None and available.recorded_due_date is None
        assert available.pending_reasons == ('historical_payroll_due_date_missing',)
        assert result.staff_items[0].due_date is None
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


def seed_assignment(case_no):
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
            cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,staff_id,assignment_sequence,assigned_start_date,assigned_end_date,status) VALUES(%s,%s,%s,1,'2026-10-01','2026-10-20','active')", (case_no, generation_id, staff_id))
            assignment_id = cursor.lastrowid
            cursor.execute("INSERT INTO assignment_payroll_rate_snapshots(assignment_id,policy_version,policy_kind,hourly_rate_ntd,source_identity_status) SELECT %s,policy_version,policy_kind,hourly_rate_ntd,source_identity_status FROM case_payroll_rate_policy_snapshots WHERE case_no=%s", (assignment_id, case_no))
            cursor.executemany("INSERT INTO staff_schedule(case_no,generation_id,assignment_id,staff_id,work_date,is_work_day,effective_marker) VALUES(%s,%s,%s,%s,%s,1,1)", [(case_no,generation_id,assignment_id,staff_id,date(2026,10,day)) for day in range(1,21)])
            cursor.execute("UPDATE orders SET actual_end_date='2026-10-20' WHERE case_no=%s", (case_no,))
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
    from infrastructure.mysql.payroll_rebuild_repository import _EVENT_INSERT_SQL, _PROJECTION_INSERT_SQL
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
    from infrastructure.mysql.payroll_rebuild_repository import _EVENT_INSERT_SQL, _PROJECTION_INSERT_SQL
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


@pytest.mark.parametrize(('explicit_manual', 'bound_policy'), [(False, True), (True, True), (True, False)])
def test_historical_accounting_completed_birth_forward_reverse_uses_bound_policy_and_preserves_sources(client, explicit_manual, bound_policy):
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


class _HistoricalTotalReadCursor:
    def __init__(self, cursor, statements):
        self.cursor = cursor
        self.statements = statements

    def __enter__(self):
        self.cursor.__enter__()
        return self

    def __exit__(self, *args):
        return self.cursor.__exit__(*args)

    def execute(self, statement, params):
        assert statement.lstrip().startswith('SELECT')
        assert 'FOR UPDATE' not in statement
        self.statements.append((statement, params))
        return self.cursor.execute(statement, params)

    def fetchall(self):
        return self.cursor.fetchall()


class _HistoricalTotalReadConnection:
    def __init__(self, connection):
        self.connection = connection
        self.statements = []

    def cursor(self):
        return _HistoricalTotalReadCursor(self.connection.cursor(), self.statements)


def _seed_historical_total_original_rate(cursor, case_no):
    source = case_no + ':original-terms'
    cursor.execute(
        "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
        "deposit_service_days,deposit_due_date,first_payment_due_date,expected_account_version,"
        "source_event_identity,idempotency_key,actor,reason) "
        "VALUES(%s,'historical-total-fixture',200,0,'2026-09-29','2026-09-30',0,%s,%s,"
        "'synthetic','historical T parity')", (case_no, source, source))
    cursor.execute(
        "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,"
        "deposit_service_days,deposit_due_date,first_payment_due_date,current_event_id) "
        "VALUES(%s,'historical-total-fixture',200,0,'2026-09-29','2026-09-30',%s)",
        (case_no, cursor.lastrowid))


def _historical_total_snapshot(connection):
    with connection.cursor() as cursor:
        result = {}
        for table, order in (
            ('orders', 'case_no'), ('clients', 'id'), ('accounting_pricing_policies', 'id'),
            ('case_pricing_events', 'id'), ('client_payment_terms', 'case_no'),
            ('client_payment_terms_events', 'id'), ('historical_service_day_projections', 'case_no'),
            ('historical_service_day_events', 'id'), ('historical_order_adoption_receipts', 'id'),
            ('beclass_records', 'id'), ('beclass_record_correction_states', 'beclass_record_id'),
        ):
            cursor.execute(f'SELECT * FROM {table} ORDER BY {order}')
            result[table] = cursor.fetchall()
    return result


def test_historical_accounting_total_batch_bindings_match_single_and_preserve_sources_mysql(database, monkeypatch):
    """04 §2.2 immutable bindings and manual precedence; 27 §6.3 historical T."""
    from infrastructure.mysql import pricing_configuration_repository as repository

    prefix = 'hist-total-' + uuid4().hex[:8]
    names = ('policy', 'manual', 'legacy-policy', 'unbound', 'foreign-override',
             'manual-invalid-identity', 'corrected-twins', 'ambiguous')
    cases = {name: prefix + '-' + name for name in names}
    for case_no in cases.values():
        seed_historical_accounting_case(case_no, '一般市民', 80, None)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            payload = policy()
            payload['identities'][0]['client']['excess'] = 400
            payload['twins_client']['excess'] = 420
            cursor.execute('SELECT COALESCE(MAX(id),0)+1 AS id FROM accounting_pricing_policies')
            policy_id = cursor.fetchone()['id']
            cursor.execute("INSERT INTO accounting_pricing_policies(id,effective_on,policy_json,actor,reason,created_at_utc) "
                           "VALUES(%s,'1990-01-01',%s,'synthetic','historical T binding parity',UTC_TIMESTAMP(6))",
                           (policy_id, json.dumps(payload)))
            for name, case_no in cases.items():
                _seed_historical_total_original_rate(cursor, case_no)
                cursor.execute('UPDATE orders SET floor_fee=100,pricing_policy_id=%s WHERE case_no=%s',
                               (None if name in ('unbound', 'foreign-override') else policy_id, case_no))
            manual = {'identity_name': '一般市民', 'rule': 'citizen', 'subsidy_hours': 40,
                      'client': {'covered': 250, 'excess': 500}, 'payroll': {'covered': 250, 'excess': 500}}
            for name in ('manual', 'manual-invalid-identity', 'legacy-policy'):
                event = {**manual}
                if name == 'legacy-policy':
                    event['historical_accounting'] = {'rate_authority': 'legacy'}
                cursor.execute("INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                               "VALUES(%s,1,%s,'synthetic','historical T manual parity',UTC_TIMESTAMP(6))",
                               (cases[name], json.dumps(event)))
                event_id = cursor.lastrowid
                cursor.execute('UPDATE orders SET pricing_override_event_id=%s,pricing_revision=1 WHERE case_no=%s',
                               (event_id, cases[name]))
                if name == 'manual':
                    cursor.execute('UPDATE orders SET pricing_override_event_id=%s WHERE case_no=%s',
                                   (event_id, cases['foreign-override']))
            cursor.execute("UPDATE clients SET identity_status='原住民' WHERE case_no=%s",
                           (cases['manual-invalid-identity'],))
            cursor.execute("INSERT INTO beclass_record_correction_states(beclass_record_id,aggregate_version,effective_values_json,updated_by) "
                           "SELECT id,1,%s,'synthetic' FROM beclass_records WHERE bound_case_no=%s",
                           (json.dumps({'multi_birth_count': '雙胞胎'}), cases['corrected-twins']))
            cursor.execute("INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) "
                           "VALUES(%s,'admin_manual','{}')", (cases['ambiguous'],))
            cursor.execute('SELECT id FROM clients WHERE case_no=%s', (cases['manual-invalid-identity'],))
            other_client = cursor.fetchone()['id']
            cursor.execute('UPDATE orders SET client_id=%s WHERE case_no=%s', (other_client, cases['policy']))
        connection.commit()
        before = _historical_total_snapshot(connection)
        expected = dict(policy=28100, manual=30100, **{'legacy-policy': 28100, 'unbound': 16100,
                        'foreign-override': None, 'manual-invalid-identity': None,
                        'corrected-twins': 34900, 'ambiguous': None})
        for name, case_no in cases.items():
            assert repository.query_case_pricing_total(connection, case_no) == expected[name]
        counted = _HistoricalTotalReadConnection(connection)
        with monkeypatch.context() as patch:
            def forbidden_single(*args, **kwargs):
                raise AssertionError('batch must not call the detailed single-case reader')
            patch.setattr(repository, 'query_case_pricing_total', forbidden_single)
            batch = repository.query_historical_case_pricing_totals(counted, tuple(cases.values()))
        assert len(counted.statements) == 2
        assert {name: batch[case_no].total_ntd for name, case_no in cases.items()} == expected
        assert all(item.status == 'historical' for item in batch.values())
        assert _historical_total_snapshot(connection) == before
    finally:
        connection.close()


def _seed_historical_total_volume_event(cursor, case_no):
    cursor.execute('SELECT id FROM historical_order_adoption_receipts WHERE case_no=%s', (case_no,))
    adoption_id = cursor.fetchone()['id']
    identity = case_no + ':volume'
    cursor.execute(
        "INSERT INTO historical_service_day_events(event_identity,case_no,historical_adoption_receipt_id,"
        "expected_day_revision,resulting_day_revision,total_actual_service_days,total_actual_service_hours,"
        "historical_floor_fee_ntd,client_obligation_amount_ntd,staff_obligation_amount_ntd,preview_fingerprint,"
        "command_fingerprint,idempotency_key,actor_id,reason,correlation_id,result_snapshot) "
        "VALUES(%s,%s,%s,0,1,2,16,70,3200,3200,%s,%s,%s,'synthetic','historical T volume parity',%s,'{}')",
        (identity, case_no, adoption_id, 'a' * 64, 'b' * 64, identity, identity))
    return cursor.lastrowid, adoption_id


def test_historical_accounting_total_batch_matching_volume_adoption_zero_and_scope_mysql(database):
    """27 §3.2/6.3 formal volume first, complete adopted fallback, zero distinct from unknown."""
    from infrastructure.mysql.pricing_configuration_repository import (
        query_case_pricing_total, query_historical_case_pricing_totals,
    )

    prefix = 'hist-volume-' + uuid4().hex[:8]
    names = ('formal', 'mismatched-event', 'adopted', 'zero', 'incomplete', 'donor')
    cases = {name: prefix + '-' + name for name in names}
    for case_no in cases.values():
        seed_historical_accounting_case(case_no, '一般市民', 80, None)
    no_adoption, current, missing = (prefix + '-' + name for name in ('no-adoption', 'current', 'missing'))
    seed_case(no_adoption, '一般市民')
    seed_case(current, '一般市民')
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            for case_no in (*cases.values(), no_adoption, current):
                _seed_historical_total_original_rate(cursor, case_no)
                cursor.execute('UPDATE orders SET pricing_policy_id=NULL,pricing_override_event_id=NULL,floor_fee=100 WHERE case_no=%s',
                               (case_no,))
            cursor.execute("UPDATE orders SET status='歷史訂單－服務完成' WHERE case_no=%s", (no_adoption,))
            cursor.execute('UPDATE orders SET service_days=0,floor_fee=0 WHERE case_no=%s', (cases['zero'],))
            cursor.execute('UPDATE orders SET service_days=NULL WHERE case_no=%s', (cases['incomplete'],))
            for event_owner, projection_case in ((cases['formal'], cases['formal']),
                                                  (cases['donor'], cases['mismatched-event'])):
                event_id, adoption_id = _seed_historical_total_volume_event(cursor, event_owner)
                cursor.execute(
                    'INSERT INTO historical_service_day_projections(case_no,current_event_id,historical_adoption_receipt_id,'
                    'day_revision,total_actual_service_days,total_actual_service_hours) VALUES(%s,%s,%s,1,2,3.5)',
                    (projection_case, event_id, adoption_id))
        connection.commit()
        before = _historical_total_snapshot(connection)
        expected = {'formal': 720, 'mismatched-event': 16100, 'adopted': 16100, 'zero': 0, 'incomplete': None}
        requested = tuple(cases[name] for name in expected) + (no_adoption, current, missing)
        for name, total in expected.items():
            assert query_case_pricing_total(connection, cases[name]) == total
        assert query_case_pricing_total(connection, no_adoption) is None
        counted = _HistoricalTotalReadConnection(connection)
        batch = query_historical_case_pricing_totals(counted, requested)
        assert len(counted.statements) == 1
        assert {name: batch[cases[name]].total_ntd for name in expected} == expected
        assert batch[no_adoption].status == 'historical' and batch[no_adoption].total_ntd is None
        assert batch[current].status == 'not_historical' and batch[current].total_ntd is None
        assert batch[missing].status == 'missing' and batch[missing].total_ntd is None
        assert cases['donor'] not in batch
        assert tuple(batch) == requested
        assert _historical_total_snapshot(connection) == before
    finally:
        connection.close()


def _seed_current_freeze_terms(cursor, case_no, before, after, version, *, scheduling=10, status='服務中', event_case=None):
    identity = f'{case_no}:terms:{version}'
    event_case = event_case or case_no
    cursor.execute(
        'INSERT INTO order_terms_change_events(case_no,expected_order_version,resulting_order_version,'
        'preview_fingerprint,idempotency_key,actor,reason,correlation_id,before_terms,after_terms) '
        "VALUES(%s,%s,%s,%s,%s,'synthetic','current freeze basis',%s,%s,%s)",
        (event_case, version - 1, version, 'a' * 64, identity, identity,
         json.dumps({'service_days': before}), json.dumps({'service_days': after})))
    event = cursor.lastrowid
    cursor.execute(
        'INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,'
        'actor,business_date,expected_version,idempotency_key,facts_snapshot) '
        "VALUES(%s,'order_terms_changed','服務中','服務中','synthetic','2026-10-01',%s,%s,'{}')",
        (case_no, version - 1, identity))
    lifecycle = cursor.lastrowid
    cursor.execute(
        'INSERT INTO order_terms_apply_receipts(idempotency_key,command_fingerprint,preview_fingerprint,'
        'case_no,order_terms_event_id,lifecycle_event_id,order_version,scheduling_version,scheduling_generation,'
        'lifecycle_status,service_data_lock_formed,correlation_id,result_snapshot) '
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,1,%s,0,%s,'{}')",
        (identity, 'a' * 64, 'b' * 64, case_no, event, lifecycle, version, scheduling, status, identity))
    return int(cursor.lastrowid)


def _seed_current_freeze_holiday(cursor, key, totals, shortening=None):
    cursor.execute(
        'INSERT INTO admin_command_receipts(command_family,idempotency_key,request_fingerprint,'
        'preview_fingerprint,actor,reason,result_snapshot) '
        "VALUES('scheduling_holiday_maintenance/v2',%s,%s,%s,'synthetic','current freeze parity',%s)",
        (key, 'a' * 64, 'b' * 64, json.dumps({
            'service_shortening_receipts': shortening or {},
            'case_results': [{'case_no': case_no, 'case_total_amount': total} for case_no, total in totals.items()],
        })))


def _seed_current_freeze_date(cursor, case_no, version, total, key):
    cursor.execute(
        'INSERT INTO service_date_adjustment_receipts(case_no,idempotency_key,command_fingerprint,'
        "actor_id,result_snapshot) VALUES(%s,%s,%s,'synthetic',%s)",
        (case_no, key, 'a' * 64, json.dumps({
            'scheduling_version': version, 'frozen_case_total_amount': total,
        })))


def _current_freeze_snapshot(connection):
    with connection.cursor() as cursor:
        result = {}
        for table in ('orders', 'order_terms_apply_receipts', 'order_terms_change_events',
                      'admin_command_receipts', 'service_date_adjustment_receipts'):
            cursor.execute(f'SELECT * FROM {table} ORDER BY ' + ('case_no' if table == 'orders' else 'id'))
            result[table] = cursor.fetchall()
        return result


def test_holiday_current_pricing_freeze_batch_receipt_order_ownership_zero_and_historical_accounting_isolation_mysql(database):
    from infrastructure.mysql.current_case_pricing_freezes import query_current_case_pricing_freezes
    from infrastructure.mysql.holiday_repricing import load_frozen_holiday_case_total
    from infrastructure.mysql.order_terms_read_model import select_order
    from infrastructure.mysql.pricing_configuration_repository import (
        find_service_shortening_pricing_basis, query_case_pricing_total,
    )

    prefix = 'cf-' + uuid4().hex[:8]
    names = ('holiday', 'zero', 'date', 'equal', 'extension', 'mismatch', 'receipt-status',
             'order-status', 'cross-event', 'plain', 'history', 'donor')
    cases = {name: prefix + '-' + name for name in names}
    for name, case_no in cases.items():
        if name == 'history':
            seed_historical_accounting_case(case_no, '一般市民', 80, None)
        else:
            seed_case(case_no, '一般市民')
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            for case_no in cases.values():
                _seed_historical_total_original_rate(cursor, case_no)
                cursor.execute("UPDATE orders SET status='服務中',service_days=10,floor_fee=100,"
                               'pricing_policy_id=NULL,pricing_override_event_id=NULL WHERE case_no=%s', (case_no,))
            cursor.execute("UPDATE orders SET status='歷史訂單－服務完成' WHERE case_no=%s", (cases['history'],))
            cursor.execute("UPDATE orders SET status='訂單成立' WHERE case_no=%s", (cases['order-status'],))
            shortening = {name: _seed_current_freeze_terms(cursor, cases[name], 20, 10, 1)
                          for name in ('holiday', 'zero', 'date', 'equal', 'mismatch', 'order-status')}
            # A later non-quantity edit must not hide the latest quantity edit.
            _seed_current_freeze_terms(cursor, cases['holiday'], 10, 10, 2)
            # A newer extension/mismatch supersedes an older shortening, without searching backwards for a match.
            _seed_current_freeze_terms(cursor, cases['extension'], 20, 10, 1)
            _seed_current_freeze_terms(cursor, cases['extension'], 8, 10, 2)
            _seed_current_freeze_terms(cursor, cases['mismatch'], 10, 8, 2)
            _seed_current_freeze_terms(cursor, cases['receipt-status'], 20, 10, 1, status='訂單成立')
            _seed_current_freeze_terms(cursor, cases['cross-event'], 20, 10, 1, event_case=cases['donor'])
            for name, total in (('extension', 4400), ('mismatch', 4500), ('receipt-status', 4600),
                                ('order-status', 4700), ('cross-event', 4800), ('plain', 4900)):
                _seed_current_freeze_holiday(cursor, prefix + name, {cases[name]: total})
            _seed_current_freeze_holiday(cursor, prefix + 'old',
                                        {cases['holiday']: 1100, cases['zero']: 700},
                                        {cases[name]: shortening[name] for name in ('holiday', 'zero')})
            _seed_current_freeze_holiday(cursor, prefix + 'correct',
                                        {cases['holiday']: 1200, cases['zero']: 0},
                                        {cases[name]: shortening[name] for name in ('holiday', 'zero')})
            _seed_current_freeze_holiday(cursor, prefix + 'null', {cases['holiday']: None},
                                        {cases['holiday']: shortening['holiday']})
            # The newest receipt belongs to a different shortening. Rank must follow ownership filtering.
            _seed_current_freeze_holiday(cursor, prefix + 'wrong',
                                        {cases['holiday']: 9900, cases['zero']: 9900, cases['donor']: 9999,
                                         cases['history']: 9999},
                                        {cases['holiday']: shortening['holiday'] + 10000,
                                         cases['zero']: shortening['zero'] + 10000})
            for name in ('holiday', 'zero', 'date'):
                _seed_current_freeze_date(cursor, cases[name], 11, 2300, prefix + name + ':newer')
            for name in ('date', 'equal'):
                _seed_current_freeze_date(cursor, cases[name], 10, 3300, prefix + name + ':equal')
                _seed_current_freeze_date(cursor, cases[name], 9, 3400, prefix + name + ':older')
        connection.commit()
        before = _current_freeze_snapshot(connection)
        requested = tuple(cases[name] for name in names if name != 'donor') + (prefix + '-missing',)
        counted = _HistoricalTotalReadConnection(connection)
        batch = query_current_case_pricing_freezes(counted, requested)
        expected = {'holiday': 1200, 'zero': 0, 'date': 2300, 'equal': None,
                    'extension': 4400, 'mismatch': 4500, 'receipt-status': 4600,
                    'order-status': 4700, 'cross-event': 4800, 'plain': 4900}
        assert len(counted.statements) == 4
        assert sum('FROM admin_command_receipts' in sql for sql, _ in counted.statements) == 1
        assert all('beclass' not in sql for sql, _ in counted.statements)
        assert {name: batch[cases[name]].frozen_total_ntd for name in expected} == expected
        for name, total in expected.items():
            case_no = cases[name]
            with connection.cursor() as cursor:
                order = select_order(cursor, case_no, lock=False)
                single_basis = find_service_shortening_pricing_basis(cursor, order)
                assert batch[case_no].shortening == single_basis
                assert load_frozen_holiday_case_total(cursor, case_no, shortening=single_basis) == total
            assert query_case_pricing_total(connection, case_no) == total
        assert batch[cases['history']].status == 'not_current'
        assert batch[cases['history']].frozen_total_ntd is None
        from infrastructure.mysql.pricing_configuration_repository import query_historical_case_pricing_totals
        historical = query_historical_case_pricing_totals(connection, requested)
        assert historical[cases['history']].total_ntd == 16100
        assert historical[cases['holiday']].status == 'not_historical'
        assert historical[cases['holiday']].total_ntd is None
        assert batch[cases['holiday']].frozen_total_ntd == 1200
        assert batch[prefix + '-missing'].status == 'missing'
        assert cases['donor'] not in batch
        assert tuple(batch) == requested
        assert _current_freeze_snapshot(connection) == before
    finally:
        connection.close()


def test_holiday_current_pricing_freeze_batch_100_empty_invalid_and_historical_accounting_boundary_mysql(database):
    from infrastructure.mysql.current_case_pricing_freezes import query_current_case_pricing_freezes
    from infrastructure.mysql.pricing_configuration_repository import query_case_pricing_total

    prefix = 'cf100-' + uuid4().hex[:8]
    cases = tuple(f'{prefix}-{number}' for number in range(100))
    historical_case = prefix + '-historical'
    seed_historical_accounting_case(historical_case, '一般市民', 80, None)
    for case_no in cases:
        seed_case(case_no, '一般市民')
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            for case_no in cases:
                _seed_historical_total_original_rate(cursor, case_no)
                cursor.execute('UPDATE orders SET pricing_policy_id=NULL,pricing_override_event_id=NULL,'
                               'floor_fee=100 WHERE case_no=%s', (case_no,))
            _seed_current_freeze_date(cursor, cases[0], 1, 0, prefix + ':zero')
        connection.commit()
        counted = _HistoricalTotalReadConnection(connection)
        batch = query_current_case_pricing_freezes(counted, cases)
        assert len(counted.statements) == 4
        assert len(batch) == 100
        assert batch[cases[0]].frozen_total_ntd == query_case_pricing_total(connection, cases[0]) == 0
        from infrastructure.mysql.current_case_pricing_totals import query_current_case_pricing_totals

        totals = query_current_case_pricing_totals(connection, cases[:2])
        assert totals[cases[0]] == 0 and totals[cases[1]] == 32100
        assert batch[cases[1]].frozen_total_ntd is None
        # The slice must not replace a calculable unfrozen T with zero or with a receipt value.
        assert query_case_pricing_total(connection, cases[1]) == 32100
        counted = _HistoricalTotalReadConnection(connection)
        assert query_current_case_pricing_freezes(counted, ()) == {}
        for invalid in (cases + ('extra',), ('',), (' ',), ('same', 'same'), (None,)):
            with pytest.raises(ValueError):
                query_current_case_pricing_freezes(counted, invalid)
        assert counted.statements == []
        missing = query_current_case_pricing_freezes(counted, (prefix + '-missing', historical_case))
        assert missing[prefix + '-missing'].status == 'missing'
        assert missing[historical_case].status == 'not_current'
        assert missing[historical_case].frozen_total_ntd is None
        assert len(counted.statements) == 1

        class UnavailableConnection:
            def cursor(self):
                raise RuntimeError('synthetic unavailable database')

        unavailable = UnavailableConnection()
        assert query_current_case_pricing_freezes(unavailable, ()) == {}
        for invalid in (cases + ('extra',), ('',), (' ',), ('same', 'same'), (None,)):
            with pytest.raises(ValueError):
                query_current_case_pricing_freezes(unavailable, invalid)
        with pytest.raises(RuntimeError, match='synthetic unavailable database'):
            query_current_case_pricing_freezes(unavailable, (cases[0],))
    finally:
        connection.close()


def _birth_plan_metrics(line):
    import re
    match = re.search(r'actual time=[^)]* rows=([0-9.e+-]+) loops=([0-9]+)', line)
    assert match, line
    return float(match[1]), int(match[2])


def _birth_read_counters(cursor):
    cursor.execute("SHOW SESSION STATUS WHERE Variable_name IN ('Handler_read_key','Handler_read_next','Handler_read_rnd_next')")
    return {row['Variable_name']: int(row['Value']) for row in cursor.fetchall()}


def _birth_explain_evidence(connection, sql, params, label):
    with connection.cursor() as cursor:
        before = _birth_read_counters(cursor)
        cursor.execute(sql, params)
        cursor.fetchall()
        after = _birth_read_counters(cursor)
        cursor.execute('EXPLAIN ANALYZE ' + sql, params)
        plan = '\n'.join(str(next(iter(row.values()))) for row in cursor.fetchall())
    evidence = {'label': label, 'sql': sql, 'params': params, 'plan': plan,
                'handler_reads': {key: after[key] - before[key] for key in before}}
    directory = Path('scratch/historical-birth-lookup')
    directory.mkdir(parents=True, exist_ok=True)
    (directory / (label + '.json')).write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')
    print('\nBIRTH_LOOKUP_EVIDENCE ' + json.dumps(evidence, ensure_ascii=False))
    return plan


def _assert_birth_work_ceiling(plan, source_count, control_count):
    lines = plan.splitlines()
    lookup = [line for line in lines if 'Covering index lookup on source_record using idx_beclass_bound_case' in line]
    assert len(lookup) == 2, plan
    for line, count in zip(lookup, (source_count, control_count)):
        index = lines.index(line)
        assert 'Limit: 2 row(s)' in lines[index - 1], plan
        rows, loops = _birth_plan_metrics(line)
        assert rows == min(count, 2) and loops == 1, plan
    assert not any(word in plan.lower() for word in ('sort:', 'window aggregate', 'table scan on source_record')), plan
    for alias in ('payload_record', 'payload_correction'):
        reads = [line for line in lines if f'index lookup on {alias} using PRIMARY' in line]
        assert len(reads) == 1, plan
        if source_count == 1:
            payload_rows, payload_loops = _birth_plan_metrics(reads[0])
            assert payload_rows * payload_loops == 1, plan
        else:
            # A NULL primary key may still initialize an iterator; it must fetch no row.
            assert '(never executed)' in reads[0] or _birth_plan_metrics(reads[0])[0] == 0, plan


@pytest.mark.parametrize('same_case_count', [2, 4096], ids=['exactly-two', 'many-same-case'])
def test_historical_accounting_birth_lookup_limits_index_input_and_unique_payload_mysql(database, same_case_count):
    """Bound actual ID work and payload reads, not just round trips or returned rows."""
    from infrastructure.mysql import pricing_configuration_repository as repository

    prefix = 'birth-bound-' + uuid4().hex[:8]
    cases = {name: prefix + '-' + name for name in ('ambiguous', 'corrected', 'empty')}
    connection = mysql_adapter.get_connection()
    try:
        # Noise precedes the target IDs and includes many distinct, nullable provenance keys.
        with connection.cursor() as cursor:
            payload = json.dumps({'特殊計費:胎數': '雙胞胎', 'synthetic_padding': 'n' * 4096})
            cursor.executemany(
                "INSERT INTO beclass_records(bound_case_no,query_no,record_origin,survey_details) "
                "VALUES(%s,%s,'admin_manual',%s)",
                [(prefix + '-noise-' + str(i % 128), None if i % 2 else i, payload) for i in range(2048)])
        connection.commit()
        for case_no in cases.values():
            seed_historical_accounting_case(case_no, '一般市民', 80, None)
        with connection.cursor() as cursor:
            bound = policy()
            bound['identities'][0]['client']['excess'] = 400
            bound['twins_client']['excess'] = 420
            cursor.execute('SELECT COALESCE(MAX(id),0)+1 AS id FROM accounting_pricing_policies')
            policy_id = cursor.fetchone()['id']
            cursor.execute("INSERT INTO accounting_pricing_policies(id,effective_on,policy_json,actor,reason,created_at_utc) "
                           "VALUES(%s,'1990-01-01',%s,'synthetic','bounded birth work',UTC_TIMESTAMP(6))", (policy_id, json.dumps(bound)))
            for case_no in cases.values():
                cursor.execute('UPDATE orders SET pricing_policy_id=%s,floor_fee=100 WHERE case_no=%s', (policy_id, case_no))
            cursor.executemany(
                "INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) VALUES(%s,'admin_manual',%s)",
                [(cases['ambiguous'], payload)] * (same_case_count - 1))
            # Retain its source row under another case, so the zero-source case has no match.
            cursor.execute('UPDATE beclass_records SET bound_case_no=%s WHERE bound_case_no=%s',
                           (prefix + '-outside', cases['empty']))
            cursor.execute("INSERT INTO beclass_record_correction_states(beclass_record_id,aggregate_version,effective_values_json,updated_by) "
                           "SELECT id,1,%s,'synthetic' FROM beclass_records WHERE bound_case_no IN (%s,%s)",
                           (json.dumps({'multi_birth_count': '雙胞胎', 'synthetic_padding': 'c' * 4096}),
                            cases['corrected'], cases['ambiguous']))
            cursor.execute('SELECT VERSION() AS version,@@optimizer_switch AS optimizer_switch')
            version = cursor.fetchone()
            cursor.execute('SHOW INDEX FROM beclass_records')
            indexes = cursor.fetchall()
            metadata = {'version': version, 'indexes': indexes}
            for table in ('beclass_records', 'beclass_record_correction_states'):
                cursor.execute(f'SHOW CREATE TABLE {table}')
                metadata[table] = cursor.fetchone()
        connection.commit()
        print('\nBIRTH_LOOKUP_METADATA ' + json.dumps(metadata, default=str, ensure_ascii=False))
        before = _historical_total_snapshot(connection)
        expected = {'ambiguous': None, 'corrected': 34900, 'empty': 28100}
        for name, case_no in cases.items():
            assert repository.query_case_pricing_total(connection, case_no) == expected[name]
        counted = _HistoricalTotalReadConnection(connection)
        result = repository.query_historical_case_pricing_totals(counted, tuple(cases.values()))
        assert len(counted.statements) == 2
        assert {name: result[case_no].total_ntd for name, case_no in cases.items()} == expected
        assert all(row.status == 'historical' for row in result.values())
        birth_sql, birth_params = counted.statements[-1]
        mixed_plan = _birth_explain_evidence(connection, birth_sql, birth_params, f'mixed-{same_case_count}')
        source = [line for line in mixed_plan.splitlines()
                  if 'Covering index lookup on source_record using idx_beclass_bound_case' in line]
        assert len(source) == 3, mixed_plan
        assert [_birth_plan_metrics(line) for line in source] == [(2, 1), (1, 1), (0, 1)], mixed_plan
        for line in source:
            assert 'Limit: 2 row(s)' in mixed_plan.splitlines()[mixed_plan.splitlines().index(line) - 1], mixed_plan
        assert not any(word in mixed_plan.lower() for word in ('sort:', 'window aggregate')), mixed_plan
        for alias in ('payload_record', 'payload_correction'):
            reads = [line for line in mixed_plan.splitlines() if f'index lookup on {alias} using PRIMARY' in line]
            assert len(reads) == 1, mixed_plan
            rows, loops = _birth_plan_metrics(reads[0])
            assert rows * loops == 1, mixed_plan
        for name, count in (('ambiguous', same_case_count), ('corrected', 1), ('empty', 0)):
            single = _HistoricalTotalReadConnection(connection)
            one = repository.query_historical_case_pricing_totals(single, (cases[name],))
            assert one[cases[name]].total_ntd == expected[name]
            assert len(single.statements) == 2
            # A one-case aggregate can be evaluated before EXPLAIN starts its iterators.
            # A known control keeps the exact adapter SQL's ID/payload nodes observable.
            control = 'ambiguous' if name == 'empty' else 'empty'
            probe = _HistoricalTotalReadConnection(connection)
            repository.query_historical_case_pricing_totals(probe, (cases[name], cases[control]))
            sql, params = probe.statements[-1]
            plan = _birth_explain_evidence(connection, sql, params, f'{name}-{same_case_count}')
            _assert_birth_work_ceiling(plan, count, same_case_count if control == 'ambiguous' else 0)
        # Query-only baseline from aebe3a95, on the SAME indexed CI schema/data.
        baseline = (
            'SELECT case_no,survey_details,effective_values_json FROM ('
            'SELECT b.bound_case_no AS case_no,b.survey_details,s.effective_values_json,'
            'ROW_NUMBER() OVER (PARTITION BY b.bound_case_no ORDER BY b.id) AS birth_rank '
            'FROM beclass_records b LEFT JOIN beclass_record_correction_states s '
            'ON s.beclass_record_id=b.id WHERE b.bound_case_no IN (%s)'
            ') births WHERE birth_rank<=2 ORDER BY case_no,birth_rank'
        )
        plan = _birth_explain_evidence(connection, baseline, (cases['ambiguous'],), f'baseline-{same_case_count}')
        if same_case_count > 2:
            source_lines = [line for line in plan.splitlines()
                            if ' on b using ' in line or 'Table scan on b ' in line]
            assert source_lines and any(_birth_plan_metrics(line)[0] >= same_case_count for line in source_lines), plan
        assert _historical_total_snapshot(connection) == before
    finally:
        connection.close()


def test_historical_accounting_birth_lookup_fresh_and_preserved_migration_rerun_mysql(database, tmp_path, monkeypatch):
    """Official preserved runner: read-only source → dump → candidate → apply → verify."""
    from secrets import token_hex
    from scripts import migrate_preserved_database_additive_schema as migration
    from shared_kernel.migration_release import load_migration_release_manifest

    container = os.environ['BIRTH_LOOKUP_MYSQL_CONTAINER']
    settings = mysql_adapter._database_config_from_environment()
    assert settings['host'] == '127.0.0.1' and settings['port'] == 3307
    run_id = token_hex(6)
    source, candidate = (f'lu_test_birth_{kind}_{run_id}' for kind in ('source', 'candidate'))
    admin = migration.DatabaseConfig(settings['host'], settings['port'], settings['user'], settings['password'])
    root = Path(__file__).resolve().parents[6]
    manifest = root / 'db/migration_releases/labor_union_2026_11_30_beclass_bound_case_lookup_v1.json'
    artifact = '1089_beclass_bound_case_lookup.sql'
    reader = migration.DatabaseConfig(settings['host'], settings['port'], f'birth_ro_{run_id}', token_hex(20))
    created = False
    try:
        bootstrap(Namespace(**{key: settings[key] for key in ('host','port','user','password')},
                            database=source, confirm_database=source, max_schema_part=1087))
        created = True
        with admin.connect(source) as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) "
                           "VALUES('synthetic-index-upgrade','admin_manual',%s)",
                           (json.dumps({'特殊計費:胎數': '單胞胎'}),))
            cursor.execute("INSERT INTO beclass_record_correction_states(beclass_record_id,aggregate_version,effective_values_json,updated_by) "
                           "VALUES(%s,1,%s,'synthetic')", (cursor.lastrowid, json.dumps({'multi_birth_count': '雙胞胎'})))
            cursor.execute('CREATE USER %s@%s IDENTIFIED BY %s', (reader.user, '%', reader.password))
            cursor.execute(f'GRANT SELECT,SHOW VIEW,TRIGGER,EVENT ON `{source}`.* TO %s@%s', (reader.user, '%'))
            cursor.execute('GRANT SHOW_ROUTINE ON *.* TO %s@%s', (reader.user, '%'))
        config = migration.SeparateDatabaseConfig(
            migration.DatabaseDescriptor('source-read', source, reader),
            migration.DatabaseDescriptor('candidate-write', candidate, admin))
        for name in ('RELEASE_MANIFEST','SCHEMA_PARTS','OWNED_OBJECTS','MANIFEST_DRIVEN_RELEASE'):
            monkeypatch.setattr(migration, name, getattr(migration, name))
        predecessor = root / 'db/migration_releases/labor_union_2026_11_27_faq_permanent_delete_guard_v1.json'
        migration.configure_release_manifests((predecessor, manifest))
        canonical = migration._canonical_artifact_descriptor(artifact)
        released = load_migration_release_manifest(manifest, root).owned_object_descriptors(root)[artifact]
        assert released['indexes'] == canonical['indexes']
        assert not released['tables'] and not released['parent_columns']
        fresh = migration._schema_snapshot(admin, database)
        assert migration.local_additive_descriptor_state(fresh, canonical, artifact) == 'exact'
        before = migration._schema_snapshot(config, source)
        assert migration.local_additive_descriptor_state(before, canonical, artifact) == 'absent'
        rows = migration._table_evidence(config, source)
        plan_path, dump_path, backup_path, operation = (tmp_path / name for name in ('plan.json','source.sql','backup.json','operation.json'))
        plan = migration.build_plan(config, source, candidate)
        assert plan['status'] == 'ready'
        migration.write_receipt(plan_path, plan)
        migration.create_source_dump(reader, source, dump_path, backup_path, mysql_container=container)
        migration.restore_candidate(config, source, candidate, dump_path, backup_path, operation, mysql_container=container)
        class Interrupted(BaseException):
            pass
        original_write = migration.write_receipt
        def interrupt_after_guard_drop(path, receipt):
            original_write(path, receipt)
            steps = receipt.get('schema_steps', [])
            if (path == operation and steps and steps[-1].get('part') == '1088_faq_permanent_delete_guard.sql'
                    and steps[-1].get('index') == 1 and steps[-1].get('status') == 'applied'):
                raise Interrupted
        with monkeypatch.context() as crash:
            crash.setattr(migration, 'write_receipt', interrupt_after_guard_drop)
            with pytest.raises(Interrupted):
                migration.apply_schema(config, source, candidate, plan_path, operation, mysql_container=container)
        assert migration.local_additive_descriptor_state(migration._schema_snapshot(config, candidate), canonical, artifact) == 'absent'
        migration.apply_schema(config, source, candidate, plan_path, operation, mysql_container=container)
        assert migration.verify_candidate(config, source, candidate, operation)['status'] == 'verified'
        first = migration.read_receipt(operation)
        applied = [step for step in first['schema_steps'] if step['part'] == artifact and step['index'] == 1 and step['status'] == 'exact']
        assert len(applied) == 1
        migration.apply_schema(config, source, candidate, plan_path, operation, mysql_container=container)
        assert migration.verify_candidate(config, source, candidate, operation)['status'] == 'verified'
        replay_steps = migration.read_receipt(operation)['schema_steps']
        assert replay_steps[:len(first['schema_steps'])] == first['schema_steps']
        assert [step['index'] for step in replay_steps if step['part'] == artifact and step['index'] > 0] == [1]
        assert all(step.get('outcome') == 'existing_part_skipped' for step in replay_steps[len(first['schema_steps']):])
        after = migration._schema_snapshot(config, candidate)
        assert migration.local_additive_descriptor_state(after, canonical, artifact) == 'exact'
        key = lambda row: row['table_name'] == 'beclass_records' and row['index_name'] == 'idx_beclass_bound_case'
        assert [row for row in fresh['indexes'] if key(row)] == [row for row in after['indexes'] if key(row)]
        assert migration._schema_snapshot(config, source)['sha256'] == before['sha256']
        assert migration._table_evidence(config, source) == rows
        assert migration._table_evidence(config, candidate) == rows
        evidence = {'plan': plan, 'operation': migration.read_receipt(operation),
                    'fresh_index': [row for row in fresh['indexes'] if key(row)],
                    'upgraded_index': [row for row in after['indexes'] if key(row)],
                    'source_unchanged': True, 'candidate_rows_unchanged': True, 'rerun': 'verified', 'guard_interruption_recovered': True}
        directory = Path('scratch/historical-birth-lookup')
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'migration.json').write_text(json.dumps(evidence, ensure_ascii=False, default=str, indent=2), encoding='utf-8')
        print('\nBIRTH_MIGRATION_EVIDENCE ' + json.dumps(evidence, default=str, ensure_ascii=False))
    finally:
        if created:
            with admin.connect() as connection, connection.cursor() as cursor:
                for name in (candidate, source):
                    assert name.startswith('lu_test_birth_')
                    cursor.execute(f'DROP DATABASE IF EXISTS `{name}`')
                cursor.execute('DROP USER IF EXISTS %s@%s', (reader.user, '%'))


def test_historical_accounting_recorded_collection_terms_batch_single_source_parity_readonly_mysql(database):
    from dataclasses import asdict
    from pathlib import Path
    from infrastructure.mysql.client_payments_query_repository import query_recorded_collection_terms_batch
    from infrastructure.mysql.order_terms_read_model import select_order, _select_client_payment_terms

    cases = tuple('466TERMS' + suffix for suffix in ('NORMAL', 'HISTORY', 'NOACCOUNT', 'NOTERMS'))
    normal, historical, no_account, no_terms = cases
    for case_no in cases:
        seed_case(case_no)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE orders SET status='歷史訂單－服務完成',end_date='2026-10-20',"
                           "actual_end_date='2026-10-18' WHERE case_no=%s", (historical,))
            cursor.execute("UPDATE orders SET actual_start_date='2026-10-07',end_date='2026-10-20' "
                           "WHERE case_no=%s", (normal,))
            for case_no in (normal, historical, no_terms):
                cursor.execute('INSERT INTO client_finance_accounts(case_no) VALUES(%s)', (case_no,))
            for case_no in (normal, historical, no_account):
                cursor.execute(
                    'INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,'
                    'deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,'
                    'expected_account_version,source_event_identity,idempotency_key,actor,reason) '
                    "VALUES(%s,'bound-v1',350,0,'2026-09-20','2026-10-01',NULL,0,%s,%s,'synthetic','stored terms parity')",
                    (case_no, case_no + ':terms', case_no + ':terms'),
                )
                cursor.execute(
                    'INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,'
                    'deposit_service_days,deposit_due_date,first_payment_due_date,second_payment_due_date,current_event_id) '
                    "VALUES(%s,'bound-v1',350,0,'2026-09-20','2026-10-01',NULL,%s)",
                    (case_no, cursor.lastrowid),
                )
            # Unrelated scalar roots must not become batch inputs or fetched rows.
            unrelated = tuple(f'466TERMSOTHER{number:04}' for number in range(1024))
            cursor.executemany("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic unrelated','一般市民')",
                               [(case_no,) for case_no in unrelated])
            cursor.executemany("INSERT INTO orders(case_no,client_id,status) "
                               "SELECT case_no,id,'洽談中' FROM clients WHERE case_no=%s", [(case_no,) for case_no in unrelated])
            cursor.executemany('INSERT INTO client_finance_accounts(case_no) VALUES(%s)', [(case_no,) for case_no in unrelated])
            cursor.executemany(
                'INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,'
                'deposit_service_days,deposit_due_date,first_payment_due_date,expected_account_version,'
                'source_event_identity,idempotency_key,actor,reason) '
                "VALUES(%s,'unrelated',300,5,'2026-09-01','2026-10-01',0,%s,%s,'synthetic','unrelated root')",
                [(case_no, case_no + ':terms', case_no + ':terms') for case_no in unrelated],
            )
            cursor.execute(
                'INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,'
                'deposit_service_days,deposit_due_date,first_payment_due_date,current_event_id) '
                'SELECT case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,'
                'deposit_due_date,first_payment_due_date,id FROM client_payment_terms_events '
                "WHERE case_no LIKE '466TERMSOTHER%%'",
            )
        connection.commit()

        class RecordingConnection:
            def __init__(self):
                self.calls = []

            def cursor(self):
                parent = self

                class Cursor:
                    def __enter__(self):
                        self.cursor = connection.cursor()
                        return self

                    def __exit__(self, *args):
                        return self.cursor.__exit__(*args)

                    def execute(self, sql, params):
                        assert sql.startswith('SELECT ') and 'FOR UPDATE' not in sql
                        parent.calls.append((sql, params))
                        return self.cursor.execute(sql, params)

                    def fetchall(self):
                        rows = self.cursor.fetchall()
                        assert len(rows) <= len(parent.calls[-1][1]) <= 100
                        return rows

                return Cursor()

        def snapshot(cursor):
            rows = {}
            for table in ('orders', 'clients', 'client_finance_accounts', 'client_payment_terms', 'client_payment_terms_events'):
                cursor.execute(f'SELECT * FROM {table} WHERE case_no IN (%s,%s,%s,%s) ORDER BY case_no', cases)
                rows[table] = cursor.fetchall()
            return rows

        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
            before = snapshot(cursor)
        recording = RecordingConnection()
        requested = (no_terms, historical, '466TERMSABSENT', normal.lower(), normal, no_account)
        batch = query_recorded_collection_terms_batch(recording, requested)
        assert tuple(batch) == requested and batch['466TERMSABSENT'] is None
        assert batch[normal.lower()] == batch[normal]
        assert batch[normal.lower()].case_no == normal
        assert len(recording.calls) == 1
        for direction in (requested, tuple(reversed(requested))):
            assert query_recorded_collection_terms_batch(recording, direction) == batch
        with connection.cursor() as cursor:
            for case_no in cases:
                source = batch[case_no]
                assert source is not None
                order = select_order(cursor, case_no, lock=False)
                assert source.historical_stages == str(order['status']).startswith('歷史')
                assert source.service_end_date == (order['actual_end_date'] or order['end_date'])
                if case_no in (normal, historical):
                    single = _select_client_payment_terms(cursor, case_no, False)
                    terms = source.recorded_terms
                    assert terms is not None and terms.current_event_present
                    assert source.account_version == int(single['aggregate_version'])
                    for name in ('policy_version', 'client_hourly_rate_ntd', 'deposit_service_days',
                                 'deposit_due_date', 'first_payment_due_date', 'second_payment_due_date'):
                        assert asdict(terms)[name] == single[name]
                else:
                    with pytest.raises(ValueError, match='client_finance_bootstrap_required'):
                        _select_client_payment_terms(cursor, case_no, False)
            assert batch[no_account].account_version is None
            assert batch[no_account].recorded_terms is not None
            assert batch[no_terms].recorded_terms is None
            # Existing stored dates survive a different actual service start.
            assert batch[normal].recorded_terms.first_payment_due_date == date(2026, 10, 1)
            assert batch[normal].recorded_terms.second_payment_due_date is None
            assert snapshot(cursor) == before
        def explain_terms(sql, params, label):
            with connection.cursor() as cursor:
                cursor.execute('EXPLAIN ANALYZE ' + sql, params)
                plan = '\n'.join(str(next(iter(row.values()))) for row in cursor.fetchall())
                # Scanning the <=100-row requested relation is bounded; source roots
                # must each use a unique indexed probe rather than scan unrelated cases.
                cursor.execute('EXPLAIN FORMAT=JSON ' + sql, params)
                plan_json = json.loads(next(iter(cursor.fetchone().values())))
                root_nodes = []

                def visit_plan(value):
                    if isinstance(value, dict):
                        if value.get('table_name') in {'o', 'c', 'a', 't', 'e'}:
                            root_nodes.append(value)
                        for child in value.values():
                            visit_plan(child)
                    elif isinstance(value, list):
                        for child in value:
                            visit_plan(child)

                visit_plan(plan_json)
                assert {node['table_name'] for node in root_nodes} == {'o', 'c', 'a', 't', 'e'}
                assert all(node['access_type'] in {'eq_ref', 'const'}
                           and node['rows_examined_per_scan'] <= 1 for node in root_nodes), plan_json
                directory = Path('scratch/collection-terms-source')
                directory.mkdir(parents=True, exist_ok=True)
                (directory / f'terms-plan-{label}.txt').write_text(plan + '\n', encoding='utf-8')
                print(f'Recorded collection terms {label}, 1024 unrelated roots, readonly plan:\n' + plan)

        explain_terms(*recording.calls[0], 'mixed')
        hundred = (normal, *unrelated[:99])
        result = query_recorded_collection_terms_batch(recording, hundred)
        assert tuple(result) == hundred and all(value is not None for value in result.values())
        assert result[unrelated[0]].recorded_terms.policy_version == 'unrelated'
        assert result[unrelated[0]].recorded_terms.current_event_present
        assert len(recording.calls[-1][1]) == 100
        explain_terms(*recording.calls[-1], 'hundred')
        assert query_recorded_collection_terms_batch(recording, ()) == {}
        with pytest.raises(ValueError, match='collection_terms_batch_too_large'):
            query_recorded_collection_terms_batch(recording, (*hundred, '466TERMSEXCESS'))
        connection.rollback()
    finally:
        connection.close()


def test_historical_accounting_effective_service_dates_batch_complete_volume_readonly_mysql(database):
    from domains.client_finance.subsidy_coverage import is_full_subsidy_case
    from infrastructure.mysql.client_payments_query_repository import query_effective_service_dates_batch
    from infrastructure.mysql.order_terms_read_model import (
        select_order, select_scheduling_aggregate, _select_generation, _select_schedules,
        load_client_pricing_charge_days,
    )

    whole, partial, split, cancelled, missing, bad_assignment, history, invalid = (
        '466DATES' + suffix for suffix in ('WHOLE', 'PARTIAL', 'SPLIT', 'CANCELLED', 'MISSING', 'BADASSIGN', 'HISTORY', 'INVALID'))
    cases = (whole, partial, split, cancelled, missing, bad_assignment, history, invalid)
    for case_no in cases:
        seed_case(case_no, '原住民')
    unrelated = tuple(f'466DATESOTHER{i:04}' for i in range(1024))
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.executemany("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic date root','非市民')",
                               [(case_no,) for case_no in unrelated])
            cursor.executemany("INSERT INTO orders(case_no,client_id,status,start_date,service_days,service_hours_per_day) "
                               "SELECT case_no,id,'服務中','2026-10-01',1,8 FROM clients WHERE case_no=%s",
                               [(case_no,) for case_no in unrelated])
            for case_no in (*cases, *unrelated):
                cursor.execute("INSERT INTO staff(name) VALUES('Synthetic service day staff')")
                staff_id = cursor.lastrowid
                cursor.execute("UPDATE orders SET service_days=%s,service_hours_per_day=8,status=%s WHERE case_no=%s",
                               (11 if case_no == partial else (1 if case_no in unrelated else 10),
                                '訂單取消' if case_no == cancelled else ('歷史訂單－服務完成' if case_no == history else '服務中'), case_no))
                if case_no == missing:
                    continue
                cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                               "status,effective_marker,created_by,change_reason) VALUES(%s,1,1,'effective',1,'synthetic','date source fixture')",
                               (case_no,))
                generation_id = cursor.lastrowid
                cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id) "
                               "VALUES(%s,1,1,%s)", (case_no, generation_id))
                cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,staff_id,assignment_sequence,"
                               "assigned_start_date,assigned_end_date,status) VALUES(%s,%s,%s,1,'2026-10-01','2026-10-20',%s)",
                               (case_no, generation_id, staff_id, 'cancelled' if case_no == bad_assignment else 'active'))
                assignment_id = cursor.lastrowid
                count = 1 if case_no in unrelated else (20 if case_no == split else 10)
                cursor.executemany("INSERT INTO staff_schedule(case_no,generation_id,assignment_id,staff_id,work_date,"
                                   "is_work_day,effective_marker,service_hours_override) VALUES(%s,%s,%s,%s,%s,1,1,%s)",
                                   [(case_no, generation_id, assignment_id, staff_id, date(2026, 10, 1) + timedelta(days=i),
                                     4 if case_no == split else None) for i in range(count)])
                if case_no == whole:
                    # Same generation has inactive work and an active rest day.
                    cursor.execute("INSERT INTO staff_schedule(case_no,generation_id,assignment_id,staff_id,work_date,"
                                   "is_work_day,effective_marker,service_hours_override) VALUES(%s,%s,%s,%s,'2026-10-01',1,NULL,4),"
                                   "(%s,%s,%s,%s,'2026-10-25',0,1,NULL)",
                                   (case_no, generation_id, assignment_id, staff_id) * 2)
                    cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                                   "status,effective_marker,created_by,change_reason,cancelled_at) "
                                   "VALUES(%s,2,2,'cancelled',NULL,'synthetic','old generation',NOW())", (case_no,))
                    old_generation = cursor.lastrowid
                    cursor.execute("INSERT INTO staff_schedule(case_no,generation_id,assignment_id,staff_id,work_date,"
                                   "is_work_day,effective_marker) VALUES(%s,%s,%s,%s,'2026-11-01',1,NULL)",
                                   (case_no, old_generation, assignment_id, staff_id))
                if case_no == invalid:
                    cursor.execute("UPDATE scheduling_generations SET status='cancelled',effective_marker=NULL,cancelled_at=NOW() "
                                   "WHERE id=%s", (generation_id,))
            # Current confirmed dates are not official effective schedules.
            cursor.execute("INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
                           "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) VALUES(%s,1,0,0,10,%s,1,'synthetic')",
                           (missing, 'a' * 64))
            confirmed_id = cursor.lastrowid
            cursor.executemany("INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) VALUES(%s,%s,%s)",
                               [(confirmed_id, i + 1, date(2026, 10, 1) + timedelta(days=i)) for i in range(10)])
        connection.commit()

        def snapshot(cursor):
            result = {}
            for table in ('orders', 'clients', 'scheduling_aggregates', 'scheduling_generations',
                          'case_staff_assignments', 'staff_schedule', 'confirmed_service_date_versions'):
                cursor.execute(f"SELECT * FROM {table} WHERE case_no IN ({','.join('%s' for _ in cases)}) ORDER BY case_no", cases)
                result[table] = cursor.fetchall()
            cursor.execute('SELECT * FROM confirmed_service_date_days WHERE confirmed_version_id=%s ORDER BY ordinal', (confirmed_id,))
            result['confirmed_days'] = cursor.fetchall()
            return result

        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
            before = snapshot(cursor)
        recording = _HistoricalTotalReadConnection(connection)
        requested = (whole.lower(), whole, partial, split, cancelled, missing, bad_assignment, history, '466DATESABSENT')
        result = query_effective_service_dates_batch(recording, requested)
        assert tuple(result) == requested and result[whole.lower()] == result[whole]
        assert result[whole].case_no == whole and result['466DATESABSENT'] is None
        assert len(recording.statements) == 1
        assert len(result[whole].effective_days) == 10
        assert result[whole].complete_service_hours == result[split].complete_service_hours == Decimal(80)
        assert result[partial].observed_service_hours == 80 and result[partial].complete_service_hours is None
        assert is_full_subsidy_case(result[partial].identity_status, result[partial].complete_service_hours, Decimal(80)) is None
        assert is_full_subsidy_case(result[whole].identity_status, result[whole].complete_service_hours, Decimal(80)) is True
        assert result[cancelled].complete_service_hours is None
        assert result[missing].effective_generation_id is None and result[missing].effective_days == ()
        assert 'committed_confirmed_or_planned_dates_not_loaded' in result[missing].unknown_reasons
        assert result[bad_assignment].unknown_reasons == ('effective_service_assignment_unverified',)
        assert result[history].unknown_reasons == ('historical_actual_service_source_required',)
        assert query_effective_service_dates_batch(recording, tuple(reversed(requested))) == result
        with connection.cursor() as cursor:
            for case_no in (whole, partial, split):
                order = select_order(cursor, case_no, lock=False)
                aggregate = select_scheduling_aggregate(cursor, case_no, lock=False)
                generation = _select_generation(cursor, aggregate, False)
                single = tuple(row for row in _select_schedules(cursor, generation, False) if row['is_work_day'])
                source = result[case_no]
                assert source.identity_status == order['client_identity_status']
                assert source.effective_generation_id == generation['id']
                assert tuple(day.service_date for day in source.effective_days) == tuple(row['work_date'] for row in single)
                assert tuple(day.service_hours_override for day in source.effective_days) == tuple(row['service_hours_override'] for row in single)
            # The legacy financial reader also observes only these ten days for
            # the eleven-day order; this batch keeps the completeness gate.
            for case_no in (whole, partial):
                days = load_client_pricing_charge_days(cursor, select_order(cursor, case_no, lock=False), lock=False, allow_planned=False)
                assert tuple(day.service_date for day in days) == tuple(day.service_date for day in result[case_no].effective_days)
            assert snapshot(cursor) == before

        def explain(sql, params, label):
            with connection.cursor() as cursor:
                cursor.execute('EXPLAIN ANALYZE ' + sql, params)
                plan = '\n'.join(str(next(iter(row.values()))) for row in cursor.fetchall())
                cursor.execute('EXPLAIN FORMAT=JSON ' + sql, params)
                parsed = json.loads(next(iter(cursor.fetchone().values())))
            tables = []

            def visit(value):
                if isinstance(value, dict):
                    if value.get('table_name') in {'o', 'c', 'aggregate', 'g', 's', 'a'}:
                        tables.append(value)
                    for child in value.values():
                        visit(child)
                elif isinstance(value, list):
                    for child in value:
                        visit(child)

            visit(parsed)
            assert {table['table_name'] for table in tables} == {'o', 'c', 'aggregate', 'g', 's', 'a'}
            assert all(table['access_type'] in {'eq_ref', 'ref', 'const'} for table in tables), parsed
            schedules = next(table for table in tables if table['table_name'] == 's')
            assert schedules['key'] == 'uq_staff_schedule_effective_generation_day', parsed
            directory = Path('scratch/effective-service-dates-source')
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f'plan-{label}.txt').write_text(plan + '\n', encoding='utf-8')
            (directory / f'plan-{label}.json').write_text(json.dumps(parsed, indent=2), encoding='utf-8')
            print(f'Effective service dates {label}, 1024 unrelated populated generations, readonly plan:\n{plan}')

        explain(*recording.statements[0], 'mixed')
        hundred = (whole, partial, *unrelated[:98])
        bounded = query_effective_service_dates_batch(recording, hundred)
        assert tuple(bounded) == hundred and bounded[whole].complete_service_hours == 80
        assert all(bounded[case_no].complete_service_hours == 8 for case_no in unrelated[:98])
        assert all(bounded[case_no].identity_status == '非市民' for case_no in unrelated[:98])
        explain(*recording.statements[-1], 'hundred')
        count = len(recording.statements)
        assert query_effective_service_dates_batch(recording, ()) == {}
        with pytest.raises(ValueError, match='effective_service_dates_batch_too_large'):
            query_effective_service_dates_batch(recording, (*hundred, 'EXCESS'))
        assert len(recording.statements) == count
        with pytest.raises(ValueError, match='scheduling_effective_generation_invalid'):
            query_effective_service_dates_batch(recording, (invalid,))
        with connection.cursor() as cursor:
            assert snapshot(cursor) == before
        connection.rollback()
    finally:
        connection.close()


def test_historical_accounting_formal_receipt_batch_readonly_mysql(database):
    from infrastructure.mysql.service_date_adjustment_repository import (
        query_formal_service_date_adjustment_receipts_batch, _load_formal_receipts,
    )

    first, second, empty, overflow, oversized = ('466RECEIPT' + suffix for suffix in ('A', 'B', 'EMPTY', 'CAP', 'BIG'))
    cases = (first, second, empty, overflow, oversized)
    unrelated = tuple(f'466RECEIPTOTHER{i:04}' for i in range(128))
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            for case_no in (*cases, *unrelated):
                cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic receipt client','非市民')", (case_no,))
                cursor.execute("INSERT INTO orders(case_no,client_id,status,start_date,service_days,service_hours_per_day) "
                               "VALUES(%s,%s,'服務中','2026-10-01',2,4)", (case_no, cursor.lastrowid))
                cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version) VALUES(%s,9)", (case_no,))
                if case_no in (empty, overflow, oversized):
                    continue
                cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                               "status,effective_marker,created_by,change_reason) VALUES(%s,1,6,'effective',1,'synthetic','receipt source')", (case_no,))
                generation = cursor.lastrowid
                cursor.execute("UPDATE scheduling_aggregates SET generation_counter=1,effective_generation_id=%s WHERE case_no=%s", (generation, case_no))
                cursor.execute("INSERT INTO scheduling_rebuild_events(case_no,new_generation_id,expected_order_version,"
                               "expected_scheduling_version,resulting_scheduling_version,preview_fingerprint,idempotency_key,"
                               "actor,reason,correlation_id) VALUES(%s,%s,0,5,6,%s,%s,'synthetic','receipt source',%s)",
                               (case_no, generation, 'a' * 64, case_no + ':rebuild', case_no))
                event = cursor.lastrowid
                cursor.execute("INSERT INTO scheduling_command_receipts(idempotency_key,command_family,command_fingerprint,"
                               "preview_fingerprint,case_no,expected_scheduling_version,resulting_scheduling_version,"
                               "resulting_generation_id,rebuild_event_id,correlation_id,result_snapshot) "
                               "VALUES(%s,'orders_actual_start_rebuild',%s,%s,%s,5,6,%s,%s,%s,'{}')",
                               (case_no + ':command', 'a' * 64, 'b' * 64, case_no, generation, event, case_no))
                command = cursor.lastrowid
                cursor.execute("INSERT INTO order_actual_start_events(case_no,event_type,after_actual_start_date,expected_order_version,"
                               "resulting_order_version,preview_fingerprint,idempotency_key,actor,reason,correlation_id) "
                               "VALUES(%s,'confirmed','2026-10-01',0,1,%s,%s,'synthetic','receipt source',%s)",
                               (case_no, 'a' * 64, case_no + ':start', case_no))
                actual = cursor.lastrowid
                cursor.execute("INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,"
                               "actor,business_date,expected_version,idempotency_key,facts_snapshot) "
                               "VALUES(%s,'actual_start_confirmed','訂單成立','服務中','synthetic','2026-10-01',0,%s,'{}')",
                               (case_no, case_no + ':lifecycle'))
                lifecycle = cursor.lastrowid
                cursor.execute("INSERT INTO order_actual_start_apply_receipts(idempotency_key,command_fingerprint,preview_fingerprint,"
                               "case_no,actual_start_event_id,scheduling_command_receipt_id,lifecycle_event_id,order_version,"
                               "scheduling_version,scheduling_generation,client_finance_version,payroll_version,lifecycle_status,"
                               "actual_start_date,actual_end_date,service_data_lock_formed,correlation_id,result_snapshot) "
                               "VALUES(%s,%s,%s,%s,%s,%s,%s,1,6,1,0,0,'服務中','2026-10-01','2026-10-02',0,%s,%s)",
                               (case_no + ':actual', 'a' * 64, 'b' * 64, case_no, actual, command, lifecycle, case_no,
                                json.dumps({'service_date_adjustment_reset': {}})))
            cursor.executemany(
                "INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
                "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) "
                "VALUES(%s,1,0,6,2,%s,1,'synthetic')",
                [(case_no, 'a' * 64) for case_no in unrelated],
            )
            for version in (4, 7, 8):
                cursor.execute("INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
                               "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) VALUES(%s,%s,0,9,2,%s,%s,'synthetic')",
                               (first, version, 'a' * 64, 1 if version == 8 else None))

            def insert_receipt(case_no, version, confirmation=None, reverse=None, padding=''):
                payload = {'scheduling_version': version, 'confirmed_version': confirmation,
                           'removed': [{'service_date': '2026-10-01', 'staff_id': 3, 'hours_override': 4},
                                       {'service_date': '2026-10-02', 'staff_id': 7, 'hours_override': None}],
                           'inserted': [{'service_date': '2026-10-03', 'staff_id': 7, 'hours_override': 8}]}
                if padding:
                    payload['padding'] = padding
                cursor.execute("INSERT INTO service_date_adjustment_receipts(case_no,idempotency_key,command_fingerprint,actor_id,"
                               "reverse_receipt_id,result_snapshot) VALUES(%s,%s,%s,'synthetic',%s,%s)",
                               (case_no, uuid4().hex, 'a' * 64, reverse, json.dumps(payload)))
                return cursor.lastrowid

            ids = [insert_receipt(first, version, confirmation) for version, confirmation in
                   ((5, None), (6, None), (7, None), (9, 4), (9, 7), (9, 8))]
            reverse_id = insert_receipt(second, 7, reverse=ids[2])
            for case_no in unrelated:
                insert_receipt(case_no, 7)
            for _ in range(1001):
                insert_receipt(overflow, 7)
            insert_receipt(oversized, 7, padding='中' * 8193)
        connection.commit()

        def snapshot(cursor):
            result = {}
            for table in ('orders', 'scheduling_aggregates', 'confirmed_service_date_versions',
                          'service_date_adjustment_receipts', 'order_actual_start_apply_receipts', 'scheduling_command_receipts'):
                ordering = 'case_no' if table in ('orders', 'scheduling_aggregates') else 'case_no,id'
                cursor.execute(f"SELECT * FROM {table} WHERE case_no IN ({','.join('%s' for _ in cases)}) ORDER BY {ordering}", cases)
                result[table] = cursor.fetchall()
            return result

        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
            before = snapshot(cursor)
        recording = _HistoricalTotalReadConnection(connection)
        requested = (first.lower(), first, second, empty, overflow, oversized, '466RECEIPTABSENT')
        result = query_formal_service_date_adjustment_receipts_batch(recording, requested)
        assert len(recording.statements) == 1
        assert tuple(result) == requested and result[first.lower()] == result[first]
        assert result['466RECEIPTABSENT'] is None
        assert result[first].case_no == first and result[first].reset_scheduling_version == 6
        assert tuple(row.receipt_id for row in result[first].receipts) == (ids[2], ids[4], ids[5])
        assert result[first].receipts[0].removed[1].staff_id == 7
        assert result[first].receipts[0].removed[1].hours_override is None
        assert result[second].receipts[0].receipt_id == reverse_id
        assert result[second].receipts[0].reverse_receipt_id == ids[2]
        assert result[empty].receipts == () and result[empty].missing_reasons == ()
        assert result[overflow].receipts == () and result[overflow].missing_reasons == ('receipt_history_limit',)
        assert result[oversized].receipts == () and result[oversized].missing_reasons == ('receipt_payload_limit',)
        with connection.cursor() as cursor:
            for case_no, current in ((first, {'version': 8, 'scheduling_version': 9}), (second, None), (empty, None)):
                single = _load_formal_receipts(cursor, case_no, current, '')
                assert tuple(row['id'] for row in single) == tuple(row.receipt_id for row in result[case_no].receipts)
            assert snapshot(cursor) == before

        def explain(sql, params, label):
            with connection.cursor() as cursor:
                cursor.execute('EXPLAIN ANALYZE ' + sql, params)
                plan = '\n'.join(str(next(iter(row.values()))) for row in cursor.fetchall())
                cursor.execute('EXPLAIN FORMAT=JSON ' + sql, params)
                parsed = json.loads(next(iter(cursor.fetchone().values())))
            probes = []

            def visit(value):
                if isinstance(value, dict):
                    if value.get('table_name') in {'o', 'a', 'confirmation', 'actual_row', 'command', 'receipt', 'history'}:
                        probes.append(value)
                    for child in value.values():
                        visit(child)
                elif isinstance(value, list):
                    for child in value:
                        visit(child)

            visit(parsed)
            directory = Path('scratch/formal-adjustment-receipts-source')
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f'plan-{label}.txt').write_text(plan + '\n', encoding='utf-8')
            (directory / f'plan-{label}.json').write_text(json.dumps(parsed, indent=2), encoding='utf-8')
            print(f'Formal receipt source {label}, 128 unrelated populated receipt/reset cases, readonly plan:\n{plan}')
            print(f'Formal receipt source {label}, JSON plan:\n{json.dumps(parsed, indent=2)}')
            assert {node['table_name'] for node in probes} == {'o', 'a', 'confirmation', 'actual_row', 'command', 'receipt', 'history'}, parsed
            assert all(node['access_type'] in {'eq_ref', 'ref', 'const'} for node in probes), parsed
            assert next(node for node in probes if node['table_name'] == 'receipt')['key'] == 'idx_service_date_adjustment_case', parsed

        explain(*recording.statements[0], 'mixed')
        hundred = (first, second, *unrelated[:98])
        bounded = query_formal_service_date_adjustment_receipts_batch(recording, hundred)
        assert tuple(bounded) == hundred and all(not source.missing_reasons for source in bounded.values())
        assert all(len(bounded[case_no].receipts) == 1 for case_no in unrelated[:98])
        explain(*recording.statements[-1], 'hundred')
        assert query_formal_service_date_adjustment_receipts_batch(recording, tuple(reversed(requested))) == result
        count = len(recording.statements)
        assert query_formal_service_date_adjustment_receipts_batch(recording, ()) == {}
        with pytest.raises(ValueError, match='formal_service_date_adjustment_receipts_batch_too_large'):
            query_formal_service_date_adjustment_receipts_batch(recording, (*hundred, 'EXCESS'))
        assert len(recording.statements) == count
        with connection.cursor() as cursor:
            assert snapshot(cursor) == before
        connection.rollback()
    finally:
        connection.close()


def _current_terms_single(connection, case_no):
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates
    from infrastructure.mysql import pricing_configuration_repository as repository
    from infrastructure.mysql.order_terms_read_model import select_order

    try:
        with connection.cursor() as cursor:
            order = select_order(cursor, case_no, lock=False)
            terms = repository.load_case_pricing(cursor, order)
            if terms is not None:
                return terms
            cursor.execute('SELECT client_hourly_rate_ntd FROM client_payment_terms WHERE case_no=%s', (case_no,))
            original = cursor.fetchone()
            if not original or not original['client_hourly_rate_ntd']:
                return None
            identity = str(order['client_identity_status'])
            rule, cap = repository._legacy_rule_and_cap(identity)
            rate = int(original['client_hourly_rate_ntd'])
            return CasePricingTerms(identity, rule, cap, HourlyRates(rate, rate), HourlyRates(rate, rate))
    except ValueError:
        return None


def test_historical_accounting_current_terms_bound_sources_match_single_mysql(database, monkeypatch):
    from infrastructure.mysql import pricing_configuration_repository as repository
    from infrastructure.mysql.current_case_pricing_terms import query_current_case_pricing_terms

    prefix = 'curr-terms-' + uuid4().hex[:6]
    names = ('policy', 'manual', 'manual-unbound', 'legacy-policy', 'legacy-rate', 'unbound',
             'foreign-override', 'bad-authority', 'bad-policy', 'manual-bad-policy',
             'bad-identity', 'manual-bad-identity', 'bad-override', 'corrected', 'ambiguous', 'empty', 'zero', 'policy-zero', 'history')
    cases = {name: prefix + '-' + name for name in names}
    for case_no in cases.values():
        seed_case(case_no, '一般市民')
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            payload = policy()
            payload['identities'][0]['deposit_service_days'] = 7
            cursor.execute('SELECT COALESCE(MAX(id),0)+1 AS id FROM accounting_pricing_policies')
            policy_id = cursor.fetchone()['id']
            zero_policy = json.loads(json.dumps(payload))
            zero_policy['identities'][0].update(subsidy_hours=0, client={'covered': 0, 'excess': 500},
                                                payroll={'covered': 0, 'excess': 500})
            for offset, body in enumerate((payload, {**payload, 'effective_on': 'invalid'}, zero_policy)):
                cursor.execute("INSERT INTO accounting_pricing_policies(id,effective_on,policy_json,actor,reason,created_at_utc) "
                               "VALUES(%s,'1990-01-01',%s,'synthetic','current terms parity',UTC_TIMESTAMP(6))",
                               (policy_id + offset, json.dumps(body)))
            for name, case_no in cases.items():
                _seed_historical_total_original_rate(cursor, case_no)
                binding = None if name in ('manual-unbound', 'legacy-rate', 'unbound', 'foreign-override', 'zero') else policy_id
                if name == 'policy-zero':
                    binding = policy_id + 2
                if name in ('bad-policy', 'manual-bad-policy'):
                    binding = policy_id + 1
                cursor.execute('UPDATE orders SET pricing_policy_id=%s,pricing_override_event_id=NULL WHERE case_no=%s',
                               (binding, case_no))
            manual = {'identity_name': '一般市民', 'rule': 'citizen', 'subsidy_hours': 40,
                      'client': {'covered': 250, 'excess': 500}, 'payroll': {'covered': 250, 'excess': 500}}
            event_names = ('manual', 'manual-unbound', 'legacy-policy', 'legacy-rate', 'bad-authority',
                           'manual-bad-policy', 'manual-bad-identity', 'bad-override', 'zero')
            for name in event_names:
                body = {**manual}
                if name in ('legacy-policy', 'legacy-rate', 'bad-authority'):
                    body['historical_accounting'] = {'rate_authority': 'invalid' if name == 'bad-authority' else 'legacy'}
                if name == 'bad-override':
                    body['identity_name'] = ''
                if name == 'zero':
                    body = {**manual, 'subsidy_hours': 0, 'client': {'covered': 0, 'excess': 500},
                            'payroll': {'covered': 0, 'excess': 500}}
                cursor.execute("INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
                               "VALUES(%s,1,%s,'synthetic','current terms parity',UTC_TIMESTAMP(6))",
                               (cases[name], json.dumps(body)))
                event_id = cursor.lastrowid
                cursor.execute('UPDATE orders SET pricing_override_event_id=%s WHERE case_no=%s', (event_id, cases[name]))
                if name == 'manual':
                    cursor.execute('UPDATE orders SET pricing_override_event_id=%s WHERE case_no=%s', (event_id, cases['foreign-override']))
            cursor.execute("UPDATE clients SET identity_status='原住民' WHERE case_no IN (%s,%s,%s)",
                           (cases['bad-identity'], cases['manual-bad-identity'], cases['manual-unbound']))
            cursor.execute('SELECT id FROM clients WHERE case_no=%s', (cases['bad-identity'],))
            cursor.execute('UPDATE orders SET client_id=%s WHERE case_no=%s', (cursor.fetchone()['id'], cases['policy']))
            cursor.execute("UPDATE orders SET status='歷史訂單－未服務' WHERE case_no=%s", (cases['history'],))
            cursor.execute("INSERT INTO beclass_record_correction_states(beclass_record_id,aggregate_version,effective_values_json,updated_by) "
                           "SELECT id,1,%s,'synthetic' FROM beclass_records WHERE bound_case_no=%s",
                           (json.dumps({'multi_birth_count': '雙胞胎'}), cases['corrected']))
            cursor.execute("INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) VALUES(%s,'admin_manual','{}')",
                           (cases['ambiguous'],))
            cursor.execute('UPDATE beclass_records SET bound_case_no=%s WHERE bound_case_no=%s',
                           (prefix + '-outside', cases['empty']))
        connection.commit()
        before = _historical_total_snapshot(connection)
        expected = {name: _current_terms_single(connection, case_no) for name, case_no in cases.items() if name != 'history'}
        for name in ('foreign-override', 'bad-authority', 'bad-policy', 'manual-bad-policy', 'bad-identity',
                     'manual-bad-identity', 'bad-override', 'ambiguous'):
            assert expected[name] is None
        assert expected['manual-unbound'] is not None
        assert expected['zero'].client.covered == expected['policy-zero'].client.covered == 0
        assert expected['manual'].deposit_service_days == 7
        assert expected['corrected'].client == repository.policy_from_payload(payload).twins_client
        counted = _HistoricalTotalReadConnection(connection)
        with monkeypatch.context() as patch:
            def forbidden(*args, **kwargs):
                raise AssertionError('batch must not call single-case pricing')
            patch.setattr(repository, 'load_case_pricing', forbidden)
            patch.setattr(repository, 'query_case_pricing_total', forbidden)
            result = query_current_case_pricing_terms(counted, (*cases.values(), prefix + '-missing'))
        assert len(counted.statements) == 2
        assert cases['manual'] not in counted.statements[1][1]
        assert cases['manual-unbound'] not in counted.statements[1][1]
        assert {name: result[case_no].pricing for name, case_no in cases.items() if name != 'history'} == expected
        assert result[cases['history']].status == 'not_current' and result[cases['history']].pricing is None
        assert result[prefix + '-missing'].status == 'missing'
        assert all(result[case_no].status == 'current' for name, case_no in cases.items() if name != 'history')
        assert _historical_total_snapshot(connection) == before
    finally:
        connection.close()


def test_historical_accounting_current_terms_limits_and_missing_sources():
    from infrastructure.mysql.current_case_pricing_terms import query_current_case_pricing_terms

    class Rows:
        def __init__(self, rows=(), error=None):
            self.rows, self.error, self.statements = rows, error, []
        def cursor(self):
            return self
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def execute(self, sql, params):
            self.statements.append((sql, params))
            if self.error:
                raise self.error
        def fetchall(self):
            return self.rows

    empty = Rows()
    assert query_current_case_pricing_terms(empty, ()) == {}
    for invalid in (('',), (' ',), (' spaced',), ('same', 'same'), (None,), (1,), tuple(map(str, range(101)))):
        with pytest.raises(ValueError):
            query_current_case_pricing_terms(empty, invalid)
    assert empty.statements == []
    base = dict(case_no='case', status='洽談中', pricing_policy_id=None, pricing_override_event_id=None,
                client_identity_status='一般市民', bound_policy_id=None, policy_json=None,
                override_event_id=None, pricing_json=None, client_hourly_rate_ntd=200)
    for changes in ({'pricing_override_event_id': 1}, {'pricing_policy_id': 1}, {'client_hourly_rate_ntd': 0}, {'client_hourly_rate_ntd': None}):
        source = Rows(({**base, **changes},))
        assert query_current_case_pricing_terms(source, ('case',))['case'].pricing is None
        assert len(source.statements) == 1
    for changes in ({'status': '歷史訂單－未服務'},):
        source = Rows(({**base, **changes},))
        assert query_current_case_pricing_terms(source, ('case',))['case'].status == 'not_current'
        assert len(source.statements) == 1
    failed = Rows(error=RuntimeError('database unavailable'))
    with pytest.raises(RuntimeError, match='database unavailable'):
        query_current_case_pricing_terms(failed, ('case',))


def test_historical_accounting_current_terms_max_batch_actual_source_work_mysql(database):
    from infrastructure.mysql.current_case_pricing_terms import query_current_case_pricing_terms

    prefix = 'curr-work-' + uuid4().hex[:6]
    cases = tuple(prefix + '-' + str(index) for index in range(100))
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO clients(case_no,name,identity_status,service_type) VALUES(%s,'Synthetic source noise','一般市民','連續服務')",
                [(prefix + '-noise-' + str(index),) for index in range(1024)])
            cursor.execute("INSERT INTO orders(case_no,client_id,status) SELECT case_no,id,'洽談中' FROM clients WHERE case_no LIKE %s",
                           (prefix + '-noise-%',))
            cursor.executemany(
                "INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) VALUES(%s,'admin_manual',%s)",
                [(prefix + '-noise-' + str(index), json.dumps({'synthetic_padding': 'n' * 4096})) for index in range(1024)])
        connection.commit()
        for case_no in cases:
            seed_case(case_no, '一般市民')
        with connection.cursor() as cursor:
            payload = policy()
            cursor.execute('SELECT COALESCE(MAX(id),0)+1 AS id FROM accounting_pricing_policies')
            policy_id = cursor.fetchone()['id']
            cursor.execute("INSERT INTO accounting_pricing_policies(id,effective_on,policy_json,actor,reason,created_at_utc) "
                           "VALUES(%s,'1990-01-01',%s,'synthetic','current source work',UTC_TIMESTAMP(6))",
                           (policy_id, json.dumps(payload)))
            cursor.executemany('UPDATE orders SET pricing_policy_id=%s,pricing_override_event_id=NULL WHERE case_no=%s',
                               [(policy_id, case_no) for case_no in cases])
            cursor.executemany("INSERT INTO beclass_records(bound_case_no,record_origin,survey_details) VALUES(%s,'admin_manual',%s)",
                               [(cases[0], json.dumps({'synthetic_padding': 'a' * 4096}))] * 2047)
            cursor.execute("INSERT INTO beclass_record_correction_states(beclass_record_id,aggregate_version,effective_values_json,updated_by) "
                           "SELECT id,1,%s,'synthetic' FROM beclass_records WHERE bound_case_no=%s",
                           (json.dumps({'multi_birth_count': '雙胞胎'}), cases[1]))
            cursor.execute('UPDATE beclass_records SET bound_case_no=%s WHERE bound_case_no=%s', (prefix + '-outside', cases[2]))
        connection.commit()
        before = _historical_total_snapshot(connection)
        counted = _HistoricalTotalReadConnection(connection)
        result = query_current_case_pricing_terms(counted, cases)
        assert len(result) == 100 and len(counted.statements) == 2
        assert result[cases[0]].pricing is None
        assert result[cases[1]].pricing.client.excess == payload['twins_client']['excess']
        assert all(result[case_no].pricing == _current_terms_single(connection, case_no) for case_no in cases)
        root_sql, root_params = counted.statements[0]
        root_plan = _birth_explain_evidence(connection, root_sql, root_params, 'current-terms-root-100')
        assert not any(f'table scan on {alias} ' in root_plan.lower() for alias in ('o', 'c', 'p', 'e', 't')), root_plan
        for alias, index in (('o', 'PRIMARY'), ('c', 'case_no'), ('p', 'PRIMARY'), ('e', 'PRIMARY'), ('t', 'PRIMARY')):
            source_lines = [line for line in root_plan.splitlines() if f'on {alias} using {index}' in line]
            assert source_lines, (alias, root_plan)
            for line in source_lines:
                if '(never executed)' not in line:
                    rows, loops = _birth_plan_metrics(line)
                    assert rows * loops <= 100, (alias, root_plan)
        birth_sql, birth_params = counted.statements[1]
        birth_plan = _birth_explain_evidence(connection, birth_sql, birth_params, 'current-terms-birth-100')
        lines = birth_plan.splitlines()
        lookups = [line for line in lines if 'Covering index lookup on source_record using idx_beclass_bound_case' in line]
        assert len(lookups) == 100, birth_plan
        assert sum(_birth_plan_metrics(line)[0] * _birth_plan_metrics(line)[1] for line in lookups) == 100
        for line in lookups:
            assert 'Limit: 2 row(s)' in lines[lines.index(line) - 1], birth_plan
            rows, loops = _birth_plan_metrics(line)
            assert rows <= 2 and loops == 1, birth_plan
        assert not any(word in birth_plan.lower() for word in ('sort:', 'window aggregate', 'table scan on source_record')), birth_plan
        for alias in ('payload_record', 'payload_correction'):
            reads = [line for line in lines if f'index lookup on {alias} using PRIMARY' in line]
            assert len(reads) == 1, birth_plan
            rows, loops = _birth_plan_metrics(reads[0])
            assert rows * loops <= (98.1 if alias == 'payload_record' else 1.1), birth_plan
        assert _historical_total_snapshot(connection) == before
    finally:
        connection.close()


@dataclass(frozen=True)
class _CurrentFinancialGeneration:
    generation_id: int
    assignment_ids: tuple[int, ...]
    staff_ids: tuple[int, ...]


def _seed_current_financial_generation(
    cursor: Any, case_no: str, number: int, staff_ids: tuple[int, ...],
    rows: tuple[tuple[int, date, int | None, bool], ...], *, effective: bool = True,
) -> _CurrentFinancialGeneration:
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
    return _CurrentFinancialGeneration(generation, tuple(assignments), staff_ids)


def _seed_current_financial_lineage(
    cursor: Any, case_no: str, parent: _CurrentFinancialGeneration,
    current: _CurrentFinancialGeneration, number: int, family: str,
) -> None:
    key = f'{case_no}:lineage:{number}'
    cursor.execute(
        'INSERT INTO scheduling_rebuild_events(case_no,previous_generation_id,new_generation_id,'
        'expected_order_version,expected_scheduling_version,resulting_scheduling_version,'
        'preview_fingerprint,idempotency_key,actor,reason,correlation_id) '
        "VALUES(%s,%s,%s,0,%s,%s,%s,%s,'synthetic','financial lineage',%s)",
        (case_no, parent.generation_id, current.generation_id, number - 1, number, 'a' * 64, key, key),
    )
    event = int(cursor.lastrowid)
    cursor.executemany(
        'INSERT INTO scheduling_rebuild_lineage(rebuild_event_id,old_assignment_identity,new_assignment_id,'
        'new_generation_id,lineage_ordinal) VALUES(%s,%s,%s,%s,%s)',
        [(event, f'assignment:{old}', new, current.generation_id, ordinal)
         for ordinal, (old, new) in enumerate(zip(parent.assignment_ids, current.assignment_ids), 1)],
    )
    cursor.execute(
        'INSERT INTO scheduling_command_receipts(idempotency_key,command_family,command_fingerprint,'
        'preview_fingerprint,case_no,expected_scheduling_version,resulting_scheduling_version,'
        'resulting_generation_id,rebuild_event_id,correlation_id,result_snapshot) '
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'{}')",
        (key, family, 'a' * 64, 'b' * 64, case_no, number - 1, number,
         current.generation_id, event, key),
    )


def _seed_current_financial_receipt(
    cursor: Any, case_no: str, removed: tuple[tuple[date, int, int | None], ...],
    inserted: tuple[tuple[date, int, int | None], ...], *, reverse: int | None = None,
) -> int:
    def days(values: tuple[tuple[date, int, int | None], ...]) -> list[dict[str, object]]:
        return [{'service_date': day.isoformat(), 'staff_id': staff, 'hours_override': hours}
                for day, staff, hours in values]

    cursor.execute(
        'INSERT INTO service_date_adjustment_receipts(case_no,idempotency_key,command_fingerprint,'
        'actor_id,reverse_receipt_id,result_snapshot) VALUES(%s,%s,%s,\'synthetic\',%s,%s)',
        (case_no, case_no + ':' + uuid4().hex, 'a' * 64, reverse,
         json.dumps({'scheduling_version': 1, 'confirmed_version': None,
                     'removed': days(removed), 'inserted': days(inserted)})),
    )
    return int(cursor.lastrowid)


def _current_financial_snapshot(connection: Any) -> dict[str, object]:
    with connection.cursor() as cursor:
        result = {}
        for table in ('orders', 'clients', 'staff', 'holidays', 'scheduling_aggregates',
                      'scheduling_generations', 'case_staff_assignments', 'staff_schedule',
                      'scheduling_rebuild_events', 'scheduling_rebuild_lineage', 'scheduling_command_receipts',
                      'service_date_adjustment_receipts', 'order_terms_change_events',
                      'order_terms_apply_receipts', 'order_lifecycle_state_events',
                      'confirmed_service_date_versions', 'confirmed_service_date_days',
                      'precontract_service_commitments', 'precontract_service_commitment_days',
                      'precontract_service_commitment_events', 'caregiver_matching_plans',
                      'caregiver_matching_plan_segments'):
            cursor.execute('SELECT * FROM ' + table + ' ORDER BY ' + (
                'case_no' if table in ('orders', 'scheduling_aggregates') else
                'holiday_date' if table == 'holidays' else
                'confirmed_version_id,ordinal' if table == 'confirmed_service_date_days' else 'id'))
            result[table] = cursor.fetchall()
        return result


def test_historical_accounting_current_financial_days_unsigned_aggregate_projection_mysql(database: str) -> None:
    from pydantic import ValidationError
    from pymysql.constants import FIELD_TYPE

    from infrastructure.mysql.current_case_financial_days import _Order, query_current_case_financial_days_batch
    from infrastructure.mysql.order_terms_read_model import validate_scheduling_aggregate_state

    present, empty, absent, conflict = cases = ('466TYPEACTIVE', '466TYPEEMPTY', '466TYPEABSENT', '466TYPECONFLICT')
    for case_no in cases:
        seed_case(case_no)
    max_version = 2**64 - 1
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET status='服務中',start_date='2047-05-10',service_days=1 WHERE case_no=%s",
                (present,),
            )
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic aggregate projection staff')")
            staff_id = int(cursor.lastrowid)
            generation = _seed_current_financial_generation(
                cursor, present, 1, (staff_id,), ((0, date(2047, 5, 10), None, True),),
            )
            cursor.executemany(
                'INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter) VALUES(%s,%s,0)',
                ((empty, 0), (conflict, max_version)),
            )
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
            cursor.execute(
                'SELECT COLUMN_NAME AS name, COLUMN_TYPE AS kind FROM INFORMATION_SCHEMA.COLUMNS '
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='scheduling_aggregates' "
                "AND COLUMN_NAME IN ('aggregate_version','generation_counter')",
            )
            schema_types = {row['name']: row['kind'] for row in cursor.fetchall()}
            assert schema_types == {'aggregate_version': 'bigint unsigned', 'generation_counter': 'int unsigned'}

        recording = _HistoricalTotalReadConnection(connection)
        batch = query_current_case_financial_days_batch(recording, cases)
        sql, params = recording.statements[0]
        projection = 'CAST(COALESCE(a.aggregate_version,0) AS UNSIGNED)'
        assert projection in sql
        baseline_sql = sql.replace(projection, 'COALESCE(a.aggregate_version,0)', 1)

        with connection.cursor() as cursor:
            cursor.execute(baseline_sql, params)
            baseline_types = {column[0]: column[1] for column in cursor.description}
            baseline_rows = cursor.fetchall()
            cursor.execute(sql, params)
            projected_types = {column[0]: column[1] for column in cursor.description}
            projected_rows = {row['case_no']: row for row in cursor.fetchall()}
        assert baseline_types['aggregate_version'] == FIELD_TYPE.NEWDECIMAL
        assert projected_types['aggregate_version'] == FIELD_TYPE.LONGLONG
        assert len(baseline_rows) == len(projected_rows) == len(cases)
        for raw in baseline_rows:
            assert type(raw['aggregate_version']) is Decimal
            assert type(raw['generation_counter']) is int
            with pytest.raises(ValidationError) as invalid:
                _Order.model_validate(raw)
            errors = invalid.value.errors(include_input=False)
            assert [(error['loc'], error['type']) for error in errors] == [(('aggregate_version',), 'int_type')]

        expected = {
            present: (1, 1, generation.generation_id), empty: (0, 0, None),
            absent: (0, 0, None), conflict: (max_version, 0, None),
        }
        for case_no, raw in projected_rows.items():
            assert type(raw['aggregate_version']) is int
            assert type(raw['generation_counter']) is int
            order = _Order.model_validate(raw)
            assert (order.aggregate_version, order.generation_counter, order.effective_generation_id) == expected[case_no]
            if case_no == conflict:
                with pytest.raises(ValueError, match='^scheduling_generation_conflict$'):
                    validate_scheduling_aggregate_state(order.model_dump())
            else:
                validate_scheduling_aggregate_state(order.model_dump())
        for case_no in (present, empty, absent):
            source = batch[case_no]
            assert source is not None and source.missing == ()
        source = batch[conflict]
        assert source is not None and source.missing == ('formal_generation_required',)
        print(
            'aggregate_version BIGINT UNSIGNED: COALESCE NEWDECIMAL/Decimal rejected as int_type, '
            'unsigned projection LONGLONG/int preserves full range; generation_counter INT UNSIGNED decoded as int'
        )
        connection.rollback()
    finally:
        connection.close()


def test_historical_accounting_current_financial_days_same_snapshot_parity_mysql(database: str) -> None:
    from domains.client_finance.pricing_policy import calculate_case_total_amount, calculate_holiday_premium
    from infrastructure.mysql.current_case_financial_days import query_current_case_financial_days_batch
    from infrastructure.mysql.order_terms_read_model import load_client_pricing_charge_days, select_order
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing, query_case_pricing_total
    from infrastructure.mysql.service_date_adjustment_repository import load_payroll_service_dates

    labels = ('merge', 'reverse', 'staff-mismatch', 'hours-mismatch', 'actual-start', 'cancellation',
              'history', 'restart', 'zero', 'short-valid', 'short-start', 'short-end', 'short-count',
              'short-range', 'short-no-effective', 'no-generation')
    cases = {label: '466FD' + label.replace('-', '').upper() for label in labels}
    for case_no in cases.values():
        seed_case(case_no, '補助市民')
    connection = mysql_adapter.get_connection()
    generations: dict[str, _CurrentFinancialGeneration] = {}
    original_ancestor: dict[str, _CurrentFinancialGeneration] = {}
    try:
        with connection.cursor() as cursor:
            for case_no in cases.values():
                cursor.execute(
                    "UPDATE orders SET status='服務中',start_date='2040-01-01',service_days=2,"
                    'service_hours_per_day=4,floor_fee=17,pricing_policy_id=NULL WHERE case_no=%s', (case_no,),
                )
                cursor.execute(
                    'INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) '
                    "VALUES(%s,1,%s,'synthetic','financial source parity',UTC_TIMESTAMP(6))",
                    (case_no, json.dumps({'identity_name': '補助市民', 'rule': 'social', 'subsidy_hours': 6,
                                        'client': {'covered': 350, 'excess': 300},
                                        'payroll': {'covered': 350, 'excess': 300}})),
                )
                cursor.execute('UPDATE orders SET pricing_override_event_id=%s WHERE case_no=%s',
                               (cursor.lastrowid, case_no))
            cursor.executemany(
                "INSERT INTO holidays(holiday_date,holiday_name,is_double_pay_default) VALUES(%s,'Synthetic financial day',1)",
                [(date(2040, 1, 1),), (date(2040, 1, 3),), (date(2040, 5, 1),)],
            )
            for label, case_no in cases.items():
                cursor.execute("INSERT INTO staff(name) VALUES('Synthetic financial day staff')")
                staff = int(cursor.lastrowid)
                if label == 'no-generation':
                    continue
                if label in ('merge', 'reverse', 'staff-mismatch', 'hours-mismatch'):
                    cursor.execute("INSERT INTO staff(name) VALUES('Synthetic second financial owner')")
                    other = int(cursor.lastrowid)
                    reversed_case = label == 'reverse'
                    generations[label] = _seed_current_financial_generation(cursor, case_no, 1, (staff, other), (
                        (0, date(2040, 1, 1), None, reversed_case),
                        (1, date(2040, 1, 2), None, reversed_case),
                        (1, date(2040, 1, 3), 8, not reversed_case),
                    ))
                    original_hours = None if reversed_case else 4
                    removed = ((date(2040, 1, 1), other if label == 'staff-mismatch' else staff, original_hours),
                               (date(2040, 1, 2), other, original_hours))
                    inserted = ((date(2040, 1, 3), other, 8),)
                    receipt = _seed_current_financial_receipt(cursor, case_no, removed, inserted)
                    if reversed_case:
                        _seed_current_financial_receipt(cursor, case_no, inserted, removed, reverse=receipt)
                    if label == 'hours-mismatch':
                        cursor.execute('UPDATE orders SET service_hours_per_day=8 WHERE case_no=%s', (case_no,))
                    continue
                if label in ('actual-start', 'cancellation'):
                    ancestor = _seed_current_financial_generation(cursor, case_no, 1, (staff,), (
                        (0, date(2040, 2, 1), None, False), (0, date(2040, 2, 2), None, False),
                    ), effective=False)
                    original_ancestor[label] = ancestor
                    if label == 'actual-start':
                        middle = _seed_current_financial_generation(cursor, case_no, 2, (staff,), (
                            (0, date(2040, 3, 1), 4, False), (0, date(2040, 3, 2), 4, False),
                        ), effective=False)
                        _seed_current_financial_lineage(cursor, case_no, ancestor, middle, 2, 'orders_actual_start_rebuild')
                        current = _seed_current_financial_generation(cursor, case_no, 3, (staff,), (
                            (0, date(2040, 4, 1), 4, True), (0, date(2040, 4, 2), 4, True),
                        ))
                        _seed_current_financial_lineage(cursor, case_no, middle, current, 3, 'orders_actual_start_rebuild')
                    else:
                        current = _seed_current_financial_generation(cursor, case_no, 2, (staff,), (
                            (0, date(2040, 3, 1), 4, True), (0, date(2040, 3, 2), 4, True),
                        ))
                        _seed_current_financial_lineage(cursor, case_no, ancestor, current, 2, 'orders_cancellation')
                    generations[label] = current
                    continue
                rows = ((0, date(2040, 6, 1), None, True), (0, date(2040, 6, 2), None, True))
                if label == 'restart':
                    rows = ((0, date(2040, 5, 1), 8, True), (0, date(2040, 5, 2), 8, True),
                            (0, date(2040, 5, 11), None, False), (0, date(2040, 5, 12), None, False))
                    cursor.execute(
                        'INSERT INTO order_lifecycle_state_events(case_no,trigger_event,before_status,after_status,'
                        'actor,business_date,expected_version,idempotency_key,facts_snapshot) '
                        "VALUES(%s,'orders_historical_precision_restart','歷史訂單－服務完成','訂單成立',"
                        "'synthetic','2040-05-01',0,%s,'{}')", (case_no, case_no + ':restart'),
                    )
                if label == 'history':
                    cursor.execute("UPDATE orders SET status='歷史訂單－服務完成' WHERE case_no=%s", (case_no,))
                if label == 'short-count':
                    rows = rows[:1]
                if label == 'short-no-effective':
                    rows = tuple((owner, day, hours, False) for owner, day, hours, _ in rows)
                generations[label] = _seed_current_financial_generation(cursor, case_no, 1, (staff,), rows)
                if label.startswith('short-'):
                    _seed_current_freeze_terms(cursor, case_no, 3, 2, 1, scheduling=1)
                    cursor.execute(
                        "UPDATE orders SET actual_start_date='2040-06-01',actual_end_date='2040-06-02' WHERE case_no=%s",
                        (case_no,),
                    )
                    if label in ('short-start', 'short-end'):
                        field = 'actual_start_date' if label == 'short-start' else 'actual_end_date'
                        cursor.execute('UPDATE orders SET ' + field + '=NULL WHERE case_no=%s', (case_no,))
                    if label == 'short-range':
                        cursor.execute("UPDATE orders SET actual_end_date='2040-06-01' WHERE case_no=%s", (case_no,))
                    cursor.execute(
                        'INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,'
                        'service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) '
                        "VALUES(%s,1,0,1,2,%s,1,'synthetic')", (case_no, 'a' * 64),
                    )
                    confirmed = int(cursor.lastrowid)
                    cursor.executemany(
                        'INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) VALUES(%s,%s,%s)',
                        [(confirmed, i + 1, date(2040, 6, 1) + timedelta(days=i)) for i in range(2)],
                    )
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
        before = _current_financial_snapshot(connection)
        recording = _HistoricalTotalReadConnection(connection)
        requested = (*cases.values(), cases['merge'].lower(), '466FDABSENT')
        batch = query_current_case_financial_days_batch(recording, requested)
        assert tuple(batch) == requested and batch['466FDABSENT'] is None
        from infrastructure.mysql.current_case_pricing_totals import query_current_case_pricing_totals

        totals = query_current_case_pricing_totals(recording, (*cases.values(), '466FDABSENT'))
        assert totals == {
            case_no: (None if label == 'history' else query_case_pricing_total(connection, case_no))
            for label, case_no in cases.items()
        } | {'466FDABSENT': None}
        assert batch[cases['merge'].lower()] == batch[cases['merge']]
        assert query_current_case_financial_days_batch(recording, tuple(reversed(requested))) == batch
        present = {case_no: source for case_no, source in batch.items() if source is not None}
        assert set(cases.values()) <= present.keys()
        known = ('merge', 'reverse', 'actual-start', 'cancellation', 'restart', 'zero', 'short-valid', 'no-generation')
        with connection.cursor() as cursor:
            for label in known:
                case_no = cases[label]
                source = batch[case_no]
                assert source is not None and source.case_no == case_no and source.missing == ()
                order = select_order(cursor, case_no, lock=False)
                single = load_client_pricing_charge_days(cursor, order, lock=False, allow_planned=label != 'short-valid')
                assert source.charge_days == single
                assert tuple((day.service_date, day.holiday_hours, day.holiday_hour_segments) for day in source.charge_days) == tuple(
                    (day.service_date, day.holiday_hours, day.holiday_hour_segments) for day in single)
                pricing = load_case_pricing(cursor, order)
                assert pricing is not None
                hours = Decimal(str(order['service_hours_per_day']))
                total = calculate_case_total_amount(pricing, tuple((hours, day.is_double_pay) for day in source.charge_days), int(order['floor_fee']))
                total += calculate_holiday_premium(pricing, tuple(
                    (hours, day.holiday_hour_segments or ((Decimal(0), day.holiday_hours),)) for day in source.charge_days))
                assert total == query_case_pricing_total(connection, case_no)
            for label in ('staff-mismatch', 'hours-mismatch'):
                with pytest.raises(ValueError):
                    load_client_pricing_charge_days(cursor, select_order(cursor, cases[label], lock=False), lock=False)
                assert present[cases[label]].charge_days == ()
                assert present[cases[label]].missing[:2] == (
                    'holiday_service_attribution_ambiguous', 'receipt_source_financial_pair')
                assert query_case_pricing_total(connection, cases[label]) is None
            for label in ('short-start', 'short-end', 'short-count', 'short-range', 'short-no-effective'):
                assert present[cases[label]].charge_days == ()
                assert present[cases[label]].missing == ('shortening_actual_service_dates_required',)
                assert query_case_pricing_total(connection, cases[label]) is None
            assert present[cases['history']].missing == ('historical_actual_service_source_required',)
            assert present[cases['history']].charge_days == ()
            assert tuple(day.service_date for day in present[cases['no-generation']].charge_days) == (
                date(2040, 1, 1), date(2040, 1, 2))
            cancellation = generations['cancellation']
            ancestor = original_ancestor['cancellation']
            financial = load_payroll_service_dates(cursor, cancellation.generation_id,
                ({'id': cancellation.assignment_ids[0], 'staff_id': cancellation.staff_ids[0]},), 2, lock=False)
            assert all(row['financial_assignment_identity'] == f'assignment:{ancestor.assignment_ids[0]}' for row in financial)
        assert tuple(day.service_date for day in present[cases['merge']].charge_days) == (date(2040, 1, 1), date(2040, 1, 2))
        assert tuple(day.holiday_hours for day in present[cases['merge']].charge_days) == (Decimal(4), Decimal(4))
        assert tuple(day.holiday_hour_segments for day in present[cases['merge']].charge_days) == (((Decimal(0), Decimal(4)),),) * 2
        assert tuple(day.holiday_hours for day in present[cases['reverse']].charge_days) == (Decimal(4), Decimal(0))
        assert tuple(day.service_date for day in present[cases['actual-start']].charge_days) == (date(2040, 2, 1), date(2040, 2, 2))
        assert tuple(day.service_date for day in present[cases['cancellation']].charge_days) == (date(2040, 3, 1), date(2040, 3, 2))
        assert tuple(day.service_date for day in present[cases['restart']].charge_days) == (date(2040, 5, 1), date(2040, 5, 2))
        for label in ('restart', 'zero'):
            assert present[cases[label]].missing == ()
            assert all(day.holiday_hours == 0 and day.holiday_hour_segments == () for day in present[cases[label]].charge_days)
        assert any(original_ancestor['cancellation'].generation_id in params for _, params in recording.statements)
        assert _current_financial_snapshot(connection) == before
        connection.rollback()
    finally:
        connection.close()


def test_historical_accounting_current_financial_days_input_and_database_error_mysql(database: str) -> None:
    from infrastructure.mysql.current_case_financial_days import query_current_case_financial_days_batch

    class NoSqlConnection:
        def cursor(self) -> Any:
            raise AssertionError('input must be rejected before SQL')

    no_sql = NoSqlConnection()
    assert query_current_case_financial_days_batch(no_sql, ()) == {}
    with pytest.raises(ValueError, match='current_financial_days_batch_too_large'):
        query_current_case_financial_days_batch(no_sql, tuple(f'466FDBOUND{i:03}' for i in range(101)))
    invalid: tuple[Any, ...]
    for invalid in (('',), ('   ',), (None,), (42,)):
        with pytest.raises(ValueError):
            query_current_case_financial_days_batch(no_sql, invalid)

    class FailedDatabaseConnection:
        def cursor(self) -> Any:
            raise pymysql.err.OperationalError(2013, 'synthetic disconnected read')

    with pytest.raises(pymysql.err.OperationalError, match='synthetic disconnected read'):
        query_current_case_financial_days_batch(FailedDatabaseConnection(), ('466FDBOUND000',))


def _current_financial_explain(
    connection: Any, statements: list[tuple[str, tuple[object, ...]]], label: str,
    *, handler_read_limit: int | None = None,
) -> None:
    def read_counters(cursor: Any) -> dict[str, int]:
        cursor.execute("SHOW SESSION STATUS LIKE 'Handler_read_%'")
        return {row['Variable_name']: int(row['Value']) for row in cursor.fetchall()}

    directory = Path('scratch/formal-adjustment-receipts-source/current-case-financial-days')
    directory.mkdir(parents=True, exist_ok=True)
    for index, (sql, params) in enumerate(statements):
        with connection.cursor() as cursor:
            before_reads = read_counters(cursor)
            cursor.execute(sql, params)
            returned = cursor.fetchall()
            after_reads = read_counters(cursor)
            cursor.execute('EXPLAIN ANALYZE ' + sql, params)
            text_plan = '\n'.join(str(next(iter(row.values()))) for row in cursor.fetchall())
            cursor.execute('EXPLAIN FORMAT=JSON ' + sql, params)
            plan = json.loads(next(iter(cursor.fetchone().values())))
        stem = f'plan-{label}-{index:02}'
        (directory / (stem + '.txt')).write_text(text_plan + '\n', encoding='utf-8')
        (directory / (stem + '.json')).write_text(json.dumps(plan, indent=2), encoding='utf-8')
        evidence = {
            'label': label, 'query': index, 'returned_rows': len(returned),
            'returned_serialized_bytes': len(json.dumps(returned, default=str).encode('utf-8')),
            'handler_reads': {key: after_reads[key] - before_reads[key] for key in before_reads},
            'returned_bytes_are_not_original_json_read_bytes': True,
        }
        (directory / (stem + '-work.json')).write_text(json.dumps(evidence, indent=2), encoding='utf-8')
        print(f'Current financial days {label} query {index}, 128 unrelated populated cases:\n{text_plan}')
        print(f'Current financial days {label} query {index}, JSON:\n{json.dumps(plan, indent=2)}')
        if handler_read_limit is not None:
            assert sum(after_reads[key] - before_reads[key] for key in before_reads) <= handler_read_limit, evidence
        probes: list[dict[str, Any]] = []

        def visit(value: object) -> None:
            if isinstance(value, dict):
                if ('table_name' in value and 'access_type' in value
                        and 'materialized_from_subquery' not in value and 'table_function' not in value
                        and not value['table_name'].startswith('<')):
                    probes.append(value)
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        visit(plan)
        assert probes, plan
        if handler_read_limit is not None:
            indexes = {
                'commitment': 'idx_precontract_commitment_case',
                'terminal': 'uq_precontract_commitment_terminal',
                'day': 'uq_precontract_commitment_segment_date',
                'confirmation': 'uq_confirmed_service_date_current',
                'confirmed_day': 'PRIMARY',
            }
            for probe in probes:
                if probe['table_name'] in indexes:
                    assert probe.get('key') == indexes[probe['table_name']], plan
        assert all(probe['access_type'] in ('const', 'eq_ref', 'ref', 'range', 'system') for probe in probes), plan
        assert not any(
            re.search(r'Table scan on ' + re.escape(str(probe['table_name'])) + r'(?=\s|$)', text_plan)
            for probe in probes
        ), text_plan


def test_historical_accounting_current_financial_days_hundred_and_source_work_mysql(database: str) -> None:
    from infrastructure.mysql.current_case_financial_days import query_current_case_financial_days_batch
    from infrastructure.mysql.order_terms_read_model import load_client_pricing_charge_days, select_order

    requested = tuple(f'466FDBOUND{i:03}' for i in range(100))
    unrelated = tuple(f'466FDUNRELATED{i:03}' for i in range(128))
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO holidays(holiday_date,holiday_name,is_double_pay_default) "
                "VALUES('2041-01-01','Synthetic bounded financial holiday',1)")
            for case_no in (*requested, *unrelated):
                cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic source bound','非市民')", (case_no,))
                cursor.execute(
                    'INSERT INTO orders(case_no,client_id,status,start_date,service_days,service_hours_per_day) '
                    "VALUES(%s,%s,'服務中','2041-01-01',1,8)", (case_no, cursor.lastrowid),
                )
                cursor.execute("INSERT INTO staff(name) VALUES('Synthetic bounded source staff')")
                staff = int(cursor.lastrowid)
                parent = _seed_current_financial_generation(cursor, case_no, 1, (staff,),
                    ((0, date(2040, 12, 31), None, False),), effective=False)
                current = _seed_current_financial_generation(cursor, case_no, 2, (staff,),
                    ((0, date(2041, 1, 1), 8, True),))
                _seed_current_financial_lineage(cursor, case_no, parent, current, 2, 'orders_actual_start_rebuild')
                cursor.execute(
                    'INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,'
                    'service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) '
                    "VALUES(%s,1,0,2,1,%s,1,'synthetic')", (case_no, 'a' * 64),
                )
                _seed_current_financial_receipt(cursor, case_no,
                    ((date(2040, 12, 31), staff, 8),), ((date(2041, 1, 1), staff, 8),))
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
        before = _current_financial_snapshot(connection)
        recording = _HistoricalTotalReadConnection(connection)
        batch = query_current_case_financial_days_batch(recording, requested)
        hundred_statements = list(recording.statements)
        assert tuple(batch) == requested
        present = {case_no: source for case_no, source in batch.items() if source is not None}
        assert tuple(present) == requested
        assert all(source is not None and source.missing == () and len(source.charge_days) == 1 for source in batch.values())
        with connection.cursor() as cursor:
            for case_no in requested:
                assert present[case_no].charge_days == load_client_pricing_charge_days(
                    cursor, select_order(cursor, case_no, lock=False), lock=False)
        assert query_current_case_financial_days_batch(recording, requested[:1]) == {requested[0]: batch[requested[0]]}
        singleton_statements = recording.statements[len(hundred_statements):]
        assert _current_financial_snapshot(connection) == before
        _current_financial_explain(connection, singleton_statements, 'one')
        _current_financial_explain(connection, hundred_statements, 'hundred')
        assert _current_financial_snapshot(connection) == before
        connection.rollback()
    finally:
        connection.close()


@pytest.mark.parametrize('source,reason', [
    ('generation', 'generation_history_limit'),
    ('schedule', 'schedule_history_limit'),
    ('assignment', 'assignment_history_limit'),
    ('receipt', 'receipt_history_limit'),
    ('payload', 'receipt_payload_limit'),
])
def test_historical_accounting_current_financial_days_source_overflow_unknown_mysql(
    database: str, source: str, reason: str,
) -> None:
    from infrastructure.mysql.current_case_financial_days import query_current_case_financial_days_batch

    case_no = '466FDCAP' + source.upper()
    seed_case(case_no)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders SET status='服務中',start_date='2042-01-01',service_days=1,"
                'service_hours_per_day=8 WHERE case_no=%s', (case_no,),
            )
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic source overflow staff')")
            staff = int(cursor.lastrowid)
            if source == 'generation':
                parent = _seed_current_financial_generation(cursor, case_no, 1, (staff,),
                    ((0, date(2042, 1, 1), None, False),), effective=False)
                for number in range(2, 34):
                    current = _seed_current_financial_generation(cursor, case_no, number, (staff,),
                        ((0, date(2042, 1, 1) + timedelta(days=number), 8, number == 33),), effective=number == 33)
                    _seed_current_financial_lineage(cursor, case_no, parent, current, number, 'orders_actual_start_rebuild')
                    parent = current
            else:
                owners = [staff]
                if source == 'assignment':
                    for _ in range(128):
                        cursor.execute("INSERT INTO staff(name) VALUES('Synthetic overflow owner')")
                        owners.append(int(cursor.lastrowid))
                schedule = tuple((0, date(2042, 1, 1) + timedelta(days=day), None, True)
                                 for day in range(1001 if source == 'schedule' else 1))
                _seed_current_financial_generation(cursor, case_no, 1, tuple(owners), schedule)
                if source in ('receipt', 'payload'):
                    cursor.execute(
                        "INSERT INTO holidays(holiday_date,holiday_name,is_double_pay_default) "
                        "VALUES('2042-01-01','Synthetic overflow holiday',1) ON DUPLICATE KEY UPDATE "
                        'is_double_pay_default=VALUES(is_double_pay_default)')
                    if source == 'receipt':
                        for _ in range(1001):
                            _seed_current_financial_receipt(cursor, case_no,
                                ((date(2042, 1, 1), staff, 8),), ((date(2042, 1, 1), staff, 8),))
                    else:
                        payload = {'scheduling_version': 1, 'confirmed_version': None,
                                   'removed': [{'service_date': '2042-01-01', 'staff_id': staff, 'hours_override': 8}],
                                   'inserted': [{'service_date': '2042-01-01', 'staff_id': staff, 'hours_override': 8}],
                                   'padding': '中' * 8193}
                        cursor.execute(
                            'INSERT INTO service_date_adjustment_receipts(case_no,idempotency_key,command_fingerprint,'
                            "actor_id,result_snapshot) VALUES(%s,%s,%s,'synthetic',%s)",
                            (case_no, case_no + ':payload', 'a' * 64, json.dumps(payload, ensure_ascii=False)),
                        )
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
        before = _current_financial_snapshot(connection)
        recording = _HistoricalTotalReadConnection(connection)
        result = query_current_case_financial_days_batch(recording, (case_no,))[case_no]
        assert result is not None and result.charge_days == () and result.missing == (reason,)
        assert _current_financial_snapshot(connection) == before
        connection.rollback()
    finally:
        connection.close()


def _seed_current_financial_commitment(
    cursor: Any, case_no: str, number: int, staff_ids: tuple[int, ...],
    rows: tuple[tuple[int, date], ...], *, terminal: str | None = None,
) -> int:
    start = min((day for _, day in rows), default=date(2042, 1, 1))
    end = max((day for _, day in rows), default=start)
    cursor.execute(
        'INSERT INTO caregiver_matching_plans(case_no,version,status,start_date,end_date,created_by) '
        "VALUES(%s,%s,'accepted',%s,%s,'synthetic')", (case_no, number, start, end),
    )
    plan = int(cursor.lastrowid)
    segments: list[int] = []
    for ordinal, staff in enumerate(staff_ids, 1):
        cursor.execute(
            'INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,'
            'assigned_start_date,assigned_end_date) VALUES(%s,%s,%s,%s,%s)',
            (plan, ordinal, staff, start, end),
        )
        segments.append(int(cursor.lastrowid))
    cursor.execute(
        'INSERT INTO precontract_service_commitments(case_no,matching_plan_id,commitment_key,'
        "plan_snapshot_sha256,created_by) VALUES(%s,%s,%s,%s,'synthetic')",
        (case_no, plan, f'{case_no}:commitment:{number}', 'a' * 64),
    )
    commitment = int(cursor.lastrowid)
    if rows:
        cursor.executemany(
            'INSERT INTO precontract_service_commitment_days(commitment_id,matching_segment_id,staff_id,service_date) '
            'VALUES(%s,%s,%s,%s)',
            [(commitment, segments[owner], staff_ids[owner], day) for owner, day in rows],
        )
    if terminal is not None:
        cursor.execute(
            'INSERT INTO precontract_service_commitment_events(commitment_id,event_type,event_key,actor,payload) '
            "VALUES(%s,%s,%s,'synthetic','{}')", (commitment, terminal, f'{case_no}:terminal:{number}'),
        )
    return commitment


def _seed_current_financial_confirmation(
    cursor: Any, case_no: str, dates: tuple[date, ...], *, current: bool = True,
) -> None:
    cursor.execute(
        'INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,'
        'service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) '
        "VALUES(%s,1,99,77,%s,%s,%s,'synthetic')", (case_no, len(dates), 'a' * 64, 1 if current else None),
    )
    version = int(cursor.lastrowid)
    if dates:
        cursor.executemany(
            'INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) VALUES(%s,%s,%s)',
            [(version, ordinal, day) for ordinal, day in enumerate(dates, 1)],
        )


def test_historical_accounting_current_financial_days_no_generation_fallback_parity_mysql(database: str) -> None:
    from infrastructure.mysql.current_case_financial_days import query_current_case_financial_days_batch
    from infrastructure.mysql.order_terms_read_model import load_client_pricing_charge_days, select_order

    labels = ('commitment', 'cancelled', 'converted', 'confirmation', 'stale', 'planned', 'empty-current',
              'completed-planned', 'empty-aggregate', 'version-conflict', 'counter-conflict',
              'missing-start', 'shortening', 'invalid-generation', 'historical', 'zero-days', 'negative-days', 'missing-terms')
    cases = {label: '466FB' + label.replace('-', '').upper() for label in labels}
    for case_no in cases.values():
        seed_case(case_no)
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic fallback first owner')")
            first = int(cursor.lastrowid)
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic fallback second owner')")
            second = int(cursor.lastrowid)
            for label, case_no in cases.items():
                cursor.execute(
                    "UPDATE orders SET status='服務中',start_date='2042-01-01',actual_start_date='2042-02-01',"
                    'service_days=3,service_hours_per_day=8 WHERE case_no=%s', (case_no,),
                )
                if label == 'commitment':
                    _seed_current_financial_commitment(cursor, case_no, 1, (first, second), (
                        (0, date(2042, 3, 3)), (1, date(2042, 3, 1)), (0, date(2042, 3, 1))))
                    _seed_current_financial_commitment(cursor, case_no, 2, (second,), ((0, date(2042, 3, 2)),))
                    _seed_current_financial_confirmation(cursor, case_no, (date(2042, 4, 1),))
                elif label in ('cancelled', 'converted'):
                    _seed_current_financial_commitment(cursor, case_no, 1, (first,),
                        ((0, date(2042, 3, 1)),), terminal=label)
                    _seed_current_financial_confirmation(cursor, case_no, (date(2042, 4, 2), date(2042, 4, 1)))
                elif label in ('confirmation', 'stale', 'empty-current', 'shortening'):
                    _seed_current_financial_confirmation(cursor, case_no,
                        () if label == 'empty-current' else (date(2042, 4, 2), date(2042, 4, 1)),
                        current=label != 'stale')
                if label == 'shortening':
                    _seed_current_financial_commitment(cursor, case_no, 1, (first,), ((0, date(2042, 3, 1)),))
                    _seed_current_freeze_terms(cursor, case_no, 4, 3, 1, scheduling=0)
                elif label == 'missing-start':
                    cursor.execute('UPDATE orders SET start_date=NULL WHERE case_no=%s', (case_no,))
                elif label == 'invalid-generation':
                    invalid = _seed_current_financial_generation(cursor, case_no, 1, (first,), (), effective=False)
                    cursor.execute(
                        'INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id) '
                        'VALUES(%s,1,1,%s)', (case_no, invalid.generation_id),
                    )
                elif label in ('empty-aggregate', 'version-conflict', 'counter-conflict'):
                    cursor.execute(
                        'INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id) '
                        'VALUES(%s,%s,%s,NULL)',
                        (case_no, int(label == 'version-conflict'), int(label == 'counter-conflict')),
                    )
                elif label == 'completed-planned':
                    cursor.execute("UPDATE orders SET status='訂單完成' WHERE case_no=%s", (case_no,))
                elif label == 'historical':
                    cursor.execute("UPDATE orders SET status='歷史訂單－服務完成' WHERE case_no=%s", (case_no,))
                elif label in ('zero-days', 'negative-days', 'missing-terms'):
                    cursor.execute('UPDATE orders SET service_days=%s WHERE case_no=%s',
                        (None if label == 'missing-terms' else 0 if label == 'zero-days' else -1, case_no))
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
        before = _current_financial_snapshot(connection)
        recording = _HistoricalTotalReadConnection(connection)
        batch = query_current_case_financial_days_batch(recording, tuple(cases.values()))
        assert all('holidays' not in sql and 'staff_schedule' not in sql and 'scheduling_rebuild_lineage' not in sql
                   for sql, _ in recording.statements)
        collection = query_current_case_financial_days_batch(
            recording, (cases['planned'], cases['completed-planned'], cases['shortening']), for_collection_terms=True,
        )
        with connection.cursor() as cursor:
            for label in ('planned', 'completed-planned', 'shortening'):
                case_no = cases[label]
                order = select_order(cursor, case_no, lock=False)
                expected_days = load_client_pricing_charge_days(
                    cursor, order, lock=False, allow_planned=label != 'completed-planned',
                )
                source = collection[case_no]
                assert source is not None and source.charge_days == expected_days
        assert collection[cases['completed-planned']].missing == ('formal_effective_days_required',)
        assert collection[cases['shortening']].charge_days
        assert batch[cases['completed-planned']].charge_days
        known = ('commitment', 'cancelled', 'converted', 'confirmation', 'stale', 'planned', 'empty-current', 'empty-aggregate')
        with connection.cursor() as cursor:
            for label in known:
                case_no = cases[label]
                cursor.execute('SELECT effective_generation_id FROM scheduling_aggregates WHERE case_no=%s', (case_no,))
                aggregate = cursor.fetchone()
                if label == 'empty-aggregate':
                    assert aggregate == {'effective_generation_id': None}
                else:
                    assert aggregate is None
                order = select_order(cursor, case_no, lock=False)
                single = load_client_pricing_charge_days(cursor, order, lock=False)
                assert single
                source = batch[case_no]
                assert source is not None and source.missing == () and source.charge_days == single
                assert all(day.holiday_hours == 0 and day.holiday_hour_segments == () for day in single)
            for label in ('version-conflict', 'counter-conflict'):
                with pytest.raises(ValueError, match='scheduling_generation_conflict'):
                    load_client_pricing_charge_days(cursor, select_order(cursor, cases[label], lock=False), lock=False)
            order = select_order(cursor, cases['shortening'], lock=False)
            assert load_client_pricing_charge_days(cursor, order, lock=False, allow_planned=False) == ()
            with pytest.raises(ValueError, match='order_terms_start_date_required'):
                load_client_pricing_charge_days(cursor, select_order(cursor, cases['missing-start'], lock=False), lock=False)
        expected = {
            'commitment': (date(2042, 3, 1), date(2042, 3, 1), date(2042, 3, 2), date(2042, 3, 3)),
            'cancelled': (date(2042, 4, 2), date(2042, 4, 1)),
            'converted': (date(2042, 4, 2), date(2042, 4, 1)),
            'confirmation': (date(2042, 4, 2), date(2042, 4, 1)),
        }
        for label in ('stale', 'planned', 'empty-current', 'empty-aggregate'):
            expected[label] = tuple(date(2042, 1, 1) + timedelta(days=i) for i in range(3))
        for label, dates in expected.items():
            source = batch[cases[label]]
            assert source is not None and tuple(day.service_date for day in source.charge_days) == dates
        missing = {
            'version-conflict': 'formal_generation_required', 'counter-conflict': 'formal_generation_required',
            'missing-start': 'source_invalid', 'shortening': 'shortening_actual_service_dates_required',
            'invalid-generation': 'formal_generation_required', 'historical': 'historical_actual_service_source_required',
            'zero-days': 'formal_effective_days_required', 'negative-days': 'formal_effective_days_required',
            'missing-terms': 'service_terms_required',
        }
        for label, reason in missing.items():
            source = batch[cases[label]]
            assert source is not None and source.charge_days == () and source.missing == (reason,)
        assert _current_financial_snapshot(connection) == before
        connection.rollback()
    finally:
        connection.close()


def test_historical_accounting_current_financial_days_no_generation_hundred_source_work_mysql(database: str) -> None:
    from infrastructure.mysql.current_case_financial_days import query_current_case_financial_days_batch
    from infrastructure.mysql.order_terms_read_model import load_client_pricing_charge_days, select_order

    requested = tuple(f'466FBBATCH{i:03}' for i in range(100))
    unrelated = tuple(f'466FBUNRELATED{i:03}' for i in range(128))
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic bounded fallback owner')")
            staff = int(cursor.lastrowid)
            for index, case_no in enumerate((*requested, *unrelated)):
                cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic fallback bound','非市民')", (case_no,))
                cursor.execute(
                    'INSERT INTO orders(case_no,client_id,status,start_date,actual_start_date,service_days,service_hours_per_day) '
                    "VALUES(%s,%s,'服務中','2043-01-01','2043-02-01',2,8)", (case_no, cursor.lastrowid),
                )
                _seed_current_financial_commitment(cursor, case_no, 1, (staff,),
                    ((0, date(2043, 3, 1)),), terminal='cancelled' if index % 2 == 0 else None)
                _seed_current_financial_confirmation(cursor, case_no, (date(2043, 4, 1), date(2043, 4, 2)))
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
        before = _current_financial_snapshot(connection)
        recording = _HistoricalTotalReadConnection(connection)
        batch = query_current_case_financial_days_batch(recording, requested)
        hundred_statements = list(recording.statements)
        assert tuple(batch) == requested
        with connection.cursor() as cursor:
            for case_no in requested:
                source = batch[case_no]
                assert source is not None and source.missing == ()
                assert source.charge_days == load_client_pricing_charge_days(
                    cursor, select_order(cursor, case_no, lock=False), lock=False)
        assert query_current_case_financial_days_batch(recording, requested[:1]) == {requested[0]: batch[requested[0]]}
        one_statements = recording.statements[len(hundred_statements):]
        assert len(one_statements) == len(hundred_statements) == 5
        assert not any(value in unrelated for _, params in hundred_statements for value in params)
        _current_financial_explain(connection, one_statements, 'fallback-one', handler_read_limit=20)
        _current_financial_explain(connection, hundred_statements, 'fallback-hundred', handler_read_limit=2000)
        assert _current_financial_snapshot(connection) == before
        connection.rollback()
    finally:
        connection.close()


@pytest.mark.parametrize('source,reason', [
    ('header', 'commitment_history_limit'),
    ('empty-header-boundary', None),
    ('commitment-day', 'commitment_day_limit'),
    ('confirmation-day', 'confirmation_day_limit'),
    ('planned', 'planned_day_limit'),
])
def test_historical_accounting_current_financial_days_no_generation_overflow_unknown_mysql(
    database: str, source: str, reason: str | None,
) -> None:
    from infrastructure.mysql.current_case_financial_days import MAX_CASE_HISTORY, query_current_case_financial_days_batch
    from infrastructure.mysql.order_terms_read_model import load_client_pricing_charge_days, select_order

    case_no = '466FBOVER' + source.replace('-', '').upper()
    seed_case(case_no)
    connection = mysql_adapter.get_connection()
    dates = tuple(date(2044, 1, 1) + timedelta(days=i) for i in range(MAX_CASE_HISTORY + 1))
    try:
        with connection.cursor() as cursor:
            cursor.execute('UPDATE orders SET start_date=%s,service_days=%s WHERE case_no=%s',
                           (dates[0], len(dates) if source == 'planned' else 2, case_no))
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic fallback overflow owner')")
            staff = int(cursor.lastrowid)
            if source in ('header', 'empty-header-boundary'):
                for number in range(1, MAX_CASE_HISTORY + (2 if source == 'header' else 1)):
                    _seed_current_financial_commitment(cursor, case_no, number, (staff,), (),
                        terminal='cancelled' if source == 'header' else None)
            elif source == 'commitment-day':
                _seed_current_financial_commitment(cursor, case_no, 1, (staff,), tuple((0, day) for day in dates))
            elif source == 'confirmation-day':
                _seed_current_financial_confirmation(cursor, case_no, dates)
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
        before = _current_financial_snapshot(connection)
        with connection.cursor() as cursor:
            assert load_client_pricing_charge_days(cursor, select_order(cursor, case_no, lock=False), lock=False)
        batch = query_current_case_financial_days_batch(connection, (case_no,))
        result = batch[case_no]
        assert result is not None
        if reason is None:
            assert result.missing == () and tuple(day.service_date for day in result.charge_days) == dates[:2]
        else:
            assert result.charge_days == () and result.missing == (reason,)
        assert _current_financial_snapshot(connection) == before
        connection.rollback()
    finally:
        connection.close()


def test_historical_accounting_staff_expected_totals_batch_matches_owner_readonly_mysql(database: str) -> None:
    from infrastructure.mysql.case_staff_accounting_repository import (
        query_case_staff_accounting,
        query_case_staff_expected_totals_batch,
    )

    prefix = '466staff-' + uuid4().hex[:8]
    cases = {name: prefix + '-' + name for name in (
        'handover', 'settlement', 'effective', 'zero', 'empty', 'excluded', 'large', 'replaced', 'cancelled',
    )}
    people = {
        name: seed_historical_accounting_case(case_no, '一般市民', 80, None, with_staff=True)
        for name, case_no in cases.items()
    }
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            def obligation(
                name: str, suffix: str, amount: int, *, direction: str = 'payable_to_staff',
                status: str = 'open', source: str | None = None, owner: tuple[int, int] | None = None,
            ) -> str:
                staff_id, assignment_id = owner if owner is not None else people[name]
                case_no = cases[name]
                identity = (f'staff-handover:{case_no}:{suffix}' if source is not None
                            else f'{case_no}:{suffix}')
                cursor.execute(
                    'INSERT INTO staff_obligation_events(obligation_identity,assignment_id,case_no,staff_id,'
                    'obligation_kind,direction,source_obligation_identity,event_type,before_amount_ntd,after_amount_ntd,'
                    'payroll_fingerprint,expected_payroll_version,resulting_payroll_version,idempotency_key,actor,reason) '
                    "VALUES(%s,%s,%s,%s,'service_pay',%s,%s,'established',%s,%s,%s,0,1,%s,'synthetic','batch expected owner parity')",
                    (identity, assignment_id, case_no, staff_id, direction, source,
                     1 if amount == 0 else 0, amount, 'd' * 64, identity + ':event'),
                )
                cursor.execute(
                    'INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,'
                    'obligation_kind,direction,source_obligation_identity,amount_due_ntd,status,current_event_id,payroll_version) '
                    "VALUES(%s,%s,%s,%s,'service_pay',%s,%s,%s,%s,%s,1)",
                    (identity, assignment_id, case_no, staff_id, direction, source, amount, status, cursor.lastrowid),
                )
                return identity

            root = obligation('handover', 'original', 1000)
            obligation('handover', 'increase', 300, source=root)
            obligation('handover', 'decrease', 200, source=root, direction='receivable_from_staff')
            obligation('handover', 'cancelled-delta', 0, source=root, status='cancelled')
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic Second Batch Staff')")
            second_staff = int(cursor.lastrowid)
            cursor.execute(
                'INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,status) '
                "VALUES(%s,%s,2,'completed')", (cases['handover'], second_staff),
            )
            second_owner = (second_staff, int(cursor.lastrowid))
            obligation('handover', 'second', 70, owner=second_owner)
            for name, effective, settlement in (('settlement', 700, 450), ('effective', 800, None)):
                identity = obligation(name, 'original', 1000)
                obligation(name, 'ignored-increase', 300, source=identity)
                cursor.execute(
                    'INSERT INTO payroll_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,'
                    "effective_ntd,settlement_base_ntd) VALUES(%s,%s,'automatic',1000,%s,%s)",
                    (identity, cases[name], effective, settlement),
                )
            obligation('zero', 'formal', 0, status='settled')
            obligation('excluded', 'cancelled', 0, status='cancelled')
            obligation('excluded', 'receivable', 555, direction='receivable_from_staff')
            obligation('large', 'formal', 2**53 + 17)
            for name in ('replaced', 'cancelled'):
                obligation(name, 'formal', 321)
                cursor.execute('UPDATE case_staff_assignments SET status=%s WHERE id=%s', (name, people[name][1]))
        connection.commit()

        requested = (*cases.values(), cases['handover'].upper(), prefix + '-absent')
        placeholders = ','.join(['%s'] * len(cases))

        def snapshot() -> dict[str, object]:
            with connection.cursor() as cursor:
                result: dict[str, object] = {}
                for table, ordering in (
                    ('staff_obligations', 'obligation_identity'), ('staff_obligation_events', 'id'),
                    ('payroll_amount_controls', 'obligation_identity'), ('case_staff_assignments', 'id'),
                ):
                    cursor.execute(f'SELECT * FROM {table} WHERE case_no IN ({placeholders}) ORDER BY {ordering}',
                                   tuple(cases.values()))
                    result[table] = cursor.fetchall()
                return result

        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
        before = snapshot()
        recording = _HistoricalTotalReadConnection(connection)
        batch = query_case_staff_expected_totals_batch(recording, (*requested, ' ' + cases['handover'] + ' '))
        assert len(recording.statements) == 1
        expected = {
            cases['handover']: 1170, cases['settlement']: 450, cases['effective']: 800,
            cases['zero']: 0, cases['empty']: None, cases['excluded']: None,
            cases['large']: 2**53 + 17, cases['replaced']: 321, cases['cancelled']: 321,
            cases['handover'].upper(): 1170, prefix + '-absent': None,
        }
        assert batch == expected
        for case_no in requested:
            items, _transactions = query_case_staff_accounting(connection, case_no)
            payable = [item for item in items if item.direction == 'payable' and item.summary_included]
            assert batch[case_no] == (sum(item.expected_ntd for item in payable) if payable else None)
        assert query_case_staff_expected_totals_batch(recording, tuple(reversed(requested))) == expected
        hundred = (*requested, *(f'{prefix}-missing-{number}' for number in range(100 - len(requested))))
        call_count = len(recording.statements)
        hundred_result = query_case_staff_expected_totals_batch(recording, hundred)
        assert len(recording.statements) == call_count + 1
        assert hundred_result == {**expected, **{case_no: None for case_no in hundred[len(requested):]}}
        statement, params = recording.statements[-1]
        with connection.cursor() as cursor:
            cursor.execute('EXPLAIN ' + statement, params)
            plan = cursor.fetchall()
        accesses = {row['table']: row for row in plan if row['table'] in {'assignment', 'o'}}
        assert set(accesses) == {'assignment', 'o'}, plan
        for alias, key in (('assignment', 'idx_case_assignment_case_no'), ('o', 'fk_staff_obligation_owner')):
            assert accesses[alias]['key'] == key, plan
            assert accesses[alias]['type'] in {'ref', 'eq_ref'}, plan
        assert query_case_staff_expected_totals_batch(recording, ()) == {}
        assert len(recording.statements) == call_count + 1
        assert snapshot() == before
        connection.rollback()
    finally:
        connection.close()


def test_historical_accounting_current_collection_terms_batch_matches_single_mysql(database: str) -> None:
    from domains.client_finance.reconciliation import PaymentStage
    from infrastructure.mysql.accounting_workspace_repository import (
        build_accounting_workspace, query_case_list_accounting_batch,
    )
    from infrastructure.mysql.client_payments_query_repository import (
        query_case_payment_terms,
        query_current_collection_terms_batch,
    )

    prefix = 'terms-batch-' + uuid4().hex[:10]
    known, completed, no_terms, legacy, absent = (prefix + '-' + key for key in (
        'known', 'completed', 'no-terms', 'legacy', 'absent',
    ))
    for case_no in (known, completed, no_terms, legacy):
        seed_case(case_no, '一般市民')
    connection = mysql_adapter.get_connection()
    try:
        with connection.cursor() as cursor:
            for case_no in (known, completed, legacy):
                cursor.execute('INSERT INTO client_finance_accounts(case_no) VALUES(%s)', (case_no,))
                _seed_historical_total_original_rate(cursor, case_no)
            cursor.execute("UPDATE orders SET status='訂單完成' WHERE case_no=%s", (completed,))
            cursor.execute('UPDATE orders SET pricing_policy_id=NULL,pricing_override_event_id=NULL WHERE case_no=%s',
                           (legacy,))
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
        read = _HistoricalTotalReadConnection(connection)
        cases = (known, completed, no_terms, legacy, absent)
        batch = query_current_collection_terms_batch(read, cases)
        assert batch == {case_no: query_case_payment_terms(connection, case_no) for case_no in cases[:-1]} | {absent: None}
        assert batch[known] is not None and batch[known].funding is not None
        assert PaymentStage.DEPOSIT in batch[known].zero_stages
        assert batch[legacy] is not None and batch[legacy].funding is None
        assert PaymentStage.DEPOSIT in batch[legacy].zero_stages
        for case_no in (completed, no_terms):
            assert batch[case_no] is not None and not batch[case_no].zero_stages
            assert batch[case_no].funding is None
        assert all(sql.lstrip().upper().startswith('SELECT') for sql, _ in read.statements)
        assert query_current_collection_terms_batch(read, ()) == {}
        from infrastructure.mysql.client_payments_query_repository import query_case_accounting, query_case_client_accounting_batch

        assert query_case_client_accounting_batch(read, cases[:4]) == {
            case_no: query_case_accounting(connection, case_no) for case_no in cases[:4]
        }
        projected = query_case_list_accounting_batch(read, {known: '洽談中', completed: '訂單完成'})
        for case_no, result in projected.items():
            assert result is not None
            original = build_accounting_workspace(connection).query(case_no)
            assert result.ongoing_completed is original.ongoing_completed
            assert result.collection_progress == original.collection_progress
            assert result.case_total_ntd == original.scheme_case_total_ntd
        connection.rollback()
    finally:
        connection.close()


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
                "UPDATE orders SET status='服務中',start_date='2040-01-01',actual_start_date='2040-01-01',"
                "pricing_policy_id=NULL,pricing_override_event_id=%s,pricing_revision=1 WHERE case_no=%s",
                (cursor.lastrowid, case_no),
            )
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic Effective Schedule Staff')")
            scheduled_staff = int(cursor.lastrowid)
            _seed_current_financial_generation(cursor, case_no, 1, (scheduled_staff,), tuple(
                (0, date(2040, 1, 1) + timedelta(days=day), None, True) for day in range(20)
            ))
            cursor.execute("INSERT INTO staff(name) VALUES('Synthetic Formal Payee')")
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
        assert page['items'][0]['order']['staff_display_label'] == payee['party']
