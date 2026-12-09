"""Missing historical scenarios: no daily schedule, real original cash, explicit corrections."""
from dataclasses import replace
from datetime import date, time
from decimal import Decimal
from pathlib import Path
import os
import runpy

import pytest
from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
from infrastructure.mysql.historical_service_accounting_repository import MySqlHistoricalServiceAccountingRepository
from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
from infrastructure.mysql.pricing_configuration_repository import MySqlPricingConfigurationRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.clock import SystemBusinessClock
from shared_kernel.identities import ActorContext,CorrelationId,IdempotencyKey,ExpectedVersion
from shared_kernel.money import MoneyNTD
from subsystems.client_finance.pricing_configuration import PricingConfigurationApplication
from subsystems.orders.terms_workflow import OrderTermsWorkflow
from subsystems.orders.historical_service_accounting_workflow import HistoricalServiceAccountingWorkflow,ConfirmHistoricalServiceDaysIntent,ApplyHistoricalServiceAccounting
from domains.orders.historical_service_accounting import HistoricalActualServiceDaysInput
from domains.orders.terms import ServiceTimeTerms
from subsystems.finance_import.accounting_workspace import AccountingConflict, ArrangementNotReady
from subsystems.finance_import.query import FinanceImportQueryService
from infrastructure.mysql.client_receipt_reconciliation_repository import MySqlClientReceiptReconciliationRepository
from api.dependencies.client_receipt_reconciliation import ClientReceiptReconciliationApplication
from subsystems.client_finance.reconciliation_workflow import ClientReconciliationWorkflow, ClientReconciliationApplyRequest, ReconciliationSelection
from infrastructure.mysql.client_difference_repository import MySqlClientDifferenceRepository
from subsystems.client_finance.difference_resolution import ClientDifferenceApplication, ClientDifferenceCommand
from infrastructure.mysql.payroll_amount_correction_repository import MySqlPayrollAmountRepository
from subsystems.payroll.amount_correction import PayrollAmountApplication, PayrollAmountCommand
from domains.client_finance.pricing_policy import HourlyRates

_scenario=runpy.run_path(str(Path(__file__).with_name('historical_accounting_scenarios.py')))
pytestmark=pytest.mark.skipif(os.getenv('ACCOUNTING_SYNC_MYSQL')!='1',reason='opt-in localhost historical scenarios')


@pytest.fixture(scope='module')
def scenarios():
    with _scenario['scenario_database']() as connection:
        cases={
            'contract_terms':_scenario['create_historical_scenario'](connection,'115990019'),
            'shortened':_scenario['create_historical_scenario'](connection,'115990001'),
            'closed_fee':_scenario['create_historical_scenario'](connection,'115990002',paid=72000,waiting=1000),
            'subsidy_hours':_scenario['create_historical_scenario'](connection,'115990003',waiting=64000,excess_rate=400,subsidy_return=True),
            'subsidy_rates':_scenario['create_historical_scenario'](connection,'115990004',waiting=72000,subsidy_return=True),
            'plan_direct':_scenario['create_historical_scenario'](connection,'115990007',waiting=48000),
            'legacy_identity':_scenario['create_historical_scenario'](connection,'115990008',legacy_identity=True),
            **{f'plan_{scheme}':_scenario['create_historical_scenario'](connection,f'11599000{index}',waiting=48000)
               for index,scheme in enumerate(('advance','split'),5)},
        }
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE government_subsidy_amount_controls SET computed_ntd=%s,effective_ntd=%s WHERE case_no=%s",
                (12000, 12000, cases['plan_direct'].case_no),
            )
            assert cursor.rowcount == 1
        connection.commit()
        yield connection,cases


def bank_candidate(connection, case):
    connection.commit()
    page=FinanceImportQueryService(connection).bank_transactions(bank=None,direction=None,status='all',start=None,end=None,search='',limit=50,before_row_id=None,row_id=case.bank_row_id)
    assert len(page['items'])==1
    return page['items'][0]


def reconcile_original_source(connection, case):
    row=bank_candidate(connection,case)
    assert row['status']=='pending'
    target=row['reconciliation_target']
    assert target is not None and target['case_no']==case.case_no
    repository=MySqlClientReceiptReconciliationRepository(connection)
    application=ClientReceiptReconciliationApplication(repository,ClientReconciliationWorkflow(repository,lambda:MySqlUnitOfWork(connection)))
    selection=ReconciliationSelection(case.case_no,None,(str(case.bank_row_id),),tuple(target['obligation_identities']))
    preview=application.preview(selection)
    assert preview.candidate.status.value=='exact'
    request=ClientReconciliationApplyRequest(selection,ExpectedVersion(preview.account_version),preview.fingerprint,
        IdempotencyKey(case.case_no+'-original-bank-reconcile'),ActorContext('synthetic'),'核銷原歷史流水',CorrelationId(case.case_no+'-original-bank-reconcile'))
    receipt=application.apply(request)
    assert application.apply(request)==receipt
    assert bank_candidate(connection,case)['status']=='posted'


def assert_original_cash_preserved(connection, case, before):
    after=_scenario['cash_snapshot'](connection,case)
    for name,rows in before.items():
        assert all(row in after[name] for row in rows),name


def assert_payroll_expected(connection, case, amount):
    from infrastructure.mysql.case_staff_accounting_repository import query_case_staff_accounting
    items,_=query_case_staff_accounting(connection,case.case_no)
    assert sum(item.expected_ntd for item in items if item.direction=='payable' and item.summary_included)==amount


def original_installments(connection, case):
    with connection.cursor() as cursor:
        cursor.execute("SELECT obligation_identity,obligation_type,due_date FROM client_obligations WHERE case_no=%s AND obligation_type IN ('deposit','first','second') AND status<>'cancelled' ORDER BY obligation_identity",(case.case_no,))
        return cursor.fetchall()


def assert_historical_service_preserved(connection, case, status='歷史訂單－服務完成'):
    with connection.cursor() as cursor:
        cursor.execute('SELECT COUNT(*) n FROM staff_schedule WHERE case_no=%s',(case.case_no,))
        assert cursor.fetchone()['n']==0
        cursor.execute('SELECT status,actual_start_date,actual_end_date FROM orders WHERE case_no=%s',(case.case_no,))
        assert cursor.fetchone()=={'status':status,'actual_start_date':date(2025,1,2),'actual_end_date':date(2025,1,31)}


def test_fixtures_include_historical_bindings_original_cash_and_zero_daily_schedule(scenarios):
    connection,cases=scenarios
    for case in cases.values():
        from api.routes.finance_statement_workspace import _case_view
        assert _case_view(build_accounting_workspace(connection).query(case.case_no)).case_no==case.case_no
        facts=MySqlHistoricalServiceAccountingRepository(connection).load(case.case_no,for_update=False)
        assert facts.adoption_receipt_id>0 and facts.assignments
        assert facts.lifecycle_status.value=='歷史訂單－服務完成'
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) n FROM staff_schedule WHERE case_no=%s',(case.case_no,))
            assert cursor.fetchone()['n']==0
        cash=_scenario['cash_snapshot'](connection,case)
        assert cash['client_cash'] and cash['staff_cash']
        assert sum(row['amount_ntd'] for row in cash['client_cash'])==case.original_client_paid
        assert sum(row['amount_ntd'] for row in cash['staff_cash'])==case.original_staff_paid


def test_adoption_preserves_preexisting_obligation_with_a_legacy_identity(scenarios):
    connection,cases=scenarios;case=cases['legacy_identity']
    # An older root need not use today's generated identity. Adoption must not
    # turn the same evidenced assignment into a second service liability.
    with connection.cursor() as cursor:
        cursor.execute("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s AND status<>'cancelled'",(case.case_no,))
        assert [row['obligation_identity'] for row in cursor.fetchall()]==[case.staff_obligation]


def test_historical_shortened_service_saves_comparison_without_overwriting_original_cash(scenarios):
    connection,cases=scenarios;case=cases['shortened']
    before=_scenario['cash_snapshot'](connection,case)
    installments=original_installments(connection,case)
    workflow=HistoricalServiceAccountingWorkflow(MySqlHistoricalServiceAccountingRepository(connection),lambda:MySqlUnitOfWork(connection))
    intent=ConfirmHistoricalServiceDaysIntent(case.case_no,(HistoricalActualServiceDaysInput(f'assignment:{case.assignment_id}',case.staff_id,20),))
    preview=workflow.preview(intent)
    request=ApplyHistoricalServiceAccounting(intent,preview.facts.lifecycle_version,preview.facts.historical_day_revision,
        preview.facts.client_finance_version,preview.facts.payroll_version,preview.fingerprint,
        IdempotencyKey('synthetic-historical-shortened'),ActorContext('synthetic'),'提早結束：確認實際二十天',CorrelationId('synthetic-historical-shortened'))
    receipt=workflow.apply(request)
    assert receipt.total_actual_service_days==20
    assert receipt.client_obligation_amount_ntd==48000
    assert receipt.staff_obligation_amount_ntd==48000
    assert receipt.resulting_client_finance_version==preview.facts.client_finance_version+1
    assert receipt.resulting_payroll_version==preview.facts.payroll_version+1
    assert _scenario['cash_snapshot'](connection,case)==before
    replay=workflow.apply(request)
    assert replay.replayed is True
    assert replay.total_actual_service_days==20
    with connection.cursor() as cursor:
        cursor.execute("SELECT amount_due_ntd,status FROM client_obligations WHERE obligation_identity=%s",(case.client_obligation,))
        assert cursor.fetchone()=={'amount_due_ntd':24000,'status':'open'}
    assert_payroll_expected(connection,case,48000)
    assert_original_cash_preserved(connection,case,before)
    reconcile_original_source(connection,case)
    assert_original_cash_preserved(connection,case,before)
    assert original_installments(connection,case)==installments


def test_historical_closed_fee_formal_preview_does_not_require_daily_schedule(scenarios):
    connection,cases=scenarios;case=cases['closed_fee']
    before=_scenario['cash_snapshot'](connection,case)
    installments=original_installments(connection,case)
    repository=MySqlOrderTermsRepository(connection)
    terms=repository.load_for_query(case.case_no).registry.order.terms
    workflow=OrderTermsWorkflow(repository,lambda:MySqlUnitOfWork(connection),SystemBusinessClock())
    preview=workflow.preview(case.case_no,replace(terms,floor_fee=MoneyNTD(1000)),floor_fee_correction=True)
    assert preview.requires_formal_apply
    assert not preview.scheduling_replacement_required
    assert _scenario['cash_snapshot'](connection,case)==before
    from subsystems.orders.terms_workflow import OrderTermsApplyRequest
    request=OrderTermsApplyRequest(case.case_no,preview.after,ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version),ExpectedVersion(preview.client_finance_version),None,
        preview.fingerprint,IdempotencyKey(case.case_no+'-floor'),ActorContext('synthetic'),'結案漏填樓層費',CorrelationId(case.case_no+'-floor'),floor_fee_correction=True)
    # A new historical-volume revision invalidates the original Preview even
    # when the day count and downstream account versions happen to be equal.
    history=HistoricalServiceAccountingWorkflow(MySqlHistoricalServiceAccountingRepository(connection),lambda:MySqlUnitOfWork(connection))
    intent=ConfirmHistoricalServiceDaysIntent(case.case_no,(HistoricalActualServiceDaysInput(f'assignment:{case.assignment_id}',case.staff_id,30),))
    volume=history.preview(intent)
    history.apply(ApplyHistoricalServiceAccounting(intent,volume.facts.lifecycle_version,volume.facts.historical_day_revision,
        volume.facts.client_finance_version,volume.facts.payroll_version,volume.fingerprint,
        IdempotencyKey(case.case_no+'-confirm-days'),ActorContext('synthetic'),'確認原服務天數',CorrelationId(case.case_no+'-confirm-days')))
    from subsystems.orders.terms_workflow import TermsWorkflowError
    with pytest.raises(TermsWorkflowError) as stale:
        workflow.apply(request)
    assert stale.value.error.code=='stale_preview'
    preview=workflow.preview(case.case_no,preview.after,floor_fee_correction=True)
    request=replace(request,preview_fingerprint=preview.fingerprint)
    class FailingRepository(MySqlOrderTermsRepository):
        def persist_historical_correction(self,plan,command):
            super().persist_historical_correction(plan,command)
            raise RuntimeError('synthetic historical correction rollback')
    failure=OrderTermsWorkflow(FailingRepository(connection),lambda:MySqlUnitOfWork(connection),SystemBusinessClock())
    with pytest.raises(RuntimeError,match='synthetic historical correction rollback'):
        failure.apply(request)
    assert repository.load_for_query(case.case_no).registry.order.terms==terms
    assert _scenario['cash_snapshot'](connection,case)==before
    receipt=workflow.apply(request)
    assert workflow.apply(request)==receipt
    assert _scenario['cash_snapshot'](connection,case)==before
    assert_payroll_expected(connection,case,72000)
    reconcile_original_source(connection,case)
    assert_original_cash_preserved(connection,case,before)
    assert_historical_service_preserved(connection,case)
    assert [row for row in original_installments(connection,case)
            if row['obligation_type'] != 'deposit'] == installments
    with pytest.raises(TermsWorkflowError):
        workflow.apply(replace(request,proposed_terms=replace(terms,floor_fee=MoneyNTD(1500))))
    next_terms=replace(terms,floor_fee=MoneyNTD(1500))
    next_preview=workflow.preview(case.case_no,next_terms,floor_fee_correction=True)
    next_request=replace(request,proposed_terms=next_terms,expected_order_version=ExpectedVersion(next_preview.order_version),
        expected_client_finance_version=ExpectedVersion(next_preview.client_finance_version),
        preview_fingerprint=next_preview.fingerprint,idempotency_key=IdempotencyKey(case.case_no+'-floor-next'))
    workflow.apply(next_request)
    assert bank_candidate(connection,case)['status']=='posted'
    assert_payroll_expected(connection,case,72000)
    assert_original_cash_preserved(connection,case,before)


def test_historical_contract_terms_save_updates_service_amounts_and_deposit(scenarios):
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting
    from subsystems.orders.terms_workflow import OrderTermsApplyRequest

    connection, cases = scenarios
    case = cases['contract_terms']
    original_cash = _scenario['cash_snapshot'](connection, case)
    repository = MySqlOrderTermsRepository(connection)
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection), SystemBusinessClock())
    original = repository.load_for_query(case.case_no).registry.order.terms
    proposed = replace(
        original, planned_start_date=date(2025, 1, 3), service_days=25,
        service_hours_per_day=7.5, requires_cooking=True, floor_fee=MoneyNTD(1200),
        service_time=ServiceTimeTerms(time(20), time(4), 1),
    )

    preview = workflow.preview(case.case_no, proposed)
    assert preview.requires_formal_apply
    assert not preview.scheduling_replacement_required
    assert repository.load_for_query(case.case_no).registry.order.terms == original
    request = OrderTermsApplyRequest(
        case.case_no, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint,
        IdempotencyKey(case.case_no + '-terms'), ActorContext('synthetic'), '',
        CorrelationId(case.case_no + '-terms'),
    )
    receipt = workflow.apply(request)

    assert workflow.apply(request) == receipt
    assert repository.load_for_query(case.case_no).registry.order.terms == proposed
    assert_historical_service_preserved(connection, case)
    assert _scenario['cash_snapshot'](connection, case) == original_cash
    assert_payroll_expected(connection, case, 56250)
    items, _ = query_case_accounting(connection, case.case_no)
    (first,) = (item for item in items if item.payment_stage == "first")
    assert first.identity == case.client_obligation
    assert (first.expected_ntd, first.actual_ntd, first.remaining_ntd) == (56250, 24000, 32250)
    (deposit,) = (item for item in items if item.payment_stage == "deposit")
    assert (deposit.expected_ntd, deposit.actual_ntd, deposit.remaining_ntd) == (1200, 0, 1200)



@pytest.mark.parametrize(("dedicated", "change_volume", "case_no", "expected"), [
    (True, False, "115990525", 73500),
    (False, False, "115990526", 73500),
    (False, True, "115990527", 61500),
])
def test_historical_floor_fee_updates_untouched_payroll(scenarios, dedicated, change_volume, case_no, expected):
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting
    from subsystems.orders.terms_workflow import OrderTermsApplyRequest

    connection, _ = scenarios
    case = _scenario["create_historical_scenario"](connection, case_no, paid=0)
    if dedicated:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
                "VALUES(%s,'client',72000,'2025-02-15')", (case.staff_obligation,),
            )
        connection.commit()
    before = _scenario["cash_snapshot"](connection, case)
    repository = MySqlOrderTermsRepository(connection)
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection), SystemBusinessClock())
    original = repository.load_for_query(case_no).registry.order.terms
    proposed = replace(original, floor_fee=MoneyNTD(1500),
        service_days=25 if change_volume else original.service_days)
    assert_payroll_expected(connection, case, 72000)

    preview = workflow.preview(case_no, proposed, floor_fee_correction=dedicated)
    assert preview.payroll_version is not None
    assert preview.client_finance_version is not None
    assert _scenario["cash_snapshot"](connection, case) == before
    assert_payroll_expected(connection, case, 72000)
    key = case_no + "-floor-and-payroll"
    request = OrderTermsApplyRequest(case_no, proposed, ExpectedVersion(preview.order_version),
        ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
        ExpectedVersion(preview.payroll_version), preview.fingerprint, IdempotencyKey(key),
        ActorContext("synthetic"), "補正原樓層費", CorrelationId(key), floor_fee_correction=dedicated)
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert_payroll_expected(connection, case, expected)
    if dedicated:
        from infrastructure.mysql.staff_payout_repository import query_staff_funding_portions

        with connection.cursor() as cursor:
            (portion,) = query_staff_funding_portions(cursor, case.staff_obligation, settled_total=0, amount_total=expected)
        assert portion.remaining_ntd == expected
        assert portion.due_date == date(2025, 2, 15)
    items, _ = query_case_accounting(connection, case_no)
    assert sum(item.expected_ntd for item in items if item.payment_stage == "deposit") == 1500
    assert _scenario["cash_snapshot"](connection, case) == before
    assert_historical_service_preserved(connection, case)


@pytest.mark.parametrize(('identity', 'new_case', 'original_case'), [
    ('一般市民', '115990010', '115990011'),
    ('補助市民', '115990012', '115990013'),
    ('原住民', '115990014', '115990015'),
    ('非市民', 'A115016', 'A115017'),
])
@pytest.mark.parametrize('has_original_deposit', [False, True])
def test_historical_floor_fee_is_read_back_as_deposit(
    scenarios, has_original_deposit, identity, new_case, original_case, monkeypatch,
):
    from infrastructure.mysql.client_registry_query_repository import _finance_values
    from infrastructure.mysql import pricing_configuration_repository
    from subsystems.orders.terms_workflow import OrderTermsApplyRequest

    connection, _ = scenarios
    bank_amount = 1000 if has_original_deposit else 1500
    case = _scenario['create_historical_scenario'](
        connection, original_case if has_original_deposit else new_case,
        paid=48000 if has_original_deposit else 0, waiting=bank_amount,
        client_stage='deposit' if has_original_deposit else 'first',
    )
    if has_original_deposit:
        history = HistoricalServiceAccountingWorkflow(
            MySqlHistoricalServiceAccountingRepository(connection), lambda: MySqlUnitOfWork(connection),
        )
        intent = ConfirmHistoricalServiceDaysIntent(case.case_no, (
            HistoricalActualServiceDaysInput(f'assignment:{case.assignment_id}', case.staff_id, 20),
        ))
        volume = history.preview(intent)
        history.apply(ApplyHistoricalServiceAccounting(
            intent, volume.facts.lifecycle_version, volume.facts.historical_day_revision,
            volume.facts.client_finance_version, volume.facts.payroll_version, volume.fingerprint,
            IdempotencyKey(case.case_no+'-recorded-days'), ActorContext('synthetic'), '確認歷史服務天數',
            CorrelationId(case.case_no+'-recorded-days'),
        ))
    lifecycle = '歷史訂單－帳務完成' if has_original_deposit else '歷史訂單－服務完成'
    with connection.cursor() as cursor:
        cursor.execute("UPDATE clients SET identity_status=%s WHERE case_no=%s", (identity, case.case_no))
        cursor.execute("UPDATE orders SET status=%s WHERE case_no=%s", (lifecycle, case.case_no))
        if not has_original_deposit:
            cursor.execute("UPDATE client_obligations SET status='cancelled',amount_due_ntd=0 WHERE obligation_identity=%s",
                           (case.client_obligation,))
            cursor.execute("UPDATE staff_obligations SET status='cancelled',amount_due_ntd=0 WHERE obligation_identity=%s",
                           (case.staff_obligation,))
    connection.commit()
    original_cash = _scenario['cash_snapshot'](connection, case)
    def snapshots():
        with connection.cursor() as cursor:
            cursor.execute('SELECT * FROM historical_service_day_projections WHERE case_no=%s', (case.case_no,))
            service_volume = cursor.fetchone()
            cursor.execute('SELECT * FROM staff_obligations WHERE case_no=%s ORDER BY obligation_identity', (case.case_no,))
            return service_volume, cursor.fetchall()

    service_and_payables = snapshots()
    if not has_original_deposit:
        assert all(row['status'] == 'cancelled' for row in service_and_payables[1])

    def reject_combined_repricing(*args, **kwargs):
        pytest.fail('Customer deposit correction must not load Payroll or reconstruct historical hours')

    monkeypatch.setattr(pricing_configuration_repository, 'load_historical_pricing_facts', reject_combined_repricing)
    repository = MySqlOrderTermsRepository(connection)
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection), SystemBusinessClock())
    terms = repository.load_for_query(case.case_no).registry.order.terms

    for fee in (1200, 1500):
        expected_delta = fee * 20 // 30 if has_original_deposit else fee
        preview = workflow.preview(case.case_no, replace(terms, floor_fee=MoneyNTD(fee)), floor_fee_correction=True)
        assert preview.payroll_version is None
        request = OrderTermsApplyRequest(
            case.case_no, preview.after, ExpectedVersion(preview.order_version),
            ExpectedVersion(preview.scheduling_version), ExpectedVersion(preview.client_finance_version),
            None, preview.fingerprint,
            IdempotencyKey(f'{case.case_no}-fee-{fee}'), ActorContext('synthetic'),
            '補登樓層費', CorrelationId(f'{case.case_no}-fee-{fee}'), floor_fee_correction=True,
        )
        receipt = workflow.apply(request)
        assert receipt.payroll_version is None
        assert workflow.apply(request) == receipt
        assert _scenario['cash_snapshot'](connection, case) == original_cash
        assert snapshots() == service_and_payables
        status, code, values = _finance_values(connection, case.case_no)
        assert (status, code) == ('ready', None)
        assert values['deposit_amount_ntd'] == case.original_client_paid + expected_delta
        assert values['customer_balance_ntd'] == expected_delta
        with connection.cursor() as cursor:
            cursor.execute("SELECT obligation_identity,status,amount_due_ntd FROM client_obligations "
                           "WHERE case_no=%s AND obligation_type='deposit' AND status<>'cancelled'", (case.case_no,))
            (deposit,) = cursor.fetchall()
            if has_original_deposit:
                assert (deposit['obligation_identity'], deposit['status']) == (case.client_obligation, 'settled')
                cursor.execute("SELECT SUM(amount_due_ntd) AS amount FROM client_obligations "
                               "WHERE source_obligation_identity=%s AND status='open'", (case.client_obligation,))
                assert cursor.fetchone()['amount'] == expected_delta
            else:
                assert (deposit['status'], deposit['amount_due_ntd']) == ('open', expected_delta)

    reconcile_original_source(connection, case)
    status, code, values = _finance_values(connection, case.case_no)
    assert (status, code) == ('ready', None)
    assert values['deposit_amount_ntd'] == values['received_total_ntd'] == case.original_client_paid + bank_amount
    assert values['customer_balance_ntd'] == 0
    assert snapshots() == service_and_payables
    assert_historical_service_preserved(connection, case, lifecycle)


def test_historical_subsidy_hours_formal_apply_preserves_original_cash(scenarios,monkeypatch):
    connection,cases=scenarios;case=cases['subsidy_hours']
    before=_scenario['cash_snapshot'](connection,case)
    installments=original_installments(connection,case)
    application=PricingConfigurationApplication(MySqlPricingConfigurationRepository(connection),lambda:MySqlUnitOfWork(connection))
    current,_=application.query_case(case.case_no)
    terms=replace(current.terms,subsidy_hours=Decimal(80))
    preview=application.preview_case(case.case_no,terms,current.revision)
    import infrastructure.mysql.pricing_configuration_repository as persistence
    real_persist=persistence.persist_historical_repricing
    def fail_after_amounts(*args,**kwargs):
        real_persist(*args,**kwargs)
        raise RuntimeError('synthetic historical pricing rollback')
    with monkeypatch.context() as patch:
        patch.setattr(persistence,'persist_historical_repricing',fail_after_amounts)
        with pytest.raises(RuntimeError,match='synthetic historical pricing rollback'):
            application.apply_case(case.case_no,terms,current.revision,preview.fingerprint,'synthetic','測試歷史補助上限更正','synthetic-history-cap')
    assert application.query_case(case.case_no)[0].revision==current.revision
    assert_payroll_expected(connection,case,92000)
    assert _scenario['cash_snapshot'](connection,case)==before
    version=application.apply_case(case.case_no,terms,current.revision,preview.fingerprint,'synthetic','測試歷史補助上限更正','synthetic-history-cap')
    assert application.apply_case(case.case_no,terms,current.revision,preview.fingerprint,'synthetic','測試歷史補助上限更正','synthetic-history-cap')==version
    assert application.query_case(case.case_no)[0].revision==version
    assert _scenario['cash_snapshot'](connection,case)==before
    # Different covered/excess rates make the hours change observable in money.
    assert_payroll_expected(connection,case,88000)
    reconcile_original_source(connection,case)
    assert_original_cash_preserved(connection,case,before)
    assert original_installments(connection,case)==installments
    assert_historical_service_preserved(connection,case)
    with connection.cursor() as cursor:
        cursor.execute("SELECT amount_due_ntd FROM client_obligations WHERE case_no=%s AND obligation_type='subsidy_return'",(case.case_no,))
        assert cursor.fetchone()['amount_due_ntd']==24000


def test_historical_subsidy_rates_reconcile_original_source(scenarios):
    connection,cases=scenarios;case=cases['subsidy_rates']
    before=_scenario['cash_snapshot'](connection,case)
    installments=original_installments(connection,case)
    application=PricingConfigurationApplication(MySqlPricingConfigurationRepository(connection),lambda:MySqlUnitOfWork(connection))
    current,_=application.query_case(case.case_no)
    terms=replace(current.terms,client=HourlyRates(400,400),payroll=HourlyRates(400,400))
    preview = application.preview_case(case.case_no, terms, current.revision)
    assert _scenario['cash_snapshot'](connection, case) == before
    application.apply_case(case.case_no,terms,current.revision,preview.fingerprint,'synthetic','歷史費率更正',case.case_no+'-rate')
    assert _scenario['cash_snapshot'](connection,case)==before
    assert_payroll_expected(connection,case,96000)
    reconcile_original_source(connection,case)
    assert_original_cash_preserved(connection,case,before)
    assert original_installments(connection,case)==installments
    assert_historical_service_preserved(connection,case)
    with connection.cursor() as cursor:
        cursor.execute("SELECT amount_due_ntd FROM client_obligations WHERE case_no=%s AND obligation_type='subsidy_return'",(case.case_no,))
        assert cursor.fetchone()['amount_due_ntd']==16000


@pytest.mark.parametrize('scheme',('advance','split'))
def test_historical_manual_plan_versions_preserve_money_and_original_bank_candidate(scenarios,scheme):
    connection,cases=scenarios;case=cases[f'plan_{scheme}']
    before=_scenario['cash_snapshot'](connection,case)
    workspace=build_accounting_workspace(connection)
    for version,plan in enumerate(('advance','split',scheme)):
        preview=workspace.preview_subsidy_plan(case.case_no,plan,version)
        assert _scenario['cash_snapshot'](connection,case)==before
        result=workspace.save_subsidy_plan(
            case.case_no,plan,version,f'{case.case_no}-plan-{version}','synthetic',
            preview_fingerprint=preview.fingerprint.value,
        )
        assert result.applied_version==version+1
        assert _scenario['cash_snapshot'](connection,case)==before
    assert_payroll_expected(connection,case,72000)
    reconcile_original_source(connection,case)
    assert_original_cash_preserved(connection,case,before)


def test_historical_direct_arrangement_preserves_money_and_original_bank_candidate(scenarios):
    connection, cases = scenarios
    case = cases['plan_direct']
    workspace = build_accounting_workspace(connection)
    original_cash = _scenario['cash_snapshot'](connection, case)
    original = workspace.query(case.case_no)
    assert (original.scheme_case_total_ntd, original.customer_paid_ntd, original.subsidy_ntd) == (72000, 24000, 12000)
    assert not original.can_confirm_direct
    command = (case.case_no, 'confirm_direct', '確認政府直接退客戶', 0, case.case_no + '-direct', 'synthetic')
    with pytest.raises(ArrangementNotReady, match='direct_arrangement_not_ready'):
        workspace.confirm_arrangement(*command)

    preview = workspace.preview_subsidy_plan(case.case_no, 'direct', 0)
    assert preview.blocker is None
    assert not preview.payables
    assert preview.refund_plan is None
    plan_command = (case.case_no, 'direct', 0, case.case_no + '-plan', 'synthetic')
    with pytest.raises(AccountingConflict, match='subsidy_plan_preview_changed'):
        workspace.save_subsidy_plan(*plan_command, preview_fingerprint='0' * 64)
    assert workspace.subsidy_plan_history(case.case_no) == original.subsidy_plan
    assert workspace.arrangement_history(case.case_no).version == 0
    assert _scenario['cash_snapshot'](connection, case) == original_cash

    receipt = workspace.save_subsidy_plan(*plan_command, preview_fingerprint=preview.fingerprint.value)
    assert receipt.applied_version == 1
    assert receipt.plan.selected_scheme == 'direct'
    assert workspace.save_subsidy_plan(*plan_command, preview_fingerprint=preview.fingerprint.value) == receipt
    assert workspace.query(case.case_no).scheme == 'direct'
    assert workspace.arrangement_history(case.case_no).version == 0
    assert _scenario['cash_snapshot'](connection, case) == original_cash

    reconcile_original_source(connection, case)
    assert_original_cash_preserved(connection, case, original_cash)
    confirmed = workspace.query(case.case_no)
    assert confirmed.customer_paid_ntd == confirmed.scheme_case_total_ntd == 72000
    assert confirmed.scheme == 'direct'
    assert confirmed.subsidy_plan == receipt.plan
    assert not any(item.obligation_type == 'subsidy_return' for item in confirmed.client_items)
    assert not any(
        portion.funding_kind == 'subsidy'
        for item in confirmed.staff_items
        for portion in item.funding_portions
    )
    assert bank_candidate(connection, case)['status'] == 'posted'
    assert_payroll_expected(connection, case, 72000)


def _create_two_stage_historical_case(connection, case_no: str, *, deposit_ntd: int = 6000, first_ntd: int = 12000, paid_first: int = 0):
    case = _scenario['create_historical_scenario'](connection, case_no, paid=0, waiting=0, client_stage='first')
    with connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET service_days=30,service_hours_per_day=2,floor_fee=0 WHERE case_no=%s", (case_no,))
        cursor.execute(
            "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
            "idempotency_key,actor,reason) VALUES(%s,%s,'first','receivable_from_client','adjusted',%s,%s,"
            "'2025-02-15',%s,1,%s,'synthetic','調整第一期測試金額')",
            (case.client_obligation, case_no, case.original_expected, first_ntd, f'{case_no}-first-adj', f'{case_no}-first-adj'),
        )
        cursor.execute(
            "UPDATE client_obligations SET amount_due_ntd=%s,status='open',current_event_id=%s,projection_version=2 WHERE obligation_identity=%s",
            (first_ntd, cursor.lastrowid, case.client_obligation),
        )
        deposit_id = f'client-obligation:{case_no}:deposit'
        cursor.execute(
            "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,"
            "idempotency_key,actor,reason) VALUES(%s,%s,'deposit','receivable_from_client','established',0,%s,"
            "'2025-01-01',%s,2,%s,'synthetic','原訂金證據')",
            (deposit_id, case_no, deposit_ntd, f'{case_no}-deposit-src', f'{case_no}-deposit-src'),
        )
        cursor.execute(
            "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
            "due_date,status,current_event_id,projection_version) VALUES(%s,%s,'deposit','receivable_from_client',%s,"
            "'2025-01-01','open',%s,3)",
            (deposit_id, case_no, deposit_ntd, cursor.lastrowid),
        )
        cursor.execute("UPDATE client_finance_accounts SET aggregate_version=3 WHERE case_no=%s", (case_no,))
    connection.commit()
    if paid_first:
        from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService
        from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
        service = CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection))
        with MySqlUnitOfWork(connection) as unit:
            service.execute(
                case_no, 'sinopac', 'client_receipt', case.client_obligation, paid_first, '2025-02-15',
                '合成原第一期收款', case_no + '-first-paid', 'synthetic',
                settlement_mode='exact' if paid_first == first_ntd else 'partial',
            )
            unit.commit()
    return case, f'client-obligation:{case_no}:deposit'


def test_historical_day_count_syncs_multi_stage_obligations_and_reconciliation(scenarios):
    connection, _ = scenarios
    case_no = '115990021'
    case, deposit_id = _create_two_stage_historical_case(connection, case_no)
    workflow = HistoricalServiceAccountingWorkflow(
        MySqlHistoricalServiceAccountingRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    intent = ConfirmHistoricalServiceDaysIntent(
        case_no, (HistoricalActualServiceDaysInput(f'assignment:{case.assignment_id}', case.staff_id, 24),),
    )
    preview = workflow.preview(intent)
    assert preview.volume_repricing is not None
    assert preview.volume_repricing.client_delta == -3600
    receipt = workflow.apply(ApplyHistoricalServiceAccounting(
        intent, preview.facts.lifecycle_version, preview.facts.historical_day_revision,
        preview.facts.client_finance_version, preview.facts.payroll_version, preview.fingerprint,
        IdempotencyKey(case_no + '-24d'), ActorContext('synthetic'), '更正實際天數為24天',
        CorrelationId(case_no + '-24d'),
    ))
    assert receipt.client_obligation_amount_ntd == 14400
    assert receipt.resulting_client_finance_version == preview.facts.client_finance_version + 1
    recon = MySqlClientReceiptReconciliationRepository(connection).query(case_no)
    by_id = {row['obligation_identity']: row['amount_due_ntd'] for row in recon['obligations']}
    assert by_id[deposit_id] == 6000
    assert by_id[case.client_obligation] == 8400
    accounting = build_accounting_workspace(connection).query(case_no)
    assert accounting.scheme_case_total_ntd == 14400
    assert 'historical_client_obligations_total_mismatch' not in accounting.accounting_pending_reasons


def test_historical_day_count_freezes_settled_and_manual_obligations_and_flags_mismatch(scenarios):
    connection, _ = scenarios
    settled_case, _ = _create_two_stage_historical_case(connection, '115990022', paid_first=12000)
    original_cash = _scenario['cash_snapshot'](connection, settled_case)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT amount_due_ntd,status,current_event_id FROM client_obligations WHERE obligation_identity=%s",
            (settled_case.client_obligation,),
        )
        original_stage = cursor.fetchone()
    assert (original_stage['status'], original_stage['amount_due_ntd']) == ('settled', 0)
    workflow = HistoricalServiceAccountingWorkflow(
        MySqlHistoricalServiceAccountingRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    intent_settled = ConfirmHistoricalServiceDaysIntent(
        settled_case.case_no,
        (HistoricalActualServiceDaysInput(f'assignment:{settled_case.assignment_id}', settled_case.staff_id, 24),),
    )
    preview_settled = workflow.preview(intent_settled)
    workflow.apply(ApplyHistoricalServiceAccounting(
        intent_settled, preview_settled.facts.lifecycle_version, preview_settled.facts.historical_day_revision,
        preview_settled.facts.client_finance_version, preview_settled.facts.payroll_version, preview_settled.fingerprint,
        IdempotencyKey('115990022-24d'), ActorContext('synthetic'), '已結清後調降天數',
        CorrelationId('115990022-24d'),
    ))
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT obligation_identity,obligation_type,direction,amount_due_ntd,status,current_event_id "
            "FROM client_obligations WHERE case_no=%s ORDER BY obligation_identity",
            (settled_case.case_no,),
        )
        rows = cursor.fetchall()
    by_id = {row['obligation_identity']: row for row in rows}
    first = by_id[settled_case.client_obligation]
    assert {key: first[key] for key in original_stage} == original_stage
    settled_accounting = build_accounting_workspace(connection).query(settled_case.case_no)
    # One installment is settled, but 12,000 received is below the revised
    # whole-case total of 14,400. The installment decrease is not a cash refund.
    assert (settled_accounting.customer_paid_ntd, settled_accounting.scheme_case_total_ntd) == (12000, 14400)
    assert not any(row['obligation_type'] == 'refund' for row in rows)
    assert _scenario['cash_snapshot'](connection, settled_case) == original_cash

    manual_case, _ = _create_two_stage_historical_case(connection, '115990023')
    diff_app = ClientDifferenceApplication(MySqlClientDifferenceRepository(connection), lambda: MySqlUnitOfWork(connection))
    diff_view = diff_app.query(manual_case.case_no)
    diff_app.apply(ClientDifferenceCommand(
        manual_case.case_no, manual_case.client_obligation, 'manual_amount', 12000,
        '人工鎖定原第一期', diff_view.version, '115990023-manual', 'synthetic',
    ))
    intent_manual = ConfirmHistoricalServiceDaysIntent(
        manual_case.case_no,
        (HistoricalActualServiceDaysInput(f'assignment:{manual_case.assignment_id}', manual_case.staff_id, 24),),
    )
    preview_manual = workflow.preview(intent_manual)
    workflow.apply(ApplyHistoricalServiceAccounting(
        intent_manual, preview_manual.facts.lifecycle_version, preview_manual.facts.historical_day_revision,
        preview_manual.facts.client_finance_version, preview_manual.facts.payroll_version, preview_manual.fingerprint,
        IdempotencyKey('115990023-24d'), ActorContext('synthetic'), '手控鎖定後調整天數',
        CorrelationId('115990023-24d'),
    ))
    after_diff = diff_app.query(manual_case.case_no)
    first_diff = next(item for item in after_diff.items if item.identity == manual_case.client_obligation)
    assert (first_diff.mode, first_diff.effective_ntd, first_diff.computed_ntd) == ('manual', 12000, 8400)
    manual_accounting = build_accounting_workspace(connection).query(manual_case.case_no)
    assert manual_accounting.scheme_case_total_ntd == 14400
    assert 'historical_client_obligations_total_mismatch' in manual_accounting.accounting_pending_reasons


def test_legacy_drifted_historical_case_recovers_via_difference_panel_adopt_calculation(scenarios):
    connection, _ = scenarios
    case_no = '115990024'
    case, deposit_id = _create_two_stage_historical_case(connection, case_no)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT id FROM historical_order_adoption_receipts WHERE case_no=%s ORDER BY id DESC LIMIT 1",
            (case_no,),
        )
        adoption_id = int(cursor.fetchone()['id'])
        cursor.execute(
            "INSERT INTO historical_service_day_events(event_identity,case_no,historical_adoption_receipt_id,"
            "expected_day_revision,resulting_day_revision,total_actual_service_days,total_actual_service_hours,"
            "historical_floor_fee_ntd,client_obligation_amount_ntd,staff_obligation_amount_ntd,preview_fingerprint,"
            "command_fingerprint,idempotency_key,actor_id,reason,correlation_id,result_snapshot) "
            "VALUES(%s,%s,%s,0,1,24,48.0,0,14400,14400,%s,%s,%s,'synthetic','舊版未同步天數','legacy-drift','{}')",
            (f'legacy-drift:{case_no}', case_no, adoption_id, 'a' * 64, 'b' * 64, f'legacy-drift:{case_no}'),
        )
        event_id = int(cursor.lastrowid)
        cursor.execute(
            "INSERT INTO historical_service_day_items(event_id,assignment_id,staff_id,item_ordinal,"
            "actual_service_days,actual_service_hours,floor_fee_allocated_ntd,staff_obligation_amount_ntd,"
            "payroll_policy_version,payroll_policy_kind,hourly_rate_ntd) "
            "VALUES(%s,%s,%s,1,24,48.0,0,14400,'approved-rates-v1','citizen',300)",
            (event_id, case.assignment_id, case.staff_id),
        )
        cursor.execute(
            "INSERT INTO historical_service_day_projections(case_no,current_event_id,historical_adoption_receipt_id,"
            "day_revision,total_actual_service_days,total_actual_service_hours) VALUES(%s,%s,%s,1,24,48.0)",
            (case_no, event_id, adoption_id),
        )
    connection.commit()

    before = build_accounting_workspace(connection).query(case_no)
    assert before.scheme_case_total_ntd == 14400
    assert 'historical_client_obligations_total_mismatch' in before.accounting_pending_reasons

    diff_app = ClientDifferenceApplication(MySqlClientDifferenceRepository(connection), lambda: MySqlUnitOfWork(connection))
    diff_view = diff_app.query(case_no)
    first_item = next(item for item in diff_view.items if item.identity == case.client_obligation)
    assert first_item.effective_ntd == 12000
    assert first_item.computed_ntd == 8400

    adopted = diff_app.apply(ClientDifferenceCommand(
        case_no, case.client_obligation, 'adopt_calculation', None,
        '採用歷史最新計算', diff_view.version, f'{case_no}-adopt-calc', 'synthetic',
    ))
    first_adopted = next(item for item in adopted.items if item.identity == case.client_obligation)
    assert (first_adopted.effective_ntd, first_adopted.computed_ntd) == (8400, 8400)

    recon = MySqlClientReceiptReconciliationRepository(connection).query(case_no)
    by_id = {row['obligation_identity']: row['amount_due_ntd'] for row in recon['obligations']}
    assert (by_id[deposit_id], by_id[case.client_obligation]) == (6000, 8400)
    after = build_accounting_workspace(connection).query(case_no)
    assert 'historical_client_obligations_total_mismatch' not in after.accounting_pending_reasons


def test_historical_day_count_stale_preview_when_client_obligation_changes(scenarios):
    from subsystems.orders.historical_service_accounting_workflow import HistoricalServiceAccountingError

    connection, _ = scenarios
    case_no = '115990025'
    case, _ = _create_two_stage_historical_case(connection, case_no)
    workflow = HistoricalServiceAccountingWorkflow(
        MySqlHistoricalServiceAccountingRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    intent = ConfirmHistoricalServiceDaysIntent(
        case_no, (HistoricalActualServiceDaysInput(f'assignment:{case.assignment_id}', case.staff_id, 24),),
    )
    preview = workflow.preview(intent)
    diff_app = ClientDifferenceApplication(MySqlClientDifferenceRepository(connection), lambda: MySqlUnitOfWork(connection))
    diff_view = diff_app.query(case_no)
    diff_app.apply(ClientDifferenceCommand(
        case_no, case.client_obligation, 'manual_amount', 10000,
        '外部修改期款', diff_view.version, f'{case_no}-ext-edit', 'synthetic',
    ))

    with pytest.raises(HistoricalServiceAccountingError) as stale:
        workflow.apply(ApplyHistoricalServiceAccounting(
            intent, preview.facts.lifecycle_version, preview.facts.historical_day_revision,
            preview.facts.client_finance_version, preview.facts.payroll_version, preview.fingerprint,
            IdempotencyKey(f'{case_no}-stale-apply'), ActorContext('synthetic'), '應因期款變動拒絕',
            CorrelationId(f'{case_no}-stale-apply'),
        ))
    assert stale.value.error.code == 'historical_actual_service_days_candidate_stale'
    assert workflow.query(case_no).historical_day_revision == preview.facts.historical_day_revision


@pytest.mark.parametrize("deposit_paid", [False, True], ids=["stage-only-overpayment", "case-overpayment"])
def test_historical_partial_payment_overpayment_creates_and_adjusts_general_pending_refund(scenarios, deposit_paid):
    from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
    from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService

    connection, _ = scenarios
    case_no = '115990027' if deposit_paid else '115990026'
    case, deposit_id = _create_two_stage_historical_case(connection, case_no, paid_first=10000)
    if deposit_paid:
        service = CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection))
        with MySqlUnitOfWork(connection) as unit:
            service.execute(
                case_no, 'sinopac', 'client_receipt', deposit_id, 6000, '2025-02-15',
                '合成原訂金收款', case_no + '-deposit-paid', 'synthetic', settlement_mode='exact',
            )
            unit.commit()
    original_cash = _scenario['cash_snapshot'](connection, case)
    workflow = HistoricalServiceAccountingWorkflow(
        MySqlHistoricalServiceAccountingRepository(connection), lambda: MySqlUnitOfWork(connection),
    )
    assert_historical_service_preserved(connection, case)

    def pending():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT direction,amount_due_ntd,due_date FROM client_obligations "
                "WHERE case_no=%s AND obligation_type='refund' AND status='open' ORDER BY obligation_identity",
                (case_no,),
            )
            return list(cursor.fetchall())

    assert pending() == []
    # Whole case: 18,000 -> 14,400 -> 15,600. The same 10,000 first-stage cash
    # is not refundable unless the original 6,000 deposit was also received.
    for days, formal_total, surplus in ((24, 14400, 1600), (26, 15600, 400)):
        intent = ConfirmHistoricalServiceDaysIntent(
            case_no, (HistoricalActualServiceDaysInput(f'assignment:{case.assignment_id}', case.staff_id, days),),
        )
        preview = workflow.preview(intent)
        key = case_no + f'-{days}d'
        apply = ApplyHistoricalServiceAccounting(
            intent, preview.facts.lifecycle_version, preview.facts.historical_day_revision,
            preview.facts.client_finance_version, preview.facts.payroll_version, preview.fingerprint,
            IdempotencyKey(key), ActorContext('synthetic'), '補正歷史已完工服務天數', CorrelationId(key),
        )
        receipt = workflow.apply(apply)
        assert receipt.client_obligation_amount_ntd == formal_total
        assert workflow.apply(apply).replayed
        assert_historical_service_preserved(connection, case)
        assert pending() == ([
            {'direction': 'payable_to_client', 'amount_due_ntd': surplus, 'due_date': date(2025, 2, 15)},
        ] if deposit_paid else [])
        assert _scenario['cash_snapshot'](connection, case) == original_cash

def test_historical_open_stage_reduction_preserves_other_stage_adjustment(scenarios):
    """Apply approved historical amounts through the canonical Client Finance writer."""
    from types import SimpleNamespace

    from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
    from infrastructure.mysql.client_difference_repository import persist_historical_source_amounts
    from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService

    connection, _ = scenarios
    case_no = '115990028'
    case, deposit = _create_two_stage_historical_case(connection, case_no, first_ntd=5000)
    with MySqlUnitOfWork(connection) as unit:
        CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection)).execute(
            case_no, 'sinopac', 'client_receipt', deposit, 6000, '2025-02-15',
            '合成原訂金收款', case_no + '-original-paid', 'synthetic', settlement_mode='exact',
        )
        unit.commit()
    assert_historical_service_preserved(connection, case)
    cash = _scenario['cash_snapshot'](connection, case)

    def apply(identity, before, after, suffix):
        with MySqlUnitOfWork(connection) as unit, connection.cursor() as cursor:
            cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
            version = int(cursor.fetchone()['aggregate_version'])
            update = SimpleNamespace(identity=identity, before_computed=before, before_effective=before,
                                     computed=after, effective=after, mode='automatic')
            plan = SimpleNamespace(case_no=case_no, client_changed=True, client_version=version,
                                   client_updates=(update,), new_deposit=None)
            persist_historical_source_amounts(connection, plan, 'synthetic', '歷史案件帳務來源補正', case_no + suffix)
            unit.commit()

    def open_receivables():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT obligation_type,source_obligation_identity,amount_due_ntd FROM client_obligations "
                "WHERE case_no=%s AND direction='receivable_from_client' AND status='open' ORDER BY obligation_type",
                (case_no,),
            )
            return {(row["obligation_type"], row["source_obligation_identity"]): row["amount_due_ntd"]
                    for row in cursor.fetchall()}

    apply(deposit, 6000, 8000, '-raise-A')
    assert open_receivables() == {('first', None): 5000, ('adjustment', deposit): 2000}
    apply(case.client_obligation, 5000, 4000, '-lower-B')
    assert open_receivables() == {('first', None): 4000, ('adjustment', deposit): 2000}
    assert _scenario['cash_snapshot'](connection, case) == cash


def _seed_confirmed_staff_split(connection, case, *, total=72000, subsidy=12000):
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState

    MySqlAccountingWorkspaceState(connection).append_subsidy_plan(
        case.case_no, 1, 'split', 'synthetic', case.case_no + '-confirmed-split',
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE government_subsidy_amount_controls SET computed_ntd=%s,effective_ntd=%s WHERE case_no=%s",
            (subsidy, subsidy, case.case_no),
        )
        cursor.executemany(
            "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
            "VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE amount_ntd=VALUES(amount_ntd),due_date=VALUES(due_date)",
            (
                (case.staff_obligation, 'client', total - subsidy, date(2025, 2, 15)),
                (case.staff_obligation, 'subsidy', subsidy, date(2025, 3, 15)),
            ),
        )
    connection.commit()


def _staff_installment_snapshot(connection, case):
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments '
            'WHERE obligation_identity=%s ORDER BY funding_kind',
            (case.staff_obligation,),
        )
        return tuple((r['funding_kind'], r['amount_ntd'], r['due_date']) for r in cursor.fetchall())


@pytest.mark.parametrize(('case_no', 'status', 'intervention'), [
    ('115990531', '歷史訂單－服務中', 'manual_client'),
    ('115990532', '歷史訂單－服務中', 'received_deposit'),
    ('115990533', '歷史訂單－服務完成', 'manual_client'),
    ('115990534', '歷史訂單－服務完成', 'received_deposit'),
    ('115990535', '歷史訂單－服務完成', 'none'),
])
def test_historical_floor_fee_syncs_confirmed_unpaid_split(scenarios, case_no, status, intervention):
    from infrastructure.mysql.accounting_freeze import is_case_accounting_intervened, is_staff_payroll_accounting_frozen
    from infrastructure.mysql.case_manual_supplement_repository import MySqlCaseManualSupplementRepository
    from subsystems.finance_import.case_manual_supplement import CaseManualSupplementService
    from subsystems.orders.terms_workflow import OrderTermsApplyRequest

    connection, _ = scenarios
    case = _scenario['create_historical_scenario'](
        connection, case_no, paid=0, client_stage='deposit' if intervention == 'received_deposit' else 'first',
    )
    _seed_confirmed_staff_split(connection, case)
    client_amounts = MySqlClientDifferenceRepository(connection)
    if intervention == 'manual_client':
        with MySqlUnitOfWork(connection) as unit:
            client_amounts.apply(ClientDifferenceCommand(
                case_no, case.client_obligation, 'manual_amount', 70000,
                '人工確認客戶期款', client_amounts.query(case_no).version, case_no + '-manual-client', 'synthetic',
            ))
            unit.commit()
    elif intervention == 'received_deposit':
        with MySqlUnitOfWork(connection) as unit:
            CaseManualSupplementService(MySqlCaseManualSupplementRepository(connection)).execute(
                case_no, 'sinopac', 'client_receipt', case.client_obligation, 5000, '2025-02-15',
                '原訂金付款', case_no + '-customer-paid', 'synthetic', settlement_mode='partial',
            )
            unit.commit()

    with connection.cursor() as cursor:
        if status == '歷史訂單－服務中':
            cursor.execute('UPDATE orders SET status=%s WHERE case_no=%s', (status, case_no))
        assert is_case_accounting_intervened(cursor, case_no) is (intervention != 'none')
        assert not is_staff_payroll_accounting_frozen(cursor, case_no)
    connection.commit()
    before = _scenario['cash_snapshot'](connection, case)
    assert not before['staff_cash']
    assert bool(before['client_cash']) is (intervention == 'received_deposit')
    repository = MySqlOrderTermsRepository(connection)
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection), SystemBusinessClock())
    original = repository.load_for_query(case_no).registry.order.terms
    proposed = replace(original, floor_fee=MoneyNTD(1500))
    preview = workflow.preview(case_no, proposed)

    assert preview.historical_correction is not None
    assert preview.historical_correction.staff_updates
    assert preview.payroll_version is not None
    assert preview.client_finance_version is not None
    assert_payroll_expected(connection, case, 72000)
    key = case_no + '-split-floor'
    request = OrderTermsApplyRequest(
        case_no, proposed, ExpectedVersion(preview.order_version), ExpectedVersion(preview.scheduling_version),
        ExpectedVersion(preview.client_finance_version), ExpectedVersion(preview.payroll_version),
        preview.fingerprint, IdempotencyKey(key), ActorContext('synthetic'), '新增樓層費', CorrelationId(key),
    )
    receipt = workflow.apply(request)
    assert workflow.apply(request) == receipt
    assert_payroll_expected(connection, case, 73500)
    parts = _staff_installment_snapshot(connection, case)
    assert parts == (('client', 61500, date(2025, 2, 15)), ('subsidy', 12000, date(2025, 3, 15)))
    assert sum(amount for _, amount, _ in parts) == 73500
    with connection.cursor() as cursor:
        cursor.execute('SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity=%s', (case.staff_obligation,))
        assert cursor.fetchone()['amount_due_ntd'] == 73500
    assert _scenario['cash_snapshot'](connection, case) == before
    if intervention == 'manual_client':
        (manual,) = tuple(item for item in client_amounts.query(case_no).items if item.identity == case.client_obligation)
        assert manual.mode == 'manual' and manual.effective_ntd == 70000
    assert_historical_service_preserved(connection, case, status)


def test_historical_floor_fee_below_existing_subsidy_is_blocked_without_writes(scenarios):
    from subsystems.orders.terms_workflow import TermsWorkflowError, OrderTermsApplyRequest

    connection, _ = scenarios
    case_no = '115990536'
    case = _scenario['create_historical_scenario'](connection, case_no, paid=0)
    repository = MySqlOrderTermsRepository(connection)
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection), SystemBusinessClock())
    original = repository.load_for_query(case_no).registry.order.terms
    with_floor = replace(original, floor_fee=MoneyNTD(1500))
    added = workflow.preview(case_no, with_floor)
    assert added.payroll_version is not None
    assert added.client_finance_version is not None
    key = case_no + '-set-starting-floor'
    workflow.apply(OrderTermsApplyRequest(
        case_no, with_floor, ExpectedVersion(added.order_version), ExpectedVersion(added.scheduling_version),
        ExpectedVersion(added.client_finance_version), ExpectedVersion(added.payroll_version),
        added.fingerprint, IdempotencyKey(key), ActorContext('synthetic'), '設定原樓層費', CorrelationId(key),
    ))
    assert_payroll_expected(connection, case, 73500)
    _seed_confirmed_staff_split(connection, case, total=73500, subsidy=72500)
    before = _staff_installment_snapshot(connection, case)
    cash = _scenario['cash_snapshot'](connection, case)
    with pytest.raises((TermsWorkflowError, ValueError)) as blocked:
        workflow.preview(case_no, original)
    error = blocked.value
    assert (error.error.code if isinstance(error, TermsWorkflowError) else str(error)) == 'payroll_installment_amount_below_subsidy'
    assert repository.load_for_query(case_no).registry.order.terms == with_floor
    assert_payroll_expected(connection, case, 73500)
    assert _staff_installment_snapshot(connection, case) == before
    assert _scenario['cash_snapshot'](connection, case) == cash


@pytest.mark.parametrize(('case_no', 'confirmed_split'), [('115990537', False), ('115990538', True)])
def test_historical_floor_fee_preserves_paid_staff_with_or_without_split(scenarios, case_no, confirmed_split):
    from infrastructure.mysql.accounting_freeze import is_case_accounting_intervened, is_staff_payroll_accounting_frozen
    from subsystems.orders.terms_workflow import OrderTermsApplyRequest

    connection, _ = scenarios
    case = _scenario['create_historical_scenario'](connection, case_no, paid=24000)
    if confirmed_split:
        _seed_confirmed_staff_split(connection, case)
    before = _scenario['cash_snapshot'](connection, case)
    installments = _staff_installment_snapshot(connection, case)
    assert before['staff_cash'] and before['staff_allocations']
    with connection.cursor() as cursor:
        assert is_case_accounting_intervened(cursor, case_no)
        assert is_staff_payroll_accounting_frozen(cursor, case_no)
        cursor.execute('SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity=%s', (case.staff_obligation,))
        amount_due = cursor.fetchone()['amount_due_ntd']

    repository = MySqlOrderTermsRepository(connection)
    workflow = OrderTermsWorkflow(repository, lambda: MySqlUnitOfWork(connection), SystemBusinessClock())
    original = repository.load_for_query(case_no).registry.order.terms
    proposed = replace(original, floor_fee=MoneyNTD(1500))
    preview = workflow.preview(case_no, proposed, floor_fee_correction=True)
    assert preview.historical_correction is not None
    assert not preview.historical_correction.staff_updates
    assert preview.client_finance_version is not None
    key = case_no + '-paid-staff-floor'
    workflow.apply(OrderTermsApplyRequest(
        case_no, proposed, ExpectedVersion(preview.order_version), ExpectedVersion(preview.scheduling_version),
        ExpectedVersion(preview.client_finance_version), None, preview.fingerprint, IdempotencyKey(key),
        ActorContext('synthetic'), '更正樓層費不覆寫已付薪資', CorrelationId(key), floor_fee_correction=True,
    ))
    assert repository.load_for_query(case_no).registry.order.terms.floor_fee.amount == 1500
    assert _scenario['cash_snapshot'](connection, case) == before
    assert _staff_installment_snapshot(connection, case) == installments
    with connection.cursor() as cursor:
        cursor.execute('SELECT amount_due_ntd FROM staff_obligations WHERE obligation_identity=%s', (case.staff_obligation,))
        assert cursor.fetchone()['amount_due_ntd'] == amount_due
